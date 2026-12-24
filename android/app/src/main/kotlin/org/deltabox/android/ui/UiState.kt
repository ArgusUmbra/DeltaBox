package org.deltabox.android.ui

import org.deltabox.android.record.StorageDecision
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.sb.SpiritBoxConfig
import org.deltabox.android.sb.SpiritBoxValidation
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/**
 * Explicit session lifecycle phases for accurate operator display across acquisition,
 * shutdown draining, post-acquisition sealing/analysis, and terminal states.
 */
enum class SessionPhase(val isActive: Boolean, val isTerminal: Boolean, val label: String) {
    IDLE(false, false, "IDLE"),
    STARTING(true, false, "STARTING (preflight & receiver setup)"),
    RUNNING(true, false, "RUNNING"),
    STOPPING(true, false, "STOPPING (draining streams)"),
    FINALIZING(true, false, "FINALIZING (sealing evidence & analysis)"),
    COMPLETED(false, true, "COMPLETED"),
    INCOMPLETE(false, true, "INCOMPLETE"),
    ABORTED(false, true, "ABORTED"),
    FAILED(false, true, "FAILED");

    companion object {
        fun fromManifestStatus(status: Any?): SessionPhase = when (status?.toString()) {
            "COMPLETE" -> COMPLETED
            "INCOMPLETE" -> INCOMPLETE
            "ABORTED" -> ABORTED
            else -> FAILED
        }
    }
}

enum class UiUpdateKind { LIVE_ONLY, STRUCTURAL }

/**
 * Coalesces high-frequency (e.g. 50 Hz) live telemetry notifications into a steady 5-10 Hz
 * UI cadence (default 125 ms = 8 Hz) while delivering structural state transitions immediately.
 * Pure JVM (no Android Handler dependency) so coalescing guarantees are unit-testable.
 */
class UiRenderCoalescer(
    val minLiveIntervalMs: Long = DEFAULT_LIVE_INTERVAL_MS,
    private val clockMs: () -> Long = System::currentTimeMillis,
    private val postImmediate: (Runnable) -> Unit,
    private val postDelayed: (Runnable, Long) -> Unit,
    private val onDeliver: (UiUpdateKind) -> Unit,
) {
    private val lock = Any()
    private var pendingKind: UiUpdateKind? = null
    private var lastLiveDeliveredMs = Long.MIN_VALUE / 4
    val liveRequests = AtomicLong()
    val liveCoalesced = AtomicLong()
    val liveDelivered = AtomicLong()
    val structuralDelivered = AtomicLong()

    fun requestLive() {
        liveRequests.incrementAndGet()
        var scheduleDelay: Long? = null
        synchronized(lock) {
            if (pendingKind != null) {
                liveCoalesced.incrementAndGet()
                return
            }
            pendingKind = UiUpdateKind.LIVE_ONLY
            val elapsed = clockMs() - lastLiveDeliveredMs
            scheduleDelay = if (elapsed >= minLiveIntervalMs) 0L else (minLiveIntervalMs - elapsed)
        }
        val d = scheduleDelay!!
        val task = Runnable { deliver() }
        if (d <= 0L) postImmediate(task) else postDelayed(task, d)
    }

    fun requestStructural() {
        var shouldPost = false
        synchronized(lock) {
            if (pendingKind == null) {
                pendingKind = UiUpdateKind.STRUCTURAL
                shouldPost = true
            } else {
                // Upgrade any already-queued live update to structural; post immediately so we don't wait for delay
                val wasLive = pendingKind == UiUpdateKind.LIVE_ONLY
                pendingKind = UiUpdateKind.STRUCTURAL
                shouldPost = wasLive
            }
        }
        if (shouldPost) postImmediate(Runnable { deliver() })
    }

    private fun deliver() {
        val kind = synchronized(lock) {
            val k = pendingKind ?: return
            pendingKind = null
            if (k == UiUpdateKind.LIVE_ONLY) lastLiveDeliveredMs = clockMs()
            k
        }
        if (kind == UiUpdateKind.LIVE_ONLY) liveDelivered.incrementAndGet() else structuralDelivered.incrementAndGet()
        onDeliver(kind)
    }

    companion object {
        /** 125 ms = 8 Hz (centered in the 5-10 Hz target window). */
        const val DEFAULT_LIVE_INTERVAL_MS = 125L
    }
}

/**
 * Caches [SpiritBoxConfig] validation, fingerprint SHA-256 and planned storage requirement
 * until the configuration or setup label actually changes.
 */
class SpiritBoxConfigCache {
    data class Entry(
        val config: SpiritBoxConfig,
        val setupLabel: String,
        val validation: SpiritBoxValidation,
        val fingerprintSha256: String?,
        val requiredStorageBytes: Long,
    )

    @Volatile private var cached: Entry? = null
    val hits = AtomicLong()
    val recomputes = AtomicLong()

    fun get(config: SpiritBoxConfig, setupLabel: String): Entry {
        val normalized = config.copy(setupLabel = setupLabel)
        val cur = cached
        if (cur != null && cur.config == normalized && cur.setupLabel == setupLabel) {
            hits.incrementAndGet()
            return cur
        }
        recomputes.incrementAndGet()
        val v = normalized.validate()
        val fp = if (v.ok) normalized.fingerprintSha256() else null
        val reqBytes = if (v.ok) StoragePolicy.requiredBytes(normalized.toDualConfig().base.plannedRecordingBytes) else 0L
        val next = Entry(normalized, setupLabel, v, fp, reqBytes)
        cached = next
        return next
    }
}

/**
 * Coordinates off-main-thread storage capacity checks and explicit on-drive verifications:
 * - Main-thread reads ([cachedDecision]) NEVER perform blocking SAF I/O.
 * - Overlapping probe / verification requests are rejected cleanly rather than piling up on USB.
 * - Generation tokens discard stale asynchronous completions if the storage target changed mid-flight.
 * - Passive capacity refreshes are skipped while an acquisition/sealing session is active.
 */
class AsyncStorageGate(
    private val nowMs: () -> Long = System::currentTimeMillis,
    private val verifyMaxAgeMs: Long = VERIFY_CACHE_MS,
) {
    data class Snapshot(val target: StorageTarget, val decision: StorageDecision, val atMs: Long, val explicitVerify: Boolean)

    private val lock = Any()
    private val generation = AtomicLong(0L)
    @Volatile private var currentTarget: StorageTarget? = null
    @Volatile private var explicitVerified: Snapshot? = null
    @Volatile private var passiveSnapshot: Snapshot? = null
    private val verifyInFlight = AtomicBoolean(false)
    private val probeInFlight = AtomicBoolean(false)

    val queriesStarted = AtomicLong()
    val overlapsBlocked = AtomicLong()
    val staleDiscarded = AtomicLong()
    val lastQueryMs = AtomicLong()

    fun isVerifying(): Boolean = verifyInFlight.get()
    fun isProbing(): Boolean = probeInFlight.get()
    fun currentGeneration(): Long = generation.get()

    /** Called whenever the selected storage target changes or is cleared; invalidates in-flight results. */
    fun setTarget(target: StorageTarget?) {
        synchronized(lock) {
            if (currentTarget === target) return
            currentTarget = target
            generation.incrementAndGet()
            explicitVerified = null
            passiveSnapshot = null
        }
    }

    /** Returns the explicit on-drive verification snapshot for [target], or null if unverified/different target. */
    fun verifiedFor(target: StorageTarget?): Snapshot? {
        if (target == null) return null
        return explicitVerified?.takeIf { it.target === target }
    }

    /**
     * Strictly non-blocking read for UI rendering: returns the fresh explicit verification if valid (< 10 min),
     * else the latest asynchronous passive probe snapshot for [target], else null. NEVER calls [StorageTarget.capacity].
     */
    fun cachedDecision(target: StorageTarget?): StorageDecision? {
        if (target == null) return null
        val v = explicitVerified
        if (v != null && v.target === target) {
            val age = nowMs() - v.atMs
            if (age in 0 until verifyMaxAgeMs) return v.decision
        }
        val p = passiveSnapshot
        if (p != null && p.target === target) return p.decision
        return null
    }

    /**
     * Attempts to begin an explicit on-drive verification for [target].
     * Returns a generation token to pass to [completeVerify], or null if blocked (no target or already running).
     */
    fun tryBeginVerify(target: StorageTarget?): Long? {
        if (target == null) return null
        val gen = synchronized(lock) {
            if (currentTarget !== target) return null
            generation.get()
        }
        if (!verifyInFlight.compareAndSet(false, true)) {
            overlapsBlocked.incrementAndGet()
            return null
        }
        queriesStarted.incrementAndGet()
        return gen
    }

    /** Completes an explicit verification; discards the result if [target]/[gen] is stale. */
    fun completeVerify(target: StorageTarget, gen: Long, decision: StorageDecision?, elapsedMs: Long): Boolean {
        lastQueryMs.set(elapsedMs)
        return try {
            if (decision == null) return false
            synchronized(lock) {
                if (generation.get() != gen || currentTarget !== target) {
                    staleDiscarded.incrementAndGet()
                    false
                } else {
                    val snap = Snapshot(target, decision, nowMs(), explicitVerify = true)
                    explicitVerified = snap
                    passiveSnapshot = snap
                    true
                }
            }
        } finally {
            verifyInFlight.set(false)
        }
    }

    /**
     * Attempts to begin a non-destructive background capacity check for [target] (skipped if busy or already running).
     */
    fun tryBeginPassiveProbe(target: StorageTarget?, sessionBusy: Boolean): Long? {
        if (target == null || sessionBusy || verifyInFlight.get()) return null
        val gen = synchronized(lock) {
            if (currentTarget !== target) return null
            generation.get()
        }
        if (!probeInFlight.compareAndSet(false, true)) {
            overlapsBlocked.incrementAndGet()
            return null
        }
        queriesStarted.incrementAndGet()
        return gen
    }

    fun completePassiveProbe(target: StorageTarget, gen: Long, decision: StorageDecision?, elapsedMs: Long): Boolean {
        lastQueryMs.set(elapsedMs)
        return try {
            if (decision == null) return false
            synchronized(lock) {
                if (generation.get() != gen || currentTarget !== target) {
                    staleDiscarded.incrementAndGet()
                    false
                } else {
                    passiveSnapshot = Snapshot(target, decision, nowMs(), explicitVerify = false)
                    true
                }
            }
        } finally {
            probeInFlight.set(false)
        }
    }

    companion object {
        const val VERIFY_CACHE_MS = 600_000L
    }
}

/**
 * Lightweight UI & lifecycle performance counters exposed for hardware acceptance verification.
 */
class UiPerfStats {
    val liveRenders = AtomicLong()
    val structuralRenders = AtomicLong()
    val permBoxRebuilds = AtomicLong()
    val lastRenderUs = AtomicLong()
    val maxRenderUs = AtomicLong()
    val lastFinalizingMs = AtomicLong()

    fun recordRenderNs(durationNs: Long, structural: Boolean) {
        if (structural) structuralRenders.incrementAndGet() else liveRenders.incrementAndGet()
        val us = durationNs / 1_000L
        lastRenderUs.set(us)
        while (true) {
            val prev = maxRenderUs.get()
            if (us <= prev || maxRenderUs.compareAndSet(prev, us)) break
        }
    }

    fun resetSessionCounters() {
        liveRenders.set(0)
        structuralRenders.set(0)
        permBoxRebuilds.set(0)
        lastRenderUs.set(0)
        maxRenderUs.set(0)
        lastFinalizingMs.set(0)
    }

    fun formatSummary(coalescer: UiRenderCoalescer?, cache: SpiritBoxConfigCache, storage: AsyncStorageGate): String {
        val raw = coalescer?.liveRequests?.get() ?: 0L
        val coal = coalescer?.liveCoalesced?.get() ?: 0L
        return "UI perf: renders live=${liveRenders.get()} struct=${structuralRenders.get()} (raw=$raw coalesced=$coal) " +
            "permRebuilds=${permBoxRebuilds.get()} renderMs=%.2f/%.2f".format(lastRenderUs.get() / 1000.0, maxRenderUs.get() / 1000.0) +
            "\n   cfgCache hit=${cache.hits.get()} calc=${cache.recomputes.get()} | " +
            "SAF async=${storage.queriesStarted.get()} blk=${storage.overlapsBlocked.get()} stale=${storage.staleDiscarded.get()} " +
            "last=${storage.lastQueryMs.get()}ms | sealMs=${lastFinalizingMs.get()}ms"
    }
}
