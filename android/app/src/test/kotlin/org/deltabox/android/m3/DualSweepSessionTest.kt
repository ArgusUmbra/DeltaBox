package org.deltabox.android.m3

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.FakeRx
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m21.CtrlSummary
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.InstrumentedRetune
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Receiver
import org.deltabox.android.m21.M21Session
import org.deltabox.android.m21.TestJson
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageCheck
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.deltabox.android.stream.ConfigReadback
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.RetuneResult
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.security.MessageDigest
import kotlin.math.log10

/**
 * A dual-sweep receiver in software: the M2 FakeRx stream (bytes scaled around mid-scale by [scale], so two receivers
 * differ by a known power), its own clock, an instrumented retune taking [latencyMs], optional failures and an optional
 * clock offset on its retune timestamps.
 */
class FakeRxD(seed: Int, val rate: Int, val latencyMs: Long = 2, val scale: Double = 1.0, val clockOffsetNs: Long = 0,
              override val clockDomain: String = "CLOCK_BOOTTIME", val inner: FakeRx = FakeRx(seed, rate),
              /** M4 tests: a CW carrier (rate/8 offset, amplitude [injectAmp] of full scale) while tuned to [injectHz] */
              val injectHz: Int? = null, val injectAmp: Double = 0.0) : M21Receiver, ReceiverDriver by inner {
    private val switches = java.util.Collections.synchronizedList(ArrayList<Pair<Long, Int>>())     // accepted position -> tuned Hz
    private var readPos = 0L
    var failCalls: Set<Int> = emptySet()
    /** 010N: retune call number -> extra ms inside the call (a slow or hung USB control path) */
    var slowCalls: Map<Int, Long> = emptyMap()
    var configuredHz = 0; var configured = 0; var started = 0
    val retunes = ArrayList<Int>()
    /** 010V: the PLL observation this fake tuner reports for a retune to a frequency (default: none, UNOBSERVED) */
    var pllFor: ((Int) -> org.deltabox.android.m21.PllObservation)? = null
    override fun clockNs() = System.nanoTime()
    override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback {
        configured++; configuredHz = centerHz; return inner.configure(rate, centerHz, gainTenthDb)
    }
    override fun start(bufNum: Int, bufLen: Int) { started++; inner.start(bufNum, bufLen) }
    override fun read(dst: ByteBuffer, timeoutMs: Int): Int {
        val n = inner.read(dst, timeoutMs)
        // FakeRx sleeps while holding its lock when no data is due; pausing here, outside it, lets the retune workers'
        // stats() calls through (the native driver's stats are lock-free atomics, so this models the device, not a fix)
        if (n == 0) Thread.sleep(2)
        if (scale != 1.0) for (i in 0 until n) dst.put(i, (127.5 + ((dst.get(i).toInt() and 0xff) - 127.5) * scale).toInt().toByte())
        if (injectHz != null) {
            val sw = synchronized(switches) { switches.toList() }
            for (i in 0 until n step 2) {
                val p = readPos + i
                val hz = sw.lastOrNull { it.first <= p }?.second ?: configuredHz
                if (hz != injectHz) continue
                val k = p / 2; val ph = 2 * Math.PI * k / 8.0
                for ((j, v) in listOf(Math.cos(ph), Math.sin(ph)).withIndex()) {
                    val b = (dst.get(i + j).toInt() and 0xff) + 127.5 * injectAmp * v
                    dst.put(i + j, b.toInt().coerceIn(0, 255).toByte())
                }
            }
        }
        readPos += n
        return n
    }
    fun byteAt(i: Long): Byte = if (scale == 1.0) inner.byteAt(i) else (127.5 + ((inner.byteAt(i).toInt() and 0xff) - 127.5) * scale).toInt().toByte()

    override fun retuneInstrumented(centerHz: Int): InstrumentedRetune {
        val tReq = clockNs()
        val acc0 = inner.stats()["bytes_accepted"]
        Thread.sleep(latencyMs)
        slowCalls[synchronized(retunes) { retunes.size + 1 }]?.let { Thread.sleep(it) }
        synchronized(retunes) { retunes += centerHz }
        val fail = retunes.size in failCalls
        val r = if (fail) RetuneResult(-5, 0, 0, 0, 0, 0, 0, 0) else inner.retune(centerHz)
        if (!fail) switches += acc0 to centerHz
        val tAck = clockNs()
        val acc1 = inner.stats()["bytes_accepted"]
        return InstrumentedRetune(RetuneResult(if (fail) -5 else r.rc, tReq + clockOffsetNs, tAck + clockOffsetNs, acc0, acc1, acc0, acc1,
            if (fail) 0 else centerHz.toLong()), CtrlSummary(11, 0, (tAck - tReq) * 9 / 10, 1, (tAck - tReq) / 5, listOf(0L, 0L, 0L, 0L, 11L, 0L, 0L),
            pllFor?.invoke(centerHz) ?: org.deltabox.android.m21.PllObservation.UNOBSERVED))
    }
}

class DualSweepSessionTest {
    @get:Rule val tmp = TemporaryFolder()

    private val rate = 64_000
    private val pass = DspPreflight("test: 2 monitors + FM", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)
    // JVM test timing (Windows timer granularity about 15 ms, FakeRx byte generation under its lock) is far noisier than
    // the device (lateness p99 2.35 ms measured in M2.1): the logic tests use a 400 ms dwell and a 150 ms lateness limit;
    // the production values (200 ms, 50 ms) are fixed in DualConfig and M3Protocol and tested in DualOverlapTest
    private fun cfg(ms: Long = 3_000, maxLateMs: Long = 150) = DualConfig(
        base = M21Config(sweep = org.deltabox.android.m2.SweepPlan(dwellMs = 400), rate = rate, streamMs = ms, recordStartBytes = 12_800,
                         recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000), blockSamples = 640, maxStartLatenessMs = maxLateMs)

    private val identities = mapOf("RX-A" to mapOf("device_name" to "/dev/bus/usb/001/004", "serial" to "00000001"),
                                   "RX-B" to mapOf("device_name" to "/dev/bus/usb/001/005", "serial" to "00000001"))

    private fun run(a: FakeRxD, b: FakeRxD, c: DualConfig = cfg(), name: String = "S", dsp: DspPreflight? = pass,
                    during: (DualSweepSession) -> Unit = {}, duringAtMs: Long = 300): Pair<Map<String, Any?>, File> {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        StorageCheck.onSessionDir(t, dir, c.base.plannedRecordingBytes, pf)
        val s = DualSweepSession(c, a, b, dir, mapOf("run_id" to name, "simulated" to true, "identities" to identities,
            "identity_assessment" to mapOf("serial_status" to "DUPLICATE")), pf, CountingSink(2_000), dsp, DspEngines.KOTLIN)
        val th = Thread { Thread.sleep(duringAtMs); during(s) }.apply { start() }
        val m = s.run(); th.join()
        System.getProperty("dbx.fixtureOut")?.let { out -> if (name.startsWith("FIXTURE_M3")) File(tmp.root, name).copyRecursively(File(out, name), true) }
        return m to File(tmp.root, name)
    }

    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>
    private fun lines(d: File, f: String) = File(d, f).readLines().map { TestJson.parse(it) as Map<*, *> }
    private fun sha(f: File) = hex(MessageDigest.getInstance("SHA-256").digest(f.readBytes()))

    @Test fun `both receivers follow one immutable plan, measured overlap, A-B comparison, sealed evidence`() {
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate, scale = 0.5)                  // B: half amplitude = -6.02 dB
        val (m, d) = run(a, b, name = "FIXTURE_M3")
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals("SYNCHRONISED_DUAL_SWEEP", m["mode"]); assertEquals(M3Protocol.SESSION_SCHEMA, m["schema"])
        // the same plan, in order, on BOTH receivers -- nothing fixed, nothing substituted
        val plan = DualPlan(cfg().base.sweep, cfg().base.streamMs)
        assertTrue("retunes ${a.retunes.size}", a.retunes.size in 5..7)
        assertEquals((1..a.retunes.size).map { plan.frequencyOfSlot(it.toLong()) }, a.retunes)
        assertEquals(a.retunes, b.retunes)
        assertEquals(plan.frequencyOfSlot(0), a.configuredHz); assertEquals(plan.frequencyOfSlot(0), b.configuredHz)
        for (role in listOf("A", "B")) {
            val rows = lines(d, "timeline_$role.jsonl")
            assertEquals("INITIAL", rows[0]["status"])
            assertTrue(rows.drop(1).all { it["status"] == "OK" && it["clock_bracket_ok"] == true && it["plan_sha256"] == plan.sha256 })
        }
        val slots = lines(d, DualSweepSession.DUAL_FILE)
        assertEquals(a.retunes.size, slots.size)
        val shared = slots.filter { it["shared_valid"] == true }
        assertTrue("shared ${shared.size}/${slots.size}: ${slots.map { it["invalid_reason"] }}", shared.size >= slots.size - 1)
        for (s in shared) {
            assertTrue((s["overlap_ms"] as Number).toDouble() >= 50); assertTrue((s["a_blocks"] as Number).toInt() >= 3)
            assertEquals(20 * log10(2.0), (s["power_diff_db"] as Number).toDouble(), 0.4)      // A - B = +6.02 dB
            assertTrue(kotlin.math.abs((s["request_skew_ms"] as Number).toDouble()) < 20)
        }
        val dual = m.sub("dual")
        assertEquals(shared.size, dual["shared_valid_slots"])
        assertTrue(dual["overlap_basis"].toString().contains("not sample-accurate"))
        // session plan: the mode is fixed before acquisition and sealed
        val sp = TestJson.parse(File(d, "session_plan.json").readText()) as Map<*, *>
        assertEquals("SYNCHRONISED_DUAL_SWEEP", sp["mode"]); assertEquals(plan.sha256, sp["dual_plan_sha256"])
        assertEquals(M3Protocol.sha256, (m.sub("protocol"))["definition_sha256"])
        // seal: every other file; independent raw IQ of each receiver
        val seal = File(d, "seal.json").readText()
        for (n in listOf("session_open.json", "session_plan.json", "storage_check.json", "preflight.bin", "dual_sweep_plan.json",
                         "timeline_A.jsonl", "timeline_B.jsonl", "blocks_A.jsonl", "blocks_B.jsonl", "dual_slots.jsonl",
                         "rx_A.iq.u8", "rx_B.iq.u8", "manifest.json"))
            assertTrue("$n sealed", seal.contains("\"$n\"") && seal.contains(sha(File(d, n))))
        for ((role, f) in listOf("A" to a, "B" to b)) {
            val bytes = File(d, "rx_$role.iq.u8").readBytes()
            assertEquals(25_600, bytes.size); assertTrue(bytes.withIndex().all { (i, v) -> v == f.byteAt(12_800L + i) })
        }
        assertEquals(sha(File(d, "seal.json")), m["seal_sha256"])
    }

    @Test fun `concurrent retunes with unequal latencies - completion skew is measured, not assumed`() {
        val (m, d) = run(FakeRxD(1, rate, latencyMs = 5), FakeRxD(2, rate, latencyMs = 90))
        assertEquals(M2Status.COMPLETE, m["status"])
        val slots = lines(d, DualSweepSession.DUAL_FILE)
        val skews = slots.map { (it["completion_skew_ms"] as Number).toDouble() }.sorted()
        assertTrue("skew ${skews[skews.size / 2]}", skews[skews.size / 2] in 60.0..110.0)         // B completes ~85 ms later
        val req = slots.map { (it["request_skew_ms"] as Number).toDouble() }
        assertTrue("request skews $req", req.all { kotlin.math.abs(it) < 20 })
        assertTrue(slots.count { it["shared_valid"] == true } >= slots.size - 1)                  // still about 230 ms shared
        val cs = (m.sub("dual")["completion_skew_ms"] as Map<*, *>)
        assertTrue((cs["abs_p50"] as Double) > 60)
    }

    @Test fun `a slow receiver misses slots without backlog, never shifts the plan, and those slots are not shared`() {
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate, latencyMs = 520)
        val (m, d) = run(a, b, c = cfg(ms = 4_000))
        val rowsB = lines(d, "timeline_B.jsonl").drop(1)
        val missed = rowsB.filter { it["status"] == "MISSED_DEADLINE" }
        assertTrue("missed ${missed.size}", missed.isNotEmpty())
        val plan = DualPlan(cfg().base.sweep, 4_000)
        // whatever B executed, it executed its own slot's frequency: no substitution, no queue of stale commands
        for (r in rowsB.filter { it["status"] == "OK" }) assertEquals(plan.frequencyOfSlot((r["slot"] as Number).toLong()), (r["planned_hz"] as Number).toInt())
        assertTrue(b.retunes.size < a.retunes.size)
        val bySlot = lines(d, DualSweepSession.DUAL_FILE).associateBy { (it["slot"] as Number).toLong() }
        for (r in missed) assertEquals(false, bySlot[(r["slot"] as Number).toLong()]?.get("shared_valid"))
        assertTrue(m["degradations"].toString().contains("RX-B: ${missed.size} slot(s) missed"))
        assertEquals(0, (m.sub("sweep").sub("RX-A"))["slots_missed"])
    }

    @Test fun `a receiver tune failure invalidates that slot only, nothing substituted`() {
        val b = FakeRxD(2, rate).apply { failCalls = setOf(3) }
        val (m, d) = run(FakeRxD(1, rate), b)
        val s3 = lines(d, DualSweepSession.DUAL_FILE).first { (it["slot"] as Number).toInt() == 3 }
        assertEquals(false, s3["shared_valid"]); assertTrue(s3["invalid_reason"].toString().contains("RX-B retune failed"))
        assertEquals(null, s3["b_power_dbfs"])
        val row3 = lines(d, "timeline_B.jsonl").first { (it["slot"] as Number).toInt() == 3 }
        assertEquals("RETUNE_FAILED", row3["status"]); assertEquals(null, row3["attributed_hz"])
        assertEquals(M2Status.COMPLETE, m["status"])
        assertTrue(lines(d, DualSweepSession.DUAL_FILE).count { it["shared_valid"] == true } >= 4)
    }

    @Test fun `partial overlap below the minimum and no overlap at all are not synchronised observations`() {
        for ((lat, name) in listOf(300L to "P", 345L to "N")) {                              // shared = 400 - (lat + 74 ms)
            val (_, d) = run(FakeRxD(1, rate), FakeRxD(2, rate, latencyMs = lat), name = name)
            val slots = lines(d, DualSweepSession.DUAL_FILE)
            // the final analysed slot has no next retune: both receivers stay on it until the streams stop (legitimately longer)
            val inner = slots.dropLast(1)
            assertTrue("$name: ${slots.map { it["invalid_reason"] }}", inner.none { it["shared_valid"] == true })
            assertTrue(inner.all { it["invalid_reason"].toString().contains("shared valid time") || it["invalid_reason"].toString().contains("RX-B") })
            if (name == "N") assertTrue(slots.any { (it["overlap_ms"] as Number).toDouble() == 0.0 })
        }
    }

    @Test fun `regression - a clock offset on one receiver is detected and nothing is compared`() {
        val (m, d) = run(FakeRxD(1, rate), FakeRxD(2, rate, clockOffsetNs = 16_080_229_892_930L))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("clock_domain_mismatch: RX-B"))
        assertEquals(false, m.sub("clock")["consistent"])
        assertTrue(File(d, DualSweepSession.DUAL_FILE).readText().isEmpty())
        assertTrue(m.sub("dual")["analysed"].toString().startsWith("not analysed"))
        assertTrue(File(d, "seal.json").isFile)
    }

    @Test fun `a receiver on another clock domain, or a failed DSP preflight, is refused before configuration`() {
        for ((b, dsp) in listOf(FakeRxD(2, rate, clockDomain = "CLOCK_MONOTONIC") to pass, FakeRxD(2, rate) to pass.copy(monitorFactor = 1.2),
                                FakeRxD(2, rate) to null)) {
            val a = FakeRxD(1, rate)
            val (m, _) = run(a, b, dsp = dsp, name = "R${System.nanoTime()}")
            assertEquals(M2Status.ABORTED, m["status"]); assertTrue(m["incomplete_reasons"].toString().contains("refused before acquisition"))
            assertEquals(0, a.configured + b.configured + a.started + b.started)
        }
    }

    @Test fun `receiver disconnect stops both in order and the evidence is sealed`() {
        val b = FakeRxD(2, rate).also { it.inner.loseAfterBytes = 60_000 }
        val (m, d) = run(FakeRxD(1, rate), b, c = cfg(ms = 5_000))
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: RX-B stream LOST"))
        assertTrue(File(d, "seal.json").isFile)
        assertEquals(true, (m.sub("receivers").sub("RX-A"))["closed"])
    }

    @Test fun `cancellation during a retune ends the coordinator, both workers and both streams cleanly`() {
        val (m, _) = run(FakeRxD(1, rate, latencyMs = 250), FakeRxD(2, rate, latencyMs = 250), c = cfg(ms = 10_000),
            during = { it.requestStop("operator stop") }, duringAtMs = 520)
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: operator stop"))
        assertFalse(m["incomplete_reasons"].toString().contains("did not finish"))
        assertEquals(true, (m.sub("receivers").sub("RX-A"))["closed"]); assertEquals(true, (m.sub("receivers").sub("RX-B"))["closed"])
    }

    // ------------------------------------------------------------------ 010V: tuner PLL lock diagnostics
    private val locked = org.deltabox.android.m21.PllObservation(1, true, true, 0x52, 0x52, 0)
    private val retried = org.deltabox.android.m21.PllObservation(2, false, true, 0x50, 0x52, 0)
    private val unlocked = org.deltabox.android.m21.PllObservation(2, false, false, 0x50, 0x50, 0)

    @Test fun `PLL observations are attributed per receiver and slot, warnings stay visible, and the sweep is unchanged`() {
        // the 3 s test plan visits 88.1 ... 89.3 MHz; 88.5 MHz stands in for RX-B's 90.3 MHz retries on hardware
        val a = FakeRxD(1, rate).apply { pllFor = { hz -> if (hz == 88_900_000) org.deltabox.android.m21.PllObservation.UNOBSERVED else locked } }
        val b = FakeRxD(2, rate).apply { pllFor = { hz -> when (hz) { 88_500_000 -> retried; 88_700_000 -> unlocked; else -> locked } } }
        val (m, d) = run(a, b, name = "PLL")
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        for ((role, f) in listOf("RX-A" to "timeline_A.jsonl", "RX-B" to "timeline_B.jsonl")) {
            val rows = lines(d, f).filter { it["status"] == "OK" }
            assertTrue(rows.isNotEmpty())
            for (r in rows) {
                val pll = r["pll"] as Map<*, *>
                assertEquals(role, r["receiver"])
                val hz = (r["planned_hz"] as Number).toInt()
                val want = if (role == "RX-A") (if (hz == 88_900_000) "UNOBSERVED" else "LOCKED")
                           else when (hz) { 88_500_000 -> "LOCKED_AFTER_RETRY"; 88_700_000 -> "NOT_LOCKED"; else -> "LOCKED" }
                assertEquals("$role $hz", want, pll["status"])
                // a retune whose PLL needed the retry, or did not lock, is still a successful retune (rc 0): only the
                // observation shows it -- and an unobserved check is never recorded as locked
                assertEquals(0L, (r["rc"] as Number).toLong())
                if (want == "UNOBSERVED") { assertEquals(null, pll["final_check_locked"]); assertEquals(0L, (pll["lock_checks"] as Number).toLong()) }
            }
            val slots = lines(d, f).map { (it["slot"] as Number).toLong() }
            assertEquals("timeline in slot order", slots.sorted(), slots)
        }
        @Suppress("UNCHECKED_CAST") val pb = (m.sub("sweep")["RX-B"] as Map<String, Any?>)["pll"] as Map<String, Any?>
        @Suppress("UNCHECKED_CAST") val pa = (m.sub("sweep")["RX-A"] as Map<String, Any?>)["pll"] as Map<String, Any?>
        val nRetry = b.retunes.count { it == 88_500_000 }; val nUnl = b.retunes.count { it == 88_700_000 }
        assertTrue(nRetry >= 1 && nUnl >= 1)
        assertEquals(nRetry, pb["locked_after_retry"]); assertEquals(nUnl, pb["not_locked"]); assertEquals(0, pb["unobserved"])
        assertEquals(nRetry, ((pb["retries_by_frequency_hz"] as Map<*, *>)[88_500_000] as Number).toInt())
        assertEquals(nRetry + nUnl, ((pb["retry_slots"] as Map<*, *>)["count"] as Number).toInt())
        assertEquals(0, pa["locked_after_retry"]); assertEquals(0, pa["not_locked"])
        assertEquals(a.retunes.count { it == 88_900_000 }, pa["unobserved"])
        // logging rides on the existing bounded event writer: one event per slot per receiver, none lost or reordered
        val log = m.sub("event_log")
        assertEquals(log["submitted"], log["written"]); assertEquals(0L, (log["lost"] as Number).toLong())
        assertEquals(0L, (log["reordered_events"] as Number).toLong())
        // the same plan, the same gains: a run without observations retunes to the same frequencies in the same order
        val a0 = FakeRxD(1, rate); val b0 = FakeRxD(2, rate)
        val (m0, _) = run(a0, b0, name = "PLL0")
        val n = minOf(a.retunes.size, a0.retunes.size)
        assertEquals(a0.retunes.take(n), a.retunes.take(n)); assertEquals(b0.retunes.take(n), b.retunes.take(n))
        for (role in listOf("RX-A", "RX-B"))
            assertEquals(((m0.sub("receivers")[role] as Map<*, *>)["readback"] as Map<*, *>)["tuner_gain_tenth_db"],
                         ((m.sub("receivers")[role] as Map<*, *>)["readback"] as Map<*, *>)["tuner_gain_tenth_db"])
        // evidence integrity: the seal covers the timelines that carry the observations
        @Suppress("UNCHECKED_CAST") val seal = TestJson.parse(File(d, "seal.json").readText()) as Map<String, Any?>
        @Suppress("UNCHECKED_CAST") val covers = seal["covers"] as Map<String, Map<String, Any?>>
        for (f in listOf("timeline_A.jsonl", "timeline_B.jsonl")) assertEquals(sha(File(d, f)), covers.getValue(f)["sha256"])
    }

    /** 010W DIAG-W1: the unchanged session with an explicit sequence, continuous recording from byte 0 and its protocol */
    @Test fun `DIAG-W1 style sequence plan - both receivers follow the sequence, raw IQ from byte 0, tuner_state in every row`() {
        val seq = listOf(90_300_000, 90_500_000, 90_700_000)
        val c = DualConfig(base = M21Config(sweep = org.deltabox.android.m2.SweepPlan(startHz = 90_300_000, stopHz = 90_700_000, dwellMs = 400),
            rate = rate, streamMs = 3_000, recordStartBytes = 0, recordBytes = 2L * rate * 2, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640, maxStartLatenessMs = 150, sequenceHz = seq)
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate)
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession("FIXTURE_DIAG_W1")
        val pf = Preflight.run(dir, 4096)
        StorageCheck.onSessionDir(t, dir, c.base.plannedRecordingBytes, pf)
        val m = DualSweepSession(c, a, b, dir, mapOf("run_id" to "DIAG", "simulated" to true, "identities" to identities,
            "identity_assessment" to mapOf("serial_status" to "DUPLICATE"),
            "diagnostic" to org.deltabox.android.diag.DiagW1Protocol.declarations("W1-A", "Dongle 1", "Dongle 2", "UNSPECIFIED", identities)),
            pf, CountingSink(2_000), pass, DspEngines.KOTLIN, protocol = org.deltabox.android.diag.DiagW1Protocol).run()
        val d = File(tmp.root, "FIXTURE_DIAG_W1")
        System.getProperty("dbx.fixtureOut")?.let { out -> d.copyRecursively(File(out, "FIXTURE_DIAG_W1"), true) }
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals("DIAG-W1", (m.sub("protocol"))["id"]); assertEquals(org.deltabox.android.diag.DiagW1Protocol.sha256, m.sub("protocol")["definition_sha256"])
        assertEquals(seq[0], a.configuredHz)
        assertEquals((1..a.retunes.size).map { seq[it % seq.size] }, a.retunes); assertEquals(a.retunes, b.retunes)
        val plan = TestJson.parse(File(d, DualSweepSession.PLAN_FILE).readText()) as Map<*, *>
        assertEquals(seq, (plan["sequence_hz"] as List<*>).map { (it as Number).toInt() })
        for (role in listOf("A", "B")) {
            val rows = lines(d, "timeline_$role.jsonl")
            assertTrue(rows.drop(1).all { r -> (r["tuner_state"] as Map<*, *>)["schema"] == org.deltabox.android.m21.TunerStateObservation.SCHEMA })
            assertEquals(rows.map { (it["slot"] as Number).toInt() / seq.size }, rows.map { (it["cycle"] as Number).toInt() })
        }
        for ((role, f) in listOf("A" to a, "B" to b)) {
            val bytes = File(d, "rx_$role.iq.u8").readBytes()
            assertEquals((2L * rate * 2).toInt(), bytes.size); assertTrue(bytes.withIndex().all { (i, v) -> v == f.byteAt(i.toLong()) })
        }
        assertTrue(File(d, "session_open.json").readText().contains("\"diagnostic\""))
        assertTrue((m.sub("sweep").sub("RX-A"))["tuner_state"] is Map<*, *>)
    }
}

/** Mode 2 (secondary): the M2.1 engine with an operator-selected RX-B frequency. */
class Mode2FixedMonitorTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000
    private val pass = DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)

    private fun run(fixedHz: Int, name: String): Triple<Map<String, Any?>, File, Pair<FakeRxD, FakeRxD>> {
        val c = M21Config(rate = rate, streamMs = 1_500, recordStartBytes = 12_800, recordBytes = 25_600, monitorWindowSamples = 6_400,
                          fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000, rxbCenterHz = fixedHz)
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession(name); val pf = Preflight.run(dir, 4096)
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate)
        val m = M21Session(c, a, b, dir, mapOf("run_id" to name, "simulated" to true), pf, CountingSink(2_000), pass, DspEngines.KOTLIN).run()
        return Triple(m, File(tmp.root, name), a to b)
    }

    @Test fun `RX-B stays on the operator-selected frequency, recorded in the sealed session plan`() {
        val (m, d, rx) = run(145_000_000, "F")
        assertEquals(M2Status.COMPLETE, m["status"])
        assertEquals(145_000_000, rx.second.configuredHz); assertTrue(rx.second.retunes.isEmpty())
        assertTrue(rx.first.retunes.isNotEmpty())
        val sp = TestJson.parse(File(d, "session_plan.json").readText()) as Map<*, *>
        assertEquals("SWEEP_PLUS_FIXED_MONITOR", sp["mode"]); assertEquals(145_000_000L, (sp["rx_b_fixed_hz"] as Number).toLong())
        assertTrue(File(d, "seal.json").readText().contains("\"session_plan.json\""))
    }

    @Test fun `an untunable fixed frequency is refused before anything is configured`() {
        val (m, _, rx) = run(10_000_000, "G")
        assertEquals(M2Status.ABORTED, m["status"])
        assertTrue(m["incomplete_reasons"].toString().contains("RX-B fixed frequency"))
        assertEquals(0, rx.first.configured + rx.second.configured)
    }
}

