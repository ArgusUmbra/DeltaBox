package org.deltabox.android.m5

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.M4Protocol
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** 011A-M1.5: scan_config/1, the offline scheduler and the coverage preview (no receiver, no acquisition) */
class ScanConfigTest {
    private val band = Envelope.BAND
    private fun manual(ch: List<Int>, dwell: Int, ms: Long, rv: Revisit = Revisit.COVERAGE_FIRST) =
        ScanConfig(ScanMode.MANUAL, ch, dwell, ms, revisit = rv)
    private fun deep(ch: List<Int>, dwell: Int, reps: Int = 1, rv: Revisit = Revisit.COVERAGE_FIRST) =
        ScanConfig(ScanMode.DEEP, ch, dwell, repeats = reps, revisit = rv)
    private fun near(a: Double, b: Double, tol: Double = 0.11) = assertTrue("$a vs $b", Math.abs(a - b) <= tol)

    // ------------------------------------------------------------------------------------------- legacy preset
    @Test fun `quick survey is exactly the validated M4 BES configuration`() {
        val legacy = DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS))
        val q = ScanConfig.QUICK_SURVEY.legacyDualConfig()
        assertEquals(legacy, q)
        assertEquals(legacy.plan.sha256, q.plan.sha256)
        val s = Scheduler.schedule(ScanConfig.QUICK_SURVEY)!!
        assertEquals(legacy.plan.slots, s.size)
        assertEquals(900, s.size)
        s.forEach { assertEquals(legacy.plan.frequencyOfSlot(it.k.toLong()), it.hz); assertEquals(legacy.plan.startOffsetNs(it.k.toLong()) / 1_000_000, it.startMs) }
        val p = Coverage.preview(ScanConfig.QUICK_SURVEY)
        assertEquals(Grade.VALIDATED, p.grade); assertTrue(p.warnings.isEmpty())
        assertEquals(100, p.covered); assertEquals(100, p.baselineEligible); near(p.storageMb.value!!, 121.5)
        assertTrue(p.perChannel.values.all { it.visits == 9 && it.separatedVisits == 9 })
    }

    @Test fun `quick survey is locked`() {
        assertFalse(ScanConfig(ScanMode.QUICK_SURVEY, dwellMs = 300).problems().isEmpty())
        assertEquals(Grade.BLOCKED, Coverage.preview(ScanConfig(ScanMode.QUICK_SURVEY, streamMs = 420_000)).grade)
        assertEquals(ScanConfig.QUICK_SURVEY, ScanForm.parse(FormFields(ScanMode.QUICK_SURVEY, "99.1", "999", "5")).config)
        assertTrue(runCatching { manual(band, 200, 60_000).legacyDualConfig() }.isFailure)
    }

    // --------------------------------------------- parity with scripts/bes_planner.py (out/scenarios_v2.json)
    @Test fun `golden scenarios match the Python planner`() {
        data class G(val c: ScanConfig, val req: List<Int>?, val rxb: Boolean, val grade: Grade, val covered: Int, val visits: IntRange,
                     val indep: IntRange, val eligible: Int, val storage: Double)
        val five = listOf(5, 27, 55, 83, 96).map { band[it] }; val ten = (0 until 100 step 10).map { band[it] }
        val cases = listOf(
            G(manual(band, 200, 420_000), null, false, Grade.PROVISIONAL, 100, 21..21, 21..21, 100, 163.2),
            G(manual(band, 200, 420_000, Revisit.DEPTH_FIRST), null, false, Grade.PROVISIONAL, 100, 21..21, 1..1, 0, 163.2),
            G(manual(band, 20_000, 420_000), band, false, Grade.PROVISIONAL, 21, 0..1, 0..1, 0, 156.5),
            G(deep(five, 20_000), null, false, Grade.PROVISIONAL, 5, 1..1, 1..1, 0, 106.1),
            G(deep(five, 20_000, 3), null, false, Grade.PROVISIONAL, 5, 3..3, 3..3, 0, 137.6),
            G(deep(band, 20_000), null, false, Grade.PROVISIONAL, 100, 1..1, 1..1, 0, 405.3),
            G(ScanConfig(ScanMode.HYBRID, ten, 20_000, surveyMs = 180_000), null, false, Grade.PROVISIONAL, 100, 9..10, 9..10, 100, 153.0),
            G(manual(band, 200, 3_600_000), null, false, Grade.PROVISIONAL, 100, 180..180, 180..180, 100, 714.7),
            G(manual(band, 200, 3_600_000), null, true, Grade.PROVISIONAL, 100, 180..180, 180..180, 100, 975.1),
            G(manual(band, 150, 180_000), null, false, Grade.PROVISIONAL, 100, 12..12, 12..12, 100, 122.5),
            G(manual(band, 100, 180_000), null, false, Grade.BLOCKED, 100, 18..18, 18..18, 100, 124.4))
        for (g in cases) {
            val p = Coverage.preview(g.c, g.req, g.rxb)
            val v = p.perChannel.values
            assertEquals(g.c.mode.name, g.grade, p.grade)
            assertEquals(g.covered, p.covered); assertEquals(g.eligible, p.baselineEligible)
            assertEquals(g.visits, v.minOf { it.visits }..v.maxOf { it.visits })
            assertEquals(g.indep, v.minOf { it.separatedVisits }..v.maxOf { it.separatedVisits })
            near(p.storageMb.value!!, g.storage)
        }
        val w = Coverage.preview(manual(band, 20_000, 420_000), band).warnings
        assertTrue(w.any { "79 of 100 requested channels get no dwell" in it })
        near(Coverage.preview(manual(band, 200, 3_600_000), rxBAudio = true).dspLoadOneCore.value!!, 0.252, 0.001)
    }

    // ------------------------------------------------------------------------------- frequencies and ordering
    @Test fun `frequency lists and ranges`() {
        assertEquals(band, FrequencySpec.parse("88.1-107.9/0.2"))
        assertEquals(band, FrequencySpec.parse("88.1-107.9"))
        assertEquals(listOf(99_100_000, 104_700_000, 88_700_000), FrequencySpec.parse("99.1, 104.7; 88.7"))
        assertEquals(listOf(100_000_000, 100_500_000, 101_000_000), FrequencySpec.parse("100-101/0.5"))
        assertTrue(runCatching { FrequencySpec.parse("101-100") }.isFailure)
        assertTrue(runCatching { FrequencySpec.parse("88.1-88.4/0.2") }.isFailure)        // not whole steps
        assertFalse(ScanConfig(ScanMode.DEEP, listOf(99_100_000, 99_100_000), 20_000).problems().isEmpty())
        assertFalse(ScanConfig(ScanMode.DEEP, listOf(2_000_000_000), 20_000).problems().isEmpty())
    }

    @Test fun `frequency ordering`() {
        val ch = band.take(10)
        assertEquals(ch.reversed(), Scheduler.order(ch.shuffled(java.util.Random(1)), ScanOrder.DESCENDING, 0))
        val il = Scheduler.order(ch, ScanOrder.INTERLEAVED, 0)
        assertEquals(ch.sorted(), il.sorted())
        assertTrue(il.zipWithNext().all { (a, b) -> Math.abs(a - b) > 200_000 })
        assertEquals(Scheduler.order(ch, ScanOrder.SHUFFLED, 7), Scheduler.order(ch, ScanOrder.SHUFFLED, 7))
        assertEquals(listOf(band[3], band[1]), Scheduler.schedule(deep(listOf(band[3], band[1]), 20_000))!!.map { it.hz })   // DEEP keeps order
        assertEquals(listOf(band[1], band[3]), Scheduler.schedule(manual(listOf(band[3], band[1]), 200, 400))!!.map { it.hz })
    }

    // --------------------------------------------------------------- duration, retunes, revisits, early stop
    @Test fun `duration and retune overhead accounting`() {
        val q = Coverage.preview(ScanConfig.QUICK_SURVEY)
        assertEquals(180_000L, q.streamMs); near(q.retuneExcludedMs, 900 * 74.0, 1e-9); near(q.usableFraction, 0.63, 1e-9)
        val p = Coverage.preview(manual(band.take(3), 300, 1_000))
        assertEquals(100L, p.unusedMs); assertTrue(p.warnings.any { "100 ms of the requested duration is unused" in it })
        val h = Scheduler.schedule(ScanConfig(ScanMode.HYBRID, listOf(band[3], band[7]), 20_000, surveyMs = 20_000))!!
        assertEquals(listOf(20_000L, 40_000L), h.filter { it.phase == "deep" }.map { it.startMs })    // contiguous timeline
        assertTrue(h.zipWithNext().all { (a, b) -> b.startMs == a.startMs + a.dwellMs })
    }

    @Test fun `revisit intervals for coverage-first and depth-first`() {
        val cf = Coverage.preview(manual(band.take(10), 200, 20_000)).perChannel.values
        val df = Coverage.preview(manual(band.take(10), 200, 20_000, Revisit.DEPTH_FIRST)).perChannel.values
        assertTrue(cf.all { it.visits == 10 && it.revisitGap!!.medianMs == 2_000L && it.separatedVisits == 10 })
        assertTrue(df.all { it.visits == 10 && it.revisitGap!!.medianMs == 200L && it.separatedVisits == 1 })
    }

    @Test fun `early stop reports a partial scan that is never baseline-eligible`() {
        val t = Coverage.truncate(ScanConfig.QUICK_SURVEY, 10_100)
        assertEquals("PARTIAL", t.status); assertEquals(50, t.completedSlots); assertEquals(50, t.cutSlot!!.k)
        assertEquals(100L, t.cutRanMs); assertEquals(50, t.neverVisited.size); assertEquals(0, t.baselineEligible)
        assertTrue("never" in t.baselineUse)
        assertEquals("COMPLETE", Coverage.truncate(ScanConfig.QUICK_SURVEY, 180_000).status)
        assertNull(Coverage.truncate(ScanConfig.QUICK_SURVEY, 180_000).cutSlot)
    }

    @Test fun `storage beyond what is free is blocked`() {
        val big = manual(band, 200, 3_600_000)
        assertEquals(Grade.PROVISIONAL, Coverage.preview(big, freeMb = 100_000.0).grade)
        val p = Coverage.preview(big, freeMb = 1_000.0)
        assertEquals(Grade.BLOCKED, p.grade); assertTrue(p.warnings.any { "needs 1429 MB free" in it })
    }

    @Test fun `incompatible baseline and VPR coverage is never silent`() {
        val keys = mapOf("rate" to 1_024_000, "gain_a" to 37, "gain_b" to 37, "fft" to 1024, "settle_ms" to 10)
        val vpr = Coverage.preview(manual(band, 200, 60_000))
        assertEquals("COMPATIBLE", Compatibility.check(Coverage.preview(ScanConfig.QUICK_SURVEY), vpr, keys, keys).verdict)
        val d = Compatibility.check(Coverage.preview(deep(band.take(5), 20_000, 6)), vpr, keys, keys)
        assertEquals("REFUSED", d.verdict); assertEquals(5, d.comparable)
        assertEquals("the baseline never observed this channel", d.perChannel.getValue(band[50]).reason)
        assertEquals("PARTIAL", Compatibility.check(Coverage.preview(manual(band.take(60), 200, 180_000)), vpr, keys, keys).verdict)
        val g = Compatibility.check(Coverage.preview(ScanConfig.QUICK_SURVEY), vpr, keys, keys + ("gain_b" to 40))
        assertEquals("REFUSED", g.verdict); assertTrue("gain_b" in g.perChannel.getValue(band[0]).reason)
        val df = Compatibility.check(Coverage.preview(manual(band, 200, 420_000, Revisit.DEPTH_FIRST)), vpr, keys, keys)
        assertEquals("REFUSED", df.verdict)                         // back-to-back dwells are one separated visit
    }

    // ------------------------------------------------------------------------------------------- form + flags
    @Test fun `form fields to configuration`() {
        val m = ScanForm.parse(FormFields(ScanMode.MANUAL, "88.1-107.9/0.2", "420", "20000"))
        assertEquals(manual(band, 20_000, 420_000), m.config); assertTrue(m.errors.isEmpty())
        assertTrue(ScanForm.parse(FormFields(ScanMode.MANUAL, "88.1-107.9", "abc", "200")).errors.any { "duration" in it })
        assertTrue(ScanForm.parse(FormFields(ScanMode.DEEP, "", dwellMs = "20000")).errors.contains("no channels"))
        val h = ScanForm.parse(FormFields(ScanMode.HYBRID, "99.1, 104.7", dwellMs = "20000", repeats = "2"))
        assertEquals(ScanConfig(ScanMode.HYBRID, listOf(99_100_000, 104_700_000), 20_000, repeats = 2, surveyMs = 180_000), h.config)
        val text = ScanForm.describe(Coverage.preview(h.config!!), null)
        assertTrue("[MEASURED]" in text && "[ESTIMATE]" in text && "[NOT_MEASURED]" in text && "PREVIEW ONLY" in text)
    }

    @Test fun `feature flags default off`() {
        val mem = HashMap<String, Boolean>()
        val f = M5Flags(object : FlagStore { override fun get(key: String) = mem[key]; override fun put(key: String, value: Boolean) { mem[key] = value } })
        assertTrue(M5Flags.ALL.none { f.enabled(it) })
        f.set(M5Flags.BES_MODES, true); assertTrue(f.enabled(M5Flags.BES_MODES)); assertFalse(f.enabled(M5Flags.ALLOW_PROVISIONAL))
        assertTrue(runCatching { f.enabled("connect_acquisition") }.isFailure)
        assertEquals("deltabox_m5_flags", M5Flags.FILE)
    }

    @Test fun `the m5 package references no acquisition path`() {
        val dir = File("src/main/kotlin/org/deltabox/android/m5")
        assertTrue(dir.isDirectory)
        val forbidden = listOf("DualSweepSession(", "NativeRtlSdr", "SessionService", "startForegroundService", "rtlsdr_", "configure(")
        dir.listFiles()!!.filter { it.name.endsWith(".kt") }.forEach { f ->
            val src = f.readText()
            forbidden.forEach { assertFalse("${f.name} references $it", it in src) }
        }
    }
}
