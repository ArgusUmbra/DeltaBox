package org.deltabox.android.m21

import org.deltabox.android.m2.Attribution
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.AudioSink
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m2.SweepState
import org.deltabox.android.record.Json
import org.deltabox.android.record.PreflightResult
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.stream.LIMITS_OF_EVIDENCE
import org.deltabox.android.stream.StreamState
import java.nio.ByteBuffer
import java.time.Instant
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/**
 * M2.1 configuration.  Changes from M2 (v1, frozen in m2/): the sweep dwell is 200 ms (operator decision, Phase 010H:
 * at the retune times measured in the first M2 session, a 100 ms dwell cannot leave 30 % of RX-A's bytes attributable
 * with the unchanged exclusion), and the DSP must pass a device-side throughput preflight of [dspRequiredFactor].
 * Everything else, including the exclusion after each ack (2 USB transfers + 10 ms), is unchanged.
 */
data class M21Config(
    val sweep: SweepPlan = SweepPlan(dwellMs = 200),
    val rate: Int = 1_024_000,
    val gainTenthDbA: Int = 37,
    val rxbCenterHz: Int = 99_000_000,
    val gainTenthDbB: Int = 37,
    val streamMs: Long = 60_000,
    val recordStartBytes: Long = 2L * 1_024_000 * 10,
    val recordBytes: Long = 2L * 1_024_000 * 20,
    val bufNum: Int = 32,
    val bufLen: Int = 32_768,
    val ringBytes: Long = 16L shl 20,
    val stopTimeoutMs: Int = 3_000,
    val maxConsecutiveRetuneFailures: Int = 3,
    val monitorWindowSamples: Int = 102_400,
    val fftSize: Int = 1024,
    val deemphasisUs: Double = 75.0,
    /** fixed chunk pools: each consumer queue owns this many chunks of [chunkBytes] (no allocation per chunk) */
    val poolChunks: Int = 64,
    val chunkBytes: Int = 65_536,
    val dspRequiredFactor: Double = 3.0,
) {
    val plannedRecordingBytes: Long get() = 2 * recordBytes
    fun toMap(): Map<String, Any?> = mapOf("protocol" to "M2.1", "sample_rate" to rate,
        "rx_a" to mapOf("role" to "sweep + FM audio", "start_hz" to sweep.channels.first(), "gain_tenth_db" to gainTenthDbA),
        "rx_b" to mapOf("role" to "fixed-frequency RF observation", "center_hz" to rxbCenterHz, "gain_tenth_db" to gainTenthDbB,
            "observed_band_hz" to listOf(rxbCenterHz - rate / 2, rxbCenterHz + rate / 2)),
        "agc" to false, "tuner_gain_mode" to "manual", "stream_ms" to streamMs, "record_start_bytes" to recordStartBytes,
        "record_bytes" to recordBytes, "usb_buf_num" to bufNum, "usb_buf_len" to bufLen, "ring_bytes" to ringBytes,
        "stop_timeout_ms" to stopTimeoutMs, "max_consecutive_retune_failures" to maxConsecutiveRetuneFailures,
        "monitor_window_samples" to monitorWindowSamples, "fft_size" to fftSize, "deemphasis_us" to deemphasisUs,
        "pool_chunks" to poolChunks, "chunk_bytes" to chunkBytes, "dsp_required_x_realtime" to dspRequiredFactor,
        "sweep_plan_sha256" to sweep.sha256, "sample_format" to "u8 interleaved I,Q (original driver bytes)")
}

/**
 * A versioned protocol a session runs under (M2.2 and later).  [definition] is fixed in the app; its canonical JSON
 * hash [sha256] is recorded before acquisition (session_open.json) and in the sealed manifest, and the Windows
 * verifier applies only criteria of a registered definition with that exact hash.  Without a declaration the session
 * is an M2.1 session, unchanged.
 */
data class ProtocolDeclaration(val id: String, val sessionSchema: String, val definition: Map<String, Any?>, val sha256: String,
                               val retuneOutlierMs: Double, val mismatches: (M21Config) -> List<String> = { emptyList() }) {
    fun toMap(): Map<String, Any?> = mapOf("id" to id, "definition_sha256" to sha256, "definition" to definition,
        "rule" to "SHA-256 of the canonical JSON of definition (Json.write, indent 1: the form of sweep_plan.json); " +
            "criteria apply only to that exact definition")
}

class M21Session(
    private val cfg: M21Config,
    private val rxA: M21Receiver,
    private val rxB: M21Receiver,
    private val dir: SessionDir,
    private val meta: Map<String, Any?>,
    private val preflight: PreflightResult?,
    private val audio: AudioSink?,
    /** the device-side DSP throughput result; the session refuses to acquire unless it passed */
    private val dspPreflight: DspPreflight?,
    private val engines: DspEngines = DspEngines.NATIVE,
    /** the session clock: RX-A's own clock, so planned, requested and acknowledged times share one domain */
    private val clock: () -> Long = rxA::clockNs,
    private val clockDomain: String = rxA.clockDomain,
    private val now: () -> Instant = Instant::now,
    private val onProgress: (Map<String, Any?>) -> Unit = {},
    /** null: M2.1 (unchanged); otherwise the versioned protocol of this session (M2.2) */
    private val protocol: ProtocolDeclaration? = null,
) {
    private val schema = protocol?.sessionSchema ?: SCHEMA
    private val stopReason = AtomicReference<String?>(null)
    fun requestStop(reason: String) { stopReason.compareAndSet(null, reason) }

    private val exclusion = Attribution.exclusionBytes(cfg.bufLen, cfg.rate, cfg.sweep.settleMs)
    val sweepState = SweepState(exclusion)

    // shared acquisition pipeline (Pipeline.kt): fixed chunk pools, one recording drain per receiver
    private val dspPool = ChunkPool(cfg.poolChunks, cfg.chunkBytes)
    private val monPool = ChunkPool(cfg.poolChunks, cfg.chunkBytes)
    private val END = ChunkPool.END
    private val dspDroppedChunks get() = dspPool.droppedChunks; private val dspDroppedBytes get() = dspPool.droppedBytes
    private val monDroppedChunks get() = monPool.droppedChunks; private val monDroppedBytes get() = monPool.droppedBytes
    @Volatile private var anchorAcc = 0L; @Volatile private var anchorT = 0L    // RX-B position -> time anchor (its clock)

    private fun drain(role: String, d: M21Receiver, pool: ChunkPool, anchors: Boolean) = RecordingDrain(role, d,
        RecordingSink(dir, "rx_${role.removePrefix("RX-")}.iq.u8"), cfg.recordStartBytes, cfg.recordBytes, cfg.chunkBytes, listOf(pool),
        onStats = { st -> if (anchors) { anchorT = st["last_callback_ns"]; anchorAcc = st["bytes_accepted"] } }, onStop = ::requestStop)

    private val timings = ArrayList<SlotTiming>()
    private val clockViolations = AtomicLong()

    // ------------------------------------------------------------------ RX-A sweep (the only thread that retunes)
    private inner class Sweeper(val timeline: RecordingSink) : Thread("dbx-m21-sweep") {
        @Volatile var halt = false
        var failures = 0L; var consecutive = 0; var error: Throwable? = null
        override fun run() {
            try {
                val t0 = clock()
                var k = 1L
                while (!halt && stopReason.get() == null) {
                    val tNom = t0 + k * cfg.sweep.dwellMs * 1_000_000L
                    while (!halt && clock() < tNom) Thread.sleep(maxOf(1L, minOf(5L, (tNom - clock()) / 1_000_000)))
                    if (halt || stopReason.get() != null) break
                    val hz = cfg.sweep.frequencyOfSlot(k)
                    sweepState.beginRetune(rxA.stats()["bytes_accepted"])        // conservative mute start for the DSP
                    // one clock domain: the native request/ack must lie inside the session clock's bracket of the call
                    val (rec, tm) = Retune.execute(rxA, k, cfg.sweep.cycleOfSlot(k), hz, tNom, exclusion, clock)
                    val r = rec; val clockOk = tm.clockOk; val ok = rec.status == SlotStatus.OK
                    val tCall = tm.tCallNs; val tReturn = tm.tReturnNs
                    sweepState.add(rec)
                    synchronized(timings) { timings += tm }
                    writeLine(timeline, rec.toMap(cfg.sweep.sha256) + tm.toMap(rec) + mapOf("clock_domain" to clockDomain))
                    if (!clockOk) {
                        clockViolations.incrementAndGet()
                        requestStop("clock_domain_mismatch: slot $k request ${r.tRequestNs} / ack ${r.tAckNs} outside the session " +
                            "clock bracket [$tCall, $tReturn] ($clockDomain)")
                    }
                    if (ok) consecutive = 0 else { failures++; consecutive++ }
                    if (consecutive >= cfg.maxConsecutiveRetuneFailures) requestStop("RX-A retune failed $consecutive times in a row")
                    k++
                }
            } catch (t: Throwable) { error = t; requestStop("sweep error: $t") }
        }
    }

    private fun writeLine(s: RecordingSink, m: Map<String, Any?>) = SessionFiles.writeLine(s, m)

    // RX-A FM audio and the RX-B monitor: the shared consumer threads (Pipeline.kt)
    private fun audioThread(fm: FmEngine) = AudioThread(dspPool, sweepState, fm, audio, "dbx-m21-fm")
    private fun monitorThread(mon: MonitorEngine, obsSink: RecordingSink) = MonitorThread(monPool, mon,
        { pos: Long -> anchorT - (anchorAcc - pos) * 1_000_000_000L / (2L * cfg.rate) }, { o -> writeLine(obsSink, o.toMap()) },
        { m -> requestStop("RX-B monitor: $m") }, "dbx-m21-monitor")

    fun run(): Map<String, Any?> {
        val started = now()
        val reasons = ArrayList<String>(); val degradations = ArrayList<String>()
        var aborted = false
        writeJson("session_open.json", mapOf("schema" to schema, "status" to "IN_PROGRESS", "started" to started.toString(),
            "note" to "a session folder without seal.json is incomplete", "config" to cfg.toMap()) +
            (protocol?.let { mapOf("protocol" to it.toMap()) } ?: emptyMap()) + meta)
        writeJson(PLAN_FILE, cfg.sweep.toMap() + mapOf("sha256_of_canonical_plan" to cfg.sweep.sha256))
        // Mode 2 (sweep + fixed monitor): the operating mode and RX-B's operator-selected frequency, fixed before acquisition
        writeJson(SESSION_PLAN_FILE, sessionPlan(cfg))
        val timeline = RecordingSink(dir, TIMELINE_FILE)
        val observations = RecordingSink(dir, OBS_FILE)
        val readback = LinkedHashMap<String, Any?>()
        val drains = LinkedHashMap<String, RecordingDrain>()
        val startedRx = HashMap<String, Boolean>()
        var monEngine: MonitorEngine? = null; var fmEngine: FmEngine? = null
        var sweeper: Sweeper? = null; var fm: AudioThread? = null; var monitor: MonitorThread? = null
        var initial: Pair<SlotRecord, SlotTiming>? = null
        try {
            // refusals before any receiver is configured or streams: clock domain, then DSP throughput
            protocol?.mismatches?.invoke(cfg)?.takeIf { it.isNotEmpty() }?.let { throw Refused("configuration is not protocol ${protocol.id}: $it") }
            TunerRange.check(cfg.rxbCenterHz)?.let { throw Refused("RX-B fixed frequency: $it") }
            val domains = mapOf("session" to clockDomain, "RX-A" to rxA.clockDomain, "RX-B" to rxB.clockDomain)
            if (domains.values.toSet().size != 1) throw Refused("clock_domain_mismatch $domains")
            val dp = dspPreflight
            if (dp == null || !dp.passed) throw Refused("DSP throughput preflight ${dp?.reason ?: "not run"}")
            monEngine = engines.monitor(cfg.rate, cfg.monitorWindowSamples, cfg.fftSize)
            fmEngine = engines.fm(cfg.rate, cfg.deemphasisUs)
            sweeper = Sweeper(timeline); fm = audioThread(fmEngine); monitor = monitorThread(monEngine, observations)
            val tCall = clock()
            readback["RX-A"] = rxA.configure(cfg.rate, cfg.sweep.channels.first(), cfg.gainTenthDbA).toMap()
            val tReturn = clock()
            readback["RX-B"] = rxB.configure(cfg.rate, cfg.rxbCenterHz, cfg.gainTenthDbB).toMap()
            val first = cfg.sweep.channels.first()
            // the initial tune: part of configuration, bracketed by the session clock, never scored as a retune
            val rec0 = SlotRecord(0, 0, first, first, 0, ((readback["RX-A"] as Map<*, *>)["center_hz"] as Long), tCall, tCall, tReturn,
                0, 0, 0, 0, exclusion, SlotStatus.INITIAL)
            initial = rec0 to SlotTiming(tCall, tReturn, CtrlSummary.NONE, true)
            sweepState.add(rec0)
            writeLine(timeline, rec0.toMap(cfg.sweep.sha256) + mapOf("t_call_ns" to tCall, "t_return_ns" to tReturn,
                "clock_domain" to clockDomain, "note" to "initial tune during configuration; not a scored retune"))
            fm.start(); monitor.start()
            drains["RX-A"] = drain("RX-A", rxA, dspPool, anchors = false)
            drains["RX-B"] = drain("RX-B", rxB, monPool, anchors = true)
            for ((role, d) in listOf("RX-A" to rxA, "RX-B" to rxB)) { d.start(cfg.bufNum, cfg.bufLen); startedRx[role] = true; drains.getValue(role).start() }
            sweeper.start()
            val t0 = clock()
            while (stopReason.get() == null && clock() - t0 < cfg.streamMs * 1_000_000) {
                Thread.sleep(20)
                onProgress(progress(sweeper, fm, monitor, (clock() - t0) / 1_000_000L))
            }
        } catch (t: Throwable) { aborted = true; reasons += if (t is Refused) "refused before acquisition: ${t.message}" else "aborted: $t" }
        stopReason.get()?.let { reasons += "stopped early: $it" }

        // ordered stop: no more retunes, then both streams, then the consumers, then files
        sweeper?.let { it.halt = true; if (it.isAlive) it.join(cfg.sweep.dwellMs * 3L + 2_000) }
        val stopped = mapOf("RX-A" to (if (startedRx["RX-A"] == true) rxA.stop(cfg.stopTimeoutMs) else true),
                            "RX-B" to (if (startedRx["RX-B"] == true) rxB.stop(cfg.stopTimeoutMs) else true))
        for ((role, dr) in drains) {
            dr.stopAfterDriverStopped = true
            if (!stopped.getValue(role)) dr.abandon = true
            dr.join(cfg.stopTimeoutMs.toLong() + 2_000)
            if (dr.isAlive) { dr.abandon = true; dr.join(1_000) }
            if (dr.isAlive) reasons += "$role drain thread did not finish (its recording is left unsealed)"
        }
        val consumersJoined = stopConsumers(listOf(dspPool to fm, monPool to monitor), reasons)
        val finished = now()

        val files = LinkedHashMap<String, Any?>()
        preflight?.let { files[PreflightResult.FILE] = mapOf("sha256" to it.sha256, "bytes" to it.bytes) }
        fun seal(s: RecordingSink, name: String): Map<String, Any?> {
            val sha = s.close(); val (n, back) = s.verify()
            files[name] = mapOf("sha256" to sha, "bytes" to s.bytes)
            if (n != s.bytes || back != sha) reasons += "$name re-read does not match"
            return mapOf("bytes" to s.bytes, "sha256" to sha, "reread_ok" to (n == s.bytes && back == sha))
        }
        val tl = runCatching { seal(timeline, TIMELINE_FILE) }.getOrElse { reasons += "$TIMELINE_FILE: $it"; null }
        runCatching { seal(observations, OBS_FILE) }.getOrElse { reasons += "$OBS_FILE: $it"; null }
        val receivers = LinkedHashMap<String, Any?>()
        for ((role, d) in listOf("RX-A" to rxA, "RX-B" to rxB))
            receivers[role] = SessionFiles.receiverSection(role, d, drains[role], startedRx[role] == true, stopped.getValue(role), cfg.rate,
                cfg.recordStartBytes, cfg.recordBytes, cfg.stopTimeoutMs, (meta["identities"] as? Map<*, *>)?.get(role), readback[role],
                reasons, ::seal)
        sweeper?.error?.let { reasons += "sweep error: $it" }
        monitor?.error?.let { reasons += "RX-B monitor error: $it" }
        fm?.error?.let { degradations += "FM audio processing failed: $it" }

        val slots = sweepState.all().filter { it.status != SlotStatus.INITIAL }       // the initial tune is never scored
        val tms = synchronized(timings) { timings.toList() }
        val failed = slots.count { it.status == SlotStatus.RETUNE_FAILED }
        if (failed > 0) degradations += "$failed retune(s) failed (their samples are attributed to no frequency)"
        fun pct(l: List<Double>, p: Double) = if (l.isEmpty()) null else l[minOf(l.size - 1, (p * (l.size - 1)).toInt())]
        val retuneMs = slots.map { (it.tAckNs - it.tRequestNs) / 1e6 }.sorted()
        // lateness is only meaningful within one clock: withheld (null) when any slot violated the clock bracket
        val clockConsistent = clockViolations.get() == 0L && tms.all { it.clockOk }
        val lateMs = if (clockConsistent) slots.map { (it.tRequestNs - it.tNominalNs) / 1e6 }.sorted() else emptyList()
        val accA = ((receivers["RX-A"] as Map<*, *>)["stats"] as Map<*, *>)["bytes_accepted"] as Long
        val validBytes = Attribution.segments(sweepState.all(), accA).filter { it.valid }.sumOf { it.to - it.from }
        val paired = minOf(slots.size, tms.size)                                     // timings[i] belongs to slots[i]
        val ctrlSum = (0 until paired).map { tms[it].ctrl.sumNs / 1e6 }.sorted()
        val overhead = (0 until paired).map { (slots[it].tAckNs - slots[it].tRequestNs - tms[it].ctrl.sumNs) / 1e6 }.sorted()
        val counts = tms.map { it.ctrl.count }.sorted()
        val hist = (0..CtrlSummary.EDGES_MS.size).map { b -> tms.sumOf { it.ctrl.hist[b] } }
        val sweep = mapOf("plan_sha256" to cfg.sweep.sha256, "dwell_ms" to cfg.sweep.dwellMs, "slots_requested" to slots.size,
            "slots_ok" to slots.size - failed, "slots_failed" to failed, "cycles_started" to (slots.maxOfOrNull { it.cycle } ?: 0) + 1,
            "retune_ms_p50" to pct(retuneMs, 0.5), "retune_ms_p95" to pct(retuneMs, 0.95), "retune_ms_p99" to pct(retuneMs, 0.99),
            "retune_ms_max" to retuneMs.lastOrNull(),
            "request_lateness_ms_p50" to pct(lateMs, 0.5), "request_lateness_ms_p99" to pct(lateMs, 0.99), "request_lateness_ms_max" to lateMs.lastOrNull(),
            "percentiles_exclude" to "the INITIAL tune (configuration)", "percentile_rule" to "sorted[min(n-1, floor(p*(n-1)))]",
            "exclusion_bytes_after_ack" to exclusion, "valid_attributed_bytes" to validBytes,
            "attribution" to "by position in RX-A's accepted byte stream; uncertainty about one USB transfer (16 ms); not sample-accurate",
            "retune_instrumentation" to mapOf("slots" to tms.size, "ctrl_transfers_min" to counts.firstOrNull(), "ctrl_transfers_max" to counts.lastOrNull(),
                "ctrl_transfers_total" to counts.sum(), "ctrl_errors" to tms.sumOf { it.ctrl.errors },
                "ctrl_sum_ms_p50" to pct(ctrlSum, 0.5), "ctrl_sum_ms_p99" to pct(ctrlSum, 0.99),
                "ctrl_single_max_ms" to (tms.maxOfOrNull { it.ctrl.maxNs } ?: 0L) / 1e6,
                "host_overhead_ms_p50" to pct(overhead, 0.5), "host_overhead_ms_p99" to pct(overhead, 0.99), "host_overhead_ms_max" to overhead.lastOrNull(),
                "ctrl_histogram" to hist, "ctrl_histogram_edges_ms" to CtrlSummary.EDGES_MS,
                "pll" to PllObservation.summary((0 until paired).map { Triple(slots[it].slot, slots[it].plannedHz, tms[it].ctrl.pll) }),
                "tuner_state" to TunerStateObservation.summary((0 until paired).map { Triple(slots[it].slot, slots[it].plannedHz, tms[it].ctrl.tuner) }),
                "method" to "every libusb_control_transfer made inside rtlsdr_set_center_freq, timed on the stream clock (rtlsdr_sysdev.c); " +
                    "host overhead = retune duration - sum of control-transfer durations (driver code, locking, JNI excluded)"))
        // versioned protocols (M2.2): the full retune distribution, and every retune above the outlier limit, reported
        val protocolSweep = protocol?.let { p ->
            val edges = listOf(25.0, 30.0, 35.0, 40.0, 45.0, 50.0, 60.0, 80.0, 100.0)
            val outliers = slots.filter { (it.tAckNs - it.tRequestNs) / 1e6 > p.retuneOutlierMs }
            if (outliers.isNotEmpty()) degradations += "WARNING ${outliers.size} retune(s) exceeded ${p.retuneOutlierMs} ms " +
                "(slots ${outliers.take(20).map { it.slot }}${if (outliers.size > 20) " ..." else ""})"
            mapOf("retune_ms_histogram_edges" to edges,
                  "retune_ms_histogram" to (0..edges.size).map { b -> retuneMs.count { v -> (b == 0 || v > edges[b - 1]) && (b == edges.size || v <= edges[b]) } },
                  "retune_outliers" to mapOf("limit_ms" to p.retuneOutlierMs, "count" to outliers.size,
                      "slots" to outliers.take(100).map { mapOf("slot" to it.slot, "retune_ms" to (it.tAckNs - it.tRequestNs) / 1e6) }))
        } ?: emptyMap()
        val dspDrops = dspDroppedChunks.get(); val monDrops = monDroppedChunks.get()
        if (dspDrops > 0) degradations += "FM audio input dropped $dspDrops chunk(s) (raw IQ unaffected)"
        if (monDrops > 0) degradations += "RX-B monitor input dropped $monDrops chunk(s) (monitoring loss; raw IQ unaffected)"
        if ((fm?.droppedAudio ?: 0) > 0) degradations += "${fm!!.droppedAudio} audio samples dropped at the audio output"
        val audioStats = mapOf("engine" to fmEngine?.name, "sample_rate" to fmEngine?.audioRate, "deemphasis_us" to cfg.deemphasisUs,
            "samples_produced" to (fm?.produced ?: 0L), "samples_written" to (fm?.written ?: 0L), "samples_dropped_at_output" to (fm?.droppedAudio ?: 0L),
            "muted_samples" to (fmEngine?.mutedOutputs ?: 0L), "demodulated_input_bytes" to (fm?.demodBytes ?: 0L),
            "muted_input_bytes" to (fm?.mutedBytes ?: 0L), "input_gaps" to (fm?.gapsSeen ?: 0L),
            "input_chunks_dropped" to dspDrops, "input_bytes_dropped" to dspDroppedBytes.get(),
            "output_underruns" to (audio?.underruns() ?: 0), "output_routing_changes" to (audio?.routingChanges() ?: 0),
            "derivative" to "audio is played only, not recorded: no audio file is part of the evidence")
        val monStats = mapOf("engine" to monEngine?.name, "observations" to (monEngine?.observations ?: 0L),
            "incomplete_windows" to (monEngine?.incompleteWindows ?: 0L),
            "input_chunks_dropped" to monDrops, "input_bytes_dropped" to monDroppedBytes.get(),
            "window_samples" to cfg.monitorWindowSamples, "fft_size" to cfg.fftSize, "file" to OBS_FILE,
            "observed_band_hz" to listOf(cfg.rxbCenterHz - cfg.rate / 2, cfg.rxbCenterHz + cfg.rate / 2),
            "scope" to "RX-B observes only its own instantaneous bandwidth around its fixed centre; it does not monitor the frequencies RX-A sweeps")
        if (consumersJoined) { runCatching { monEngine?.close() }; runCatching { fmEngine?.close() } }   // never free under a live thread
        val clockStats = mapOf("domain" to clockDomain, "rx_a_domain" to rxA.clockDomain, "rx_b_domain" to rxB.clockDomain,
            "source" to "native dbx_clock_boottime_ns() through JNI (NativeM21.nativeClockNs); the same clock stamps stream callbacks, " +
                "retune request/ack and control transfers",
            "used_for" to listOf("planned slot times", "retune call bracket", "retune request/ack", "stream statistics", "RX-B observation times"),
            "bracket_violations" to clockViolations.get(), "consistent" to clockConsistent,
            "initial_tune" to initial?.let { (r, t) -> mapOf("t_call_ns" to t.tCallNs, "t_return_ns" to t.tReturnNs, "readback_hz" to r.readbackHz) })
        val status = when { aborted -> M2Status.ABORTED; reasons.isEmpty() -> M2Status.COMPLETE; else -> M2Status.INCOMPLETE }
        val manifest = LinkedHashMap<String, Any?>().apply {
            put("schema", schema); put("run_id", meta["run_id"])
            put("kind", if (protocol == null) "android_m21_sweep_and_monitor" else "android_${protocol.id.lowercase().replace(".", "")}_sweep_and_monitor")
            protocol?.let { put("protocol", it.toMap()) }
            put("simulated", meta["simulated"] ?: false); put("started", started.toString()); put("finished", finished.toString())
            putAll(meta.filterKeys { it !in setOf("run_id", "simulated", "identities") })
            put("config", cfg.toMap()); put("preflight", preflight?.toMap()); put("clock", clockStats)
            put("dsp", mapOf("monitor_engine" to monEngine?.name, "fm_engine" to fmEngine?.name, "throughput_preflight" to dspPreflight?.toMap()))
            put("receivers", receivers)
            put("sweep", sweep + protocolSweep); put("sweep_files", mapOf("plan" to PLAN_FILE, "timeline" to tl?.let { TIMELINE_FILE }))
            put("audio", audioStats); put("monitor", monStats); put("files", files)
            put("status", status); put("incomplete_reasons", reasons); put("degradations", degradations); put("aborted", aborted)
            put("limits_of_evidence", LIMITS_OF_EVIDENCE + listOf(
                "Sweep attribution is by byte position with about one USB transfer of uncertainty; it is not sample-accurate.",
                "RX-B observes only its own bandwidth; its observation times are phone-clock estimates (±1 USB transfer).",
                "Audio is a played derivative of RX-A's IQ and is not recorded.",
                "Control-transfer timing covers the time inside libusb_control_transfer (submission, bus and completion together); " +
                    "it does not separate host scheduling inside libusb/usbfs from time on the bus."))
            put("seal", mapOf("file" to SEAL_FILE, "covers" to "every other file in this folder, including manifest.json; not itself"))
        }
        val sealSha = runCatching {
            writeJson(MANIFEST_FILE, manifest)
            writeSeal(manifest)
        }.getOrElse { reasons += "manifest/seal not written: $it"; null }
        return manifest + mapOf("seal_sha256" to sealSha)
    }

    private fun progress(sw: Sweeper, fm: AudioThread, mon: MonitorThread, elapsedMs: Long = 0L): Map<String, Any?> {
        val nowNs = clock()
        val stA = rxA.stats()
        val stB = rxB.stats()
        val latestA = sweepState.latestSlot()
        val retunePendingA = sweepState.pendingFrom != Long.MAX_VALUE
        val settlingA = latestA != null && latestA.attributedHz != null && stA["bytes_accepted"] < latestA.validFromAccepted
        val retuningA = retunePendingA || settlingA
        val obsAHz = if (!retuningA) latestA?.attributedHz else null
        val obsB = mon.last
        val obsBAgeMs = if (obsB != null) maxOf(0L, (nowNs - obsB.tEndNs) / 1_000_000L) else null
        val rxTelemetry = linkedMapOf<String, Map<String, Any?>>(
            "RX-A" to mapOf(
                "role" to "RX-A",
                "observed_hz" to obsAHz,
                "active_slot" to if (obsAHz != null) latestA?.slot else null,
                "retuning" to retuningA,
                "retune_pending" to retunePendingA,
                "settling" to settlingA,
                "monitor_active" to false,
                "obs_valid" to false,
                "obs_hz" to null,
                "obs_slot" to null,
                "obs_index" to null,
                "obs_t_end_ns" to null,
                "obs_age_ms" to null,
                "power_dbfs" to null,
                "noise_floor_dbfs_per_bin" to null,
                "clipped_fraction" to null,
                "ring_drops" to stA["drop_chunks"],
                "usb_lost" to stA["xfer_lost"],
                "monitor_drops" to 0L,
                "retune_failures" to sw.failures,
                "missed_slots" to 0L,
            ),
            "RX-B" to mapOf(
                "role" to "RX-B",
                "observed_hz" to cfg.rxbCenterHz,
                "active_slot" to null,
                "retuning" to false,
                "retune_pending" to false,
                "settling" to false,
                "monitor_active" to mon.isAlive,
                "obs_valid" to (obsB != null && obsB.complete && obsB.powerDbfs.isFinite()),
                "obs_hz" to if (obsB != null && obsB.complete) cfg.rxbCenterHz else null,
                "obs_slot" to null,
                "obs_index" to obsB?.index,
                "obs_t_end_ns" to obsB?.tEndNs,
                "obs_age_ms" to obsBAgeMs,
                "power_dbfs" to if (obsB != null && obsB.powerDbfs.isFinite()) obsB.powerDbfs else null,
                "noise_floor_dbfs_per_bin" to if (obsB != null && obsB.noiseFloorDbfsPerBin.isFinite()) obsB.noiseFloorDbfsPerBin else null,
                "clipped_fraction" to obsB?.clippedFraction,
                "ring_drops" to stB["drop_chunks"],
                "usb_lost" to stB["xfer_lost"],
                "monitor_drops" to monDroppedChunks.get(),
                "retune_failures" to 0L,
                "missed_slots" to 0L,
            ),
        )
        return mapOf(
            "mode" to "fixed", "rx_a_hz" to sweepState.currentHz, "rx_b_hz" to cfg.rxbCenterHz,
            "now_ns" to nowNs, "elapsed_ms" to elapsedMs, "planned_duration_ms" to cfg.streamMs,
            "swept_frequency" to true,
            "sweep_active" to (sw.isAlive && !sw.halt), "monitor_active" to mon.isAlive,
            "rx_a" to stA, "rx_b" to stB, "retune_failures" to sw.failures, "audio_dropped" to fm.droppedAudio,
            "audio_underruns" to (audio?.underruns() ?: 0), "dsp_drops" to dspDroppedChunks.get(), "monitor_drops" to monDroppedChunks.get(),
            "receivers" to rxTelemetry,
            "last_observation" to obsB?.let { mapOf("power_dbfs" to it.powerDbfs, "noise_floor" to it.noiseFloorDbfsPerBin) },
        )
    }

    private fun writeJson(name: String, m: Map<String, Any?>) = SessionFiles.writeJson(dir, name, m)

    private fun writeSeal(manifest: Map<String, Any?>): String = SessionFiles.writeSeal(dir, SessionFiles.STANDARD_FILES +
        listOf(PLAN_FILE, TIMELINE_FILE, OBS_FILE, "rx_A.iq.u8", "rx_B.iq.u8", MANIFEST_FILE), manifest["run_id"], now(), SEAL_FILE)

    /** a refusal before any receiver was configured (nothing was acquired) */
    class Refused(message: String) : Exception(message)

    companion object {
        const val SCHEMA = "deltabox.android.m21_session/1"
        const val PLAN_FILE = "sweep_plan.json"
        const val TIMELINE_FILE = "sweep_timeline.jsonl"
        const val OBS_FILE = "rxb_observations.jsonl"
        const val MANIFEST_FILE = "manifest.json"
        const val SEAL_FILE = "seal.json"
        const val SESSION_PLAN_FILE = "session_plan.json"

        /** Mode 2's immutable session plan (written before acquisition, sealed) */
        fun sessionPlan(cfg: M21Config): Map<String, Any?> {
            val m = linkedMapOf<String, Any?>("schema" to "deltabox.android.session_plan/1", "mode" to OperatingMode.SWEEP_PLUS_FIXED_MONITOR.name,
                "mode_label" to OperatingMode.SWEEP_PLUS_FIXED_MONITOR.label, "rx_a" to "sweeps the plan in sweep_plan.json",
                "rx_b" to "fixed, never retuned", "rx_b_fixed_hz" to cfg.rxbCenterHz, "sweep_plan_sha256" to cfg.sweep.sha256,
                "acceptance_protocol" to "M2.1 (verify_android_m2_session_v2.py); separate from the dual-sweep protocol")
            return m + mapOf("sha256_of_canonical_session_plan" to org.deltabox.android.record.hex(
                java.security.MessageDigest.getInstance("SHA-256").digest(Json.write(m).toByteArray())))
        }
    }
}

/** The two operating modes; the dual sweep is primary and the default. */
enum class OperatingMode(val label: String) {
    SYNCHRONISED_DUAL_SWEEP("Synchronised dual sweep (both receivers follow one plan)"),
    SWEEP_PLUS_FIXED_MONITOR("Sweep + fixed monitor (RX-A sweeps, RX-B on one operator-selected frequency)"),
}

/** The R820T's tuning range on the direct (quadrature) path of the RTL-SDR Blog V3: about 24 - 1766 MHz. */
object TunerRange {
    const val MIN_HZ = 24_000_000
    const val MAX_HZ = 1_766_000_000
    /** null when [hz] is tunable, else the reason */
    fun check(hz: Int): String? = if (hz in MIN_HZ..MAX_HZ) null else "$hz Hz outside the R820T range $MIN_HZ..$MAX_HZ Hz"
}
