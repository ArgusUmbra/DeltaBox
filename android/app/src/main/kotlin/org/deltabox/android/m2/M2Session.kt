package org.deltabox.android.m2

import org.deltabox.android.record.Json
import org.deltabox.android.record.PreflightResult
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.stream.LIMITS_OF_EVIDENCE
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.StreamState
import java.nio.ByteBuffer
import java.time.Instant
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/** M2 configuration: RX-A sweeps and demodulates, RX-B observes one fixed frequency.  Engineering test defaults. */
data class M2Config(
    val sweep: SweepPlan = SweepPlan(),
    val rate: Int = 1_024_000,
    val gainTenthDbA: Int = 37,
    val rxbCenterHz: Int = 99_000_000,
    val gainTenthDbB: Int = 37,
    val streamMs: Long = 60_000,
    val recordStartBytes: Long = 2L * 1_024_000 * 10,      // each receiver's seconds 10..30
    val recordBytes: Long = 2L * 1_024_000 * 20,
    val bufNum: Int = 32,
    val bufLen: Int = 32_768,
    val ringBytes: Long = 16L shl 20,
    val stopTimeoutMs: Int = 3_000,
    val maxConsecutiveRetuneFailures: Int = 3,
    val monitorWindowSamples: Int = 102_400,              // 100 ms at 1.024 MS/s
    val fftSize: Int = 1024,
    val deemphasisUs: Double = 75.0,
    val dspQueueChunks: Int = 64,
    val monitorQueueChunks: Int = 64,
) {
    val plannedRecordingBytes: Long get() = 2 * recordBytes
    fun toMap(): Map<String, Any?> = mapOf("sample_rate" to rate, "rx_a" to mapOf("role" to "sweep + FM audio",
        "start_hz" to sweep.channels.first(), "gain_tenth_db" to gainTenthDbA), "rx_b" to mapOf("role" to "fixed-frequency RF observation",
        "center_hz" to rxbCenterHz, "gain_tenth_db" to gainTenthDbB, "observed_band_hz" to listOf(rxbCenterHz - rate / 2, rxbCenterHz + rate / 2)),
        "agc" to false, "tuner_gain_mode" to "manual", "stream_ms" to streamMs, "record_start_bytes" to recordStartBytes,
        "record_bytes" to recordBytes, "usb_buf_num" to bufNum, "usb_buf_len" to bufLen, "ring_bytes" to ringBytes,
        "stop_timeout_ms" to stopTimeoutMs, "max_consecutive_retune_failures" to maxConsecutiveRetuneFailures,
        "monitor_window_samples" to monitorWindowSamples, "fft_size" to fftSize, "deemphasis_us" to deemphasisUs,
        "sweep_plan_sha256" to sweep.sha256, "sample_format" to "u8 interleaved I,Q (original driver bytes)")
}

/** Audio output, non-blocking: returns the number of samples accepted (the rest are dropped and counted by the caller). */
interface AudioSink {
    val sampleRate: Int
    fun write(buf: FloatArray, n: Int): Int
    fun underruns(): Int = 0
    fun routingChanges(): Int = 0
    fun close() {}
}

/**
 * Thread-safe sweep state shared by the sweep thread (writer) and the DSP/UI threads (readers).
 *
 * Phase 4F.3 (0.12.4-p4f3) concurrency and bounded-history guarantees:
 *  - [beginRetune], [add], and [classify] share one monitor lock so the applicable slot history,
 *    [pendingFrom] retune boundary, and [evictedUpToByte] expiration frontier are always captured
 *    atomically (eliminating torn reads between [slots] and [pendingFrom]).
 *  - When [maxHistory] is bounded (e.g., 256 slots in DualSweepSession = 51.2 s at 200 ms dwell,
 *    ~5x the 20.06 MiB / 10.27 s maximum 16 MiB ring + 4 MiB ChunkPool backlog), evicting an old
 *    slot advances [evictedUpToByte] to the new oldest retained slot's `acceptedAtRequest`.
 *    Any byte range `< evictedUpToByte` fails closed as `valid = false, hz = null, slot = -1`
 *    (counted in [expiredAudioSegments]) and NEVER fabricates valid attribution.
 */
class SweepState(private val exclusion: Long, val maxHistory: Int = Int.MAX_VALUE) {
    init { require(maxHistory >= 1) { "maxHistory must be >= 1" } }
    private val slots = ArrayDeque<SlotRecord>()
    private var evictedUpToByte: Long = Long.MIN_VALUE
    @Volatile var pendingFrom: Long = Long.MAX_VALUE; private set
    @Volatile var currentHz: Int? = null; private set
    val evictedSlotCount = AtomicLong()
    val expiredAudioSegments = AtomicLong()
    val expiredDisplayQueries = AtomicLong()

    @Synchronized fun beginRetune(pos: Long) { pendingFrom = pos }

    @Synchronized fun add(r: SlotRecord) {
        slots.addLast(r)
        while (slots.size > maxHistory) {
            slots.removeFirst()
            evictedSlotCount.incrementAndGet()
            val newOldest = slots.firstOrNull()
            if (newOldest != null && newOldest.acceptedAtRequest > evictedUpToByte) {
                evictedUpToByte = newOldest.acceptedAtRequest
            }
        }
        currentHz = r.attributedHz
        pendingFrom = Long.MAX_VALUE
    }

    @Synchronized fun all(): List<SlotRecord> = slots.toList()
    @Synchronized fun historySize(): Int = slots.size
    /** Read-only latest slot record for live UI attribution (never mutates sweep state). */
    @Synchronized fun latestSlot(): SlotRecord? = slots.lastOrNull()
    /** Atomic snapshot of (latestSlot, pendingFrom) for live telemetry / operator mark attribution. */
    @Synchronized fun latestSnapshot(): Pair<SlotRecord?, Long> = slots.lastOrNull() to pendingFrom

    /**
     * Segments of [from, to): from the atomically captured slot records, with everything `< evictedUpToByte`
     * failed closed as invalid/unknown and everything `>= pendingFrom` invalidated during a pending retune.
     */
    fun classify(from: Long, to: Long) = classify(from, to, expiredAudioSegments)

    fun classifyDisplay(from: Long, to: Long) = classify(from, to, expiredDisplayQueries)

    private fun classify(from: Long, to: Long, expired: AtomicLong): List<Segment> {
        if (to <= from) return emptyList()
        val pf: Long
        val evictedEnd: Long
        val relevant: List<SlotRecord>
        synchronized(this) {
            pf = pendingFrom
            evictedEnd = evictedUpToByte
            val effFrom = maxOf(from, evictedEnd)
            if (slots.isEmpty() || effFrom >= to) {
                relevant = emptyList()
            } else {
                // Collect only the tail slice overlapping [effFrom, to): scan backwards to the first slot
                // whose acceptedAtRequest <= effFrom (typically 1-3 records instead of copying all slots).
                var startIdx = slots.size - 1
                while (startIdx > 0 && slots[startIdx].acceptedAtRequest > effFrom) {
                    startIdx--
                }
                val slice = ArrayList<SlotRecord>(slots.size - startIdx)
                for (i in startIdx until slots.size) slice += slots[i]
                relevant = slice
            }
        }
        val out = ArrayList<Segment>()
        var cursor = from
        if (evictedEnd > Long.MIN_VALUE && cursor < evictedEnd) {
            val expTo = minOf(to, evictedEnd)
            out += Segment(cursor, expTo, null, false, -1L, historyExpired = true)
            expired.incrementAndGet()
            cursor = expTo
            if (cursor >= to) return out
        }
        val base = if (relevant.isEmpty()) listOf(Segment(cursor, to, null, false, -1L))
                   else Attribution.segments(relevant, to).filter { it.to > cursor }.map { it.copy(from = maxOf(it.from, cursor)) }
        for (s in base) {
            if (s.from >= pf) out += s.copy(valid = false, hz = null)
            else if (s.to > pf) { out += s.copy(to = pf); out += s.copy(from = pf, valid = false, hz = null) }
            else out += s
        }
        return out
    }
    fun exclusionBytes() = exclusion
}

enum class M2Status { COMPLETE, INCOMPLETE, ABORTED }

class M2Session(
    private val cfg: M2Config,
    private val rxA: ReceiverDriver,
    private val rxB: ReceiverDriver,
    private val dir: SessionDir,
    private val meta: Map<String, Any?>,
    private val preflight: PreflightResult?,
    private val audio: AudioSink?,
    private val nanoTime: () -> Long = System::nanoTime,
    private val now: () -> Instant = Instant::now,
    private val onProgress: (Map<String, Any?>) -> Unit = {},
) {
    private val stopReason = AtomicReference<String?>(null)
    fun requestStop(reason: String) { stopReason.compareAndSet(null, reason) }

    private val exclusion = Attribution.exclusionBytes(cfg.bufLen, cfg.rate, cfg.sweep.settleMs)
    val sweepState = SweepState(exclusion)
    private class Chunk(val pos: Long, val data: ByteArray)
    private val dspQ = ArrayBlockingQueue<Chunk>(cfg.dspQueueChunks)
    private val monQ = ArrayBlockingQueue<Chunk>(cfg.monitorQueueChunks)
    private val END = Chunk(-1, ByteArray(0))
    private val dspDroppedChunks = AtomicLong(); private val dspDroppedBytes = AtomicLong()
    private val monDroppedChunks = AtomicLong(); private val monDroppedBytes = AtomicLong()
    @Volatile private var anchorAcc = 0L; @Volatile private var anchorT = 0L    // RX-B position -> time anchor

    private inner class Drain(val role: String, val d: ReceiverDriver, val q: ArrayBlockingQueue<Chunk>, val dropC: AtomicLong,
                              val dropB: AtomicLong, val anchors: Boolean) : Thread("dbx-m2-drain-$role") {
        @Volatile var stopAfterDriverStopped = false
        @Volatile var abandon = false
        val sink = RecordingSink(dir, "rx_${role.removePrefix("RX-")}.iq.u8")
        var consumed = 0L
        var error: Throwable? = null
        private val buf: ByteBuffer = ByteBuffer.allocateDirect(1 shl 18)
        private val arr = ByteArray(1 shl 18)
        override fun run() {
            try {
                while (!abandon) {
                    buf.clear()
                    val n = d.read(buf, 20)
                    if (n > 0) {
                        buf.get(arr, 0, n)
                        val a = cfg.recordStartBytes; val b = a + cfg.recordBytes
                        val lo = maxOf(consumed, a); val hi = minOf(consumed + n, b)
                        if (hi > lo) sink.write(arr, (lo - consumed).toInt(), (hi - lo).toInt())
                        if (!q.offer(Chunk(consumed, arr.copyOf(n)))) { dropC.incrementAndGet(); dropB.addAndGet(n.toLong()) }
                        consumed += n
                    } else if (stopAfterDriverStopped) break
                    val st = d.stats()
                    if (anchors) { anchorT = st["last_callback_ns"]; anchorAcc = st["bytes_accepted"] }
                    if (st.state == StreamState.LOST || st.state == StreamState.FAILED) requestStop("$role stream ${st.state}")
                }
            } catch (t: Throwable) { error = t; requestStop("$role drain error: $t") }
        }
    }

    // ------------------------------------------------------------------ RX-A sweep (the only thread that retunes)
    private inner class Sweeper(val timeline: RecordingSink) : Thread("dbx-m2-sweep") {
        @Volatile var halt = false
        var failures = 0L; var consecutive = 0; var error: Throwable? = null
        override fun run() {
            try {
                val t0 = nanoTime()
                var k = 1L
                while (!halt && stopReason.get() == null) {
                    val tNom = t0 + k * cfg.sweep.dwellMs * 1_000_000L
                    while (!halt && nanoTime() < tNom) Thread.sleep(maxOf(1L, minOf(5L, (tNom - nanoTime()) / 1_000_000)))
                    if (halt || stopReason.get() != null) break
                    val hz = cfg.sweep.frequencyOfSlot(k)
                    sweepState.beginRetune(rxA.stats()["bytes_accepted"])        // conservative mute start for the DSP
                    val r = rxA.retune(hz)
                    val ok = r.ok && r.readbackHz == hz.toLong()
                    val rec = SlotRecord(k, cfg.sweep.cycleOfSlot(k), hz, hz, r.rc, r.readbackHz, tNom, r.tRequestNs, r.tAckNs,
                        r.acceptedAtRequest, r.acceptedAtAck, r.deliveredAtRequest, r.deliveredAtAck, r.acceptedAtAck + exclusion,
                        if (ok) SlotStatus.OK else SlotStatus.RETUNE_FAILED)
                    sweepState.add(rec)
                    writeLine(timeline, rec.toMap(cfg.sweep.sha256))
                    if (ok) consecutive = 0 else { failures++; consecutive++ }
                    if (consecutive >= cfg.maxConsecutiveRetuneFailures) requestStop("RX-A retune failed $consecutive times in a row")
                    k++
                }
            } catch (t: Throwable) { error = t; requestStop("sweep error: $t") }
        }
    }

    private fun writeLine(s: RecordingSink, m: Map<String, Any?>) {
        val b = (Json.write(m, indent = 0).replace("\n", "") + "\n").toByteArray()
        s.write(b, 0, b.size)
    }

    // ------------------------------------------------------------------ RX-A FM audio (may drop audio, never raw IQ)
    private inner class Audio : Thread("dbx-m2-fm") {
        val demod = FmDemod(inRate = cfg.rate, deemphasisUs = cfg.deemphasisUs)
        var produced = 0L; var written = 0L; var droppedAudio = 0L; var mutedBytes = 0L; var demodBytes = 0L
        var gapsSeen = 0L; var error: Throwable? = null
        override fun run() {
            val out = FloatArray(1 shl 16)
            var expected = -1L
            try {
                while (true) {
                    val c = dspQ.poll(200, TimeUnit.MILLISECONDS) ?: continue
                    if (c === END) break
                    if (expected >= 0 && c.pos != expected) { gapsSeen++; demod.reset() }          // a dropped DSP chunk
                    expected = c.pos + c.data.size
                    for (s in sweepState.classify(c.pos, c.pos + c.data.size)) {
                        val off = (s.from - c.pos).toInt(); val len = ((s.to - s.from).toInt()) and 1.inv()
                        if (len <= 0) continue
                        val n = if (s.valid) { demodBytes += len; demod.process(c.data, off, len, out, 0) }
                                else { mutedBytes += len; demod.silence(len.toLong(), out, 0, out.size) }
                        produced += n
                        val sink = audio
                        if (sink != null && n > 0) { val w = sink.write(out, n); written += w; droppedAudio += n - w }
                    }
                }
            } catch (t: Throwable) { error = t }
        }
    }

    // ------------------------------------------------------------------ RX-B observation
    private inner class Monitor(val obsSink: RecordingSink) : Thread("dbx-m2-monitor") {
        val mon = PowerMonitor(cfg.rate, cfg.monitorWindowSamples, cfg.fftSize)
        var error: Throwable? = null
        var last: Observation? = null
        override fun run() {
            val timeOf = { pos: Long -> anchorT - (anchorAcc - pos) * 1_000_000_000L / (2L * cfg.rate) }
            try {
                while (true) {
                    val c = monQ.poll(200, TimeUnit.MILLISECONDS) ?: continue
                    if (c === END) break
                    mon.feed(c.data, 0, c.data.size, c.pos, timeOf) { o -> last = o; writeLine(obsSink, o.toMap()) }
                }
            } catch (t: Throwable) { error = t; requestStop("RX-B monitor error: $t") }
        }
    }

    fun run(): Map<String, Any?> {
        val started = now()
        val reasons = ArrayList<String>(); val degradations = ArrayList<String>()
        var aborted = false
        writeJson("session_open.json", mapOf("schema" to SCHEMA, "status" to "IN_PROGRESS", "started" to started.toString(),
            "note" to "a session folder without seal.json is incomplete", "config" to cfg.toMap()) + meta)
        writeJson(PLAN_FILE, cfg.sweep.toMap() + mapOf("sha256_of_canonical_plan" to cfg.sweep.sha256))
        val timeline = RecordingSink(dir, TIMELINE_FILE)
        val observations = RecordingSink(dir, OBS_FILE)
        val readback = LinkedHashMap<String, Any?>()
        val drains = LinkedHashMap<String, Drain>()
        val startedRx = HashMap<String, Boolean>()
        val sweeper = Sweeper(timeline); val fm = Audio(); val monitor = Monitor(observations)
        try {
            readback["RX-A"] = rxA.configure(cfg.rate, cfg.sweep.channels.first(), cfg.gainTenthDbA).toMap()
            readback["RX-B"] = rxB.configure(cfg.rate, cfg.rxbCenterHz, cfg.gainTenthDbB).toMap()
            sweepState.add(SlotRecord(0, 0, cfg.sweep.channels.first(), cfg.sweep.channels.first(), 0,
                ((readback["RX-A"] as Map<*, *>)["center_hz"] as Long), nanoTime(), nanoTime(), nanoTime(), 0, 0, 0, 0, exclusion,
                SlotStatus.INITIAL).also { writeLine(timeline, it.toMap(cfg.sweep.sha256)) })
            fm.start(); monitor.start()
            drains["RX-A"] = Drain("RX-A", rxA, dspQ, dspDroppedChunks, dspDroppedBytes, anchors = false)
            drains["RX-B"] = Drain("RX-B", rxB, monQ, monDroppedChunks, monDroppedBytes, anchors = true)
            for ((role, d) in listOf("RX-A" to rxA, "RX-B" to rxB)) { d.start(cfg.bufNum, cfg.bufLen); startedRx[role] = true; drains.getValue(role).start() }
            sweeper.start()
            val t0 = nanoTime()
            while (stopReason.get() == null && nanoTime() - t0 < cfg.streamMs * 1_000_000) {
                Thread.sleep(20)
                onProgress(progress(sweeper, fm, monitor))
            }
        } catch (t: Throwable) { aborted = true; reasons += "aborted: $t" }
        stopReason.get()?.let { reasons += "stopped early: $it" }

        // ordered stop: no more retunes, then both streams, then the consumers, then files
        sweeper.halt = true; if (sweeper.isAlive) sweeper.join(cfg.sweep.dwellMs * 3L + 2_000)
        val stopped = mapOf("RX-A" to (if (startedRx["RX-A"] == true) rxA.stop(cfg.stopTimeoutMs) else true),
                            "RX-B" to (if (startedRx["RX-B"] == true) rxB.stop(cfg.stopTimeoutMs) else true))
        for ((role, dr) in drains) {
            dr.stopAfterDriverStopped = true
            if (!stopped.getValue(role)) dr.abandon = true
            dr.join(cfg.stopTimeoutMs.toLong() + 2_000)
            if (dr.isAlive) { dr.abandon = true; dr.join(1_000) }
            if (dr.isAlive) reasons += "$role drain thread did not finish (its recording is left unsealed)"
        }
        for ((q, th) in listOf(dspQ to fm, monQ to monitor)) {
            if (th.isAlive) { while (!q.offer(END, 200, TimeUnit.MILLISECONDS) && th.isAlive) q.poll(); th.join(5_000) }
        }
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
        val ob = runCatching { seal(observations, OBS_FILE) }.getOrElse { reasons += "$OBS_FILE: $it"; null }
        val receivers = LinkedHashMap<String, Any?>()
        for ((role, d) in listOf("RX-A" to rxA, "RX-B" to rxB)) {
            val s = d.stats(); val ev = d.dropEvents(); val dr = drains[role]
            val rec = dr?.takeIf { !it.isAlive }?.let { drain ->
                val r = runCatching { seal(drain.sink, drain.sink.file) }.getOrElse { reasons += "${drain.sink.file}: $it"; null }
                val gaps = ev.filter { it.atAccepted in cfg.recordStartBytes..(cfg.recordStartBytes + cfg.recordBytes) }
                if (drain.sink.bytes != cfg.recordBytes) reasons += "$role recording has ${drain.sink.bytes} of ${cfg.recordBytes} bytes"
                if (gaps.isNotEmpty()) reasons += "$role recording window contains ${gaps.size} ring drop(s)"
                drain.error?.let { reasons += "$role drain error: $it" }
                mapOf("file" to drain.sink.file, "window_start_byte" to cfg.recordStartBytes, "window_bytes_planned" to cfg.recordBytes,
                      "bytes" to drain.sink.bytes, "sha256" to r?.get("sha256"), "verified" to (r?.get("reread_ok") == true),
                      "complete" to (drain.sink.bytes == cfg.recordBytes), "drops_in_window" to gaps.size, "bytes_consumed_total" to drain.consumed)
            }
            val closedOk = if (stopped.getValue(role)) d.close() else false
            if (!stopped.getValue(role)) reasons += "$role stream thread did not stop within ${cfg.stopTimeoutMs} ms (device left open)"
            if (s.state != StreamState.STOPPED && startedRx[role] == true) reasons += "$role ended ${s.state}"
            if (s["drop_chunks"] > 0) reasons += "$role ring dropped ${s["drop_chunks"]} chunk(s), ${s["drop_bytes"]} B"
            if (s["xfer_lost"] > 0) reasons += "$role lost ${s["xfer_lost"]} USB transfer(s) (error status)"
            if (s["submit_failures"] > 0) reasons += "$role ${s["submit_failures"]} failed USB transfer submission(s)"
            val spanNs = s["last_callback_ns"] - s["first_callback_ns"]
            val expected = if (spanNs > 0 && s["callbacks"] > 1) 2.0 * cfg.rate * spanNs / 1e9 else 0.0
            val after = s["bytes_delivered"] - minOf(s["bytes_delivered"], s["buf_len"])
            receivers[role] = mapOf("identity" to (meta["identities"] as? Map<*, *>)?.get(role), "readback" to readback[role],
                "stats" to s.toMap(), "drop_events" to ev.map { mapOf("at_accepted" to it.atAccepted, "bytes" to it.bytes) },
                "derived" to mapOf("callback_span_s_phone_clock" to spanNs / 1e9, "expected_bytes_over_span" to expected,
                    "delivered_bytes_over_span" to after, "delivered_over_expected" to (if (expected > 0) after / expected else null)),
                "recording" to rec, "stopped" to stopped.getValue(role), "closed" to closedOk)
        }
        sweeper.error?.let { reasons += "sweep error: $it" }
        monitor.error?.let { reasons += "RX-B monitor error: $it" }
        fm.error?.let { degradations += "FM audio processing failed: $it" }

        val slots = sweepState.all().filter { it.status != SlotStatus.INITIAL }
        val failed = slots.count { it.status == SlotStatus.RETUNE_FAILED }
        if (failed > 0) degradations += "$failed retune(s) failed (their samples are attributed to no frequency)"
        val retuneMs = slots.map { (it.tAckNs - it.tRequestNs) / 1e6 }.sorted()
        val lateMs = slots.map { (it.tRequestNs - it.tNominalNs) / 1e6 }.sorted()
        fun pct(l: List<Double>, p: Double) = if (l.isEmpty()) null else l[minOf(l.size - 1, (p * (l.size - 1)).toInt())]
        val validBytes = Attribution.segments(sweepState.all(), (receivers["RX-A"] as Map<*, *>).let { cfgAcc(it) })
            .filter { it.valid }.sumOf { it.to - it.from }
        val sweep = mapOf("plan_sha256" to cfg.sweep.sha256, "slots_requested" to slots.size, "slots_ok" to slots.size - failed,
            "slots_failed" to failed, "cycles_started" to (slots.maxOfOrNull { it.cycle } ?: 0) + 1,
            "retune_ms_p50" to pct(retuneMs, 0.5), "retune_ms_p99" to pct(retuneMs, 0.99), "retune_ms_max" to retuneMs.lastOrNull(),
            "request_lateness_ms_p50" to pct(lateMs, 0.5), "request_lateness_ms_p99" to pct(lateMs, 0.99), "request_lateness_ms_max" to lateMs.lastOrNull(),
            "exclusion_bytes_after_ack" to exclusion, "valid_attributed_bytes" to validBytes,
            "attribution" to "by position in RX-A's accepted byte stream; uncertainty about one USB transfer (16 ms); not sample-accurate")
        val dspDrops = dspDroppedChunks.get(); val monDrops = monDroppedChunks.get()
        if (dspDrops > 0) degradations += "FM audio input dropped $dspDrops chunk(s) (raw IQ unaffected)"
        if (monDrops > 0) degradations += "RX-B monitor input dropped $monDrops chunk(s) (monitoring loss; raw IQ unaffected)"
        if (fm.droppedAudio > 0) degradations += "${fm.droppedAudio} audio samples dropped at the audio output"
        val audioStats = mapOf("sample_rate" to fm.demod.audioRate, "deemphasis_us" to cfg.deemphasisUs, "samples_produced" to fm.produced,
            "samples_written" to fm.written, "samples_dropped_at_output" to fm.droppedAudio, "muted_samples" to fm.demod.mutedOutputs,
            "demodulated_input_bytes" to fm.demodBytes, "muted_input_bytes" to fm.mutedBytes, "input_gaps" to fm.gapsSeen,
            "input_chunks_dropped" to dspDrops, "input_bytes_dropped" to dspDroppedBytes.get(),
            "output_underruns" to (audio?.underruns() ?: 0), "output_routing_changes" to (audio?.routingChanges() ?: 0),
            "derivative" to "audio is played only, not recorded: no audio file is part of the evidence")
        val monStats = mapOf("observations" to monitor.mon.observations, "incomplete_windows" to monitor.mon.incompleteWindows,
            "input_chunks_dropped" to monDrops, "input_bytes_dropped" to monDroppedBytes.get(),
            "window_samples" to cfg.monitorWindowSamples, "fft_size" to cfg.fftSize, "file" to OBS_FILE,
            "observed_band_hz" to listOf(cfg.rxbCenterHz - cfg.rate / 2, cfg.rxbCenterHz + cfg.rate / 2),
            "scope" to "RX-B observes only its own instantaneous bandwidth around its fixed centre; it does not monitor the frequencies RX-A sweeps")
        val status = when { aborted -> M2Status.ABORTED; reasons.isEmpty() -> M2Status.COMPLETE; else -> M2Status.INCOMPLETE }
        val manifest = LinkedHashMap<String, Any?>().apply {
            put("schema", SCHEMA); put("run_id", meta["run_id"]); put("kind", "android_m2_sweep_and_monitor")
            put("simulated", meta["simulated"] ?: false); put("started", started.toString()); put("finished", finished.toString())
            putAll(meta.filterKeys { it !in setOf("run_id", "simulated", "identities") })
            put("config", cfg.toMap()); put("preflight", preflight?.toMap()); put("receivers", receivers)
            put("sweep", sweep); put("sweep_files", mapOf("plan" to PLAN_FILE, "timeline" to tl?.let { TIMELINE_FILE }))
            put("audio", audioStats); put("monitor", monStats); put("files", files)
            put("status", status); put("incomplete_reasons", reasons); put("degradations", degradations); put("aborted", aborted)
            put("limits_of_evidence", LIMITS_OF_EVIDENCE + listOf(
                "Sweep attribution is by byte position with about one USB transfer of uncertainty; it is not sample-accurate.",
                "RX-B observes only its own bandwidth; its observation times are phone-clock estimates (±1 USB transfer).",
                "Audio is a played derivative of RX-A's IQ and is not recorded."))
            put("seal", mapOf("file" to SEAL_FILE, "covers" to "every other file in this folder, including manifest.json; not itself"))
        }
        val sealSha = runCatching {
            writeJson(MANIFEST_FILE, manifest)
            writeSeal(manifest)
        }.getOrElse { reasons += "manifest/seal not written: $it"; null }
        return manifest + mapOf("seal_sha256" to sealSha)
    }

    private fun cfgAcc(m: Map<*, *>): Long = ((m["stats"] as Map<*, *>)["bytes_accepted"] as Long)

    private fun progress(sw: Sweeper, fm: Audio, mon: Monitor): Map<String, Any?> = mapOf(
        "rx_a_hz" to sweepState.currentHz, "sweep_active" to (sw.isAlive && !sw.halt), "monitor_active" to mon.isAlive,
        "rx_a" to rxA.stats(), "rx_b" to rxB.stats(), "retune_failures" to sw.failures, "audio_dropped" to fm.droppedAudio,
        "audio_underruns" to (audio?.underruns() ?: 0), "dsp_drops" to dspDroppedChunks.get(), "monitor_drops" to monDroppedChunks.get(),
        "last_observation" to mon.last?.let { mapOf("power_dbfs" to it.powerDbfs, "noise_floor" to it.noiseFloorDbfsPerBin) })

    private fun writeJson(name: String, m: Map<String, Any?>) {
        dir.create(name).also { it.stream.write(Json.write(m).toByteArray()); it.sync(); it.stream.close() }
    }

    /** the seal: SHA-256 and size of every other file, re-read from storage; returns the seal file's own SHA-256 */
    private fun writeSeal(manifest: Map<String, Any?>): String {
        val names = listOf("session_open.json", "storage_check.json", PreflightResult.FILE, PLAN_FILE, TIMELINE_FILE, OBS_FILE,
                           "rx_A.iq.u8", "rx_B.iq.u8", MANIFEST_FILE).filter { dir.exists(it) }
        val covered = names.associateWith { n -> RecordingSink.rehash(dir, n).let { (b, h) -> mapOf("bytes" to b, "sha256" to h) } }
        val seal = mapOf("schema" to "deltabox.android.session_seal/1", "run_id" to manifest["run_id"], "sealed" to now().toString(),
            "covers" to covered, "excludes" to listOf(SEAL_FILE), "rule" to "every file of the session except this seal; recompute to verify")
        writeJson(SEAL_FILE, seal)
        return RecordingSink.rehash(dir, SEAL_FILE).second
    }

    companion object {
        const val SCHEMA = "deltabox.android.m2_session/1"
        const val PLAN_FILE = "sweep_plan.json"
        const val TIMELINE_FILE = "sweep_timeline.jsonl"
        const val OBS_FILE = "rxb_observations.jsonl"
        const val MANIFEST_FILE = "manifest.json"
        const val SEAL_FILE = "seal.json"
    }
}
