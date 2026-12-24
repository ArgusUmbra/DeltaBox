package org.deltabox.android.m4

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.FakeRxD
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Json
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest

/**
 * 010Q: the baseline gate applies every M4-DS1 acceptance criterion as the independent verifier does.  010P's BES
 * (RX-B max callback gap 32.2 ms, no sample lost) was promoted by gate 1; gate 2 refuses it with the verifier's own
 * criterion name, agrees with the verifier on the three hardware sessions, and exports single-field variants of a
 * session for the Python verifier to grade the same way (tests/unit/test_android_m42_gate_consistency.py).
 */
class AcceptanceGateTest {
    @get:Rule val tmp = TemporaryFolder()
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(cfg, mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)), "home-bench-v3x2", "0.4.2-m4")
    private val model: Map<String, Any?> = linkedMapOf("schema" to Bes.SCHEMA, "rules" to Bes.RULES, "baseline_id" to "B",
        "created" to "2026-11-10T18:00:00Z", "fingerprint" to fp, "class_counts" to mapOf("INSUFFICIENT" to 0, "OCCUPIED" to 34, "QUIET" to 36),
        "frequencies" to (0 until 100).map { mapOf("hz" to 88_100_000 + it * 200_000) })
    private val good = GateFixtures.manifest("B", fp)

    @Test fun `a valid session without lost samples is promoted - every criterion holds`() {
        assertEquals(emptyList<String>(), BaselineGate.evaluate(good, model))
        val r = DualAcceptance.evaluate(good, 200)
        assertEquals("M4-DS1", r.protocol)
        assertEquals(listOf("RX-A", "RX-B", "synchronisation", "audio", "dsp", "session"), r.criteria.keys.toList())
        assertEquals(14, r.criteria.getValue("RX-B").size)
        assertTrue(r.criteria.values.all { g -> g.values.all { it } })
    }

    @Test fun `a callback gap over 30 ms refuses the baseline although no sample was lost - 010P`() {
        val gap = GateFixtures.set(good, listOf("receivers", "RX-B", "stats", "max_callback_gap_ns"), 32_217_977L)
        assertEquals(listOf("acquisition criterion RX-B: max_callback_gap_le_30ms (32.218 ms)"), BaselineGate.evaluate(gap, model))
        assertEquals(emptyList<String>(), BaselineGate.evaluate(GateFixtures.set(good, listOf("receivers", "RX-B", "stats", "max_callback_gap_ns"),
            30_000_000L), model))                                                   // the unchanged limit itself passes
        val r = BaselineRegistry(tmp.root).consider(gap, model, Bes.sha256(model))
        assertEquals("INVALID", r["status"]); assertEquals(false, r["active"]); assertEquals(BaselineGate.VERSION, r["gate"])
    }

    @Test fun `each acquisition criterion the verifier applies refuses on its own`() {
        val expected = mapOf("drop_chunks" to "RX-A: no_ring_drops", "xfer_lost" to "RX-A: no_usb_transfer_loss",
            "submit_failures" to "RX-B: no_usb_transfer_loss", "state_name" to "RX-B: clean_stop",
            "delivered_over_expected" to "RX-A: delivered_over_expected_ge_0.999", "verified" to "RX-B: recording_complete_and_verified",
            "stopped" to "RX-A: clean_stop", "monitor_input_chunks_dropped" to "RX-B: no_monitor_input_loss",
            "input_chunks_dropped" to "audio: no_dsp_input_loss", "samples_written" to "audio: written_ge_90pct_of_produced",
            "passed" to "dsp: preflight_passed_both_monitors_and_fm", "status" to "session: status_complete")
        for ((path, v) in GateFixtures.MUTATIONS) {
            val p = DualAcceptance.evaluate(GateFixtures.set(good, path, v), 200).problems
            expected[path.last()]?.let { assertTrue("$path=$v: $p", it in p) }
        }
        // the other figures the manifest carries
        fun probs(path: List<String>, v: Any?) = DualAcceptance.evaluate(GateFixtures.set(good, path, v), 200).problems
        assertEquals(listOf("RX-A: no_missed_slots"), probs(listOf("sweep", "RX-A", "slots_missed"), 1L))
        assertEquals(listOf("RX-B: no_failed_retunes"), probs(listOf("sweep", "RX-B", "slots_failed"), 1L))
        assertEquals(listOf("RX-A: request_lateness_p99_le_20ms"), probs(listOf("sweep", "RX-A", "request_lateness_ms_p99"), 20.5))
        assertEquals(listOf("RX-A: slots_executed_ge_95pct"), probs(listOf("sweep", "RX-A", "slots_executed"), 849L))
        assertEquals(listOf("RX-B: no_incomplete_blocks"), probs(listOf("sweep", "RX-B", "blocks_incomplete"), 1L))
        assertEquals(listOf("synchronisation: shared_valid_slots_ge_90pct"), probs(listOf("dual", "shared_valid_fraction"), 0.89))
        assertEquals(listOf("synchronisation: median_overlap_ge_80ms"), probs(listOf("dual", "overlap_ms_p50"), 79.9))
        // aborted, or an inconsistent clock: no dual analysis exists, so no synchronisation criterion can pass (as the verifier)
        val ab = probs(listOf("aborted"), true)
        assertTrue(ab.toString(), "session: not_aborted" in ab && ab.count { it.startsWith("synchronisation:") } == 4)
        // an unregistered protocol: nothing can be applied
        val unreg = DualAcceptance.evaluate(good + ("protocol" to mapOf("definition_sha256" to "0".repeat(64))), 200)
        assertTrue(unreg.problems.single().contains("is not registered"))
    }

    @Test fun `a simulated session is never a baseline, whatever its figures`() {
        assertTrue(BaselineGate.evaluate(good + ("simulated" to true), model).single().startsWith("simulated session"))
    }

    // ------------------------------------------------------------------ the three hardware sessions (read-only evidence)
    private fun hw(path: String) = File(GateFixtures.PROCESSED, path)

    @Test fun `app and verifier agree on every criterion of the M3 PASS, the 010N stuck sweep, the 010P gap and the 010R PASS`() {
        val cases = listOf(
            "phase8_task010k_m3_first_hw/transfer/20261109_000007_android_m3" to "phase8_task010k_m3_first_hw/m3_verification.json",
            "phase8_task010n_m4_first_hw/transfer/20261110_000003_android_m4_bes" to "phase8_task010n_m4_first_hw/verify_dual_m4_bes.json",
            "phase8_task010p_m41_bes_hw/transfer/20261110_000005_android_m4_bes" to "phase8_task010p_m41_bes_hw/verify_dual_m41_bes.json",
            "phase8_task010r_m42_bes_hw/transfer/20261110_000008_android_m4_bes" to "phase8_task010r_m42_bes_hw/verify_dual_m42_bes.json")
        assumeTrue("hardware evidence not present", cases.all { (d, v) -> hw("$d/manifest.json").isFile && hw(v).isFile })
        for ((d, v) in cases) {
            val app = DualAcceptance.evaluate(GateFixtures.json(hw("$d/manifest.json")), 200)
            val ver = GateFixtures.json(hw(v))
            assertEquals(d, ver["criteria"], app.criteria)
            assertEquals(d, (ver["problems"] as List<*>).filter { p -> app.criteria.keys.any { p.toString().startsWith("$it: ") } }, app.problems)
        }
    }

    @Test fun `gate 2 refuses the 010P baseline that gate 1 promoted, for the verifier's reason only`() {
        val d = hw("phase8_task010p_m41_bes_hw/transfer/20261110_000005_android_m4_bes")
        assumeTrue("010P evidence not present", File(d, "seal.json").isFile)
        val m = GateFixtures.json(File(d, "manifest.json")) +
            ("seal_sha256" to hex(MessageDigest.getInstance("SHA-256").digest(File(d, "seal.json").readBytes())))
        val b = GateFixtures.json(File(d, "bes_baseline.json"))
        assertEquals(listOf("acquisition criterion RX-B: max_callback_gap_le_30ms (32.218 ms)"), BaselineGate.evaluate(m, b))
        val n = hw("phase8_task010n_m4_first_hw/transfer/20261110_000003_android_m4_bes")
        if (File(n, "manifest.json").isFile) {
            val why = BaselineGate.evaluate(GateFixtures.json(File(n, "manifest.json")) + ("seal_sha256" to "x"), GateFixtures.json(File(n, "bes_baseline.json")))
            assertTrue(why.toString(), why.any { it.startsWith("acquisition criterion RX-A: no_missed_slots (413)") } &&
                why.any { it.startsWith("coverage: 100/100") })
        }
    }

    // ------------------------------------------------------------------ export for the Python verifier
    @Test fun `single-field variants of a session are graded here and exported for the verifier`() {
        val out = System.getProperty("dbx.fixtureOut")
        assumeTrue("DELTABOX_FIXTURE_OUT not set", out != null)
        val rate = 64_000
        val c = DualConfig(base = M21Config(sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400), rate = rate,
            streamMs = 4_000, recordStartBytes = 12_800, recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640, maxStartLatenessMs = 150)
        val name = "FIXTURE_M42_GATE"
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession(name)
        DualSweepSession(c, FakeRxD(1, rate), FakeRxD(2, rate), dir, mapOf("run_id" to name, "simulated" to true,
            "host" to mapOf("app_version" to "test")), Preflight.run(dir, 4096), CountingSink(2_000),
            DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0), DspEngines.KOTLIN, protocol = M4Protocol,
            analysis = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN)).run()
        val base = GateFixtures.json(File(tmp.root, "$name/manifest.json"))
        val cases = (listOf(emptyList<String>() to null) + GateFixtures.MUTATIONS).map { (path, v) ->
            val m = if (path.isEmpty()) base else GateFixtures.set(base, path, v)
            linkedMapOf("path" to path, "value" to v, "app_criteria" to DualAcceptance.evaluate(m, 400).criteria)
        }
        val target = File(out, name); target.deleteRecursively()
        File(tmp.root, name).copyRecursively(target, true)
        File(out, "m42_gate_cases.json").writeText(Json.write(mapOf("session" to name, "dwell_ms" to 400, "acceptance" to DualAcceptance.VERSION,
            "manifest_sha256" to hex(MessageDigest.getInstance("SHA-256").digest(File(target, "manifest.json").readBytes())), "cases" to cases)))
    }
}
