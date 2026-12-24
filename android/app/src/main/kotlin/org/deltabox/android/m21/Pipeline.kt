package org.deltabox.android.m21

import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.record.Json
import org.deltabox.android.record.PreflightResult
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.StreamState
import org.deltabox.android.stream.StreamStats
import java.nio.ByteBuffer
import java.time.Instant
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.atomic.AtomicLong

/**
 * Session building blocks shared by M2.1 (sweep + fixed monitor) and M3 (synchronised dual sweep): one acquisition,
 * evidence and retune path for every mode.
 */

/** a pooled chunk: [data] is allocated once; [pos]/[len] describe the current content */
class Chunk(val data: ByteArray) { var pos = 0L; var len = 0 }

/** A fixed pool of chunks feeding one consumer thread.  Offering never blocks: no free chunk = counted loss. */
class ChunkPool(n: Int, size: Int) {
    val free = ArrayBlockingQueue<Chunk>(n).apply { repeat(n) { add(Chunk(ByteArray(size))) } }
    val queue = ArrayBlockingQueue<Chunk>(n + 1)                     // + the END marker
    val droppedChunks = AtomicLong(); val droppedBytes = AtomicLong()

    fun offer(src: ByteArray, n: Int, pos: Long) {
        val c = free.poll()
        if (c == null) { droppedChunks.incrementAndGet(); droppedBytes.addAndGet(n.toLong()); return }
        System.arraycopy(src, 0, c.data, 0, n); c.pos = pos; c.len = n; queue.add(c)
    }

    companion object { val END = Chunk(ByteArray(0)) }
}

/**
 * One receiver's drain: reads the native ring, writes the planned raw-IQ window FIRST, then offers the bytes to each
 * consumer pool (a consumer that falls behind loses only its own copy, counted).  [onStats] sees every statistics
 * snapshot (time anchors); a lost or failed stream calls [onStop].
 */
class RecordingDrain(val role: String, private val d: ReceiverDriver, val sink: RecordingSink, private val recordStart: Long,
                     private val recordBytes: Long, chunkBytes: Int, private val pools: List<ChunkPool>,
                     private val onStats: (StreamStats) -> Unit, private val onStop: (String) -> Unit) : Thread("dbx-drain-$role") {
    @Volatile var stopAfterDriverStopped = false
    @Volatile var abandon = false
    var consumed = 0L
    var error: Throwable? = null
    private val buf: ByteBuffer = ByteBuffer.allocateDirect(chunkBytes)
    private val arr = ByteArray(chunkBytes)

    override fun run() {
        try {
            while (!abandon) {
                buf.clear()
                val n = d.read(buf, 20)
                if (n > 0) {
                    buf.get(arr, 0, n)
                    val a = recordStart; val b = a + recordBytes
                    val lo = maxOf(consumed, a); val hi = minOf(consumed + n, b)
                    if (hi > lo) sink.write(arr, (lo - consumed).toInt(), (hi - lo).toInt())    // raw IQ first, always
                    for (p in pools) p.offer(arr, n, consumed)
                    consumed += n
                } else if (stopAfterDriverStopped) break
                val st = d.stats()
                onStats(st)
                if (st.state == StreamState.LOST || st.state == StreamState.FAILED) onStop("$role stream ${st.state}")
            }
        } catch (t: Throwable) { error = t; onStop("$role drain error: $t") }
    }
}

/** M2.1 timing of one retune, kept beside the (unchanged) M2 slot record */
data class SlotTiming(val tCallNs: Long, val tReturnNs: Long, val ctrl: CtrlSummary, val clockOk: Boolean) {
    fun toMap(r: SlotRecord): Map<String, Any?> = mapOf("t_call_ns" to tCallNs, "t_return_ns" to tReturnNs,
        "clock_bracket_ok" to clockOk, "host_overhead_ms" to (r.tAckNs - r.tRequestNs - ctrl.sumNs) / 1e6) + ctrl.toMap()
}

object Retune {
    /**
     * One instrumented retune of [rx] to [hz] for slot [k], bracketed by two session-clock reads: the native request
     * and ack must lie inside the bracket (one clock domain), otherwise [SlotTiming.clockOk] is false.
     */
    fun execute(rx: M21Receiver, k: Long, cycle: Long, hz: Int, tNom: Long, exclusion: Long, clock: () -> Long): Pair<SlotRecord, SlotTiming> {
        val tCall = clock()
        val ir = rx.retuneInstrumented(hz)
        val tReturn = clock()
        val r = ir.r
        val clockOk = tCall <= r.tRequestNs && r.tRequestNs <= r.tAckNs && r.tAckNs <= tReturn
        val ok = r.ok && r.readbackHz == hz.toLong()
        val rec = SlotRecord(k, cycle, hz, hz, r.rc, r.readbackHz, tNom, r.tRequestNs, r.tAckNs, r.acceptedAtRequest, r.acceptedAtAck,
            r.deliveredAtRequest, r.deliveredAtAck, r.acceptedAtAck + exclusion, if (ok) SlotStatus.OK else SlotStatus.RETUNE_FAILED)
        return rec to SlotTiming(tCall, tReturn, ir.ctrl, clockOk)
    }
}

object SessionFiles {
    fun writeLine(s: RecordingSink, m: Map<String, Any?>) {
        val b = (Json.write(m, indent = 0).replace("\n", "") + "\n").toByteArray()
        s.write(b, 0, b.size)
    }

    fun writeJson(dir: SessionDir, name: String, m: Map<String, Any?>) {
        dir.create(name).also { it.stream.write(Json.write(m).toByteArray()); it.sync(); it.stream.close() }
    }

    /** the seal: SHA-256 and size of every listed file that exists, re-read from storage; returns the seal's own SHA-256 */
    fun writeSeal(dir: SessionDir, names: List<String>, runId: Any?, sealed: Instant, sealFile: String = "seal.json"): String {
        val covered = names.filter { dir.exists(it) }.associateWith { n -> RecordingSink.rehash(dir, n).let { (b, h) -> mapOf("bytes" to b, "sha256" to h) } }
        writeJson(dir, sealFile, mapOf("schema" to "deltabox.android.session_seal/1", "run_id" to runId, "sealed" to sealed.toString(),
            "covers" to covered, "excludes" to listOf(sealFile), "rule" to "every file of the session except this seal; recompute to verify"))
        return RecordingSink.rehash(dir, sealFile).second
    }

    /**
     * One receiver's manifest section after an ordered stop: counters, delivered/expected, its sealed recording,
     * clean-stop state; problems are appended to [reasons].  [seal] closes and re-reads a sink.
     */
    fun receiverSection(role: String, d: M21Receiver, drain: RecordingDrain?, started: Boolean, stopped: Boolean, rate: Int,
                        recordStart: Long, recordBytes: Long, stopTimeoutMs: Int, identity: Any?, readback: Any?,
                        reasons: MutableList<String>, seal: (RecordingSink, String) -> Map<String, Any?>): Map<String, Any?> {
        val s = d.stats(); val ev = d.dropEvents()
        val timing = runCatching { d.deliveryTiming(rate)?.toMap(role) }.getOrElse { mapOf("error" to it.toString()) }
        val rec = drain?.takeIf { !it.isAlive }?.let { dr ->
            val r = runCatching { seal(dr.sink, dr.sink.file) }.getOrElse { reasons += "${dr.sink.file}: $it"; null }
            val gaps = ev.filter { it.atAccepted in recordStart..(recordStart + recordBytes) }
            if (dr.sink.bytes != recordBytes) reasons += "$role recording has ${dr.sink.bytes} of $recordBytes bytes"
            if (gaps.isNotEmpty()) reasons += "$role recording window contains ${gaps.size} ring drop(s)"
            dr.error?.let { reasons += "$role drain error: $it" }
            mapOf("file" to dr.sink.file, "window_start_byte" to recordStart, "window_bytes_planned" to recordBytes,
                  "bytes" to dr.sink.bytes, "sha256" to r?.get("sha256"), "verified" to (r?.get("reread_ok") == true),
                  "complete" to (dr.sink.bytes == recordBytes), "drops_in_window" to gaps.size, "bytes_consumed_total" to dr.consumed)
        }
        val closedOk = if (stopped) d.close() else false
        if (!stopped) reasons += "$role stream thread did not stop within $stopTimeoutMs ms (device left open)"
        if (s.state != StreamState.STOPPED && started) reasons += "$role ended ${s.state}"
        if (s["drop_chunks"] > 0) reasons += "$role ring dropped ${s["drop_chunks"]} chunk(s), ${s["drop_bytes"]} B"
        if (s["xfer_lost"] > 0) reasons += "$role lost ${s["xfer_lost"]} USB transfer(s) (error status)"
        if (s["submit_failures"] > 0) reasons += "$role ${s["submit_failures"]} failed USB transfer submission(s)"
        val spanNs = s["last_callback_ns"] - s["first_callback_ns"]
        val expected = if (spanNs > 0 && s["callbacks"] > 1) 2.0 * rate * spanNs / 1e9 else 0.0
        val after = s["bytes_delivered"] - minOf(s["bytes_delivered"], s["buf_len"])
        return mapOf("identity" to identity, "readback" to readback, "clock_domain" to d.clockDomain,
            "stats" to s.toMap(), "drop_events" to ev.map { mapOf("at_accepted" to it.atAccepted, "bytes" to it.bytes) },
            "derived" to mapOf("callback_span_s_phone_clock" to spanNs / 1e9, "expected_bytes_over_span" to expected,
                "delivered_bytes_over_span" to after, "delivered_over_expected" to (if (expected > 0) after / expected else null)),
            "recording" to rec, "stopped" to stopped, "closed" to closedOk) + (timing?.let { mapOf("delivery_timing" to it) } ?: emptyMap())
    }

    val STANDARD_FILES = listOf("session_open.json", "session_plan.json", "storage_check.json", PreflightResult.FILE)
}

/** An observer of every demodulated or muted audio span (M4: audio evidence and voice-activity analysis). Called on the
 *  audio thread: it must be bounded and must never block. */
interface AudioTap {
    fun onSegment(slot: Long, valid: Boolean, fromByte: Long, toByte: Long, out: FloatArray, n: Int, historyExpired: Boolean = false)
}

/** RX-A FM audio from a chunk pool: valid spans demodulated, retune/settling spans muted; may drop audio, never raw IQ. */
class AudioThread(private val pool: ChunkPool, private val state: org.deltabox.android.m2.SweepState, val fm: FmEngine,
                  private val audio: org.deltabox.android.m2.AudioSink?, name: String, private val tap: AudioTap? = null) : Thread(name) {
    var produced = 0L; var written = 0L; var droppedAudio = 0L; var mutedBytes = 0L; var demodBytes = 0L
    var expiredAudioSamples = 0L
        private set
    var gapsSeen = 0L; var error: Throwable? = null
    override fun run() {
        val out = FloatArray(1 shl 16)
        var expected = -1L
        try {
            while (true) {
                val c = pool.queue.poll(200, java.util.concurrent.TimeUnit.MILLISECONDS) ?: continue
                if (c === ChunkPool.END) break
                try {
                    if (expected >= 0 && c.pos != expected) { gapsSeen++; fm.reset() }        // a dropped DSP chunk
                    expected = c.pos + c.len
                    for (s in state.classify(c.pos, c.pos + c.len)) {
                        val off = (s.from - c.pos).toInt(); val len = ((s.to - s.from).toInt()) and 1.inv()
                        if (len <= 0) continue
                        val n = if (s.valid) { demodBytes += len; fm.process(c.data, off, len, out, 0) }
                                else { mutedBytes += len; fm.silence(len.toLong(), out, 0, out.size) }
                        produced += n
                        if (s.historyExpired) expiredAudioSamples += n
                        tap?.onSegment(s.slot, s.valid, s.from, s.from + len, out, n, s.historyExpired)
                        val sink = audio
                        if (sink != null && n > 0) { val w = sink.write(out, n); written += w; droppedAudio += n - w }
                    }
                } finally { pool.free.add(c) }
            }
        } catch (t: Throwable) { error = t }
    }
}

/** A receiver's power monitor from a chunk pool; every finished window goes to [onObservation] in order. */
class MonitorThread(private val pool: ChunkPool, val mon: MonitorEngine, private val timeOf: (Long) -> Long,
                    private val onObservation: (org.deltabox.android.m2.Observation) -> Unit, private val onError: (String) -> Unit,
                    name: String) : Thread(name) {
    var error: Throwable? = null
    @Volatile var last: org.deltabox.android.m2.Observation? = null
    override fun run() {
        try {
            while (true) {
                val c = pool.queue.poll(200, java.util.concurrent.TimeUnit.MILLISECONDS) ?: continue
                if (c === ChunkPool.END) break
                try { mon.feed(c.data, 0, c.len, c.pos, timeOf) { o -> last = o; onObservation(o) } }
                finally { pool.free.add(c) }
            }
        } catch (t: Throwable) { error = t; onError("$name error: $t") }
    }
}

/** ordered consumer shutdown: END into each pool, join; false when a consumer did not finish */
fun stopConsumers(pairs: List<Pair<ChunkPool, Thread?>>, reasons: MutableList<String>): Boolean {
    var joined = true
    for ((pool, th) in pairs) {
        if (th == null) continue
        if (th.isAlive) { while (!pool.queue.offer(ChunkPool.END, 200, java.util.concurrent.TimeUnit.MILLISECONDS) && th.isAlive) Unit; th.join(5_000) }
        if (th.isAlive) { joined = false; reasons += "${th.name} did not finish" }
    }
    return joined
}
