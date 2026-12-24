package org.deltabox.android.m3

import org.deltabox.android.record.BesDiagnostics
import org.deltabox.android.record.BesDiagnostics.Stage

import org.deltabox.android.m2.Attribution
import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m2.AudioSink
import org.deltabox.android.m2.DualAudioPlaybackRouter
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.SweepState
import org.deltabox.android.m21.AudioThread
import org.deltabox.android.m21.ChunkPool
import org.deltabox.android.m21.CtrlSummary
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.FmEngine
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Receiver
import org.deltabox.android.m21.MonitorEngine
import org.deltabox.android.m21.MonitorThread
import org.deltabox.android.m21.OperatingMode
import org.deltabox.android.m21.RecordingDrain
import org.deltabox.android.m21.Retune
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.m21.SlotTiming
import org.deltabox.android.m21.TunerRange
import org.deltabox.android.m21.stopConsumers
import org.deltabox.android.record.Json
import org.deltabox.android.record.PreflightResult
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.hex
import org.deltabox.android.stream.LIMITS_OF_EVIDENCE
import java.security.MessageDigest
import java.time.Instant
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.abs

/**
 * M3 configuration: the M2.1 acquisition settings ([base]: rate, gain, USB, recording window, exclusion, pools,
 * DSP requirement) with BOTH receivers sweeping [plan], plus the dual-sweep rules.
 */
data class DualConfig(
    val base: M21Config = M21Config(),
    /** RX-A and RX-B measurement blocks: 10 240 samples = 10 ms */
    val blockSamples: Int = 10_240,
    /** a command that cannot start within this time after its planned instant is not executed (MISSED_DEADLINE) */
    val maxStartLatenessMs: Long = 50,
    val minOverlapMs: Double = 50.0,
    val minBlocks: Int = 3,
    /** 010N stall guard: a receiver that misses this many consecutive scheduled slots stops the session (sweep_stalled) */
    val stallMissedSlots: Int = 10,
    /** 010N: bounded timeline event queue between the scheduler threads and the timeline writer (power of two) */
    val eventQueueCapacity: Int = 1024,
    /** 010W: an explicit cyclic frequency sequence (diagnostic protocols only); null = the ascending sweep, unchanged */
    val sequenceHz: List<Int>? = null,
    /** Phase 4F.3 (M4-BES2 only): compact cyclic plan without materialized slot_table */
    val compactPlan: Boolean = false,
) {
    val plan: DualPlan by lazy { DualPlan(base.sweep, base.streamMs, sequenceHz, compact = compactPlan) }
    val exclusionBytes: Long get() = Attribution.exclusionBytes(base.bufLen, base.rate, base.sweep.settleMs)
    /** Conservative storage estimate for one receiver's continuous 16-bit PCM audio + index/VAD JSONL over [base.streamMs]. */
    fun estimatedAudioBytesPerReceiver(): Long {
        val secs = (base.streamMs + 999L) / 1_000L
        val audioRate = maxOf(1L, base.rate.toLong() / 32L)
        val pcmBytes = secs * audioRate * 2L
        val metaAllowanceBytes = secs * 16_000L
        return pcmBytes + metaAllowanceBytes
    }
    /** Total planned recording bytes (both raw IQ windows plus each continuously recorded audio channel). */
    fun plannedRecordingBytes(recordAudioA: Boolean = false, recordAudioB: Boolean = false): Long =
        2L * base.recordBytes +
            (if (recordAudioA) estimatedAudioBytesPerReceiver() else 0L) +
            (if (recordAudioB) estimatedAudioBytesPerReceiver() else 0L)
    val overlapParams: OverlapParams get() = OverlapParams(
        exclusionNs = exclusionBytes * 1_000_000_000L / (2L * base.rate),
        guardNs = base.bufLen * 1_000_000_000L / (2L * base.rate),
        blockNs = blockSamples * 1_000_000_000L / base.rate,
        minOverlapNs = (minOverlapMs * 1e6).toLong(), minBlocks = minBlocks)

    fun toMap(): Map<String, Any?> = mapOf("protocol" to M3Protocol.ID, "mode" to OperatingMode.SYNCHRONISED_DUAL_SWEEP.name,
        "sample_rate" to base.rate, "gain_tenth_db" to mapOf("RX-A" to base.gainTenthDbA, "RX-B" to base.gainTenthDbB),
        "agc" to false, "tuner_gain_mode" to "manual", "stream_ms" to base.streamMs, "record_start_bytes" to base.recordStartBytes,
        "record_bytes" to base.recordBytes, "usb_buf_num" to base.bufNum, "usb_buf_len" to base.bufLen, "ring_bytes" to base.ringBytes,
        "stop_timeout_ms" to base.stopTimeoutMs, "max_consecutive_retune_failures" to base.maxConsecutiveRetuneFailures,
        "block_samples" to blockSamples, "fft_size" to base.fftSize, "deemphasis_us" to base.deemphasisUs, "audio_source" to "RX-A",
        "pool_chunks" to base.poolChunks, "chunk_bytes" to base.chunkBytes, "dsp_required_x_realtime" to base.dspRequiredFactor,
        "max_start_lateness_ms" to maxStartLatenessMs, "sweep_stall_missed_slots" to stallMissedSlots,
        "event_queue_capacity" to eventQueueCapacity, "exclusion_bytes_after_ack" to exclusionBytes,
        "overlap" to overlapParams.toMap(), "dual_plan_sha256" to plan.sha256, "sweep_plan_sha256" to base.sweep.sha256,
        "sample_format" to "u8 interleaved I,Q (original driver bytes)")
}

/**
 * Mode 1, primary: SYNCHRONISED DUAL SWEEP.  Both receivers follow one immutable [DualPlan].  A coordinator posts
 * slot k at its planned instant to two retune workers, one per receiver; each worker retunes its own receiver
 * (concurrently; no shared lock -- separate libusb contexts and device fds) and records its own request, ack, call
 * bracket, byte positions and control-transfer summary on the one session clock.  Each worker holds at most ONE
 * pending command: a command superseded before it starts, or that would start more than maxStartLatenessMs late, is
 * recorded MISSED_DEADLINE and not executed, so no backlog can build and a late receiver never shifts the plan.
 * Neither the coordinator nor a worker writes evidence: each hands a small event to the [TimelineWriter] (bounded,
 * lock-free), which serialises and writes the timelines.  A receiver that misses [DualConfig.stallMissedSlots]
 * consecutive slots stops the session (sweep_stalled).  Simultaneous retune commands do not imply simultaneous retunes: skews and valid overlaps are MEASURED
 * ([DualOverlap]).  Raw IQ of both receivers is recorded independently and never waits for DSP, audio or comparison.
 */
class DualSweepSession(
    private val cfg: DualConfig,
    private val rxA: M21Receiver,
    private val rxB: M21Receiver,
    private val dir: SessionDir,
    private val meta: Map<String, Any?>,
    private val preflight: PreflightResult?,
    private val audio: AudioSink?,
    /** the device-side throughput of BOTH monitors + FM, concurrently; the session refuses to acquire unless it passed */
    private val dspPreflight: DspPreflight?,
    private val engines: DspEngines = DspEngines.NATIVE,
    private val clock: () -> Long = rxA::clockNs,
    private val clockDomain: String = rxA.clockDomain,
    private val now: () -> Instant = Instant::now,
    private val onProgress: (Map<String, Any?>) -> Unit = {},
    /** the protocol of this session: M3-DS1, or M4-DS1 when the analysis layer runs */
    private val protocol: DualProtocol = M3Protocol,
    /** M4: BES / VPR analysis after acquisition; null = M3 behaviour, unchanged */
    private val analysis: org.deltabox.android.m4.M4Analysis? = null,
    /** test hook: runs on the timeline writer before each event is written (slow storage) */
    private val beforeTimelineWrite: (TimelineEvent) -> Unit = {},
    /** 010Q: the phone's thermal / power state during the session (diagnostic), collected after both streams stopped */
    private val environment: () -> Map<String, Any?>? = { null },
    /** R1 shadow mode (disabled by default): observation-only post-acquisition health log; never alters acceptance/VPR */
    private val r1ShadowEnabled: Boolean = false,
    /** Standalone audio + VAD attribution recording when [analysis] is null (used by SB-DS1 configurable spirit-box) */
    private val recordStandaloneAudio: Boolean = false,
    private val vadEngine: org.deltabox.android.m4.VadEngine = org.deltabox.android.m4.VadEngines.NATIVE,
    /** When true, splits long-dwell (>16 384 sample) slots into sequential VAD windows rather than truncating */
    private val chunkLongVadSlots: Boolean = false,
    /** Optional additive manifest entries evaluated with final tuner readback (used by SB-DS1) */
    private val extraManifestProvider: (Map<String, Any?>) -> Map<String, Any?> = { emptyMap() },
    /** Optional lifecycle phase observer ("RUNNING", "STOPPING", "FINALIZING"); never alters acquisition timing */
    private val onPhase: (String) -> Unit = {},
    /** Phase 3: when true and audio recording is active, runs an independent RX-B FM demodulator, recorder, and VAD worker */
    private val recordDualAudio: Boolean = false,
    /** Phase 4D: optional selectable live playback router (RX-A Only / RX-B Only / Comparative Stereo / Silent); never affects recorded audio */
    private val audioRouter: DualAudioPlaybackRouter? = null,
    /** Phase 4E.1: bounded operator-mark queue capacity (testable overflow behavior) */
    private val markQueueCapacity: Int = 512,
    /** Phase 4E.1: optional test hook invoked on mark writer thread before writing each row */
    private val beforeMarkWrite: (Map<String, Any?>) -> Unit = {},
    /** Phase 4E.1: optional sink factory for injecting mark storage failures in regression tests */
    private val markSinkFactory: (SessionDir, String) -> RecordingSink = { d, name -> RecordingSink(d, name) },
    /** Phase 4E.1: optional callback invoked immediately if the operator-mark writer fails */
    private val onMarkWriterError: (Throwable) -> Unit = {},
    /** Phase 4F.3: optional Extended BES configuration (null for legacy M3/M4/VPR/SB sessions) */
    private val besAcquisitionConfig: org.deltabox.android.m4.BesAcquisitionConfig? = null,
    /** Phase 4F.3: optional runtime protective resource monitor (storage, heap, thermal, battery) */
    private val resourceMonitor: SessionResourceMonitor? = null,
) {
    private val base = cfg.base
    private val plan = cfg.plan
    private val stopReason = AtomicReference<String?>(null)
    private val stopKind = AtomicReference<org.deltabox.android.m4.BesTerminationKind?>(null)
    fun requestStop(reason: String) {
        if (stopReason.compareAndSet(null, reason)) {
            stopKind.compareAndSet(null, org.deltabox.android.m4.BesTerminationKind.UNEXPECTED_FAILURE)
        }
    }
    fun requestOperatorStop(reason: String = "operator stop") {
        val kind = if (besAcquisitionConfig?.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS) {
            org.deltabox.android.m4.BesTerminationKind.CONTINUOUS_OPERATOR_STOP
        } else {
            org.deltabox.android.m4.BesTerminationKind.TIMED_EARLY_STOP
        }
        if (stopReason.compareAndSet(null, reason)) {
            stopKind.compareAndSet(null, kind)
        }
    }
    fun requestResourceLimitStop(reason: String) {
        if (stopReason.compareAndSet(null, reason)) {
            stopKind.compareAndSet(null, org.deltabox.android.m4.BesTerminationKind.RESOURCE_LIMIT_STOP)
        }
    }

    @Volatile private var markRecorder: SessionMarkRecorder? = null
    @Volatile private var liveMonitors: Map<String, MonitorThread> = emptyMap()

    /**
     * Phase 4E.1: captures actual per-receiver observations directly at the exact monotonic [monoNs]
     * of a MARK EVENT tap (never using lagging UI `m2Live`, wall-clock deltas, stabilized display values,
     * or scheduled frequencies).
     */
    internal fun captureLiveObservations(monoNs: Long): Map<String, ReceiverMarkSnapshot> {
        val out = LinkedHashMap<String, ReceiverMarkSnapshot>(roles.size)
        val mons = liveMonitors
        for (role in roles) {
            val st = states.getValue(role)
            val stats = rx.getValue(role).stats()
            val accepted = stats["bytes_accepted"]
            val (latestSlot, pendingFromSnap) = st.latestSnapshot()
            val retunePending = pendingFromSnap != Long.MAX_VALUE
            val settling = latestSlot != null && latestSlot.attributedHz != null && accepted < latestSlot.validFromAccepted
            val retuning = retunePending || settling
            val mon = mons[role]
            val monitorAlive = mon?.isAlive == true
            val obs = mon?.last
            val rawAgeNs = if (obs != null) monoNs - obs.tEndNs else null
            val obsAgeMs = rawAgeNs?.let { maxOf(0L, it / 1_000_000L) }
            val futureSkewAnomaly = rawAgeNs != null && rawAgeNs < -5_000_000L
            val obsSegs = if (obs != null) st.classifyDisplay(obs.fromAccepted, obs.toAccepted) else emptyList()
            val obsSingleValid = obs != null && obs.complete && obsSegs.size == 1 && obsSegs[0].valid && obsSegs[0].hz != null
            val obsSlot = if (obsSingleValid) obsSegs[0].slot else null
            val obsHz = if (obsSingleValid) obsSegs[0].hz else null
            val stale = obsAgeMs != null && obsAgeMs > org.deltabox.android.ui.rf.LiveRfEvaluator.STALE_OBS_MS
            val slotChanged = obsSingleValid && latestSlot != null && obsSlot != latestSlot.slot

            out[role] = when {
                obs == null && retuning -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.RETUNING.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = null,
                    powerDbfs = null,
                    uncertainty = "retune or settling exclusion active; no prior monitor block",
                    obsEndNs = null,
                )
                obs == null && !monitorAlive -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.UNAVAILABLE.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = null,
                    powerDbfs = null,
                    uncertainty = "monitor unavailable; no observation yet",
                    obsEndNs = null,
                )
                obs == null -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.STARTING.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = null,
                    powerDbfs = null,
                    uncertainty = "session starting; awaiting first settled monitor block",
                    obsEndNs = null,
                )
                futureSkewAnomaly -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.INVALID.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "observation timestamp ahead of mark clock by ${(-rawAgeNs!!) / 1_000_000L} ms",
                    obsEndNs = obs.tEndNs,
                )
                stale -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.STALE.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "monotonic observation stale (${obsAgeMs} ms old; limit ${org.deltabox.android.ui.rf.LiveRfEvaluator.STALE_OBS_MS} ms)",
                    obsEndNs = obs.tEndNs,
                )
                retuning -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.RETUNING.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "retune or settling exclusion active (last block ${obsAgeMs} ms old)",
                    obsEndNs = obs.tEndNs,
                )
                !monitorAlive -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.UNAVAILABLE.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "monitor thread inactive (last block ${obsAgeMs} ms old)",
                    obsEndNs = obs.tEndNs,
                )
                !obsSingleValid -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.INVALID.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "latest monitor block unsettled, incomplete, or spans retune (${obsAgeMs} ms old)",
                    obsEndNs = obs.tEndNs,
                )
                slotChanged -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.INVALID.name,
                    observedHz = null,
                    obsSlot = null,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = null,
                    uncertainty = "awaiting monitor block for current slot #${latestSlot!!.slot}; last valid block was slot #$obsSlot (${obsAgeMs} ms old)",
                    obsEndNs = obs.tEndNs,
                )
                else -> ReceiverMarkSnapshot(
                    role = role,
                    obsState = org.deltabox.android.ui.rf.ReceiverObsState.VALID.name,
                    observedHz = obsHz,
                    obsSlot = obsSlot,
                    obsAgeMs = obsAgeMs,
                    powerDbfs = obs.powerDbfs.takeIf { it.isFinite() },
                    uncertainty = null,
                    obsEndNs = obs.tEndNs,
                )
            }
        }
        return out
    }

    /** Phase 4E.1: non-blocking one-tap MARK EVENT hook using live monotonic receiver observations. */
    fun tryMarkEvent(
        listeningMode: AudioListeningMode,
        outputDeviceLabel: String,
    ): MarkAttemptResult {
        val mr = markRecorder ?: return MarkAttemptResult(
            status = MarkAttemptStatus.SESSION_INACTIVE,
            reason = "session is not actively recording",
        )
        return mr.tryRecordMark(
            listeningMode = listeningMode,
            outputDeviceLabel = outputDeviceLabel,
            observationSource = "LIVE_MONOTONIC",
            captureReceivers = ::captureLiveObservations,
        )
    }

    /** Convenience wrapper returning the accepted [OperatorMarkRecord] or null. */
    fun markEvent(
        listeningMode: AudioListeningMode,
        outputDeviceLabel: String,
    ): OperatorMarkRecord? = tryMarkEvent(listeningMode, outputDeviceLabel).record

    /** Phase 4E.1: optional pre-seal category/note annotation with explicit attempt status. */
    fun tryAnnotateMark(eventId: String, category: OperatorEventCategory, note: String): MarkAttemptResult {
        val mr = markRecorder ?: return MarkAttemptResult(
            status = MarkAttemptStatus.SESSION_INACTIVE,
            reason = "session is not actively recording",
        )
        return mr.tryAnnotatePreSeal(eventId, category, note)
    }

    /** Phase 4E: optional pre-seal category/note annotation appended into live operator_marks.jsonl. */
    fun annotateMark(eventId: String, category: OperatorEventCategory, note: String): Boolean =
        tryAnnotateMark(eventId, category, note).status == MarkAttemptStatus.ACCEPTED

    private val exclusion = cfg.exclusionBytes
    private val roles = listOf("RX-A", "RX-B")
    private val rx = mapOf("RX-A" to rxA, "RX-B" to rxB)
    val states = roles.associateWith { SweepState(exclusion, SWEEP_STATE_MAX_HISTORY) }
    private val monPools = roles.associateWith { ChunkPool(base.poolChunks, base.chunkBytes) }
    private val dspPool = ChunkPool(base.poolChunks, base.chunkBytes)                       // RX-A audio
    private val dualAudioEnabled = recordDualAudio && (analysis != null || recordStandaloneAudio)
    private val dspPoolB: ChunkPool? = if (dualAudioEnabled) ChunkPool(base.poolChunks, base.chunkBytes) else null // RX-B audio (independent)
    private val anchorT = roles.associateWith { AtomicLong() }; private val anchorAcc = roles.associateWith { AtomicLong() }
    private val clockViolations = AtomicLong()
    @Volatile private var planEpochNs: Long? = null
    @Volatile private var lastIssued = 0L

    private data class Cmd(val slot: Long, val hz: Int, val tNom: Long)
    private var writer: TimelineWriter? = null
    private val stalls = roles.associateWith { AtomicInteger() }               // consecutive missed slots, per receiver

    // ------------------------------------------------------------------ one retune worker per receiver
    private inner class Worker(val role: String, val r: M21Receiver, val state: SweepState) : Thread("dbx-m3-retune-$role") {
        private val lock = Object()
        private var pending: Cmd? = null
        @Volatile private var halt = false
        private val missedRun = stalls.getValue(role)
        val missed = AtomicLong(); val cancelled = AtomicLong()
        var failures = 0L; var consecutive = 0; var error: Throwable? = null

        /** coordinator thread: O(1); a superseded command becomes an event, never a write */
        fun post(c: Cmd) = synchronized(lock) {
            pending?.let { missedRow(it, "MISSED_DEADLINE", "superseded by slot ${c.slot} before it could start") }
            pending = c; lock.notifyAll()
        }

        fun finish() = synchronized(lock) {
            halt = true
            pending?.let { missedRow(it, "CANCELLED", "session stopping before the retune could start") }
            pending = null; lock.notifyAll()
        }

        fun initial(rec: SlotRecord, tCall: Long, tReturn: Long) {
            state.add(rec)
            writer!!.submit(TimelineEvent(role, 0, "INITIAL", rec.plannedHz, rec.tNominalNs, rec, SlotTiming(tCall, tReturn, CtrlSummary.NONE, true)))
        }

        private fun missedRow(c: Cmd, status: String, reason: String) {
            writer!!.submit(TimelineEvent(role, c.slot, status, c.hz, c.tNom, null, null, reason, clock()))
            if (status == "CANCELLED") { cancelled.incrementAndGet(); return }
            missed.incrementAndGet(); missedRun.incrementAndGet()
        }

        override fun run() {
            try {
                while (true) {
                    val c = synchronized(lock) {
                        while (pending == null && !halt) lock.wait(50)
                        if (halt) null else pending.also { pending = null }
                    } ?: break
                    val lateNs = clock() - c.tNom
                    if (lateNs > cfg.maxStartLatenessMs * 1_000_000L) {
                        missedRow(c, "MISSED_DEADLINE", "would start %.1f ms after its planned instant (limit %d ms)".format(lateNs / 1e6, cfg.maxStartLatenessMs))
                        continue
                    }
                    missedRun.set(0)                                               // this receiver is retuning again
                    state.beginRetune(r.stats()["bytes_accepted"])                // mute from here for the DSP
                    val (rec, tm) = Retune.execute(r, c.slot, plan.cycleOfSlot(c.slot), c.hz, c.tNom, exclusion, clock)
                    state.add(rec)
                    writer!!.submit(TimelineEvent(role, c.slot, rec.status.name, c.hz, c.tNom, rec, tm))
                    if (!tm.clockOk) {
                        clockViolations.incrementAndGet()
                        requestStop("clock_domain_mismatch: $role slot ${c.slot} request ${rec.tRequestNs} / ack ${rec.tAckNs} outside " +
                            "the session clock bracket [${tm.tCallNs}, ${tm.tReturnNs}] ($clockDomain)")
                    }
                    if (rec.status == SlotStatus.OK) consecutive = 0 else { failures++; consecutive++ }
                    if (consecutive >= base.maxConsecutiveRetuneFailures) requestStop("$role retune failed $consecutive times in a row")
                }
            } catch (t: Throwable) { error = t; requestStop("$role retune worker error: $t") }
        }
    }

    /**
     * the stall guard, checked by the coordinator after each slot from the actual scheduler outcomes (each receiver's
     * run of consecutive MISSED_DEADLINE slots; an executed retune resets it): names every receiver that is stalled
     */
    private fun checkStall(slot: Long) {
        val run = stalls.mapValues { it.value.get() }
        val stalled = run.filterValues { it >= cfg.stallMissedSlots }.keys
        if (stalled.isEmpty()) return
        requestStop("sweep_stalled: " + (if (stalled.size == roles.size) "both receivers" else stalled.joinToString()) +
            " missed ${cfg.stallMissedSlots} or more consecutive scheduled slots (limit ${cfg.stallMissedSlots}, at slot $slot); " +
            run.entries.joinToString { "${it.key} ${it.value} consecutive" })
    }

    // ------------------------------------------------------------------ the coordinator: one plan, both receivers
    private inner class Coordinator(val workers: List<Worker>) : Thread("dbx-m3-coordinator") {
        @Volatile var halt = false
        var error: Throwable? = null
        override fun run() {
            try {
                val epoch = clock(); planEpochNs = epoch
                for (k in 1L until plan.slots) {
                    val tNom = epoch + plan.startOffsetNs(k)
                    while (!halt && stopReason.get() == null && clock() < tNom) Thread.sleep(maxOf(1L, minOf(5L, (tNom - clock()) / 1_000_000)))
                    if (halt || stopReason.get() != null) break
                    val c = Cmd(k, plan.frequencyOfSlot(k), tNom)
                    for (w in workers) w.post(c)                          // the same command, back to back, to both
                    lastIssued = k
                    checkStall(k)
                }
            } catch (t: Throwable) { error = t; requestStop("coordinator error: $t") }
        }
    }

    fun run(): Map<String, Any?> {
        val started = now()
        val reasons = ArrayList<String>(); val degradations = ArrayList<String>()
        var aborted = false
        val sessionPlan = sessionPlan()
        SessionFiles.writeJson(dir, "session_open.json", mapOf("schema" to protocol.SESSION_SCHEMA, "status" to "IN_PROGRESS",
            "started" to started.toString(), "note" to "a session folder without seal.json is incomplete", "config" to cfg.toMap(),
            "protocol" to protocol.toMap(), "session_plan_sha256" to sessionPlan["sha256_of_canonical_session_plan"]) + meta)
        SessionFiles.writeJson(dir, PLAN_FILE, plan.toMap() + mapOf("sha256_of_canonical_plan" to plan.sha256))
        SessionFiles.writeJson(dir, SESSION_PLAN_FILE, sessionPlan)
        val timelines = roles.associateWith { RecordingSink(dir, timelineFile(it)) }
        val tw = TimelineWriter(timelines, plan.sha256, clockDomain, plan::cycleOfSlot, cfg.eventQueueCapacity, ::requestStop,
            beforeTimelineWrite, retainFullEvents = false).also { writer = it; it.start() }
        val obsSinks = roles.associateWith { RecordingSink(dir, obsFile(it)) }
        val blockTrackers = roles.associateWith { BlockBoundaryTracker() }
        val retainVadMaps = analysis?.purpose != org.deltabox.android.m4.Purpose.BASELINE
        var recorder: org.deltabox.android.m4.M4AudioRecorder? = null
        var recorderB: org.deltabox.android.m4.M4AudioRecorder? = null
        val readback = LinkedHashMap<String, Any?>()
        val drains = LinkedHashMap<String, RecordingDrain>()
        val startedRx = HashMap<String, Boolean>()
        val profile = BesDiagnostics.current.get()
        profile?.queues = {
            intArrayOf(tw.depth, tw.peakDepth, monPools.getValue("RX-A").queue.size,
                monPools.getValue("RX-B").queue.size, dspPool.queue.size, dspPoolB?.queue?.size ?: -1,
                recorder?.vadDepth ?: -1, recorderB?.vadDepth ?: -1)
        }
        val monEngines = LinkedHashMap<String, MonitorEngine>(); var fmEngine: FmEngine? = null; var fmEngineB: FmEngine? = null
        val monitors = LinkedHashMap<String, MonitorThread>(); var fm: AudioThread? = null; var fmB: AudioThread? = null
        val workers = LinkedHashMap<String, Worker>(); var coordinator: Coordinator? = null
        try {
            // refusals before any receiver is configured or streams
            (0 until plan.channels.size).mapNotNull { TunerRange.check(plan.channels[it]) }.firstOrNull()?.let { throw Refused("plan: $it") }
            val domains = mapOf("session" to clockDomain, "RX-A" to rxA.clockDomain, "RX-B" to rxB.clockDomain)
            if (domains.values.toSet().size != 1) throw Refused("clock_domain_mismatch $domains")
            val dp = dspPreflight
            if (dp == null || !dp.passed) throw Refused("DSP throughput preflight ${dp?.reason ?: "not run"}")
            for (role in roles) monEngines[role] = engines.monitor(base.rate, cfg.blockSamples, base.fftSize)
            fmEngine = engines.fm(base.rate, base.deemphasisUs)
            if (dualAudioEnabled) fmEngineB = engines.fm(base.rate, base.deemphasisUs)
            for (role in roles) {
                val ta = anchorT.getValue(role); val aa = anchorAcc.getValue(role)
                monitors[role] = MonitorThread(monPools.getValue(role), monEngines.getValue(role),
                    { pos: Long -> ta.get() - (aa.get() - pos) * 1_000_000_000L / (2L * base.rate) },
                    { o -> blockTrackers.getValue(role).onBlock(o.fromAccepted, o.complete)
                        SessionFiles.writeLine(obsSinks.getValue(role), o.toMap()) },
                    { m -> requestStop("$role monitor: $m") }, "dbx-m3-monitor-$role")
                workers[role] = Worker(role, rx.getValue(role), states.getValue(role))
            }
            val effectiveVad = analysis?.vad ?: vadEngine
            recorder = when {
                analysis != null || recordStandaloneAudio -> org.deltabox.android.m4.M4AudioRecorder(
                    dir, fmEngine.audioRate, effectiveVad, chunkLongSlots = chunkLongVadSlots,
                    role = "RX-A",
                    audioFileName = org.deltabox.android.m4.M4AudioRecorder.AUDIO_FILE,
                    indexFileName = org.deltabox.android.m4.M4AudioRecorder.AUDIO_INDEX_FILE,
                    vadFileName = org.deltabox.android.m4.M4AudioRecorder.VAD_FILE,
                    planFreqHz = plan::frequencyOfSlot,
                    includeReceiverMetadata = dualAudioEnabled,
                    retainPerSlotMaps = retainVadMaps,
                )
                else -> null
            }
            val rxASpeakerSink: AudioSink? = audioRouter?.rxASink ?: audio
            val rxBSpeakerSink: AudioSink? = if (dualAudioEnabled) audioRouter?.rxBSink else null
            fm = AudioThread(dspPool, states.getValue("RX-A"), fmEngine, rxASpeakerSink, "dbx-m3-fm", recorder)
            if (dualAudioEnabled && fmEngineB != null && dspPoolB != null) {
                recorderB = org.deltabox.android.m4.M4AudioRecorder(
                    dir, fmEngineB.audioRate, effectiveVad, chunkLongSlots = chunkLongVadSlots,
                    role = "RX-B",
                    audioFileName = org.deltabox.android.m4.M4AudioRecorder.AUDIO_B_FILE,
                    indexFileName = org.deltabox.android.m4.M4AudioRecorder.AUDIO_INDEX_B_FILE,
                    vadFileName = org.deltabox.android.m4.M4AudioRecorder.VAD_B_FILE,
                    planFreqHz = plan::frequencyOfSlot,
                    includeReceiverMetadata = true,
                    retainPerSlotMaps = retainVadMaps,
                )
                // RX-B recording and VAD run strictly independently of RX-A; optional Phase 4D router taps live playback only
                fmB = AudioThread(dspPoolB, states.getValue("RX-B"), fmEngineB, rxBSpeakerSink, "dbx-m3-fm-RX-B", recorderB)
            }
            // slot 0: both receivers tuned to the plan's first frequency during configuration, each bracketed
            val first = plan.frequencyOfSlot(0)
            for (role in roles) {
                val tCall = clock()
                val rb = rx.getValue(role).configure(base.rate, first, if (role == "RX-A") base.gainTenthDbA else base.gainTenthDbB)
                val tReturn = clock()
                readback[role] = rb.toMap()
                workers.getValue(role).initial(SlotRecord(0, 0, first, first, 0, rb.centerHz, tCall, tCall, tReturn, 0, 0, 0, 0, exclusion,
                    SlotStatus.INITIAL), tCall, tReturn)
            }
            liveMonitors = monitors.toMap()
            fm.start(); fmB?.start(); monitors.values.forEach { it.start() }; workers.values.forEach { it.start() }
            for (role in roles) {
                val ta = anchorT.getValue(role); val aa = anchorAcc.getValue(role)
                val rxPools = when (role) {
                    "RX-A" -> listOf(monPools.getValue(role), dspPool)
                    else -> if (dspPoolB != null) listOf(monPools.getValue(role), dspPoolB) else listOf(monPools.getValue(role))
                }
                drains[role] = RecordingDrain(role, rx.getValue(role), RecordingSink(dir, "rx_${role.removePrefix("RX-")}.iq.u8"),
                    base.recordStartBytes, base.recordBytes, base.chunkBytes, rxPools,
                    onStats = { st -> ta.set(st["last_callback_ns"]); aa.set(st["bytes_accepted"]) }, onStop = ::requestStop)
            }
            for (role in roles) { rx.getValue(role).start(base.bufNum, base.bufLen); startedRx[role] = true; drains.getValue(role).start() }
            coordinator = Coordinator(workers.values.toList()).also { it.start() }
            val t0 = clock()
            markRecorder = SessionMarkRecorder(
                dir = dir,
                sessionId = meta["run_id"]?.toString() ?: "unknown",
                clockDomain = clockDomain,
                clock = clock,
                sessionStartNs = t0,
                nowUtc = now,
                queueCapacity = markQueueCapacity,
                beforeWrite = beforeMarkWrite,
                sinkFactory = markSinkFactory,
                onWriterFailure = onMarkWriterError,
            )
            runCatching { onPhase("RUNNING") }
            val isContinuous = besAcquisitionConfig?.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS
            var lastProgressEmitMs = Long.MIN_VALUE
            var lastResourceSnap: ResourceSnapshot? = null
            while (stopReason.get() == null) {
                val elapsedNs = clock() - t0
                val elapsedMs = elapsedNs / 1_000_000L
                if (elapsedNs >= base.streamMs * 1_000_000L) {
                    if (isContinuous) {
                        requestResourceLimitStop("protective max continuous duration (${besAcquisitionConfig!!.continuousMaxDurationSec} s) reached")
                    }
                    break
                }
                val rSnap = resourceMonitor?.poll(elapsedMs)
                if (rSnap?.stopReason != null) {
                    requestResourceLimitStop(rSnap.stopReason)
                    break
                }
                Thread.sleep(20)
                val nowElapsedMs = (clock() - t0) / 1_000_000L
                if (lastProgressEmitMs == Long.MIN_VALUE || (nowElapsedMs - lastProgressEmitMs) >= PROGRESS_INTERVAL_MS || rSnap !== lastResourceSnap) {
                    lastProgressEmitMs = nowElapsedMs
                    lastResourceSnap = rSnap
                    onProgress(progress(workers, monitors, fm, nowElapsedMs, rSnap))
                }
            }
            runCatching { onPhase("STOPPING") }
        } catch (t: Throwable) { aborted = true; reasons += if (t is Refused) "refused before acquisition: ${t.message}" else "aborted: $t" }
        val finalTerminationKind = when {
            aborted -> org.deltabox.android.m4.BesTerminationKind.UNEXPECTED_FAILURE
            stopReason.get() == null -> org.deltabox.android.m4.BesTerminationKind.TIMED_COMPLETE
            else -> stopKind.get() ?: org.deltabox.android.m4.BesTerminationKind.UNEXPECTED_FAILURE
        }
        stopReason.get()?.let { sr ->
            when (finalTerminationKind) {
                org.deltabox.android.m4.BesTerminationKind.CONTINUOUS_OPERATOR_STOP -> Unit // intentional continuous completion; not an error
                org.deltabox.android.m4.BesTerminationKind.RESOURCE_LIMIT_STOP -> reasons += "protective resource limit: $sr"
                else -> reasons += "stopped early: $sr"
            }
        }

        // ordered stop: no new slots, then both workers (a running retune completes; a pending one is CANCELLED),
        // then both streams, then the consumers, then files
        coordinator?.let { it.halt = true; it.join(base.sweep.dwellMs * 3L + 2_000) }
        for (w in workers.values) { w.finish(); w.join(base.sweep.dwellMs * 3L + 2_000) }
        workers.values.filter { it.isAlive }.forEach { reasons += "${it.name} did not finish" }
        // the timeline writer drains what the scheduler queued (bounded by the queue capacity), then stops
        val writerDone = tw.close(base.stopTimeoutMs + 2_000L)
        if (!writerDone) reasons += "timeline writer did not finish within ${base.stopTimeoutMs + 2_000} ms; timelines left unsealed"
        val stopped = roles.associateWith { if (startedRx[it] == true) rx.getValue(it).stop(base.stopTimeoutMs) else true }
        for ((role, dr) in drains) {
            dr.stopAfterDriverStopped = true
            if (!stopped.getValue(role)) dr.abandon = true
            dr.join(base.stopTimeoutMs.toLong() + 2_000)
            if (dr.isAlive) { dr.abandon = true; dr.join(1_000) }
            if (dr.isAlive) reasons += "$role drain thread did not finish (its recording is left unsealed)"
        }
        val consumersJoined = stopConsumers(
            listOfNotNull(dspPool to fm, dspPoolB?.let { it to fmB }) + roles.map { monPools.getValue(it) to monitors[it] },
            reasons,
        )
        val finished = now()
        profile?.finalizing = true
        profile?.mark("acquisition_finished")
        profile?.queues = null
        runCatching { onPhase("FINALIZING") }

        val files = LinkedHashMap<String, Any?>()
        preflight?.let { files[PreflightResult.FILE] = mapOf("sha256" to it.sha256, "bytes" to it.bytes) }
        fun seal(s: RecordingSink, name: String): Map<String, Any?> {
            val sha = s.close(); val (n, back) = s.verify()
            files[name] = mapOf("sha256" to sha, "bytes" to s.bytes)
            if (n != s.bytes || back != sha) reasons += "$name re-read does not match"
            return mapOf("bytes" to s.bytes, "sha256" to sha, "reread_ok" to (n == s.bytes && back == sha))
        }
        tw.error?.let { reasons += "timeline writer failed: $it" }
        if (tw.lostEvents > 0) reasons += "evidence_recording_loss: ${tw.lostEvents} timeline event(s) could not be recorded"
        for (role in roles) {
            if (writerDone) runCatching { seal(timelines.getValue(role), timelineFile(role)) }.onFailure { reasons += "${timelineFile(role)}: $it" }
            runCatching { seal(obsSinks.getValue(role), obsFile(role)) }.onFailure { reasons += "${obsFile(role)}: $it" }
        }
        fun sealAudioRecorder(r: org.deltabox.android.m4.M4AudioRecorder) {
            if (consumersJoined && !r.finish()) reasons += "${r.role} VAD worker did not finish"
            for ((sink, n) in listOf(r.audio to r.audioFileName, r.index to r.indexFileName, r.vadSink to r.vadFileName))
                runCatching { seal(sink, n) }.onFailure { reasons += "$n: $it" }
            r.error?.let { degradations += "${r.role} VAD worker error: $it" }
            if (r.truncatedSlots.get() > 0) {
                degradations += "${r.role} VAD buffer limit (${r.maxVadSamples} samples) truncated ${r.truncatedSlots.get()} slot(s); raw audio in ${r.audioFileName} is unaffected"
            }
        }
        recorder?.let { sealAudioRecorder(it) }
        recorderB?.let { sealAudioRecorder(it) }
        val mr = markRecorder
        var markFinish: SessionMarkFinishResult? = null
        var markFileSealed = false
        if (mr != null) {
            val fin = mr.finish()
            markFinish = fin
            if (fin.sink != null) {
                runCatching {
                    seal(fin.sink, OperatorMarkLog.FILE)
                    markFileSealed = true
                }.onFailure { reasons += "${OperatorMarkLog.FILE}: $it" }
            }
            if (!fin.workerFinished) {
                reasons += "evidence_recording_loss: operator mark writer did not finish cleanly"
                degradations += "operator mark writer did not finish cleanly"
            }
            fin.error?.let {
                reasons += "evidence_recording_loss: operator mark writer failed: $it"
                degradations += "operator mark writer error: $it"
            }
            if (fin.unwrittenRecords > 0L) {
                reasons += "evidence_recording_loss: ${fin.unwrittenRecords} accepted operator mark/annotation record(s) failed to persist to ${OperatorMarkLog.FILE}"
                degradations += "${fin.unwrittenRecords} accepted operator mark/annotation record(s) unwritten"
            }
            if (mr.marksAccepted.get() > 0L && !markFileSealed) {
                reasons += "evidence_recording_loss: ${OperatorMarkLog.FILE} was not sealed despite ${mr.marksAccepted.get()} accepted mark(s)"
            }
            if (mr.marksDropped.get() > 0L) {
                reasons += "evidence_recording_loss: ${mr.marksDropped.get()} operator mark(s) dropped due to bounded queue overflow"
                degradations += "${mr.marksDropped.get()} operator mark(s) dropped (bounded queue overflow)"
            }
            if (mr.annotationsDropped.get() > 0L) {
                degradations += "${mr.annotationsDropped.get()} pre-seal operator annotation(s) dropped at session queue"
            }
        }
        val receivers = LinkedHashMap<String, Any?>()
        for (role in roles) receivers[role] = SessionFiles.receiverSection(role, rx.getValue(role), drains[role], startedRx[role] == true,
            stopped.getValue(role), base.rate, base.recordStartBytes, base.recordBytes, base.stopTimeoutMs,
            (meta["identities"] as? Map<*, *>)?.get(role), readback[role], reasons, ::seal)
        coordinator?.error?.let { reasons += "coordinator error: $it" }
        for ((role, w) in workers) w.error?.let { reasons += "$role retune worker error: $it" }
        for ((role, m) in monitors) m.error?.let { reasons += "$role monitor error: $it" }
        fm?.error?.let {
            degradations += "RX-A FM audio processing failed: $it"
            if (recorder != null) reasons += "RX-A audio recording failed: $it"
        }
        fmB?.error?.let {
            degradations += "RX-B FM audio processing failed: $it"
            if (recorderB != null) reasons += "RX-B audio recording failed: $it"
        }

        // ------------------------------------------------------------ per-receiver sweep figures and the dual analysis
        fun pct(l: List<Double>, p: Double) = if (l.isEmpty()) null else l.sorted()[minOf(l.size - 1, (p * (l.size - 1)).toInt())]
        val rowsOf = if (writerDone) roles.associateWith { tw.compactRows(it) } else emptyMap()
        val clockConsistent = clockViolations.get() == 0L && rowsOf.values.flatten().all { it.clockBracketOk.toInt() != 0 }
        val statsOf = { role: String -> ((receivers[role] as Map<*, *>)["stats"] as Map<*, *>) }
        val perRx = LinkedHashMap<String, Any?>()
        for (role in roles) {
            val rows = rowsOf[role].orEmpty()
            val exec = rows.filter { it.isScoredExecuted }
            val retune = exec.map { (it.tAckNs - it.tRequestNs) / 1e6 }
            val late = if (clockConsistent) exec.map { (it.tRequestNs - it.tNomNs) / 1e6 } else emptyList()
            val acc = statsOf(role)["bytes_accepted"] as Long
            val valid = CompactTimelineRow.validAttributedBytes(rows, acc)
            val failed = exec.count { it.status == SlotStatus.RETUNE_FAILED.name }
            val missed = rows.count { it.status == "MISSED_DEADLINE" }
            val acqRowsForRole = rows.filter { !it.isCancelled }.map { it.toTimelineRowAcq(plan.frequencyOfSlot(it.slot)) }
            val maxConsBad = org.deltabox.android.m4.BesAcquisitionExclusions.maxConsecutiveMissedOrFailed(acqRowsForRole)
            val incBlkCount = monEngines[role]?.incompleteWindows ?: 0L
            val incTrailingOnly = blockTrackers.getValue(role).incompleteTrailingOnly(incBlkCount)
            val ctrlCountTotal = exec.sumOf { it.ctrlCount }
            val ctrlErrorsTotal = exec.sumOf { it.ctrlErrors }
            val ctrlSumList = exec.map { it.ctrlSumNs / 1e6 }
            val ctrlMaxNs = exec.maxOfOrNull { it.ctrlMaxNs } ?: 0L
            if (failed > 0) degradations += "$role: $failed retune(s) failed (their samples are attributed to no frequency)"
            if (missed > 0) degradations += "$role: $missed slot(s) missed (not retuned; no shared observation)"
            perRx[role] = mapOf("slots_executed" to exec.size, "slots_failed" to failed, "slots_missed" to missed,
                "max_consecutive_missed_or_failed" to maxConsBad,
                "slots_cancelled" to rows.count { it.isCancelled },
                "retune_ms_p50" to pct(retune, 0.5), "retune_ms_p95" to pct(retune, 0.95), "retune_ms_p99" to pct(retune, 0.99),
                "retune_ms_max" to retune.maxOrNull(), "retune_diagnostic_reference_ms" to 30.0,
                "retune_note" to "diagnostic only in M3; 30 ms is the historical single-receiver criterion (M2/M2.1)",
                "request_lateness_ms_p50" to pct(late, 0.5), "request_lateness_ms_p95" to pct(late, 0.95),
                "request_lateness_ms_p99" to pct(late, 0.99), "request_lateness_ms_max" to late.maxOrNull(),
                "ctrl_transfers_total" to ctrlCountTotal, "ctrl_errors" to ctrlErrorsTotal,
                "ctrl_sum_ms_p50" to pct(ctrlSumList, 0.5), "ctrl_sum_ms_p99" to pct(ctrlSumList, 0.99),
                "ctrl_single_max_ms" to ctrlMaxNs / 1e6,
                "pll" to tw.pllSummary(role),
                "tuner_state" to tw.tunerStateSummary(role),
                "valid_attributed_bytes" to valid, "bytes_accepted" to acc,
                "blocks_complete" to (monEngines[role]?.observations ?: 0L), "blocks_incomplete" to incBlkCount,
                "blocks_incomplete_trailing_only" to incTrailingOnly,
                "monitor_input_chunks_dropped" to monPools.getValue(role).droppedChunks.get(),
                "monitor_input_bytes_dropped" to monPools.getValue(role).droppedBytes.get(), "monitor_engine" to monEngines[role]?.name)
            if (monPools.getValue(role).droppedChunks.get() > 0)
                degradations += "$role monitor input dropped ${monPools.getValue(role).droppedChunks.get()} chunk(s) (monitoring loss; raw IQ unaffected)"
            val expired = states.getValue(role).expiredAudioSegments.get()
            if (expired > 0L) reasons += "$role audio attribution lost on $expired segment(s): SweepState history expired"
        }
        val dualSink = RecordingSink(dir, DUAL_FILE)
        val wantDual = clockConsistent && !aborted
        val wantBes = analysis != null && !aborted && writerDone
        val wantR1 = r1ShadowEnabled && !aborted && writerDone
        val streamed: StreamingBlockAnalyzer.Result? = if (wantDual || wantBes || wantR1) {
            runCatching {
                BesDiagnostics.timed(Stage.STREAM) { StreamingBlockAnalyzer.analyze(
                    dir = dir,
                    plan = plan,
                    rowsByRole = rowsOf,
                    endBytesByRole = roles.associateWith { statsOf(it)["bytes_accepted"] as Long },
                    stopNsByRole = roles.associateWith { statsOf(it)["last_callback_ns"] as Long },
                    overlapParams = cfg.overlapParams,
                    maxSlot = lastIssued,
                    computeDual = wantDual,
                    computeBesMeasures = wantBes,
                    computeR1Dwells = wantR1,
                    expectedTotalBlocksByRole = roles.associateWith { blockTrackers.getValue(it).totalBlocks },
                    dualSink = if (wantDual) dualSink else null,
                ) }
            }.getOrElse { err ->
                reasons += "streaming_evidence_failure: ${err.message ?: err}"
                null
            }
        } else null
        val dual = streamed?.dualSummaries.orEmpty()
        runCatching { seal(dualSink, DUAL_FILE) }.onFailure { reasons += "$DUAL_FILE: $it" }
        // M4: BES / VPR on the session's own evidence, after acquisition (never during it)
        val isContinuousBes = besAcquisitionConfig?.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS
        val analysisSection = if (analysis != null && streamed != null) {
            val a = analysis
            runCatching {
                val lite = roles.associateWith { role ->
                    rowsOf[role].orEmpty().filter { !it.isCancelled }.map { it.toRxRowLite(plan.frequencyOfSlot(it.slot)) }
                }
                val acqExcl = if (a.purpose == org.deltabox.android.m4.Purpose.BASELINE) {
                    val rxMaps = roles.associateWith { (receivers[it] as? Map<*, *>).orEmpty() }
                    val tlAcq = roles.associateWith { role ->
                        rowsOf[role].orEmpty().filter { !it.isCancelled }.map { it.toTimelineRowAcq(plan.frequencyOfSlot(it.slot)) }
                    }
                    org.deltabox.android.m4.BesAcquisitionExclusions.compute(rxMaps, tlAcq)
                } else null
                val fp = org.deltabox.android.m4.M4Analyzer.fingerprint(cfg, readback, a.setupLabel,
                    (meta["host"] as? Map<*, *>)?.get("app_version") as String?)
                BesDiagnostics.timed(Stage.BES) { org.deltabox.android.m4.M4Analyzer.runPrecomputed(
                    a = a, runId = meta["run_id"].toString(), finished = finished, cfg = cfg, plan = plan,
                    rows = lite, measures = streamed.measures, dualLite = dual.map { it.toDualSlotLite() },
                    recorder = recorder, fingerprint = fp, files = files, dir = dir,
                    acquisitionExclusions = acqExcl,
                    actualScoredSlotsOverride = if (isContinuousBes) lastIssued.toInt() else null,
                ) { s, n -> seal(s, n) } }
            }.getOrElse { degradations += "M4 analysis failed: $it"; mapOf("error" to it.toString()) }
        } else if (analysis != null) {
            mapOf("error" to "skipped: streaming evidence verification failed")
        } else null
        val both = dual.filter { it.requestSkewMs != null }
        val shared = dual.filter { it.sharedValid }
        val diffs = shared.mapNotNull { it.powerDiffDb }
        val dualStats = mapOf("slots_issued" to lastIssued, "slots_analysed" to dual.size,
            "analysed" to if (!clockConsistent) "not analysed: clock domains inconsistent" else if (aborted) "not analysed: aborted" else "yes",
            "slots_both_executed" to both.size, "shared_valid_slots" to shared.size,
            "shared_valid_fraction" to (if (dual.isEmpty()) null else shared.size.toDouble() / dual.size),
            "request_skew_ms" to skewStats(both.map { it.requestSkewMs!! }), "completion_skew_ms" to skewStats(both.mapNotNull { it.completionSkewMs }),
            "overlap_ms_p5" to pct(both.map { it.overlapMs }, 0.05), "overlap_ms_p50" to pct(both.map { it.overlapMs }, 0.5),
            "overlap_ms_p95" to pct(both.map { it.overlapMs }, 0.95),
            "overlap_basis" to "ESTIMATED from timestamps on one phone clock (ack + exclusion .. next request); not sample-accurate alignment",
            "invalid_reasons" to dual.mapNotNull { s -> s.invalidReason?.replace(Regex("[0-9]+([.][0-9]+)?"), "#") }.groupingBy { it }.eachCount(),
            "power_diff_db_p50" to pct(diffs, 0.5), "power_diff_db_p5" to pct(diffs, 0.05), "power_diff_db_p95" to pct(diffs, 0.95),
            "comparison_note" to "A minus B mean block power over each shared slot; includes antenna, gain, cable, oscillator and USB " +
                "differences and says nothing by itself about a source", "file" to DUAL_FILE)
        val audioStats = mapOf("engine" to fmEngine?.name, "source" to "RX-A", "sample_rate" to fmEngine?.audioRate, "deemphasis_us" to base.deemphasisUs,
            "samples_produced" to (fm?.produced ?: 0L), "samples_written" to (fm?.written ?: 0L), "samples_dropped_at_output" to (fm?.droppedAudio ?: 0L),
            "muted_samples" to (fmEngine?.mutedOutputs ?: 0L), "demodulated_input_bytes" to (fm?.demodBytes ?: 0L),
            "muted_input_bytes" to (fm?.mutedBytes ?: 0L), "input_gaps" to (fm?.gapsSeen ?: 0L),
            "input_chunks_dropped" to dspPool.droppedChunks.get(), "input_bytes_dropped" to dspPool.droppedBytes.get(),
            "output_underruns" to (audioRouter?.underruns() ?: audio?.underruns() ?: 0),
            "output_routing_changes" to (audioRouter?.routingChanges() ?: audio?.routingChanges() ?: 0),
            "derivative" to if (recorder != null) "audio is played and recorded: RX-A demodulated audio, 16-bit, in " +
                "${org.deltabox.android.m4.M4AudioRecorder.AUDIO_FILE} with ${org.deltabox.android.m4.M4AudioRecorder.AUDIO_INDEX_FILE} " +
                "(slot, validity and RX-A byte range per span); FM input chunks dropped by the DSP are gaps in it"
                else "audio is played only, not recorded: no audio file is part of the evidence")
        if (dspPool.droppedChunks.get() > 0) degradations += "RX-A FM audio input dropped ${dspPool.droppedChunks.get()} chunk(s) (raw IQ unaffected)"
        if (dspPoolB != null && dspPoolB.droppedChunks.get() > 0) degradations += "RX-B FM audio input dropped ${dspPoolB.droppedChunks.get()} chunk(s) (raw IQ unaffected)"
        val totalPlaybackDrops = audioRouter?.totalPlaybackDrops() ?: (fm?.droppedAudio ?: 0L)
        if (totalPlaybackDrops > 0) degradations += "$totalPlaybackDrops live speaker playback samples/frames dropped at AudioTrack (recorded audio unaffected)"
        val dualAudioSection: Map<String, Any?>? = if (dualAudioEnabled && recorder != null && recorderB != null && dspPoolB != null) {
            fun rxAudioMap(
                role: String,
                eng: FmEngine?,
                th: AudioThread?,
                pool: ChunkPool,
                rec: org.deltabox.android.m4.M4AudioRecorder,
                speaker: Boolean,
            ): Map<String, Any?> = linkedMapOf(
                "role" to role,
                "audio_file" to rec.audioFileName,
                "index_file" to rec.indexFileName,
                "vad_file" to rec.vadFileName,
                "engine" to eng?.name,
                "sample_rate" to eng?.audioRate,
                "samples_recorded" to rec.totalSamples,
                "bytes_recorded" to rec.audio.bytes,
                "samples_produced" to (th?.produced ?: 0L),
                "valid_samples" to rec.validSamples.get(),
                "muted_samples" to rec.mutedSamples.get(),
                "valid_spans" to rec.validSpans.get(),
                "muted_spans" to rec.mutedSpans.get(),
                "demodulated_input_bytes" to (th?.demodBytes ?: 0L),
                "muted_input_bytes" to (th?.mutedBytes ?: 0L),
                "input_gaps" to (th?.gapsSeen ?: 0L),
                "input_chunks_dropped" to pool.droppedChunks.get(),
                "input_bytes_dropped" to pool.droppedBytes.get(),
                "recording_loss_chunks" to pool.droppedChunks.get(),
                "speaker_playback_enabled" to speaker,
                "speaker_samples_written" to (if (speaker) (th?.written ?: 0L) else 0L),
                "speaker_samples_dropped" to (if (speaker) (th?.droppedAudio ?: 0L) else 0L),
                "speaker_underruns" to (if (speaker) (audio?.underruns() ?: 0) else 0),
                "vad" to rec.vadSummary(),
            )
            linkedMapOf(
                "schema" to org.deltabox.android.m4.M4AudioRecorder.DUAL_AUDIO_SCHEMA,
                "format" to "pcm_s16le_mono",
                "sample_rate_hz" to fmEngine?.audioRate,
                "deemphasis_us" to base.deemphasisUs,
                "speaker_output_receiver" to "RX-A",
                "mixed" to false,
                "independent_clocks_note" to "RX-A and RX-B have independent RTL-SDR sample clocks; audio_A.s16le and audio_B.s16le are NOT sample-synchronised. Use per-receiver audio_index byte ranges, timelines, and phone CLOCK_BOOTTIME anchors for measured offline alignment and correlation.",
                "receivers" to linkedMapOf(
                    "RX-A" to rxAudioMap("RX-A", fmEngine, fm, dspPool, recorder, speaker = true),
                    "RX-B" to rxAudioMap("RX-B", fmEngineB, fmB, dspPoolB, recorderB, speaker = false),
                ),
            )
        } else null
        if (consumersJoined) { monEngines.values.forEach { runCatching { it.close() } }; runCatching { fmEngine?.close() }; runCatching { fmEngineB?.close() } }
        val status = when { aborted -> M2Status.ABORTED; reasons.isEmpty() -> M2Status.COMPLETE; else -> M2Status.INCOMPLETE }
        val manifest = LinkedHashMap<String, Any?>().apply {
            put("schema", protocol.SESSION_SCHEMA); put("run_id", meta["run_id"]); put("kind", "android_m3_synchronised_dual_sweep")
            put("mode", OperatingMode.SYNCHRONISED_DUAL_SWEEP.name); put("protocol", protocol.toMap())
            put("simulated", meta["simulated"] ?: false); put("started", started.toString()); put("finished", finished.toString())
            putAll(meta.filterKeys { it !in setOf("run_id", "simulated", "identities") })
            put("config", cfg.toMap() + mapOf("protocol" to protocol.ID)); put("session_plan", sessionPlan); put("preflight", preflight?.toMap())
            put("clock", mapOf("domain" to clockDomain, "rx_a_domain" to rxA.clockDomain, "rx_b_domain" to rxB.clockDomain,
                "source" to "native dbx_clock_boottime_ns() through JNI; the same clock stamps both streams, both receivers' retunes and the plan",
                "plan_epoch_ns" to planEpochNs, "bracket_violations" to clockViolations.get(), "consistent" to clockConsistent))
            put("dsp", linkedMapOf<String, Any?>("monitor_engines" to monEngines.mapValues { it.value.name }, "fm_engine" to fmEngine?.name,
                "throughput_preflight" to dspPreflight?.toMap()) +
                (if (fmEngineB != null) mapOf("fm_engines" to linkedMapOf("RX-A" to fmEngine?.name, "RX-B" to fmEngineB.name)) else emptyMap()))
            put("receivers", receivers); put("sweep", perRx); put("dual", dualStats)
            put("audio", audioStats)
            dualAudioSection?.let { put("dual_audio", it) }
            audioRouter?.let { put("audio_monitoring", it.toManifestMap()) }
            markRecorder?.takeIf {
                it.marksAccepted.get() > 0L || it.marksDropped.get() > 0L || it.marksFailed.get() > 0L || it.error != null
            }?.let {
                put("operator_marks", it.manifestSummary(fileSealed = markFileSealed, finishResult = markFinish))
            }
            if (analysis == null && recorder != null) {
                put("vad", linkedMapOf(
                    "rules" to org.deltabox.android.m4.Vad.RULES_VERSION,
                    "max_samples_per_window" to recorder.maxVadSamples,
                    "chunk_long_slots" to recorder.chunkLongSlots,
                    "slots" to recorder.slotCount(),
                    "windows_analyzed" to recorder.windowsAnalyzed.get(),
                    "dropped_slots" to recorder.droppedSlots.get(),
                    "truncated_slots" to recorder.truncatedSlots.get(),
                    "classes" to (if (recorder.chunkLongSlots) recorder.windowClasses.entries.filter { it.value.get() > 0L }.associate { it.key.name to it.value.get() }.toSortedMap()
                                  else recorder.slotClassCounts()),
                    "audio_samples" to recorder.totalSamples,
                ))
            }
            put("files", files)
            put("event_log", tw.toMap())
            put("stall_guard", mapOf("rule" to "a receiver that misses ${cfg.stallMissedSlots} consecutive scheduled slots stops the session " +
                "(sweep_stalled); an executed retune resets its count", "limit_slots" to cfg.stallMissedSlots,
                "triggered" to (stopReason.get()?.startsWith("sweep_stalled") == true), "stop_reason" to stopReason.get()))
            put("loss_accounting", lossAccounting(receivers, recorder, recorderB, fm, fmB, tw, markRecorder, markFinish))
            runCatching { environment() }.getOrElse { mapOf("error" to it.toString()) }?.let { put("environment", it) }
            besAcquisitionConfig?.let { bc ->
                val actualMs = maxOf(0L, java.time.Duration.between(started, finished).toMillis())
                put("bes_acquisition", linkedMapOf<String, Any?>(
                    "schema" to org.deltabox.android.m4.BesAcquisitionConfig.SCHEMA,
                    "duration_mode" to bc.durationMode.name,
                    "planned_duration_ms" to bc.plannedDurationMs,
                    "continuous_max_duration_ms" to if (bc.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS) bc.effectiveStreamMs else null,
                    "actual_duration_ms" to actualMs,
                    "dwell_ms" to bc.dwellMs,
                    "settle_ms" to base.sweep.settleMs,
                    "sample_rate" to base.rate,
                    "silent_monitoring_requested" to bc.silentMonitoring,
                    "chunk_long_vad_slots" to chunkLongVadSlots,
                    "compatible_with_200ms_vpr" to bc.compatibleWith200msVpr,
                    "termination_schema" to org.deltabox.android.m4.BesTerminationKind.SCHEMA,
                    "termination_kind" to finalTerminationKind.name,
                    "termination_intentional" to finalTerminationKind.isIntentionalCompletion,
                    "termination_reason" to stopReason.get(),
                    "slots_issued" to lastIssued,
                    "resource_monitor_final" to resourceMonitor?.latest?.toMap(),
                ))
            }
            analysisSection?.let { put("analysis", it) }
            runCatching { extraManifestProvider(readback) }.getOrNull()?.forEach { (k, v) -> if (k !in this) put(k, v) }
            put("status", status); put("incomplete_reasons", reasons); put("degradations", degradations); put("aborted", aborted)
            put("limits_of_evidence", LIMITS_OF_EVIDENCE + (protocol.definition["limitations"] as List<*>) + listOf(
                "Per-receiver attribution is by byte position with about one USB transfer of uncertainty; it is not sample-accurate.",
                when {
                    dualAudioSection != null -> "Audio is independently demodulated and recorded for both RX-A (${org.deltabox.android.m4.M4AudioRecorder.AUDIO_FILE}) " +
                        "and RX-B (${org.deltabox.android.m4.M4AudioRecorder.AUDIO_B_FILE}, ${base.deemphasisUs} us de-emphasis, 16-bit mono PCM) with independent RTL-SDR clocks; " +
                        "the two streams are never mixed and are not sample-synchronised; DSP input drops are gaps and are tracked separately from RX-A speaker playback drops."
                    recorder != null -> "Audio is a derivative of RX-A's IQ (FM demodulation, ${base.deemphasisUs} us de-emphasis, 16-bit quantisation); " +
                        "it is recorded with its byte provenance, but DSP input drops are gaps and it carries no RX-B information."
                    else -> "Audio is a played derivative of RX-A's IQ and is not recorded."
                }))
            put("seal", mapOf("file" to SEAL_FILE, "covers" to "every other file in this folder, including manifest.json; not itself"))
        }
        if (r1ShadowEnabled && !aborted && writerDone && streamed != null) {
            runCatching {
                val scanMode = when {
                    protocol.ID == "SB-DS1" -> "SPIRIT_BOX_SB_DS1"
                    cfg.sequenceHz != null -> "DIAGNOSTIC"
                    analysis?.purpose == org.deltabox.android.m4.Purpose.INVESTIGATION -> "LEGACY_VPR"
                    else -> "LEGACY_BES"
                }
                val bl = analysis?.baseline
                val blComp = if (bl == null) null else ((analysisSection?.get("incompatibilities") as? List<*>)?.isEmpty() == true)
                val rec = BesDiagnostics.timed(Stage.R1) { org.deltabox.android.r1.R1Shadow.evaluateStreaming(
                    manifest = manifest,
                    timeline = rowsOf,
                    dwells = streamed.dwells,
                    maxClipBySlot = streamed.maxClipBySlot,
                    dualSlots = dual,
                    vprCalibrated = analysis?.lastCalibratedSlots,
                    baselineModel = bl,
                    dwellMs = base.sweep.dwellMs,
                    scanMode = scanMode,
                    baselineComparable = blComp,
                    enabled = true,
                ) }
                if (rec != null) {
                    SessionFiles.writeJson(dir, org.deltabox.android.r1.R1Shadow.FILE, rec)
                    manifest["r1_health_shadow"] = org.deltabox.android.r1.R1Shadow.summary(rec)
                }
            }.onFailure { t ->
                manifest["r1_health_shadow"] = mapOf("mode" to "SHADOW_ONLY", "enforcement" to "DISABLED", "error" to t.toString())
            }
        }
        val sealSha = runCatching {
            BesDiagnostics.timed(Stage.MANIFEST) { SessionFiles.writeJson(dir, MANIFEST_FILE, manifest) }
            profile?.mark("pre_seal_complete")
            BesDiagnostics.timed(Stage.SEAL) { SessionFiles.writeSeal(dir, SessionFiles.STANDARD_FILES + listOf(PLAN_FILE) + roles.flatMap { listOf(timelineFile(it), obsFile(it)) } +
                listOf(DUAL_FILE, "rx_A.iq.u8", "rx_B.iq.u8") + org.deltabox.android.m4.M4AudioRecorder.ANALYSIS_FILES +
                listOf(org.deltabox.android.r1.R1Shadow.FILE, OperatorMarkLog.FILE, MANIFEST_FILE),
                manifest["run_id"], now(), SEAL_FILE) }.also {
                profile?.seal = it
                profile?.mark("seal_verified")
            }
        }.getOrElse { reasons += "manifest/seal not written: $it"; null }
        return manifest + mapOf("seal_sha256" to sealSha)
    }

    /**
     * 010N: losses kept apart by kind.  Acquisition loss = bytes the driver could not deliver (raw IQ affected);
     * processing loss = live DSP input dropped (raw IQ and recorded evidence unaffected; observations and audio have
     * gaps); evidence-recording loss = events that should have been written but were not (the session is INCOMPLETE).
     */
    private fun lossAccounting(receivers: Map<String, Any?>, recorder: org.deltabox.android.m4.M4AudioRecorder?,
                               recorderB: org.deltabox.android.m4.M4AudioRecorder?, fm: AudioThread?, fmB: AudioThread?,
                               tw: TimelineWriter, mr: SessionMarkRecorder? = null,
                               markFinish: SessionMarkFinishResult? = null): Map<String, Any?> {
        fun st(role: String) = ((receivers[role] as? Map<*, *>)?.get("stats") as? Map<*, *>).orEmpty()
        val fmDropChunksByRx = linkedMapOf<String, Long>("RX-A" to dspPool.droppedChunks.get())
        val fmDropBytesByRx = linkedMapOf<String, Long>("RX-A" to dspPool.droppedBytes.get())
        val vadDropByRx = linkedMapOf<String, Long?>("RX-A" to recorder?.droppedSlots?.get())
        if (dspPoolB != null) {
            fmDropChunksByRx["RX-B"] = dspPoolB.droppedChunks.get()
            fmDropBytesByRx["RX-B"] = dspPoolB.droppedBytes.get()
            vadDropByRx["RX-B"] = recorderB?.droppedSlots?.get()
        }
        return linkedMapOf(
            "display_history_expired_queries" to states.mapValues { it.value.expiredDisplayQueries.get() },
            "audio_history_expiration" to roles.associateWith { role ->
                val worker = if (role == "RX-A") fm else fmB
                val samples = worker?.expiredAudioSamples ?: 0L
                val rate = worker?.fm?.audioRate
                linkedMapOf(
                    "segments" to states.getValue(role).expiredAudioSegments.get(),
                    "samples" to samples,
                    "duration_ns" to if (samples == 0L) 0L else samples * 1_000_000_000L / requireNotNull(rate),
                )
            },
            "acquisition" to roles.associateWith { r -> linkedMapOf("driver_drop_chunks" to st(r)["drop_chunks"],
                "driver_drop_bytes" to st(r)["drop_bytes"], "short_callbacks" to st(r)["short_callbacks"],
                "max_callback_gap_ms" to (st(r)["max_callback_gap_ns"] as? Number)?.let { it.toDouble() / 1e6 }) },
            "processing" to linkedMapOf(
                "monitor_input_chunks_dropped" to roles.associateWith { monPools.getValue(it).droppedChunks.get() },
                "monitor_input_bytes_dropped" to roles.associateWith { monPools.getValue(it).droppedBytes.get() },
                "fm_input_chunks_dropped" to dspPool.droppedChunks.get(), "fm_input_bytes_dropped" to dspPool.droppedBytes.get(),
                "fm_input_chunks_dropped_by_receiver" to fmDropChunksByRx,
                "fm_input_bytes_dropped_by_receiver" to fmDropBytesByRx,
                "vad_slots_dropped" to recorder?.droppedSlots?.get(),
                "vad_slots_dropped_by_receiver" to vadDropByRx,
                "speaker_playback_samples_dropped" to (audioRouter?.totalPlaybackDrops() ?: (fm?.droppedAudio ?: 0L))),
            "evidence_recording" to linkedMapOf("timeline_events_lost" to tw.lostEvents, "timeline_queue_high_water" to tw.toMap()["queue_high_water"],
                "timeline_queue_capacity" to cfg.eventQueueCapacity, "timeline_writer_error" to tw.error?.toString(),
                "operator_marks_dropped" to (mr?.marksDropped?.get() ?: 0L),
                "operator_annotations_dropped" to (mr?.annotationsDropped?.get() ?: 0L),
                "operator_marks_failed" to (mr?.marksFailed?.get() ?: 0L),
                "operator_marks_unwritten" to (markFinish?.unwrittenRecords ?: 0L),
                "operator_mark_writer_error" to markFinish?.error?.toString()),
            "note" to "acquisition loss affects raw IQ; processing loss affects only live observations and recorded audio (tracked separately from RX-A speaker playback drops); evidence-recording " +
                "loss makes the session INCOMPLETE")
    }

    private fun skewStats(v: List<Double>): Map<String, Any?> {
        if (v.isEmpty()) return mapOf("n" to 0)
        val a = v.map { abs(it) }.sorted(); val s = v.sorted()
        fun p(l: List<Double>, q: Double) = l[minOf(l.size - 1, (q * (l.size - 1)).toInt())]
        return mapOf("n" to v.size, "abs_p50" to p(a, 0.5), "abs_p95" to p(a, 0.95), "abs_p99" to p(a, 0.99), "abs_max" to a.last(),
            "signed_p50" to p(s, 0.5), "sign" to "RX-B minus RX-A")
    }

    private fun sessionPlan(): Map<String, Any?> {
        val m = linkedMapOf<String, Any?>("schema" to "deltabox.android.session_plan/1", "mode" to OperatingMode.SYNCHRONISED_DUAL_SWEEP.name,
            "mode_label" to OperatingMode.SYNCHRONISED_DUAL_SWEEP.label, "rx_a" to "sweeps the plan in $PLAN_FILE",
            "rx_b" to "sweeps the same plan at the same planned instants", "dual_plan_sha256" to plan.sha256,
            "protocol" to protocol.ID, "protocol_sha256" to protocol.sha256,
            "acceptance_protocol" to "${protocol.ID} (verify_android_dual_sweep_session.py); separate from Mode 2")
        analysis?.let { a ->
            m["purpose"] = a.purpose.name; m["setup_label"] = a.setupLabel
            m["baseline_id"] = a.baseline?.get("baseline_id"); m["baseline_sha256"] = a.baselineSha256
            m["analysis_verifier"] = "verify_android_m4_session.py"
        }
        if (protocol.ID == "SB-DS1") {
            m["standalone_no_baseline"] = true
            m["baseline_dependency"] = "NONE"
        }
        return m + mapOf("sha256_of_canonical_session_plan" to hex(MessageDigest.getInstance("SHA-256").digest(Json.write(m).toByteArray())))
    }

    private fun progress(
        workers: Map<String, Worker>,
        monitors: Map<String, MonitorThread>,
        fm: AudioThread,
        elapsedMs: Long = 0L,
        resourceSnap: ResourceSnapshot? = null,
    ): Map<String, Any?> {
        val nowNs = clock()
        val rxTelemetry = LinkedHashMap<String, Map<String, Any?>>()
        for (role in roles) {
            val st = states.getValue(role)
            val stats = rx.getValue(role).stats()
            BesDiagnostics.current.get()?.let {
                if (role == "RX-A") it.latestA = stats else it.latestB = stats
            }
            val accepted = stats["bytes_accepted"]
            val (latestSlot, pendingFromSnap) = st.latestSnapshot()
            val retunePending = pendingFromSnap != Long.MAX_VALUE
            val settling = latestSlot != null && latestSlot.attributedHz != null && accepted < latestSlot.validFromAccepted
            val retuning = retunePending || settling
            val observedActiveHz: Int? = if (!retuning && latestSlot != null && latestSlot.attributedHz != null) latestSlot.attributedHz else null
            val activeSlot: Long? = if (observedActiveHz != null) latestSlot?.slot else null
            val obs = monitors[role]?.last
            val obsSegs = if (obs != null) st.classifyDisplay(obs.fromAccepted, obs.toAccepted) else emptyList()
            val obsSingleValid = obs != null && obs.complete && obsSegs.size == 1 && obsSegs[0].valid && obsSegs[0].hz != null
            val obsAgeMs = if (obs != null) maxOf(0L, (nowNs - obs.tEndNs) / 1_000_000L) else null
            rxTelemetry[role] = mapOf(
                "role" to role,
                "observed_hz" to observedActiveHz,
                "active_slot" to activeSlot,
                "retuning" to retuning,
                "retune_pending" to retunePending,
                "settling" to settling,
                "monitor_active" to (monitors[role]?.isAlive == true),
                "obs_valid" to obsSingleValid,
                "obs_hz" to if (obsSingleValid) obsSegs[0].hz else null,
                "obs_slot" to if (obsSingleValid) obsSegs[0].slot else null,
                "obs_index" to obs?.index,
                "obs_t_end_ns" to obs?.tEndNs,
                "obs_age_ms" to obsAgeMs,
                "power_dbfs" to if (obs != null && obs.powerDbfs.isFinite()) obs.powerDbfs else null,
                "noise_floor_dbfs_per_bin" to if (obs != null && obs.noiseFloorDbfsPerBin.isFinite()) obs.noiseFloorDbfsPerBin else null,
                "clipped_fraction" to obs?.clippedFraction,
                "ring_drops" to stats["drop_chunks"],
                "usb_lost" to stats["xfer_lost"],
                "monitor_drops" to monPools.getValue(role).droppedChunks.get(),
                "retune_failures" to (workers[role]?.failures ?: 0L),
                "missed_slots" to (workers[role]?.missed?.get() ?: 0L),
            )
        }
        val totalChannels = maxOf(1, plan.channels.size)
        val issued = lastIssued.toInt()
        val currentSweep = (issued / totalChannels) + 1
        val channelsVisited = minOf(totalChannels, issued)
        val exclEst = (workers.values.sumOf { it.failures + it.missed.get() }).toInt()
        val validEst = maxOf(0, issued - exclEst)
        val minEligibilitySlots = org.deltabox.android.m4.BesLimits.MIN_VISITS_FOR_ELIGIBILITY * totalChannels
        val estCovPct = ((validEst * 100.0) / minEligibilitySlots).toInt().coerceIn(0, 100)
        return mapOf(
            "mode" to "dual", "rx_a_hz" to states.getValue("RX-A").currentHz, "rx_b_hz" to states.getValue("RX-B").currentHz,
            "now_ns" to nowNs, "elapsed_ms" to elapsedMs,
            "planned_duration_ms" to (besAcquisitionConfig?.plannedDurationMs ?: base.streamMs),
            "duration_mode" to (besAcquisitionConfig?.durationMode?.name ?: org.deltabox.android.m4.BesDurationMode.TIMED.name),
            "continuous_max_duration_ms" to if (besAcquisitionConfig?.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS) base.streamMs else null,
            "dwell_ms" to base.sweep.dwellMs,
            "current_sweep" to currentSweep,
            "channels_visited" to channelsVisited,
            "total_channels" to totalChannels,
            "valid_slots_est" to validEst,
            "excluded_slots_est" to exclEst,
            "estimated_coverage_pct" to estCovPct,
            "silent_monitoring" to (audioRouter?.mode?.isSilent ?: besAcquisitionConfig?.silentMonitoring ?: false),
            "free_bytes" to resourceSnap?.freeBytes,
            "heap_used_mb" to resourceSnap?.heapUsedMb,
            "heap_max_mb" to resourceSnap?.heapMaxMb,
            "thermal_status" to resourceSnap?.thermalStatus,
            "battery_pct" to resourceSnap?.batteryPct,
            "resource_warning" to resourceSnap?.warning,
            "swept_frequency" to (plan.channels.size > 1),
            "protocol_id" to protocol.ID, "purpose" to analysis?.purpose?.name,
            "sweep_active" to (workers.values.all { it.isAlive }), "monitor_active" to monitors.values.all { it.isAlive },
            "rx_a" to rxA.stats(), "rx_b" to rxB.stats(), "retune_failures" to workers.values.sumOf { it.failures },
            "missed_slots" to workers.values.sumOf { it.missed.get() },
            "audio_dropped" to (audioRouter?.totalPlaybackDrops() ?: fm.droppedAudio),
            "audio_underruns" to (audioRouter?.underruns() ?: audio?.underruns() ?: 0),
            "audio_routing_changes" to (audioRouter?.routingChanges() ?: audio?.routingChanges() ?: 0),
            "listening_mode" to audioRouter?.mode?.name,
            "audio_output_device" to audioRouter?.currentDevice()?.label,
            "operator_marks_count" to (markRecorder?.marksAccepted?.get() ?: 0L),
            "dsp_drops" to dspPool.droppedChunks.get(),
            "dsp_drops_b" to (dspPoolB?.droppedChunks?.get() ?: 0L), "dual_audio" to dualAudioEnabled,
            "recording_audio_a" to (analysis != null || recordStandaloneAudio),
            "monitor_drops" to monPools.values.sumOf { it.droppedChunks.get() },
            "receivers" to rxTelemetry,
            "last_observation" to monitors["RX-B"]?.last?.let { mapOf("power_dbfs" to it.powerDbfs, "noise_floor" to it.noiseFloorDbfsPerBin) },
        )
    }

    class Refused(message: String) : Exception(message)

    companion object {
        /** Bounded SweepState slot ring: 256 slots = 51.2 s at 200 ms dwell (~5x max 20.06 MiB ring+pool lag). */
        const val SWEEP_STATE_MAX_HISTORY = 256
        /** Live UI progress snapshot cadence (~6.7 Hz, inside 5–10 Hz target); stop/resource polling stays 20 ms. */
        const val PROGRESS_INTERVAL_MS = 150L
        const val PLAN_FILE = "dual_sweep_plan.json"
        const val SESSION_PLAN_FILE = "session_plan.json"
        const val DUAL_FILE = "dual_slots.jsonl"
        const val MANIFEST_FILE = "manifest.json"
        const val SEAL_FILE = "seal.json"
        fun timelineFile(role: String) = "timeline_${role.removePrefix("RX-")}.jsonl"
        fun obsFile(role: String) = "blocks_${role.removePrefix("RX-")}.jsonl"
    }
}
