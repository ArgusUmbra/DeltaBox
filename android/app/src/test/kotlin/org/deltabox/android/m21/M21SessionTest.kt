package org.deltabox.android.m21

import org.deltabox.android.m2.Attribution
import org.deltabox.android.m2.AudioSink
import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.FakeRx
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageCheck
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.RetuneResult
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest

/**
 * An M2.1 receiver in software: the M2 FakeRx stream, its clock (System.nanoTime, like FakeRx's stream statistics),
 * retunes stamped on that clock around the real call -- plus [retuneClockOffsetNs], which reproduces a driver whose
 * timestamps come from another clock (the first M2 session: CLOCK_BOOTTIME vs CLOCK_MONOTONIC, 16 080.23 s apart) --
 * and a synthetic control-transfer summary.
 */
class FakeRx21(val inner: FakeRx, private val retuneClockOffsetNs: Long = 0, override val clockDomain: String = "CLOCK_BOOTTIME",
               private val ctrlCount: Long = 14) : M21Receiver, ReceiverDriver by inner {
    var configured = 0; var started = 0
    override fun clockNs(): Long = System.nanoTime()
    override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int) = inner.configure(rate, centerHz, gainTenthDb).also { configured++ }
    override fun start(bufNum: Int, bufLen: Int) { started++; inner.start(bufNum, bufLen) }
    override fun retuneInstrumented(centerHz: Int): InstrumentedRetune {
        val tReq = clockNs()
        val r = inner.retune(centerHz)
        Thread.sleep(2)                                                         // a retune takes time
        val tAck = clockNs()
        val per = (tAck - tReq) / (ctrlCount + 1)
        return InstrumentedRetune(RetuneResult(r.rc, tReq + retuneClockOffsetNs, tAck + retuneClockOffsetNs, r.acceptedAtRequest,
            r.acceptedAtAck, r.deliveredAtRequest, r.deliveredAtAck, r.readbackHz),
            CtrlSummary(ctrlCount, 0, per * ctrlCount, per, per, listOf(0L, 0L, 0L, ctrlCount, 0L, 0L, 0L)))
    }
}

/** an engine that falls behind real time (a stalled consumer) */
class SlowMonitor(private val e: MonitorEngine, private val sleepMs: Long) : MonitorEngine by e {
    override fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit) {
        Thread.sleep(sleepMs); e.feed(iq, off, len, pos, timeOf, emit)
    }
}

class UnderrunSink(override val sampleRate: Int) : AudioSink {
    override fun write(buf: FloatArray, n: Int): Int = n
    override fun underruns(): Int = 3
    override fun routingChanges(): Int = 1
}

class M21SessionTest {
    @get:Rule val tmp = TemporaryFolder()

    private val rate = 64_000
    private val pass = DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)
    private fun cfg(ms: Long = 1_500, pool: Int = 64) = M21Config(rate = rate, streamMs = ms, recordStartBytes = 12_800, recordBytes = 25_600,
        monitorWindowSamples = 6_400, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000, poolChunks = pool)

    private val identities = mapOf(
        "RX-A" to mapOf("device_name" to "/dev/bus/usb/001/004", "device_id" to 1004, "serial" to "00000001"),
        "RX-B" to mapOf("device_name" to "/dev/bus/usb/001/005", "device_id" to 1005, "serial" to "00000001"))

    private fun run(a: FakeRx21, b: FakeRx21, c: M21Config = cfg(), sink: AudioSink? = CountingSink(2_000), name: String = "S",
                    dsp: DspPreflight? = pass, engines: DspEngines = DspEngines.KOTLIN,
                    during: (M21Session) -> Unit = {}): Pair<Map<String, Any?>, File> {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        StorageCheck.onSessionDir(t, dir, c.plannedRecordingBytes, pf)
        val s = M21Session(c, a, b, dir, mapOf("run_id" to name, "simulated" to true, "identities" to identities,
            "identity_assessment" to mapOf("serial_status" to "DUPLICATE")), pf, sink, dsp, engines)
        val th = Thread { Thread.sleep(300); during(s) }.apply { start() }
        val m = s.run(); th.join()
        System.getProperty("dbx.fixtureOut")?.let { out -> if (name.startsWith("FIXTURE_M21")) File(tmp.root, name).copyRecursively(File(out, name), true) }
        return m to File(tmp.root, name)
    }

    private fun rx(seed: Int, offset: Long = 0, domain: String = "CLOCK_BOOTTIME") = FakeRx21(FakeRx(seed, rate), offset, domain)
    private fun sha(f: File) = hex(MessageDigest.getInstance("SHA-256").digest(f.readBytes()))
    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>
    private fun timeline(d: File) = File(d, M21Session.TIMELINE_FILE).readLines().map { TestJson.parse(it) as Map<*, *> }

    @Test fun `complete M2_1 session - one clock, 200 ms dwell, instrumented retunes, initial tune unscored, sealed`() {
        val a = rx(1); val b = rx(2)
        val (m, d) = run(a, b, name = "FIXTURE_M21")
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(M21Session.SCHEMA, m["schema"])
        assertEquals(200, SweepPlan(dwellMs = 200).dwellMs); assertEquals(200, m.sub("sweep")["dwell_ms"])
        assertTrue("RX-B must never be retuned", b.inner.retunes.isEmpty())
        assertTrue("retunes ${a.inner.retunes.size}", a.inner.retunes.size in 5..8)          // 1.5 s at 200 ms
        val rows = timeline(d)
        assertEquals("INITIAL", rows[0]["status"]); assertEquals(a.inner.retunes.size + 1, rows.size)
        for (r in rows.drop(1)) {
            assertEquals(true, r["clock_bracket_ok"]); assertEquals("CLOCK_BOOTTIME", r["clock_domain"])
            val call = (r["t_call_ns"] as Number).toLong(); val req = (r["t_request_ns"] as Number).toLong()
            val ack = (r["t_ack_ns"] as Number).toLong(); val ret = (r["t_return_ns"] as Number).toLong()
            assertTrue(call <= req && req <= ack && ack <= ret)
            assertEquals(14L, (r["ctrl_transfers"] as Number).toLong())
            val late = (r["lateness_ms"] as Number).toDouble()
            assertTrue("lateness $late", late >= 0 && late < 200)                           // one clock: plausible values
        }
        val sw = m.sub("sweep")
        // the initial tune (configuration) is not among the scored retunes
        assertEquals(a.inner.retunes.size, sw["slots_requested"])
        val scored = rows.drop(1).map { (it["retune_ms"] as Number).toDouble() }.sorted()
        assertEquals(scored[minOf(scored.size - 1, (0.99 * (scored.size - 1)).toInt())], sw["retune_ms_p99"] as Double, 1e-9)
        assertTrue((sw["request_lateness_ms_p99"] as Double) < 200)
        val ins = sw["retune_instrumentation"] as Map<*, *>
        assertEquals(14L * a.inner.retunes.size, (ins["ctrl_transfers_total"] as Number).toLong())
        assertEquals(listOf(0L, 0L, 0L, 14L * a.inner.retunes.size, 0L, 0L, 0L), (ins["ctrl_histogram"] as List<*>).map { (it as Number).toLong() })
        assertTrue((ins["host_overhead_ms_p50"] as Double) >= 0)
        val clock = m.sub("clock")
        assertEquals("CLOCK_BOOTTIME", clock["domain"]); assertEquals(true, clock["consistent"]); assertEquals(0L, clock["bracket_violations"])
        assertEquals(true, (m.sub("dsp")["throughput_preflight"] as Map<*, *>)["passed"])
        assertTrue(m.sub("dsp")["monitor_engine"].toString().startsWith("kotlin-reference"))
        // attribution: recomputable from the timeline with the unchanged M2 rule
        val recs = rows.map { r -> SlotRecord((r["slot"] as Number).toLong(), 0, (r["planned_hz"] as Number).toInt(), 0, (r["rc"] as Number).toInt(),
            (r["readback_hz"] as Number).toLong(), 0, 0, 0, (r["accepted_at_request"] as Number).toLong(), (r["accepted_at_ack"] as Number).toLong(),
            0, 0, (r["valid_from_accepted"] as Number).toLong(), SlotStatus.valueOf(r["status"] as String)) }
        val acc = (m.sub("receivers").sub("RX-A")["stats"] as Map<*, *>)["bytes_accepted"] as Long
        assertEquals(sw["valid_attributed_bytes"], Attribution.segments(recs, acc).filter { it.valid }.sumOf { it.to - it.from })
        // RX-B observations: consecutive indices, contiguous complete windows
        val obs = File(d, M21Session.OBS_FILE).readLines().map { TestJson.parse(it) as Map<*, *> }
        assertTrue(obs.size >= 5 && obs.all { it["complete"] == true })
        assertTrue(obs.withIndex().all { (i, o) -> (o["index"] as Number).toInt() == i })
        assertTrue(obs.zipWithNext().all { (x, y) -> x["to_accepted"] == y["from_accepted"] })
        // seal covers every other file; recordings are exact windows of each stream
        val seal = File(d, M21Session.SEAL_FILE).readText()
        for (n in listOf("session_open.json", "storage_check.json", "preflight.bin", "sweep_plan.json", "sweep_timeline.jsonl",
                         "rxb_observations.jsonl", "rx_A.iq.u8", "rx_B.iq.u8", "manifest.json"))
            assertTrue("$n sealed", seal.contains("\"$n\"") && seal.contains(sha(File(d, n))))
        for ((role, f) in listOf("A" to a, "B" to b)) {
            val bytes = File(d, "rx_$role.iq.u8").readBytes()
            assertEquals(25_600, bytes.size); assertTrue(bytes.withIndex().all { (i, v) -> v == f.inner.byteAt(12_800L + i) })
        }
        assertEquals(sha(File(d, M21Session.SEAL_FILE)), m["seal_sha256"])
    }

    @Test fun `regression - the historical 16 080 s clock mismatch is detected, lateness withheld, session not complete`() {
        val offset = 16_080_229_892_930L                                         // first M2 session, slot 1
        val (m, d) = run(rx(1, offset = offset), rx(2), c = cfg(ms = 3_000))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString(), m["incomplete_reasons"].toString().contains("clock_domain_mismatch"))
        val clock = m.sub("clock")
        assertEquals(false, clock["consistent"]); assertTrue((clock["bracket_violations"] as Long) >= 1)
        assertNull("no lateness from mixed clocks", m.sub("sweep")["request_lateness_ms_p99"])
        val r1 = timeline(d)[1]
        assertEquals(false, r1["clock_bracket_ok"])
        assertTrue(((r1["lateness_ms"] as Number).toDouble()) > 16_080_000)          // the raw timestamps are preserved as measured
        assertTrue(File(d, M21Session.SEAL_FILE).isFile)                               // what exists is still sealed
    }

    @Test fun `a receiver on another clock domain is refused before anything is configured`() {
        val a = rx(1); val b = rx(2, domain = "CLOCK_MONOTONIC")
        val (m, d) = run(a, b)
        assertEquals(M2Status.ABORTED, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("refused before acquisition: clock_domain_mismatch"))
        assertEquals(0, a.configured + b.configured + a.started + b.started)
        assertFalse(File(d, "rx_A.iq.u8").exists() && File(d, "rx_A.iq.u8").length() > 0)
        assertTrue(File(d, M21Session.SEAL_FILE).isFile)
    }

    @Test fun `a DSP that cannot keep up refuses acquisition, and so does a missing preflight`() {
        for (dsp in listOf(pass.copy(monitorFactor = 0.35), pass.copy(fmFactor = 2.9), pass.copy(bothCompleted = false), pass.copy(rc = -11), null)) {
            val a = rx(1); val b = rx(2)
            val (m, _) = run(a, b, dsp = dsp, name = "R${dsp?.hashCode() ?: 0}")
            assertEquals(M2Status.ABORTED, m["status"])
            assertTrue(m["incomplete_reasons"].toString(), m["incomplete_reasons"].toString().contains("refused before acquisition: DSP throughput preflight"))
            assertEquals(0, a.configured + b.configured + a.started + b.started)
        }
        assertEquals("RX-B monitor 0.35 x real time < required 3.0", pass.copy(monitorFactor = 0.35).reason)
        assertTrue(pass.passed && !pass.copy(monitorFactor = 2.99).passed && pass.copy(monitorFactor = 3.0).passed)
    }

    @Test fun `a stalled RX-B monitor loses only monitoring input, counted, never raw IQ`() {
        val slow = DspEngines({ r, w, f -> SlowMonitor(KotlinMonitorEngine(r, w, f), 120) }, ::KotlinFmEngine)
        val a = rx(1); val b = rx(2)
        val (m, d) = run(a, b, c = cfg(ms = 2_000, pool = 3), engines = slow)
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        val mon = m.sub("monitor")
        assertTrue("drops ${mon["input_chunks_dropped"]}", (mon["input_chunks_dropped"] as Long) > 0)
        assertTrue(m["degradations"].toString().contains("RX-B monitor input dropped"))
        assertEquals(0L, (m.sub("receivers").sub("RX-B")["stats"] as Map<*, *>)["drop_chunks"])
        val bytes = File(d, "rx_B.iq.u8").readBytes()
        assertEquals(25_600, bytes.size); assertTrue(bytes.withIndex().all { (i, v) -> v == b.inner.byteAt(12_800L + i) })
        // observation records stay consistent: consecutive indices, no overlap, gaps visible as incomplete windows
        val obs = File(d, M21Session.OBS_FILE).readLines().map { TestJson.parse(it) as Map<*, *> }
        assertTrue(obs.withIndex().all { (i, o) -> (o["index"] as Number).toInt() == i })
        assertTrue(obs.zipWithNext().all { (x, y) -> (x["to_accepted"] as Number).toLong() <= (y["from_accepted"] as Number).toLong() })
        assertEquals(mon["incomplete_windows"], obs.count { it["complete"] == false }.toLong())
    }

    @Test fun `audio underruns and a saturated output are reported, never back-pressure acquisition`() {
        val (m1, _) = run(rx(1), rx(2), sink = UnderrunSink(2_000), name = "U")
        assertEquals(3, m1.sub("audio")["output_underruns"]); assertEquals(1, m1.sub("audio")["output_routing_changes"])
        val (m2, d2) = run(rx(1), rx(2), sink = CountingSink(2_000, capacity = 3), name = "V")
        assertEquals(M2Status.COMPLETE, m2["status"])
        assertTrue((m2.sub("audio")["samples_dropped_at_output"] as Long) > 0)
        assertEquals(25_600L, File(d2, "rx_A.iq.u8").length())
    }

    @Test fun `operator stop ends the sweep, both streams and the consumers cleanly`() {
        val (m, _) = run(rx(1), rx(2), c = cfg(ms = 10_000), during = { it.requestStop("operator stop") })
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: operator stop"))
        val r = m.sub("receivers")
        assertEquals(true, r.sub("RX-A")["closed"]); assertEquals(true, r.sub("RX-B")["closed"])
        assertFalse(m["incomplete_reasons"].toString().contains("did not finish"))
    }

    @Test fun `a complete session runs end to end on the native engines (host JNI build)`() {
        val lib = System.getProperty("dbx.hostDspLib")
        org.junit.Assume.assumeTrue("no desktop build of the native DSP (dbx.hostDspLib)", lib != null)
        NativeDsp.loadFrom(lib!!)
        val (m, d) = run(rx(1), rx(2), engines = DspEngines.NATIVE, name = "N")
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertTrue(m.sub("dsp")["monitor_engine"].toString().startsWith("native dbx_dsp/1"))
        assertTrue(m.sub("audio")["engine"].toString().startsWith("native dbx_dsp/1"))
        assertEquals(0L, m.sub("monitor")["input_chunks_dropped"]); assertEquals(0L, m.sub("audio")["input_chunks_dropped"])
        val obs = File(d, M21Session.OBS_FILE).readLines().map { TestJson.parse(it) as Map<*, *> }
        assertTrue(obs.size >= 5 && obs.all { it["complete"] == true })
        assertTrue((m.sub("audio")["samples_written"] as Long) > 0)
    }

    @Test fun `M2_1 keeps the M2 recording plan and the unchanged exclusion`() {
        val c = M21Config()
        assertEquals(200, c.sweep.dwellMs); assertEquals(10, c.sweep.settleMs); assertEquals(SweepPlan().channels, c.sweep.channels)
        assertEquals(2L * 32_768 + 20_480, Attribution.exclusionBytes(c.bufLen, c.rate, c.sweep.settleMs))
        assertEquals(2L * 2 * 1_024_000 * 20, c.plannedRecordingBytes)
        assertEquals(3.0, c.dspRequiredFactor, 0.0)
    }
}
