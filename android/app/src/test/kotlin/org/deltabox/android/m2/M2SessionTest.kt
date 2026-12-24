package org.deltabox.android.m2

import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Output
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.StorageCheck
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.record.hex
import org.deltabox.android.stream.ConfigReadback
import org.deltabox.android.stream.DriverException
import org.deltabox.android.stream.DropEvent
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.RetuneResult
import org.deltabox.android.stream.StreamState
import org.deltabox.android.stream.StreamStats
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.nio.ByteBuffer
import java.security.MessageDigest

/** A receiver in software for M2: noise-like bytes paced by real time; retunes recorded (and optionally failed). */
class FakeRx(private val seed: Int, private val rate: Int, private val bufLen: Int = 4096) : ReceiverDriver {
    @Volatile var state = StreamState.IDLE
    var failRetuneCalls: Set<Int> = emptySet()
    var loseAfterBytes = Long.MAX_VALUE
    val retunes = ArrayList<Int>()
    var tunedHz = 0; var closed = false
    private var t0 = 0L; private var delivered = 0L; private var consumed = 0L
    private var lastCb = 0L

    fun byteAt(i: Long): Byte = ((((i + seed * 7919L) * 0x9E3779B97F4A7C15uL.toLong()) ushr 57) + 64).toByte()  // 64..191: no clipping

    override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback {
        tunedHz = centerHz
        return ConfigReadback(rate.toLong(), centerHz.toLong(), gainTenthDb.toLong(), 5, 28_800_000, 28_800_000, mapOf())
    }
    override fun start(bufNum: Int, bufLen: Int) { t0 = System.nanoTime(); state = StreamState.RUNNING }

    @Synchronized private fun advance() {
        if (state != StreamState.RUNNING) return
        val due = (2L * rate * (System.nanoTime() - t0) / 1_000_000_000L) / bufLen * bufLen      // whole USB transfers
        if (due >= loseAfterBytes) { state = StreamState.LOST; return }
        if (due > delivered) { delivered = due; lastCb = System.nanoTime() }
    }

    @Synchronized override fun read(dst: ByteBuffer, timeoutMs: Int): Int {
        advance()
        val n = minOf(delivered - consumed, dst.capacity().toLong()).toInt()
        if (n == 0) { Thread.sleep(1); return 0 }
        for (i in 0 until n) dst.put(i, byteAt(consumed + i))
        dst.limit(n); consumed += n
        return n
    }

    @Synchronized override fun stats(): StreamStats {
        advance()
        return StreamStats.of("state" to state.ordinal.toLong(), "bytes_delivered" to delivered, "bytes_accepted" to delivered,
            "bytes_consumed" to consumed, "callbacks" to delivered / bufLen, "buf_len" to bufLen.toLong(), "first_callback_ns" to t0,
            "last_callback_ns" to lastCb, "start_ns" to t0, "stop_ns" to lastCb)
    }

    override fun dropEvents() = emptyList<DropEvent>()
    override fun stop(timeoutMs: Int): Boolean { if (state == StreamState.RUNNING) state = StreamState.STOPPED; return true }
    override fun close(): Boolean { closed = true; return true }

    @Synchronized override fun retune(centerHz: Int): RetuneResult {
        advance()
        retunes += centerHz
        val t = System.nanoTime(); val p = delivered
        if (retunes.size in failRetuneCalls) return RetuneResult(-5, t, t + 300_000, p, p, p, p, tunedHz.toLong())
        tunedHz = centerHz
        return RetuneResult(0, t, t + 300_000, p, p, p, p, centerHz.toLong())
    }
}

class CountingSink(override val sampleRate: Int, private val capacity: Int = Int.MAX_VALUE) : AudioSink {
    var accepted = 0L
    override fun write(buf: FloatArray, n: Int): Int { val w = minOf(n, capacity); accepted += w; return w }
}

class M2SessionTest {
    @get:Rule val tmp = TemporaryFolder()

    private val rate = 64_000
    private fun cfg(ms: Long = 1_500, failMax: Int = 3) = M2Config(rate = rate, streamMs = ms, recordStartBytes = 12_800, recordBytes = 25_600,
        monitorWindowSamples = 6_400, fftSize = 64, bufLen = 4096, maxConsecutiveRetuneFailures = failMax, stopTimeoutMs = 1_000)

    private val identities = mapOf(
        "RX-A" to mapOf("device_name" to "/dev/bus/usb/001/004", "device_id" to 1004, "serial" to "00000001"),
        "RX-B" to mapOf("device_name" to "/dev/bus/usb/001/005", "device_id" to 1005, "serial" to "00000001"))

    private fun run(a: FakeRx, b: FakeRx, c: M2Config = cfg(), sink: AudioSink? = CountingSink(2_000), name: String = "S",
                    wrap: (SessionDir) -> SessionDir = { it }, during: (M2Session) -> Unit = {}): Pair<Map<String, Any?>, File> {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = wrap(t.createSession(name))
        val pf = Preflight.run(dir, 4096)
        StorageCheck.onSessionDir(t, dir, c.plannedRecordingBytes, pf)
        val s = M2Session(c, a, b, dir, mapOf("run_id" to name, "simulated" to true, "identities" to identities,
            "identity_assessment" to mapOf("serial_status" to "DUPLICATE")), pf, sink)
        val th = Thread { Thread.sleep(300); during(s) }.apply { start() }
        val m = s.run(); th.join()
        System.getProperty("dbx.fixtureOut")?.let { out -> if (name == "FIXTURE_M2") File(tmp.root, name).copyRecursively(File(out, name), true) }
        return m to File(tmp.root, name)
    }

    private fun sha(f: File) = hex(MessageDigest.getInstance("SHA-256").digest(f.readBytes()))
    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>

    @Test fun `complete M2 session - sweep, audio, independent RX-B observations, sealed evidence`() {
        val a = FakeRx(1, rate); val b = FakeRx(2, rate)
        val (m, d) = run(a, b, name = "FIXTURE_M2")
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(listOf<String>(), m["degradations"])
        assertTrue("RX-B must never be retuned", b.retunes.isEmpty())
        val plan = SweepPlan()
        assertEquals(plan.channels.subList(1, 1 + a.retunes.size), a.retunes)            // the plan, in order, nothing substituted
        assertTrue(a.retunes.size in 10..16)
        // timeline: one JSON line per slot (incl. the initial one), each carrying the plan hash
        val lines = File(d, M2Session.TIMELINE_FILE).readLines()
        assertEquals(a.retunes.size + 1, lines.size)
        assertTrue(lines.all { plan.sha256 in it }); assertTrue(lines.first().contains("\"INITIAL\""))
        // observations: one per 100 ms window of RX-B, in order
        val obs = File(d, M2Session.OBS_FILE).readLines()
        assertTrue("observations ${obs.size}", obs.size in 10..16)
        assertTrue(obs.all { "\"complete\":true" in it.replace(" ", "") })
        val audio = m.sub("audio")
        assertTrue((audio["samples_written"] as Long) > 0 && (audio["muted_samples"] as Long) > 0)
        assertEquals(0L, audio["samples_dropped_at_output"])
        // seal: every other file, re-hashed independently here; not itself
        val seal = File(d, M2Session.SEAL_FILE).readText()
        val names = listOf("session_open.json", "storage_check.json", "preflight.bin", "sweep_plan.json", "sweep_timeline.jsonl",
                           "rxb_observations.jsonl", "rx_A.iq.u8", "rx_B.iq.u8", "manifest.json")
        for (n in names) assertTrue("$n sealed", seal.contains("\"$n\"") && seal.contains(sha(File(d, n))))
        assertFalse(seal.contains("\"seal.json\": {"))
        assertEquals(sha(File(d, M2Session.SEAL_FILE)), m["seal_sha256"])
        // recordings: exact windows of each receiver's own stream
        for ((role, f) in listOf("A" to a, "B" to b)) {
            val bytes = File(d, "rx_$role.iq.u8").readBytes()
            assertEquals(25_600, bytes.size)
            assertTrue(bytes.withIndex().all { (i, v) -> v == f.byteAt(12_800L + i) })
        }
        val sweep = m.sub("sweep")
        assertEquals(0, sweep["slots_failed"]); assertEquals(plan.sha256, sweep["plan_sha256"])
        assertTrue(m.sub("monitor")["scope"].toString().contains("does not monitor the frequencies RX-A sweeps"))
        assertEquals("00000001", (m.sub("receivers").sub("RX-A")["identity"] as Map<*, *>)["serial"])
        assertTrue(a.closed && b.closed)
    }

    @Test fun `a failed retune is recorded, never substituted, and attributed to no frequency`() {
        val a = FakeRx(1, rate).apply { failRetuneCalls = setOf(3) }
        val (m, d) = run(a, FakeRx(2, rate))
        val lines = File(d, M2Session.TIMELINE_FILE).readLines()
        val failed = lines.filter { "RETUNE_FAILED" in it }
        assertEquals(1, failed.size)
        assertTrue(failed[0].replace(" ", "").contains("\"attributed_hz\":null"))
        assertTrue(failed[0].replace(" ", "").contains("\"planned_hz\":${SweepPlan().channels[3]}"))
        assertEquals(1, m.sub("sweep")["slots_failed"])
        assertTrue(m["degradations"].toString().contains("1 retune(s) failed"))
        assertEquals(M2Status.COMPLETE, m["status"])                                      // raw evidence is complete
        assertEquals(SweepPlan().channels[4], a.retunes[3])                               // the next slot continues the plan
    }

    @Test fun `consecutive retune failures stop the session safely`() {
        val a = FakeRx(1, rate).apply { failRetuneCalls = setOf(2, 3, 4, 5, 6, 7) }
        val (m, _) = run(a, FakeRx(2, rate), c = cfg(ms = 5_000))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("RX-A retune failed 3 times in a row"))
        assertTrue(a.closed)
    }

    @Test fun `RX-B lost stops everything in order and is reported`() {
        val b = FakeRx(2, rate).apply { loseAfterBytes = 40_000 }
        val (m, d) = run(FakeRx(1, rate), b, c = cfg(ms = 5_000))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: RX-B stream LOST"))
        assertTrue(File(d, M2Session.SEAL_FILE).isFile)                                   // what exists is still sealed
    }

    @Test fun `storage write failure (disconnect) is an incomplete session, not a silent success`() {
        val wrap = { inner: SessionDir -> object : SessionDir by inner {
            override fun create(file: String): Output {
                val o = inner.create(file)
                if (file != "rx_A.iq.u8") return o
                var n = 0L
                return Output(object : OutputStream() {
                    override fun write(b: Int) = write(byteArrayOf(b.toByte()), 0, 1)
                    override fun write(b: ByteArray, off: Int, len: Int) { n += len; if (n > 8_000) throw IOException("storage removed"); o.stream.write(b, off, len) }
                    override fun close() = o.stream.close()
                }) { o.sync() }
            }
        } }
        val (m, _) = run(FakeRx(1, rate), FakeRx(2, rate), wrap = wrap, c = cfg(ms = 3_000))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("storage removed"))
    }

    @Test fun `a saturated audio output drops audio only, never raw IQ`() {
        val a = FakeRx(1, rate)
        val (m, d) = run(a, FakeRx(2, rate), sink = CountingSink(2_000, capacity = 3))
        assertEquals(M2Status.COMPLETE, m["status"])
        assertTrue((m.sub("audio")["samples_dropped_at_output"] as Long) > 0)
        assertTrue(m["degradations"].toString().contains("audio samples dropped at the audio output"))
        assertEquals(25_600L, File(d, "rx_A.iq.u8").length())
        assertEquals(0L, (m.sub("receivers").sub("RX-A")["stats"] as Map<*, *>)["drop_chunks"])
    }

    @Test fun `operator stop ends the sweep and both streams cleanly`() {
        val (m, _) = run(FakeRx(1, rate), FakeRx(2, rate), c = cfg(ms = 10_000), during = { it.requestStop("operator stop") })
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: operator stop"))
        val r = m.sub("receivers")
        assertEquals(true, r.sub("RX-A")["closed"]); assertEquals(true, r.sub("RX-B")["closed"])
    }

    @Test fun `M2 needs its larger storage reserve`() {
        val c = M2Config()
        assertEquals(2L * 2 * 1_024_000 * 20, c.plannedRecordingBytes)
        assertEquals(2 * c.plannedRecordingBytes + StoragePolicy.MARGIN_BYTES, StoragePolicy.requiredBytes(c.plannedRecordingBytes))
    }

    @Test fun `configuration failure aborts before streaming`() {
        val a = object : ReceiverDriver by FakeRx(1, rate) {
            override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback = throw DriverException("set_tuner_gain failed", -4)
        }
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "t"); val dir = t.createSession("X")
        val m = M2Session(cfg(), a, FakeRx(2, rate), dir, mapOf("run_id" to "X"), null, null).run()
        assertEquals(M2Status.ABORTED, m["status"])
        assertTrue(File(tmp.root, "X/seal.json").isFile)
    }
}
