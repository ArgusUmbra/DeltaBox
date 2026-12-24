package org.deltabox.android.stream

import org.deltabox.android.record.Json
import org.deltabox.android.record.PreflightResult
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import java.nio.ByteBuffer
import java.time.Instant
import java.util.concurrent.atomic.AtomicReference

/**
 * The M1 plan: two receivers, fixed settings, simultaneous streaming for [streamMs], and per receiver one recording
 * window defined in BYTES of its own accepted stream (not wall time, so it is exact):
 * [recordStartBytes, recordStartBytes + recordBytes).  Nothing here sweeps, retunes or demodulates.
 */
data class M1Plan(
    val rate: Int = 1_024_000,
    val centerHz: Map<String, Int> = mapOf("RX-A" to 96_000_000, "RX-B" to 99_000_000),
    val gainTenthDb: Map<String, Int> = mapOf("RX-A" to 37, "RX-B" to 37),
    val streamMs: Long = 60_000,
    val recordStartBytes: Long = 2L * 1_024_000 * 10,   // after 10 s of the receiver's own stream
    val recordBytes: Long = 2L * 1_024_000 * 10,        // 10 s of 8-bit I/Q
    val bufNum: Int = 32,
    val bufLen: Int = 32_768,                            // 16 ms per USB transfer at 1.024 MS/s
    val ringBytes: Long = 16L shl 20,                    // ~8 s of one receiver; fixed, never grows
    val stopTimeoutMs: Int = 3_000,
) {
    val roles: List<String> get() = centerHz.keys.sorted()
    init {
        require(centerHz.keys == gainTenthDb.keys && centerHz.size == 2) { "exactly two roles with fixed settings" }
        require(bufLen % 512 == 0 && bufLen > 0 && recordBytes > 0 && recordStartBytes >= 0)
    }
    fun toMap(): Map<String, Any?> = mapOf("sample_rate" to rate, "center_hz" to centerHz, "gain_tenth_db" to gainTenthDb,
        "agc" to false, "tuner_gain_mode" to "manual", "stream_ms" to streamMs, "record_start_bytes" to recordStartBytes,
        "record_bytes" to recordBytes, "usb_buf_num" to bufNum, "usb_buf_len" to bufLen, "ring_bytes" to ringBytes,
        "stop_timeout_ms" to stopTimeoutMs, "sample_format" to "u8 interleaved I,Q (original driver bytes)")
}

enum class SessionStatus { COMPLETE, INCOMPLETE, ABORTED }

/** what the counters can and cannot establish; written into every manifest */
val LIMITS_OF_EVIDENCE = listOf(
    "The RTL2832U stream carries no sample sequence numbers: loss inside the dongle or the host USB stack that the " +
        "driver does not report cannot be detected directly.",
    "bytes_delivered equal to an expected count does NOT prove zero RF sample loss: the expected count rests on the " +
        "phone clock (start/stop latency, no dongle-clock reference).",
    "Detected loss: chunks dropped by this app's bounded ring (exact positions in drop_events), USB transfers that " +
        "ended in an error status (xfer_lost; librtlsdr neither delivers nor resubmits them) and failed resubmissions.",
    "The two receivers are not sample-synchronised; recording windows are aligned to each receiver's own stream.",
)

/** One run.  [drivers] are opened by the caller (USB permission and fd hand-off are Android-side). */
class M1Session(
    private val plan: M1Plan,
    private val drivers: Map<String, ReceiverDriver>,
    private val dir: SessionDir,
    private val meta: Map<String, Any?>,          // run id, host, identities, storage, native build info
    private val preflight: PreflightResult?,
    private val nanoTime: () -> Long = System::nanoTime,
    private val now: () -> Instant = Instant::now,
    private val onProgress: (Map<String, StreamStats>) -> Unit = {},
) {
    private val stopReason = AtomicReference<String?>(null)

    /** ask the running session to stop in order (receiver detached, operator stop, service teardown) */
    fun requestStop(reason: String) { stopReason.compareAndSet(null, reason) }

    private inner class Drain(val role: String, val d: ReceiverDriver) : Thread("dbx-drain-$role") {
        @Volatile var stopAfterDriverStopped = false
        @Volatile var abandon = false             // set when its driver could not be stopped: exit without draining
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
                    if (n > 0) { buf.get(arr, 0, n); take(n) }
                    else if (stopAfterDriverStopped) break
                    val st = d.stats().state
                    if (st == StreamState.LOST || st == StreamState.FAILED) requestStop("$role stream ${st.name}")
                }
            } catch (t: Throwable) {
                error = t
                requestStop("$role drain error: $t")
            }
        }

        private fun take(n: Int) {
            val a = plan.recordStartBytes; val b = a + plan.recordBytes
            val lo = maxOf(consumed, a); val hi = minOf(consumed + n, b)
            if (hi > lo) sink.write(arr, (lo - consumed).toInt(), (hi - lo).toInt())
            consumed += n
        }
    }

    fun run(): Map<String, Any?> {
        val started = now()
        dir.create("session_open.json").also {
            it.stream.write(Json.write(mapOf("schema" to SCHEMA, "status" to "IN_PROGRESS", "started" to started.toString(),
                "note" to "a session folder without manifest.json is incomplete", "config" to plan.toMap()) + meta).toByteArray())
            it.sync(); it.stream.close()
        }
        val readback = LinkedHashMap<String, Any?>()
        val reasons = ArrayList<String>()
        var aborted = false
        val drains = LinkedHashMap<String, Drain>()
        val started2 = HashMap<String, Boolean>()
        try {
            for (role in plan.roles) {
                readback[role] = drivers.getValue(role).configure(plan.rate, plan.centerHz.getValue(role),
                                                                  plan.gainTenthDb.getValue(role)).toMap()
            }
            for (role in plan.roles) {
                drains[role] = Drain(role, drivers.getValue(role))
                drivers.getValue(role).start(plan.bufNum, plan.bufLen)
                started2[role] = true
                drains.getValue(role).start()
            }
            val t0 = nanoTime()
            while (stopReason.get() == null && nanoTime() - t0 < plan.streamMs * 1_000_000) {
                Thread.sleep(20)
                onProgress(drivers.mapValues { it.value.stats() })
            }
        } catch (t: Throwable) {
            aborted = true
            reasons += "aborted: $t"
        }
        stopReason.get()?.let { reasons += "stopped early: $it" }

        // ordered stop: every driver is cancelled and joined before any file is sealed or device closed
        val stopped = plan.roles.associateWith { r -> if (started2[r] == true) drivers.getValue(r).stop(plan.stopTimeoutMs) else true }
        for ((role, dr) in drains) {
            dr.stopAfterDriverStopped = true
            if (!stopped.getValue(role)) dr.abandon = true          // its ring may never run empty
            dr.join(plan.stopTimeoutMs.toLong() + 2_000)
            if (dr.isAlive) { dr.abandon = true; dr.join(1_000) }
            if (dr.isAlive) reasons += "$role drain thread did not finish (its recording is left unsealed)"
        }
        val finished = now()

        val files = LinkedHashMap<String, Any?>()
        val receivers = LinkedHashMap<String, Any?>()
        preflight?.let { files[PreflightResult.FILE] = mapOf("sha256" to it.sha256, "bytes" to it.bytes) }
        for (role in plan.roles) {
            val d = drivers.getValue(role)
            val s = d.stats()
            val ev = d.dropEvents()
            val dr = drains[role]
            val rec: Map<String, Any?>? = dr?.takeIf { !it.isAlive }?.let { drain ->
                val sha = drain.sink.close()
                val (n, back) = drain.sink.verify()
                files[drain.sink.file] = mapOf("sha256" to sha, "bytes" to drain.sink.bytes)
                val a = plan.recordStartBytes; val b = a + plan.recordBytes
                val gaps = ev.filter { it.atAccepted in a..b }
                if (drain.sink.bytes != plan.recordBytes) reasons += "$role recording has ${drain.sink.bytes} of ${plan.recordBytes} bytes"
                if (gaps.isNotEmpty()) reasons += "$role recording window contains ${gaps.size} ring drop(s)"
                if (n != drain.sink.bytes || back != sha) reasons += "$role recording re-read does not match"
                drain.error?.let { reasons += "$role drain error: $it" }
                mapOf("file" to drain.sink.file, "window_start_byte" to a, "window_bytes_planned" to plan.recordBytes,
                      "bytes" to drain.sink.bytes, "sha256" to sha, "reread_bytes" to n, "reread_sha256" to back,
                      "verified" to (n == drain.sink.bytes && back == sha), "complete" to (drain.sink.bytes == plan.recordBytes),
                      "drops_in_window" to gaps.map { mapOf("at_accepted" to it.atAccepted, "bytes" to it.bytes) },
                      "bytes_consumed_total" to drain.consumed)
            }
            val closedOk = if (stopped.getValue(role)) d.close() else false
            if (!stopped.getValue(role)) reasons += "$role stream thread did not stop within ${plan.stopTimeoutMs} ms (device left open)"
            if (s.state != StreamState.STOPPED && started2[role] == true) reasons += "$role ended ${s.state}"
            if (s["drop_chunks"] > 0) reasons += "$role ring dropped ${s["drop_chunks"]} chunk(s), ${s["drop_bytes"]} B"
            if (s["xfer_lost"] > 0) reasons += "$role lost ${s["xfer_lost"]} USB transfer(s) (error status)"
            if (s["submit_failures"] > 0) reasons += "$role ${s["submit_failures"]} failed USB transfer submission(s)"
            val durNs = s["stop_ns"] - s["start_ns"]
            // basis: the span between the first and the last callback (start-up latency excluded); the bytes counted
            // are those delivered after the first callback's buffer, i.e. over exactly that span
            val spanNs = s["last_callback_ns"] - s["first_callback_ns"]
            val expected = if (spanNs > 0 && s["callbacks"] > 1) 2.0 * plan.rate * spanNs / 1e9 else 0.0
            val afterFirst = s["bytes_delivered"] - minOf(s["bytes_delivered"], s["buf_len"])
            receivers[role] = mapOf("identity" to (meta["identities"] as? Map<*, *>)?.get(role), "readback" to readback[role],
                "stats" to s.toMap(), "drop_events" to ev.map { mapOf("at_accepted" to it.atAccepted, "at_delivered" to it.atDelivered,
                    "bytes" to it.bytes, "t_ns" to it.tNs) },
                "derived" to mapOf("stream_duration_s_phone_clock" to durNs / 1e9,
                    "callback_span_s_phone_clock" to spanNs / 1e9, "expected_bytes_over_span" to expected,
                    "delivered_bytes_over_span" to afterFirst,
                    "delivered_over_expected" to (if (expected > 0) afterFirst / expected else null),
                    "basis" to "phone CLOCK_BOOTTIME, first to last callback, bytes after the first buffer; the dongle " +
                        "clock may differ by its ppm error; a ratio near 1 is consistent with, not proof of, no loss"),
                "recording" to rec, "stopped" to stopped.getValue(role), "closed" to closedOk)
        }
        val status = when {
            aborted -> SessionStatus.ABORTED
            reasons.isEmpty() -> SessionStatus.COMPLETE
            else -> SessionStatus.INCOMPLETE
        }
        val manifest = LinkedHashMap<String, Any?>().apply {
            put("schema", SCHEMA); put("run_id", meta["run_id"]); put("kind", "android_m1_dual_stream")
            put("simulated", meta["simulated"] ?: false); put("started", started.toString()); put("finished", finished.toString())
            putAll(meta.filterKeys { it !in setOf("run_id", "simulated", "identities") })
            put("config", plan.toMap()); put("preflight", preflight?.toMap()); put("receivers", receivers); put("files", files)
            put("status", status); put("incomplete_reasons", reasons); put("aborted", aborted)
            put("limits_of_evidence", LIMITS_OF_EVIDENCE)
        }
        dir.create("manifest.json").also { it.stream.write(Json.write(manifest).toByteArray()); it.sync(); it.stream.close() }
        return manifest
    }

    companion object { const val SCHEMA = "deltabox.android.m1_session/1" }
}
