package org.deltabox.android.m4

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.TestJson
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.FakeRxD
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * BES then VPR end to end on the software receivers: a 2-channel plan with a 400 ms dwell (JVM timing, as the M3 logic
 * tests) gives each channel about 10 repeated slots per receiver in 8 s.  Injected changes: RX-B's amplitude scaled
 * between the baseline and the investigation (a differential change), or both scaled (common mode).
 */
class M4SessionTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000
    private val pass = DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)
    private fun cfg(ms: Long) = DualConfig(base = M21Config(sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400),
        rate = rate, streamMs = ms, recordStartBytes = 12_800, recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
        blockSamples = 640, maxStartLatenessMs = 150)

    private fun run(name: String, a: FakeRxD, b: FakeRxD, an: M4Analysis, ms: Long, during: (DualSweepSession) -> Unit = {}): Pair<Map<String, Any?>, File> {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test"); val dir = t.createSession(name); val pf = Preflight.run(dir, 4096)
        val s = DualSweepSession(cfg(ms), a, b, dir, mapOf("run_id" to name, "simulated" to true,
            "host" to mapOf("app_version" to "test"), "identity_assessment" to mapOf("serial_status" to "DUPLICATE")), pf, CountingSink(2_000),
            pass, DspEngines.KOTLIN, protocol = M4Protocol, analysis = an)
        val th = Thread { Thread.sleep(1_500); during(s) }.apply { start() }
        val m = s.run(); th.join()
        System.getProperty("dbx.fixtureOut")?.let { out -> if (name.startsWith("FIXTURE_M4")) File(tmp.root, name).copyRecursively(File(out, name), true) }
        return m to File(tmp.root, name)
    }

    private fun lines(d: File, f: String) = File(d, f).readLines().map { TestJson.parse(it) as Map<*, *> }
    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>

    private var saved: Pair<Map<String, Any?>, String>? = null
    private fun baseline(name: String = "FIXTURE_M4_BES"): Pair<Map<String, Any?>, String> {
        val an = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN)
        val (m, d) = run(name, FakeRxD(1, rate), FakeRxD(2, rate), an, 8_000)
        saved = an.produced
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertTrue(File(d, M4AudioRecorder.BASELINE_FILE).isFile)
        return saved!!
    }

    @Test fun `BES builds a sealed, reproducible baseline from both receivers - VPR flags only the differential change`() {
        val (bm, bsha) = baseline()
        assertEquals(Bes.SCHEMA, bm["schema"]); assertEquals("bench", (bm["fingerprint"] as Map<*, *>)["setup_label"])
        @Suppress("UNCHECKED_CAST") val freqs = bm["frequencies"] as List<Map<String, Any?>>
        assertEquals(2, freqs.size); assertTrue(freqs.all { it["class"] != "INSUFFICIENT" })
        val bdir = File(tmp.root, "FIXTURE_M4_BES")
        assertEquals(bsha, org.deltabox.android.record.hex(java.security.MessageDigest.getInstance("SHA-256").digest(File(bdir, M4AudioRecorder.BASELINE_FILE).readBytes())))
        val seal = File(bdir, "seal.json").readText()
        for (n in listOf(M4AudioRecorder.BASELINE_FILE, M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.AUDIO_INDEX_FILE, M4AudioRecorder.VAD_FILE))
            assertTrue("$n sealed", seal.contains("\"$n\""))
        val sp = TestJson.parse(File(bdir, "session_plan.json").readText()) as Map<*, *>
        assertEquals("BASELINE", sp["purpose"]); assertEquals("M4-DS1", sp["protocol"])
        // audio evidence: 16-bit samples in stream order, indexed to RX-A bytes and slots
        val idx = lines(bdir, M4AudioRecorder.AUDIO_INDEX_FILE)
        assertEquals(File(bdir, M4AudioRecorder.AUDIO_FILE).length(), 2 * (idx.last()["sample_to"] as Number).toLong())
        assertTrue(idx.zipWithNext().all { (x, y) -> x["sample_to"] == y["sample_from"] })

        // investigation 1: a local carrier at RX-B on 88.3 MHz only (simulated injection; not a localisation): differential
        val inj = 88_300_000; val other = 88_100_000
        val an = M4Analysis(Purpose.INVESTIGATION, "bench", bm, bsha, VadEngines.KOTLIN)
        val (m1, d1) = run("FIXTURE_M4_INV", FakeRxD(1, rate), FakeRxD(2, rate, injectHz = inj, injectAmp = 0.5), an, 4_000)
        assertEquals(m1["incomplete_reasons"].toString(), M2Status.COMPLETE, m1["status"])
        val r1 = lines(d1, M4AudioRecorder.VPR_FILE)
        val shared1 = r1.filter { it["outcome"] != "INCONCLUSIVE" }
        val msg = "results ${r1.map { listOf(it["hz"], it["outcome"], it["z_diff"], it["reasons"]) }}"
        assertTrue(msg, shared1.filter { (it["hz"] as Number).toInt() == inj }.let { s -> s.isNotEmpty() && s.all { it["outcome"] == "POSITIVE" && it["differential"] == true } })
        assertTrue(msg, shared1.filter { (it["hz"] as Number).toInt() == other }.let { s -> s.isNotEmpty() && s.all { it["outcome"] == "NEGATIVE" } })
        val ev = lines(d1, M4AudioRecorder.EVENTS_FILE)
        assertEquals(r1.size, ev.size); assertTrue(ev.all { it["schema"] == DetectorEvent.SCHEMA && (it["evidence"] as List<*>).isNotEmpty() })
        val cand = lines(d1, M4AudioRecorder.CANDIDATES_FILE)
        assertTrue(cand.all { (it["delta_index"] as Map<*, *>)["status"] == "DISABLED" && (it["delta_index"] as Map<*, *>)["score"] == null })
        val sp1 = TestJson.parse(File(d1, "session_plan.json").readText()) as Map<*, *>
        assertEquals(bsha, sp1["baseline_sha256"])

        // investigation 2: the same carrier at BOTH receivers (common mode): recorded, not differential
        val (_, d2) = run("INV2", FakeRxD(1, rate, injectHz = inj, injectAmp = 0.5), FakeRxD(2, rate, injectHz = inj, injectAmp = 0.5), an, 4_000)
        val r2 = lines(d2, M4AudioRecorder.VPR_FILE).filter { it["outcome"] != "INCONCLUSIVE" }
        assertTrue(r2.isNotEmpty() && r2.none { it["differential"] == true } && r2.all { it["outcome"] == "NEGATIVE" })
        assertTrue("${r2.map { listOf(it["hz"], it["z_a"], it["z_b"]) }}", r2.filter { (it["hz"] as Number).toInt() == inj }.all { it["common_mode"] == true })

        // investigation 2b: RX-B attenuated across the band (antenna/cable/gain change): the floor screen makes it inconclusive
        val (m2b, d2b) = run("INV2B", FakeRxD(1, rate), FakeRxD(2, rate, scale = 0.25), an, 4_000)
        assertTrue(lines(d2b, M4AudioRecorder.VPR_FILE).all { it["outcome"] == "INCONCLUSIVE" })
        assertTrue((m2b.sub("analysis")["incompatibilities"] as List<*>).any { it.toString().contains("RX-B noise floor moved") })

        // investigation 3: a different declared setup invalidates the comparison
        val (m3, d3) = run("INV3", FakeRxD(1, rate), FakeRxD(2, rate), an.copy(setupLabel = "antenna moved"), 4_000)
        assertTrue(lines(d3, M4AudioRecorder.VPR_FILE).all { it["outcome"] == "INCONCLUSIVE" })
        assertTrue((m3.sub("analysis")["incompatibilities"] as List<*>).single().toString().startsWith("setup_label"))
    }

    @Test fun `4F4A-M1 - a recorded VPR drops the baseline's excluded visits from its audio history`() {
        val (bm, _) = baseline("M1_BES"); val bdir = File(tmp.root, "M1_BES")   // not exported: must not replace the recorded pair
        val excluded = listOf(3L, 4L, 5L)
        // a derived, simulated baseline: the same session with an exclusion record added (its seal is left for the verifier test to renew)
        val model = LinkedHashMap(bm); model["acquisition_exclusions"] = linkedMapOf("schema" to "deltabox.bes_acquisition_exclusions/1",
            "excluded_slot_count" to excluded.size, "excluded_slots" to excluded.associate { it.toString() to listOf("RX-B: late_callback_second_1 (> 30.0 ms)") })
        val xdir = File(tmp.root, "FIXTURE_M4X_BES"); bdir.copyRecursively(xdir)
        File(xdir, M4AudioRecorder.BASELINE_FILE).writeText(Bes.canonical(model))
        System.getProperty("dbx.fixtureOut")?.let { xdir.copyRecursively(File(it, "FIXTURE_M4X_BES"), true) }
        val h = BaselineHistoryLoader.load(FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test"), model + ("baseline_id" to "FIXTURE_M4X_BES"))
        val an = M4Analysis(Purpose.INVESTIGATION, "bench", model, Bes.sha256(model), VadEngines.KOTLIN, baselineVadRows = h.rows, historyNote = h.note)
        val (m, d) = run("FIXTURE_M4X_INV", FakeRxD(1, rate), FakeRxD(2, rate), an, 4_000)
        val cal = m.sub("analysis")["vpr_calibration"] as Map<*, *>
        assertEquals("deltabox.vpr_calibration/2", cal["version"]); assertEquals("available", cal["audio_history"])
        // expected from the raw rows: analysed visits per frequency, with and without the excluded slots
        val analysed = setOf("VOICE_LIKE", "UNCERTAIN", "NOT_VOICE_LIKE", "SILENT")
        val raw = lines(bdir, M4AudioRecorder.VAD_FILE).filter { it["class"] in analysed }.map { (it["slot"] as Number).toLong() }.filter { it != 0L }.toSet()
        assertEquals(mapOf("model_excluded_slots" to 3, "analysed_visits_removed" to raw.count { it in excluded }), cal["audio_history_exclusions"])
        val seen = lines(d, VprCalibration.FILE).filter { it["audio_history"] != null }
        assertTrue(seen.isNotEmpty())
        for (r in seen) { val ci = if ((r["hz"] as Number).toInt() == 88_100_000) 0L else 1L
            assertEquals(raw.count { it % 2 == ci && it !in excluded }.toLong(), ((r["audio_history"] as Map<*, *>)["analysed"] as Number).toLong()) }
    }

    @Test fun `an interrupted investigation is still sealed with its analysis files`() {
        val (m, d) = run("INT", FakeRxD(1, rate), FakeRxD(2, rate), M4Analysis(Purpose.INVESTIGATION, "bench", vad = VadEngines.KOTLIN), 10_000,
            during = { it.requestStop("operator stop") })
        assertEquals(M2Status.INCOMPLETE, m["status"])
        val seal = File(d, "seal.json").readText()
        for (n in listOf(M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.VPR_FILE, M4AudioRecorder.EVENTS_FILE)) assertTrue("$n", seal.contains("\"$n\""))
        assertTrue(lines(d, M4AudioRecorder.VPR_FILE).all { it["outcome"] == "INCONCLUSIVE" })   // no baseline given
    }
}
