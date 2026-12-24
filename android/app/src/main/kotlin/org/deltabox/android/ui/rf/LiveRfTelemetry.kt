package org.deltabox.android.ui.rf

import org.deltabox.android.ui.SessionPhase
import kotlin.math.abs

/**
 * Pure-JVM live RF instrumentation model for Phase 4C.
 *
 * Receiver-keyed (`Map<String, ...>`) so visualization models do not hard-limit future Spatial DeltaBox
 * expansion, while current acquisition strictly uses RX-A and RX-B.
 *
 * Scientific invariants enforced here:
 * - Never presents a scheduled or unverified frequency as an observed active frequency.
 * - Strictly reports RF power in dBFS (never dBm).
 * - Explicitly distinguishes IDLE, STARTING, RETUNING, VALID, STALE, INVALID, UNAVAILABLE, FINALIZING, and HISTORICAL.
 * - Never computes or exposes a cross-receiver power difference unless both receivers hold fresh VALID observations
 *   at the same observed frequency (and same sweep slot when applicable) within the shared-window skew bound.
 * - Rolling RF history is strictly bounded and never interpolates across invalid/stale/retune gaps OR across
 *   frequency/slot transitions (a swept-frequency power history is never rendered as a continuous single-frequency curve).
 */
enum class ReceiverObsState(val badge: String) {
    IDLE("IDLE"),
    STARTING("STARTING"),
    RETUNING("RETUNING"),
    VALID("VALID"),
    STALE("STALE"),
    INVALID("INVALID"),
    UNAVAILABLE("UNAVAILABLE"),
    FINALIZING("FINALIZING"),
    HISTORICAL("LAST"),
}

data class ReceiverLiveObservation(
    val role: String,
    val state: ReceiverObsState,
    val observedHz: Int?,
    val slot: Long?,
    val powerDbfs: Double?,
    val noiseFloorDbfsPerBin: Double?,
    val obsIndex: Long?,
    val obsTimestampNs: Long?,
    val ageMs: Long?,
    val isRetuning: Boolean,
    val monitorActive: Boolean,
    val ringDrops: Long = 0L,
    val usbLost: Long = 0L,
    val monitorDrops: Long = 0L,
    val retuneFailures: Long = 0L,
    val missedSlots: Long = 0L,
) {
    val hasFaultOrLoss: Boolean
        get() = ringDrops > 0L || usbLost > 0L || monitorDrops > 0L || retuneFailures > 0L || missedSlots > 0L

    val healthLabel: String
        get() = when {
            state == ReceiverObsState.IDLE -> "IDLE"
            state == ReceiverObsState.STARTING -> "STARTING"
            retuneFailures > 0L -> "RETUNE FAULT ($retuneFailures)"
            ringDrops > 0L || usbLost > 0L -> "RF/USB LOSS"
            monitorDrops > 0L -> "MON DROP ($monitorDrops)"
            missedSlots > 0L -> "MISSED ($missedSlots)"
            state == ReceiverObsState.VALID -> "HEALTHY"
            state == ReceiverObsState.RETUNING -> "RETUNING"
            state == ReceiverObsState.STALE -> "STALE"
            state == ReceiverObsState.INVALID -> if (monitorActive) "INVALID OBS" else "NO MONITOR"
            state == ReceiverObsState.FINALIZING -> "SEALING"
            state == ReceiverObsState.HISTORICAL -> "SEALED"
            else -> "NO MONITOR"
        }

    fun formatFreqMhz(): String = when {
        state == ReceiverObsState.RETUNING -> "RETUNING…"
        state == ReceiverObsState.HISTORICAL && observedHz != null -> "Last: ${formatMhz(observedHz)}"
        observedHz != null -> formatMhz(observedHz)
        state == ReceiverObsState.IDLE -> "IDLE"
        state == ReceiverObsState.STARTING -> "STARTING…"
        state == ReceiverObsState.FINALIZING -> "FINALIZING…"
        else -> "UNAVAILABLE"
    }

    fun formatPowerDbfs(): String = when {
        state == ReceiverObsState.VALID && powerDbfs != null && powerDbfs.isFinite() -> "${formatFixed1(powerDbfs)} dBFS"
        state == ReceiverObsState.STALE && powerDbfs != null && powerDbfs.isFinite() -> "${formatFixed1(powerDbfs)} dBFS (stale)"
        state == ReceiverObsState.HISTORICAL && powerDbfs != null && powerDbfs.isFinite() -> "Last ${formatFixed1(powerDbfs)} dBFS"
        state == ReceiverObsState.RETUNING -> "RETUNING"
        state == ReceiverObsState.INVALID -> "INVALID"
        state == ReceiverObsState.IDLE -> "-- dBFS"
        state == ReceiverObsState.STARTING -> "PREFLIGHT"
        state == ReceiverObsState.FINALIZING -> "SEALING"
        else -> "UNAVAILABLE"
    }
}

data class ComparisonSnapshot(
    val valid: Boolean,
    val primaryRole: String = "RX-A",
    val secondaryRole: String = "RX-B",
    val deltaDb: Double? = null,
    val sharedHz: Int? = null,
    val sharedSlot: Long? = null,
    val skewMs: Double? = null,
    val statusLabel: String,
    val reason: String? = null,
) {
    fun formatDelta(): String = if (valid && deltaDb != null && deltaDb.isFinite()) {
        "${formatFixed1(deltaDb, forceSign = true)} dB"
    } else {
        "--"
    }
}

data class LiveInstrumentationSnapshot(
    val phase: SessionPhase,
    val protocolId: String?,
    val sweptFrequency: Boolean,
    val elapsedMs: Long?,
    val plannedDurationMs: Long?,
    val recordingStatus: String,
    val heroFrequencyText: String,
    val heroFrequencySubtitle: String,
    val receivers: Map<String, ReceiverLiveObservation>,
    val comparison: ComparisonSnapshot,
    val staleWallMs: Long?,
) {
    fun formatElapsedTimer(): String {
        val el = elapsedMs ?: return "00:00"
        val clamped = maxOf(0L, el)
        val totalTenths = clamped / 100L
        val tenths = totalTenths % 10L
        val totalSec = totalTenths / 10L
        val mins = totalSec / 60L
        val secs = totalSec % 60L
        return if (phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING) {
            "${formatTwoDigits(mins)}:${formatTwoDigits(secs)}.$tenths"
        } else {
            "${formatTwoDigits(mins)}:${formatTwoDigits(secs)}"
        }
    }

    fun formatPlannedSuffix(): String {
        val tot = plannedDurationMs ?: return ""
        val totalSec = maxOf(0L, tot) / 1000L
        val mins = totalSec / 60L
        val secs = totalSec % 60L
        return "/ ${formatTwoDigits(mins)}:${formatTwoDigits(secs)}"
    }
}

data class RfSamplePoint(
    val sampleMs: Long,
    val obsTimestampNs: Long?,
    val observedHz: Int?,
    val slot: Long?,
    val powerDbfs: Double?,
    val state: ReceiverObsState,
) {
    val isPlottable: Boolean get() = state == ReceiverObsState.VALID && powerDbfs != null && powerDbfs.isFinite()
}

/**
 * A contiguous segment of plottable samples at ONE constant observed frequency and slot.
 * Never bridges across retunes, invalid/stale gaps, or frequency hops.
 */
data class RfTraceSegment(
    val role: String,
    val observedHz: Int?,
    val slot: Long?,
    val points: List<RfSamplePoint>,
)

/**
 * Bounded, receiver-keyed rolling RF observation buffer for live visualization.
 * Thread-safe for 8 Hz UI append + draw reads; strictly bounded to [capacity] points per receiver.
 */
class RollingRfHistory(val capacity: Int = DEFAULT_CAPACITY) {
    init {
        require(capacity >= 4) { "capacity must be >= 4" }
    }

    private val lock = Any()
    private val buffers = LinkedHashMap<String, ArrayDeque<RfSamplePoint>>()
    @Volatile var sweptFrequency: Boolean = true
        private set
    @Volatile var version: Long = 0L
        private set

    fun clear() = synchronized(lock) {
        buffers.clear()
        sweptFrequency = true
        version++
    }

    fun record(snapshot: LiveInstrumentationSnapshot, sampleMs: Long) {
        if (snapshot.phase != SessionPhase.RUNNING && snapshot.phase != SessionPhase.STOPPING) return
        synchronized(lock) {
            sweptFrequency = snapshot.sweptFrequency
            var mutated = false
            for ((role, obs) in snapshot.receivers) {
                val dq = buffers.getOrPut(role) { ArrayDeque(capacity) }
                // Avoid duplicate samples for identical timestamp when UI re-renders without new telemetry
                val prev = dq.lastOrNull()
                if (prev != null && prev.sampleMs == sampleMs && prev.obsTimestampNs == obs.obsTimestampNs && prev.state == obs.state) {
                    continue
                }
                val pt = RfSamplePoint(
                    sampleMs = sampleMs,
                    obsTimestampNs = obs.obsTimestampNs,
                    observedHz = if (obs.state == ReceiverObsState.VALID) obs.observedHz else null,
                    slot = if (obs.state == ReceiverObsState.VALID) obs.slot else null,
                    powerDbfs = if (obs.state == ReceiverObsState.VALID) obs.powerDbfs else null,
                    state = obs.state,
                )
                if (dq.size >= capacity) dq.removeFirst()
                dq.addLast(pt)
                mutated = true
            }
            if (mutated) version++
        }
    }

    fun roles(): List<String> = synchronized(lock) { buffers.keys.toList() }

    fun points(role: String): List<RfSamplePoint> = synchronized(lock) {
        buffers[role]?.toList().orEmpty()
    }

    /** Single-lock copy of all receiver buffers for low-overhead chart rendering. */
    fun snapshot(): Map<String, List<RfSamplePoint>> = synchronized(lock) {
        if (buffers.isEmpty()) return emptyMap()
        val out = LinkedHashMap<String, List<RfSamplePoint>>(buffers.size)
        for ((k, v) in buffers) out[k] = v.toList()
        out
    }

    fun size(role: String): Int = synchronized(lock) { buffers[role]?.size ?: 0 }

    /**
     * Splits a receiver's rolling history into scientifically valid trace segments.
     * Rules:
     * - Non-VALID points (RETUNING, STALE, INVALID, UNAVAILABLE) always terminate the current segment (no interpolation).
     * - A change in [RfSamplePoint.observedHz] or [RfSamplePoint.slot] always starts a new segment so a swept-frequency
     *   power history is never connected as a continuous single-frequency curve.
     */
    fun traceSegments(role: String): List<RfTraceSegment> {
        val pts = points(role)
        val out = ArrayList<RfTraceSegment>()
        var cur = ArrayList<RfSamplePoint>()
        var curHz: Int? = null
        var curSlot: Long? = null
        fun flush() {
            if (cur.isNotEmpty()) {
                out += RfTraceSegment(role, curHz, curSlot, cur.toList())
                cur = ArrayList()
                curHz = null
                curSlot = null
            }
        }
        for (p in pts) {
            if (!p.isPlottable) {
                flush()
                continue
            }
            if (cur.isNotEmpty() && (p.observedHz != curHz || p.slot != curSlot)) {
                flush()
            }
            if (cur.isEmpty()) {
                curHz = p.observedHz
                curSlot = p.slot
            }
            cur += p
        }
        flush()
        return out
    }

    companion object {
        /** 120 samples at 8 Hz = 15 s rolling window; strictly bounded memory. */
        const val DEFAULT_CAPACITY = 120
    }
}

object LiveRfEvaluator {
    /** Observations older than 600 ms during active acquisition are marked STALE (blocks arrive every 10 ms). */
    const val STALE_OBS_MS = 600L

    /** If no live callback has arrived for > 1 000 ms while RUNNING, live readings become STALE. */
    const val STALE_FEED_WALL_MS = 1_000L

    /** Maximum timestamp skew between RX-A and RX-B monitor observations for a valid live simultaneous comparison. */
    const val MAX_COMPARISON_SKEW_NS = 200_000_000L

    val DEFAULT_ROLES = listOf("RX-A", "RX-B")

    fun evaluate(
        phase: SessionPhase,
        live: Map<String, Any?>?,
        lastLiveWallMs: Long?,
        nowWallMs: Long,
    ): LiveInstrumentationSnapshot {
        val elapsedMs = (live?.get("elapsed_ms") as? Number)?.toLong()
        val plannedMs = (live?.get("planned_duration_ms") as? Number)?.toLong()
        val protocolId = live?.get("protocol_id")?.toString()
        val swept = (live?.get("swept_frequency") as? Boolean) ?: true
        val liveActive = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        val feedStaleMs = if (liveActive && lastLiveWallMs != null) maxOf(0L, nowWallMs - lastLiveWallMs) else null
        val feedIsStale = feedStaleMs != null && feedStaleMs > STALE_FEED_WALL_MS

        @Suppress("UNCHECKED_CAST")
        val rawRxMap = live?.get("receivers") as? Map<String, Map<String, Any?>>
        val roleOrder = if (!rawRxMap.isNullOrEmpty()) rawRxMap.keys.toList() else DEFAULT_ROLES

        val receivers = LinkedHashMap<String, ReceiverLiveObservation>()
        for (role in roleOrder) {
            val raw = rawRxMap?.get(role)
            receivers[role] = evaluateReceiver(role, phase, live, raw, feedStaleMs, feedIsStale)
        }

        val comparison = evaluateComparison(phase, receivers, primaryRole = "RX-A", secondaryRole = "RX-B")
        val (heroFreq, heroSub) = formatHeroFrequency(phase, live, receivers)
        val recStatus = formatRecordingStatus(phase, live)

        return LiveInstrumentationSnapshot(
            phase = phase,
            protocolId = protocolId,
            sweptFrequency = swept,
            elapsedMs = elapsedMs,
            plannedDurationMs = plannedMs,
            recordingStatus = recStatus,
            heroFrequencyText = heroFreq,
            heroFrequencySubtitle = heroSub,
            receivers = receivers,
            comparison = comparison,
            staleWallMs = feedStaleMs,
        )
    }

    private fun evaluateReceiver(
        role: String,
        phase: SessionPhase,
        live: Map<String, Any?>?,
        raw: Map<String, Any?>?,
        feedStaleMs: Long?,
        feedIsStale: Boolean,
    ): ReceiverLiveObservation {
        if (phase == SessionPhase.IDLE && live == null) {
            return ReceiverLiveObservation(role, ReceiverObsState.IDLE, null, null, null, null, null, null, null, false, false)
        }
        if (phase == SessionPhase.STARTING) {
            return ReceiverLiveObservation(role, ReceiverObsState.STARTING, null, null, null, null, null, null, null, false, false)
        }

        val fallbackHz = when (role) {
            "RX-A" -> (live?.get("rx_a_hz") as? Number)?.toInt()
            "RX-B" -> (live?.get("rx_b_hz") as? Number)?.toInt()
            else -> null
        }
        val obsHz = (raw?.get("obs_hz") as? Number)?.toInt()
        val observedActiveHz = (raw?.get("observed_hz") as? Number)?.toInt()
        val retuning = raw?.get("retuning") == true
        val obsValid = raw?.get("obs_valid") == true
        val slot = (raw?.get("obs_slot") as? Number)?.toLong() ?: (raw?.get("active_slot") as? Number)?.toLong()
        val power = (raw?.get("power_dbfs") as? Number)?.toDouble()?.takeIf { it.isFinite() }
        val floor = (raw?.get("noise_floor_dbfs_per_bin") as? Number)?.toDouble()?.takeIf { it.isFinite() }
        val obsIndex = (raw?.get("obs_index") as? Number)?.toLong()
        val obsTsNs = (raw?.get("obs_t_end_ns") as? Number)?.toLong()
        val rawAgeMs = (raw?.get("obs_age_ms") as? Number)?.toLong()
        val effectiveAgeMs = when {
            rawAgeMs != null && feedStaleMs != null -> rawAgeMs + feedStaleMs
            rawAgeMs != null -> rawAgeMs
            else -> feedStaleMs
        }
        val monitorActive = raw?.get("monitor_active") == true
        val ringDrops = (raw?.get("ring_drops") as? Number)?.toLong() ?: 0L
        val usbLost = (raw?.get("usb_lost") as? Number)?.toLong() ?: 0L
        val monDrops = (raw?.get("monitor_drops") as? Number)?.toLong() ?: 0L
        val retuneFailures = (raw?.get("retune_failures") as? Number)?.toLong() ?: 0L
        val missedSlots = (raw?.get("missed_slots") as? Number)?.toLong() ?: 0L

        if (phase == SessionPhase.FINALIZING) {
            val lastHz = obsHz ?: observedActiveHz ?: fallbackHz
            return ReceiverLiveObservation(
                role, ReceiverObsState.FINALIZING, lastHz, slot, power, floor, obsIndex, obsTsNs,
                effectiveAgeMs, false, false, ringDrops, usbLost, monDrops, retuneFailures, missedSlots,
            )
        }
        if (phase.isTerminal || phase == SessionPhase.IDLE) {
            val lastHz = obsHz ?: observedActiveHz ?: fallbackHz
            val st = if (lastHz != null || power != null) ReceiverObsState.HISTORICAL else ReceiverObsState.IDLE
            return ReceiverLiveObservation(
                role, st, lastHz, slot, power, floor, obsIndex, obsTsNs,
                effectiveAgeMs, false, false, ringDrops, usbLost, monDrops, retuneFailures, missedSlots,
            )
        }

        // Active RUNNING / STOPPING phase
        val obsStale = feedIsStale || (effectiveAgeMs != null && effectiveAgeMs > STALE_OBS_MS)
        val state = when {
            obsStale -> ReceiverObsState.STALE
            retuning -> ReceiverObsState.RETUNING
            !monitorActive && obsIndex == null -> ReceiverObsState.UNAVAILABLE
            obsValid && power != null && obsHz != null -> ReceiverObsState.VALID
            obsIndex != null && !obsValid -> ReceiverObsState.INVALID
            else -> ReceiverObsState.UNAVAILABLE
        }
        val reportedHz = when (state) {
            ReceiverObsState.VALID -> obsHz
            ReceiverObsState.STALE -> obsHz ?: observedActiveHz
            ReceiverObsState.RETUNING -> null
            ReceiverObsState.INVALID -> observedActiveHz
            else -> observedActiveHz
        }
        val reportedPower = when (state) {
            ReceiverObsState.VALID, ReceiverObsState.STALE -> power
            else -> null
        }
        return ReceiverLiveObservation(
            role = role,
            state = state,
            observedHz = reportedHz,
            slot = if (state == ReceiverObsState.VALID) slot else null,
            powerDbfs = reportedPower,
            noiseFloorDbfsPerBin = if (state == ReceiverObsState.VALID || state == ReceiverObsState.STALE) floor else null,
            obsIndex = obsIndex,
            obsTimestampNs = obsTsNs,
            ageMs = effectiveAgeMs,
            isRetuning = retuning,
            monitorActive = monitorActive,
            ringDrops = ringDrops,
            usbLost = usbLost,
            monitorDrops = monDrops,
            retuneFailures = retuneFailures,
            missedSlots = missedSlots,
        )
    }

    fun evaluateComparison(
        phase: SessionPhase,
        receivers: Map<String, ReceiverLiveObservation>,
        primaryRole: String = "RX-A",
        secondaryRole: String = "RX-B",
    ): ComparisonSnapshot {
        val a = receivers[primaryRole]
        val b = receivers[secondaryRole]
        if (phase != SessionPhase.RUNNING && phase != SessionPhase.STOPPING) {
            val lbl = if (phase.isTerminal) "SESSION ${phase.label}" else phase.label
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = lbl, reason = "no active simultaneous acquisition")
        }
        if (a == null || b == null) {
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = "UNAVAILABLE", reason = "both receivers required for comparison")
        }
        if (a.state == ReceiverObsState.RETUNING || b.state == ReceiverObsState.RETUNING) {
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = "RETUNING", reason = "retuning / settling exclusion active")
        }
        if (a.state == ReceiverObsState.STALE || b.state == ReceiverObsState.STALE) {
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = "STALE", reason = "stale monitor observation")
        }
        if (a.state != ReceiverObsState.VALID || b.state != ReceiverObsState.VALID) {
            return ComparisonSnapshot(
                false, primaryRole, secondaryRole,
                statusLabel = "NOT SHARED",
                reason = "invalid or unavailable observation ($primaryRole=${a.state.badge}, $secondaryRole=${b.state.badge})",
            )
        }
        val hzA = a.observedHz
        val hzB = b.observedHz
        if (hzA == null || hzB == null) {
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = "UNATTRIBUTED", reason = "unverified observed frequency")
        }
        if (hzA != hzB) {
            return ComparisonSnapshot(
                false, primaryRole, secondaryRole,
                statusLabel = "FREQ MISMATCH",
                reason = "different frequencies ($primaryRole %.3f vs $secondaryRole %.3f MHz)".format(hzA / 1e6, hzB / 1e6),
            )
        }
        if (a.slot != null && b.slot != null && a.slot != b.slot) {
            return ComparisonSnapshot(
                false, primaryRole, secondaryRole,
                statusLabel = "SLOT MISMATCH",
                reason = "different sweep slots ($primaryRole #${a.slot} vs $secondaryRole #${b.slot})",
            )
        }
        val pA = a.powerDbfs
        val pB = b.powerDbfs
        if (pA == null || pB == null || !pA.isFinite() || !pB.isFinite()) {
            return ComparisonSnapshot(false, primaryRole, secondaryRole, statusLabel = "UNAVAILABLE", reason = "missing dBFS measurement")
        }
        val tsA = a.obsTimestampNs
        val tsB = b.obsTimestampNs
        val skewMs = if (tsA != null && tsB != null) abs(tsA - tsB) / 1e6 else null
        if (tsA != null && tsB != null && abs(tsA - tsB) > MAX_COMPARISON_SKEW_NS) {
            return ComparisonSnapshot(
                false, primaryRole, secondaryRole,
                skewMs = skewMs,
                statusLabel = "TIME SKEW",
                reason = "observation timestamp skew %.0f ms exceeds shared window".format(skewMs ?: 0.0),
            )
        }
        return ComparisonSnapshot(
            valid = true,
            primaryRole = primaryRole,
            secondaryRole = secondaryRole,
            deltaDb = pA - pB,
            sharedHz = hzA,
            sharedSlot = a.slot ?: b.slot,
            skewMs = skewMs,
            statusLabel = "SHARED VALID",
            reason = null,
        )
    }

    private fun formatHeroFrequency(
        phase: SessionPhase,
        live: Map<String, Any?>?,
        receivers: Map<String, ReceiverLiveObservation>,
    ): Pair<String, String> {
        val a = receivers["RX-A"]
        val b = receivers["RX-B"]
        val active = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        if (phase == SessionPhase.IDLE && live == null) {
            return "IDLE" to "Ready — no active frequency"
        }
        if (phase == SessionPhase.STARTING) {
            return "STARTING…" to "DSP preflight & receiver setup"
        }
        if (phase == SessionPhase.FINALIZING) {
            val lastHz = a?.observedHz ?: b?.observedHz
            val label = lastHz?.let { "Last: %.3f MHz".format(it / 1e6) } ?: "FINALIZING…"
            return label to "Finalizing — sealing evidence & post-acquisition analysis"
        }
        if (!active) {
            val hzA = a?.observedHz
            val hzB = b?.observedHz
            val text = when {
                hzA != null && hzB != null && hzA == hzB -> "Last: %.3f MHz".format(hzA / 1e6)
                hzA != null && hzB != null -> "Last A %.3f / B %.3f MHz".format(hzA / 1e6, hzB / 1e6)
                hzA != null -> "Last: %.3f MHz".format(hzA / 1e6)
                hzB != null -> "Last B: %.3f MHz".format(hzB / 1e6)
                else -> phase.label
            }
            return text to "Historical — last observed frequency (${phase.label})"
        }
        // Active RUNNING / STOPPING
        if (a?.state == ReceiverObsState.STALE && b?.state == ReceiverObsState.STALE) {
            return "STALE" to "Telemetry stale — awaiting fresh receiver observations"
        }
        if (a?.state == ReceiverObsState.RETUNING && b?.state == ReceiverObsState.RETUNING) {
            return "RETUNING…" to "Retune / settling exclusion active (not observed)"
        }
        val hzA = if (a?.state == ReceiverObsState.VALID) a.observedHz else null
        val hzB = if (b?.state == ReceiverObsState.VALID) b.observedHz else null
        return when {
            hzA != null && hzB != null && hzA == hzB ->
                "%.3f MHz".format(hzA / 1e6) to "Observed active (RX-A & RX-B shared)"
            hzA != null && hzB != null ->
                "A %.3f / B %.3f MHz".format(hzA / 1e6, hzB / 1e6) to "Observed active (receivers on different frequencies)"
            hzA != null ->
                "A %.3f MHz".format(hzA / 1e6) to "RX-A observed  •  RX-B ${b?.state?.badge ?: "UNAVAILABLE"}"
            hzB != null ->
                "B %.3f MHz".format(hzB / 1e6) to "RX-A ${a?.state?.badge ?: "UNAVAILABLE"}  •  RX-B observed"
            a?.state == ReceiverObsState.RETUNING || b?.state == ReceiverObsState.RETUNING ->
                "RETUNING…" to "Tuner settling — awaiting valid attributed window"
            else ->
                "UNAVAILABLE" to "Awaiting verified receiver observation"
        }
    }

    private fun formatRecordingStatus(phase: SessionPhase, live: Map<String, Any?>?): String = when (phase) {
        SessionPhase.IDLE -> "Idle — not recording"
        SessionPhase.STARTING -> "Preflight & opening storage…"
        SessionPhase.RUNNING -> {
            val dual = live?.get("dual_audio") == true
            val proto = live?.get("protocol_id")?.toString()
            val prefix = if (!proto.isNullOrBlank()) "$proto • " else ""
            if (dual) "${prefix}Recording IQ + Dual 32 kHz PCM (RX-A & RX-B)"
            else "${prefix}Recording IQ + monitor evidence"
        }
        SessionPhase.STOPPING -> "Stopping — draining streams…"
        SessionPhase.FINALIZING -> "Finalizing — sealing files & computing analysis…"
        SessionPhase.COMPLETED -> "Sealed COMPLETE"
        SessionPhase.INCOMPLETE -> "Sealed INCOMPLETE (partial)"
        SessionPhase.ABORTED -> "Aborted before completion"
        SessionPhase.FAILED -> "Session failed"
    }
}

enum class LiveStatusTone { OK, WARN, ERROR, MUTED }

data class StabilizedReceiverCard(
    val role: String,
    val compactText: String,
    val advancedText: String,
    val heldLastValid: Boolean,
)

data class StabilizedLiveDisplay(
    val heroFrequencyText: String,
    val heroSubtitleText: String,
    val statusBadgeText: String,
    val statusBadgeTone: LiveStatusTone,
    val receivers: Map<String, StabilizedReceiverCard>,
)

/**
 * Pure-JVM presentation stabilizer for rapid sweeps (e.g., 200 ms SB-DS1 dwells).
 *
 * Scientific invariants preserved:
 * - Never alters underlying [LiveInstrumentationSnapshot], [RollingRfHistory], or [ComparisonSnapshot].
 * - Never displays a scheduled or unverified frequency; held values come strictly from prior VALID observations
 *   in the current session and are explicitly labeled as "Last observed" / "Last".
 * - Never hides staleness ([ReceiverObsState.STALE]), hardware/drop faults, missing monitor, or sustained
 *   invalid observations exceeding [transientHoldMs].
 * - Eliminates high-frequency unreadable text flashing over the hero frequency and receiver cards during normal
 *   retune/settling transitions while exposing retuning in a small, stable status indicator.
 */
class LiveDisplayStabilizer(
    val transientHoldMs: Long = DEFAULT_TRANSIENT_HOLD_MS,
) {
    private data class HeldValidObs(
        val observedHz: Int,
        val powerDbfs: Double,
        val noiseFloorDbfsPerBin: Double?,
        val slot: Long?,
        val wallMs: Long,
    )

    private val lock = Any()
    private val lastValidByRole = LinkedHashMap<String, HeldValidObs>()
    private var lastSharedValidHz: Int? = null
    private var lastSharedValidWallMs: Long = 0L
    private var lastAnyValidHz: Int? = null
    private var lastAnyValidWallMs: Long = 0L

    fun clear() = synchronized(lock) {
        lastValidByRole.clear()
        lastSharedValidHz = null
        lastSharedValidWallMs = 0L
        lastAnyValidHz = null
        lastAnyValidWallMs = 0L
    }

    fun stabilize(snap: LiveInstrumentationSnapshot, nowWallMs: Long): StabilizedLiveDisplay = synchronized(lock) {
        val phase = snap.phase
        val active = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        if (phase == SessionPhase.STARTING) {
            lastValidByRole.clear()
            lastSharedValidHz = null
            lastSharedValidWallMs = 0L
            lastAnyValidHz = null
            lastAnyValidWallMs = 0L
        }

        if (active) {
            for ((role, obs) in snap.receivers) {
                if (obs.state == ReceiverObsState.VALID && obs.observedHz != null && obs.powerDbfs != null && obs.powerDbfs.isFinite()) {
                    lastValidByRole[role] = HeldValidObs(
                        observedHz = obs.observedHz,
                        powerDbfs = obs.powerDbfs,
                        noiseFloorDbfsPerBin = obs.noiseFloorDbfsPerBin,
                        slot = obs.slot,
                        wallMs = nowWallMs,
                    )
                    lastAnyValidHz = obs.observedHz
                    lastAnyValidWallMs = nowWallMs
                }
            }
            val a = snap.receivers["RX-A"]
            val b = snap.receivers["RX-B"]
            if (a?.state == ReceiverObsState.VALID && b?.state == ReceiverObsState.VALID &&
                a.observedHz != null && a.observedHz == b.observedHz
            ) {
                lastSharedValidHz = a.observedHz
                lastSharedValidWallMs = nowWallMs
            }
        }

        val (heroFreq, heroSub, badge, tone) = buildHero(snap, nowWallMs)
        val cards = LinkedHashMap<String, StabilizedReceiverCard>(snap.receivers.size)
        for ((role, obs) in snap.receivers) {
            cards[role] = buildReceiverCard(role, obs, phase, nowWallMs)
        }
        StabilizedLiveDisplay(
            heroFrequencyText = heroFreq,
            heroSubtitleText = heroSub,
            statusBadgeText = badge,
            statusBadgeTone = tone,
            receivers = cards,
        )
    }

    private data class HeroQuad(val freq: String, val sub: String, val badge: String, val tone: LiveStatusTone)

    private fun buildHero(snap: LiveInstrumentationSnapshot, nowWallMs: Long): HeroQuad {
        val phase = snap.phase
        val a = snap.receivers["RX-A"]
        val b = snap.receivers["RX-B"]
        val active = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        if (!active) {
            val (badge, tone) = when (phase) {
                SessionPhase.IDLE -> "IDLE" to LiveStatusTone.MUTED
                SessionPhase.STARTING -> "STARTING" to LiveStatusTone.WARN
                SessionPhase.FINALIZING -> "SEALING" to LiveStatusTone.WARN
                SessionPhase.COMPLETED -> "COMPLETE" to LiveStatusTone.OK
                SessionPhase.INCOMPLETE -> "INCOMPLETE" to LiveStatusTone.WARN
                SessionPhase.ABORTED -> "ABORTED" to LiveStatusTone.ERROR
                SessionPhase.FAILED -> "FAILED" to LiveStatusTone.ERROR
                else -> phase.label to LiveStatusTone.MUTED
            }
            return HeroQuad(snap.heroFrequencyText, snap.heroFrequencySubtitle, badge, tone)
        }

        // Active RUNNING / STOPPING
        val aStale = a?.state == ReceiverObsState.STALE
        val bStale = b?.state == ReceiverObsState.STALE
        if (aStale && bStale) {
            val heldHz = lastSharedValidHz ?: lastAnyValidHz
            val freq = heldHz?.let { formatMhz(it) } ?: "STALE"
            val sub = if (heldHz != null) "Last observed (stale)" else "Telemetry stale"
            return HeroQuad(freq, sub, "STALE", LiveStatusTone.ERROR)
        }

        val aValid = a?.state == ReceiverObsState.VALID && a.observedHz != null
        val bValid = b?.state == ReceiverObsState.VALID && b.observedHz != null
        if (aValid && bValid) {
            val hzA = a!!.observedHz!!
            val hzB = b!!.observedHz!!
            return if (hzA == hzB) {
                HeroQuad(formatMhz(hzA), "Observed active (RX-A & RX-B)", "LIVE", LiveStatusTone.OK)
            } else {
                HeroQuad("A ${formatMhzValue(hzA)} / B ${formatMhz(hzB)}", "Observed active (dual frequency)", "LIVE", LiveStatusTone.OK)
            }
        }

        val anyRetuning = a?.state == ReceiverObsState.RETUNING || b?.state == ReceiverObsState.RETUNING
        val anyStale = aStale || bStale
        val anyNoMonitor = (a != null && !a.monitorActive && a.state != ReceiverObsState.RETUNING) ||
            (b != null && !b.monitorActive && b.state != ReceiverObsState.RETUNING)

        val heldHz = lastSharedValidHz ?: lastAnyValidHz
        val heldAtMs = if (lastSharedValidHz != null) lastSharedValidWallMs else lastAnyValidWallMs
        val heldAgeMs = if (heldHz != null) maxOf(0L, nowWallMs - heldAtMs) else Long.MAX_VALUE

        // During retuning or brief transient post-retune settling/skew (never when stale or monitor dead),
        // keep the last valid observed frequency visible, clearly marked "Last observed", with a small status indicator.
        if (!anyStale && !anyNoMonitor && heldHz != null && (anyRetuning || heldAgeMs <= transientHoldMs)) {
            val badge = if (anyRetuning) "RETUNING" else "SETTLING"
            return HeroQuad(formatMhz(heldHz), "Last observed", badge, LiveStatusTone.WARN)
        }

        // Before the first valid observation in this session
        if (anyRetuning && heldHz == null) {
            return HeroQuad("RETUNING…", "Awaiting first valid observation", "RETUNING", LiveStatusTone.WARN)
        }

        // Sustained asymmetry, staleness on one receiver, or dead monitor: surface explicitly without masking
        val badge = when {
            aStale -> "RX-A STALE"
            bStale -> "RX-B STALE"
            a?.state == ReceiverObsState.INVALID -> if (a.monitorActive) "RX-A INVALID" else "NO MONITOR"
            b?.state == ReceiverObsState.INVALID -> if (b.monitorActive) "RX-B INVALID" else "NO MONITOR"
            anyNoMonitor -> "NO MONITOR"
            else -> "AWAITING OBS"
        }
        val tone = if (anyStale || anyNoMonitor) LiveStatusTone.ERROR else LiveStatusTone.WARN
        return HeroQuad(snap.heroFrequencyText, snap.heroFrequencySubtitle, badge, tone)
    }

    private fun buildReceiverCard(
        role: String,
        obs: ReceiverLiveObservation,
        phase: SessionPhase,
        nowWallMs: Long,
    ): StabilizedReceiverCard {
        val active = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        val held = lastValidByRole[role]
        val heldAgeMs = if (held != null) maxOf(0L, nowWallMs - held.wallMs) else Long.MAX_VALUE
        val inTransientHold = active &&
            held != null &&
            obs.monitorActive &&
            !obs.hasFaultOrLoss &&
            (obs.state == ReceiverObsState.RETUNING || (obs.state == ReceiverObsState.INVALID && heldAgeMs <= transientHoldMs))

        val compact = when {
            inTransientHold -> {
                "$role • HEALTHY\nLast ${formatFixed1(held!!.powerDbfs)} dBFS\nLAST ${formatMhz(held.observedHz)}"
            }
            obs.state == ReceiverObsState.VALID && obs.powerDbfs != null && obs.observedHz != null -> {
                "$role • ${obs.healthLabel}\n${formatFixed1(obs.powerDbfs)} dBFS\nLIVE ${formatMhz(obs.observedHz)}"
            }
            obs.state == ReceiverObsState.HISTORICAL -> {
                val pStr = obs.powerDbfs?.takeIf { it.isFinite() }?.let { "Last ${formatFixed1(it)} dBFS" } ?: "-- dBFS"
                val fStr = obs.observedHz?.let { "LAST ${formatMhz(it)}" } ?: "IDLE"
                "$role • ${obs.healthLabel}\n$pStr\n$fStr"
            }
            obs.state == ReceiverObsState.STALE -> {
                val pStr = obs.powerDbfs?.takeIf { it.isFinite() }?.let { "${formatFixed1(it)} dBFS (stale)" } ?: "STALE"
                val fStr = obs.observedHz?.let { formatMhz(it) } ?: "-- MHz"
                "$role • ${obs.healthLabel}\n$pStr\n$fStr"
            }
            obs.state == ReceiverObsState.INVALID -> {
                val fStr = obs.observedHz?.let { formatMhz(it) } ?: "-- MHz"
                "$role • ${obs.healthLabel}\nINVALID\n$fStr"
            }
            obs.state == ReceiverObsState.RETUNING -> {
                "$role • ${obs.healthLabel}\n-- dBFS\nRETUNING…"
            }
            else -> {
                "$role • ${obs.healthLabel}\n${obs.formatPowerDbfs()}\n${obs.formatFreqMhz()}"
            }
        }

        val ageStr = obs.ageMs?.let { "${it} ms" } ?: "--"
        val dropsLine = "Obs age: $ageStr   Drops: ring=${obs.ringDrops} usb=${obs.usbLost} mon=${obs.monitorDrops} retuneFail=${obs.retuneFailures}"
        val advanced = if (inTransientHold) {
            val transientTag = if (obs.state == ReceiverObsState.RETUNING) "RETUNING" else "SETTLING"
            val slotStr = held!!.slot?.let { "#$it" } ?: "--"
            val floorStr = held.noiseFloorDbfsPerBin?.let { "${formatFixed1(it)} dBFS/bin" } ?: "--"
            "State: $transientTag (last valid)   Health: HEALTHY\n" +
                "Last Freq: ${formatMhz(held.observedHz)}   Slot: $slotStr\n" +
                "Last Power: ${formatFixed1(held.powerDbfs)} dBFS   Floor: $floorStr\n" +
                dropsLine
        } else {
            val slotStr = obs.slot?.let { "#$it" } ?: "--"
            val floorStr = obs.noiseFloorDbfsPerBin?.let { "${formatFixed1(it)} dBFS/bin" } ?: "--"
            "State: ${obs.state.badge}   Health: ${obs.healthLabel}\n" +
                "Frequency: ${obs.formatFreqMhz()}   Slot: $slotStr\n" +
                "RF Power:  ${obs.formatPowerDbfs()}   Floor: $floorStr\n" +
                dropsLine
        }

        return StabilizedReceiverCard(
            role = role,
            compactText = compact,
            advancedText = advanced,
            heldLastValid = inTransientHold,
        )
    }

    companion object {
        /**
         * Brief hold window (450 ms) covering normal 200 ms sweep retune + settling exclusion + boundary block
         * transitions while remaining strictly below [LiveRfEvaluator.STALE_OBS_MS] (600 ms).
         */
        const val DEFAULT_TRANSIENT_HOLD_MS = 450L
    }
}

internal fun formatMhzValue(hz: Int): String {
    val neg = hz < 0
    val absHz = if (neg) -hz.toLong() else hz.toLong()
    val khz = (absHz + 500L) / 1000L
    val whole = khz / 1000L
    val frac = khz % 1000L
    val sb = StringBuilder(10)
    if (neg) sb.append('-')
    sb.append(whole).append('.')
    if (frac < 100L) sb.append('0')
    if (frac < 10L) sb.append('0')
    sb.append(frac)
    return sb.toString()
}

internal fun formatMhz(hz: Int): String = "${formatMhzValue(hz)} MHz"

internal fun formatFixed1(v: Double, forceSign: Boolean = false): String {
    val tenths = kotlin.math.round(v * 10.0).toLong()
    val neg = tenths < 0L
    val absT = if (neg) -tenths else tenths
    val whole = absT / 10L
    val frac = absT % 10L
    val sb = StringBuilder(8)
    when {
        neg -> sb.append('-')
        forceSign -> sb.append('+')
    }
    sb.append(whole).append('.').append(frac)
    return sb.toString()
}

internal fun formatTwoDigits(v: Long): String = if (v in 0L..9L) "0$v" else v.toString()
