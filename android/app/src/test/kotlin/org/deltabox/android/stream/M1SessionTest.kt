package org.deltabox.android.stream

import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.security.MessageDigest

/** A receiver in software: a deterministic byte stream at [rate] S/s (2 bytes per sample), paced by real time. */
class FakeDriver(private val seed: Int, private val rate: Int) : ReceiverDriver {
    @Volatile var state = StreamState.IDLE
    var failConfigure = false
    var refuseStop = false
    var loseAfterBytes = Long.MAX_VALUE
    var dropAt: Long? = null          // drop one chunk when the accepted stream reaches this position
    var usbLost = 0L
    var closed = false
    var started = 0L
    var delivered = 0L; var accepted = 0L; var consumed = 0L; var dropBytes = 0L
    val events = ArrayList<DropEvent>()
    var configured: Triple<Int, Int, Int>? = null

    fun byteAt(i: Long) = ((i * 0x9E3779B97F4A7C15uL.toLong()) ushr 56).toInt().xor(seed).toByte()

    override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback {
        if (failConfigure) throw DriverException("configuration failed at set_tuner_gain (rc -1)", -4)
        configured = Triple(rate, centerHz, gainTenthDb)
        return ConfigReadback(rate.toLong(), centerHz.toLong(), gainTenthDb.toLong(), 5, 28_800_000, 28_800_000, mapOf())
    }

    override fun start(bufNum: Int, bufLen: Int) { started = System.nanoTime(); state = StreamState.RUNNING }

    @Synchronized override fun read(dst: ByteBuffer, timeoutMs: Int): Int {
        if (state == StreamState.RUNNING) {
            val due = 2L * rate * (System.nanoTime() - started) / 1_000_000_000L
            if (due >= loseAfterBytes) { state = StreamState.LOST; delivered = loseAfterBytes; accepted = loseAfterBytes - dropBytes }
            else if (due > delivered) {
                var chunk = due - delivered
                val d = dropAt
                if (d != null && accepted <= d && accepted + chunk > d) {   // one chunk lost in the ring
                    events += DropEvent(accepted, delivered, chunk, 0); dropBytes += chunk; delivered += chunk; dropAt = null
                    chunk = 0
                }
                delivered += chunk; accepted += chunk
            }
        }
        val n = minOf(accepted - consumed, dst.capacity().toLong()).toInt()
        if (n == 0) { Thread.sleep(1); return 0 }
        for (i in 0 until n) {
            val streamPos = consumed + i
            dst.put(i, byteAt(streamPos + dropsBefore(streamPos)))
        }
        dst.limit(n)
        consumed += n
        return n
    }

    private fun dropsBefore(acceptedPos: Long) = events.filter { it.atAccepted <= acceptedPos }.sumOf { it.bytes }

    @Synchronized override fun stats() = StreamStats.of("state" to state.ordinal.toLong(), "bytes_delivered" to delivered,
        "bytes_accepted" to accepted, "bytes_consumed" to consumed, "drop_chunks" to events.size.toLong(),
        "drop_bytes" to dropBytes, "xfer_lost" to usbLost, "start_ns" to 1, "stop_ns" to 1 + 1_000_000_000,
        "buf_len" to 0, "callbacks" to (if (delivered > 0) 2L else 0L), "first_callback_ns" to 1,
        "last_callback_ns" to 1 + delivered * 1_000_000_000L / (2L * rate))   // paced exactly at the nominal rate

    override fun dropEvents() = events.toList()

    override fun stop(timeoutMs: Int): Boolean {
        if (refuseStop) return false
        if (state == StreamState.RUNNING) state = StreamState.STOPPED
        return true
    }

    override fun close(): Boolean { check(!refuseStop) { "closed while its stream runs" }; closed = true; return true }

    /** the bytes a complete recording window must contain */
    fun expected(from: Long, n: Long) = ByteArray(n.toInt()) { byteAt(from + it) }
}

class M1SessionTest {
    @get:Rule val tmp = TemporaryFolder()

    private val rate = 50_000
    private val plan = M1Plan(rate = rate, streamMs = 900, recordStartBytes = 20_000, recordBytes = 40_000)
    private fun sha(b: ByteArray) = hex(MessageDigest.getInstance("SHA-256").digest(b))

    private fun run(a: FakeDriver, b: FakeDriver, name: String = "S", plan: M1Plan = this.plan,
                    during: (M1Session) -> Unit = {}): Pair<Map<String, Any?>, File> {
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession(name)
        val pf = Preflight.run(dir, bytes = 100_000)
        val s = M1Session(plan, mapOf("RX-A" to a, "RX-B" to b), dir, mapOf("run_id" to name, "simulated" to true,
            "identities" to mapOf("RX-A" to mapOf("device_name" to "/dev/bus/usb/001/004"))), pf)
        val t = Thread { Thread.sleep(150); during(s) }.apply { start() }
        val m = s.run()
        t.join()
        System.getProperty("dbx.fixtureOut")?.let { out -> if (name == "FIXTURE") File(tmp.root, name).copyRecursively(File(out, name), true) }
        return m to File(tmp.root, name)
    }

    @Suppress("UNCHECKED_CAST") private fun rec(m: Map<String, Any?>, role: String) =
        ((m["receivers"] as Map<String, Any?>)[role] as Map<String, Any?>)["recording"] as Map<String, Any?>?

    @Test fun `complete session records exact windows of both independent receivers`() {
        val a = FakeDriver(1, rate); val b = FakeDriver(2, rate)
        val (m, d) = run(a, b, "FIXTURE")
        assertEquals(listOf<String>(), m["incomplete_reasons"])
        assertEquals(SessionStatus.COMPLETE, m["status"])
        assertEquals(Triple(rate, 96_000_000, 37), a.configured)
        assertEquals(Triple(rate, 99_000_000, 37), b.configured)
        for ((role, f) in listOf("RX-A" to a, "RX-B" to b)) {
            val r = rec(m, role)!!
            val want = f.expected(20_000, 40_000)
            assertEquals(sha(want), r["sha256"])
            assertTrue(File(d, r["file"] as String).readBytes().contentEquals(want))
            assertEquals(true, r["verified"]); assertEquals(true, r["complete"])
        }
        assertTrue(rec(m, "RX-A")!!["sha256"] != rec(m, "RX-B")!!["sha256"])
        @Suppress("UNCHECKED_CAST") val files = m["files"] as Map<String, Map<String, Any?>>
        assertEquals(setOf("preflight.bin", "rx_A.iq.u8", "rx_B.iq.u8"), files.keys)
        assertTrue(File(d, "manifest.json").isFile && File(d, "session_open.json").isFile)
        assertTrue(a.closed && b.closed)
        assertEquals(M1Session.SCHEMA, m["schema"])
        assertTrue((m["limits_of_evidence"] as List<*>).any { "does NOT prove zero RF sample loss" in it.toString() })
        @Suppress("UNCHECKED_CAST") val der = ((m["receivers"] as Map<String, Map<String, Any?>>)["RX-A"]!!["derived"]) as Map<String, Any?>
        assertEquals(1.0, der["delivered_over_expected"] as Double, 0.001)
    }

    @Test fun `a ring drop inside the window makes the session incomplete with its position`() {
        val a = FakeDriver(1, rate).apply { dropAt = 30_000 }
        val (m, _) = run(a, FakeDriver(2, rate))
        assertEquals(SessionStatus.INCOMPLETE, m["status"])
        val reasons = m["incomplete_reasons"] as List<*>
        assertTrue(reasons.any { "RX-A recording window contains 1 ring drop" in it.toString() })
        assertTrue(reasons.any { "RX-A ring dropped 1 chunk" in it.toString() })
        assertEquals(1, (rec(m, "RX-A")!!["drops_in_window"] as List<*>).size)
        assertEquals(0, (rec(m, "RX-B")!!["drops_in_window"] as List<*>).size)
    }

    @Test fun `a receiver lost mid-stream stops the session in order`() {
        val a = FakeDriver(1, rate).apply { loseAfterBytes = 30_000 }
        val b = FakeDriver(2, rate)
        val (m, _) = run(a, b, plan = plan.copy(streamMs = 5_000))
        assertEquals(SessionStatus.INCOMPLETE, m["status"])
        val reasons = m["incomplete_reasons"].toString()
        assertTrue(reasons, "stopped early: RX-A stream LOST" in reasons)
        assertTrue(reasons, "RX-A recording has 10000 of 40000 bytes" in reasons)
        assertTrue(reasons, "RX-A ended LOST" in reasons)
        assertFalse(reasons, "RX-B ended" in reasons)                  // the other receiver stopped cleanly
        assertTrue(a.closed && b.closed)
    }

    @Test fun `a detach notice (requestStop) ends the session early and says why`() {
        val (m, _) = run(FakeDriver(1, rate), FakeDriver(2, rate), plan = plan.copy(streamMs = 5_000),
                         during = { it.requestStop("receiver /dev/bus/usb/001/004 detached") })
        assertEquals(SessionStatus.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: receiver /dev/bus/usb/001/004 detached"))
    }

    @Test fun `USB transfers ending in error are reported`() {
        val (m, _) = run(FakeDriver(1, rate), FakeDriver(2, rate).apply { usbLost = 3 })
        assertEquals(SessionStatus.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("RX-B lost 3 USB transfer(s)"))
    }

    @Test fun `a stream that does not stop is never closed`() {
        val a = FakeDriver(1, rate).apply { refuseStop = true }
        val (m, _) = run(a, FakeDriver(2, rate))
        assertEquals(SessionStatus.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("RX-A stream thread did not stop"))
        assertFalse(a.closed)
        @Suppress("UNCHECKED_CAST") val ra = (m["receivers"] as Map<String, Map<String, Any?>>)["RX-A"]!!
        assertEquals(false, ra["closed"])
    }

    @Test fun `a configuration failure aborts before streaming and closes both`() {
        val a = FakeDriver(1, rate); val b = FakeDriver(2, rate).apply { failConfigure = true }
        val (m, d) = run(a, b)
        assertEquals(SessionStatus.ABORTED, m["status"])
        assertEquals(true, m["aborted"])
        assertEquals(StreamState.IDLE, a.state)
        assertNull(rec(m, "RX-A"))
        assertTrue(a.closed && b.closed)
        assertTrue(File(d, "manifest.json").isFile)
    }
}
