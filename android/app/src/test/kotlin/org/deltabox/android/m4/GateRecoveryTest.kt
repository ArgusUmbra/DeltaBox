package org.deltabox.android.m4

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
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
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant

/**
 * 010S: the gate decides on the manifest as sealed (0.4.2/0.4.3 compared the in-memory status enum with "COMPLETE" and
 * refused the 010R BES that the verifier passed), and a BES refused by that defect is re-qualified from its sealed
 * evidence by an appended, audited decision - never by rewriting the refused entry.
 */
class GateRecoveryTest {
    @get:Rule val tmp = TemporaryFolder()

    // ------------------------------------------------------------------ the defect: in-memory vs serialised manifest
    @Test fun `a production in-memory COMPLETE manifest and its serialised JSON get identical decisions`() {
        val rate = 64_000
        val c = DualConfig(base = M21Config(sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400), rate = rate,
            streamMs = 4_000, recordStartBytes = 12_800, recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640, maxStartLatenessMs = 150)
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession("MEM")
        val an = M4Analysis(Purpose.BASELINE, "home-bench-v3x2", vad = VadEngines.KOTLIN)
        val mem = DualSweepSession(c, FakeRxD(1, rate), FakeRxD(2, rate), dir, mapOf("run_id" to "MEM", "simulated" to true,
            "host" to mapOf("app_version" to "test")), Preflight.run(dir, 4096), CountingSink(2_000),
            DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0), DspEngines.KOTLIN, protocol = M4Protocol, analysis = an).run()
        assertTrue("the app's manifest holds the enum", mem["status"] is M2Status)            // what 0.4.3 compared with a string
        assertEquals(M2Status.COMPLETE, mem["status"])
        val disk = GateFixtures.json(File(tmp.root, "MEM/manifest.json")) + ("seal_sha256" to mem["seal_sha256"])
        assertEquals("COMPLETE", disk["status"])
        // the same decisions, criterion by criterion, and the session criteria pass on both
        val a = DualAcceptance.evaluate(mem, 400); val b = DualAcceptance.evaluate(disk, 400)
        assertEquals(b.criteria, a.criteria); assertEquals(b.problems, a.problems)
        assertEquals(mapOf("status_complete" to true, "not_aborted" to true), a.criteria["session"])
        // the whole gate, with the model in memory and as written; also as if the session were not simulated
        val modelMem = an.produced!!.first; val modelDisk = GateFixtures.json(File(tmp.root, "MEM/${M4AudioRecorder.BASELINE_FILE}"))
        assertEquals(BaselineGate.evaluate(disk, modelDisk), BaselineGate.evaluate(mem, modelMem))
        val real = { m: Map<String, Any?> -> m + ("simulated" to false) }
        val gm = BaselineGate.evaluate(real(mem), modelMem); val gd = BaselineGate.evaluate(real(disk), modelDisk)
        assertEquals(gd, gm)
        assertFalse(gm.toString(), gm.any { "status_complete" in it || it.startsWith("acquisition COMPLETE") })
    }

    @Test fun `status is type-safe - only COMPLETE passes, as enum or as its name`() {
        val fp = M4Analyzer.fingerprint(DualConfig(), emptyMap(), "home-bench-v3x2", "x")
        val good = GateFixtures.manifest("S", fp)
        for ((v, ok) in listOf(M2Status.COMPLETE to true, "COMPLETE" to true, M2Status.INCOMPLETE to false, "INCOMPLETE" to false,
                M2Status.ABORTED to false, "FAILED" to false, "complete" to false, null to false)) {
            assertEquals("$v", ok, DualAcceptance.evaluate(good + ("status" to v), 200).criteria.getValue("session")["status_complete"])
        }
        val ab = DualAcceptance.evaluate(good + mapOf("status" to M2Status.ABORTED, "aborted" to true), 200).problems
        assertTrue(ab.toString(), "session: status_complete" in ab && "session: not_aborted" in ab)
    }

    // ------------------------------------------------------------------ re-qualification from sealed evidence
    private val t0 = Instant.parse("2026-11-10T21:00:00.000Z").toEpochMilli()
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(cfg, mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)), "home-bench-v3x2", "0.4.3-m4")
    private val model: Map<String, Any?> = linkedMapOf("schema" to Bes.SCHEMA, "rules" to Bes.RULES, "baseline_id" to "R",
        "created" to Instant.ofEpochMilli(t0).toString(), "fingerprint" to fp, "class_counts" to mapOf("INSUFFICIENT" to 0, "OCCUPIED" to 34),
        "frequencies" to (0 until 100).map { mapOf("hz" to 88_100_000 + it * 200_000) })
    private val sha = Bes.sha256(model)
    private val seal = "2d5f".repeat(16)
    private val manifest = GateFixtures.manifest("R", fp) - "seal_sha256"
    private fun verifier(verdict: String = "PASS", eligible: Boolean = true, bsha: String = sha) = mapOf("verifier" to "verify_android_m4_session/2",
        "verdict" to verdict, "session" to "R", "baseline_assessment" to mapOf("baseline_sha256" to bsha, "eligibility" to mapOf("pass" to eligible)))

    /** the registry as 0.4.3 left it: the 010R BES refused by gate 2 for the status defect alone */
    private fun refusedRegistry(now: () -> Long): BaselineRegistry {
        File(tmp.root, BaselineRegistry.REGISTRY_FILE).writeText(Json.write(mapOf("schema" to BaselineRegistry.SCHEMA, "entries" to listOf(
            mapOf("baseline_id" to "R", "sha256" to sha, "status" to "INVALID", "active" to false, "source" to "session R seal $seal",
                "reasons" to listOf("acquisition criterion session: status_complete"), "recorded" to "2026-11-10T21:00:36.569Z",
                "gate" to "deltabox.baseline_gate/2")))))
        File(tmp.root, BaselineRegistry.EVENTS_FILE).writeText("{\"schema\": \"deltabox.baseline_registry_event/1\", \"seq\": 2, \"event\": \"RECORDED\", " +
            "\"baseline_id\": \"R\", \"sha256\": \"$sha\", \"status\": \"INVALID\"}\n")
        return BaselineRegistry(tmp.root, now)
    }

    @Test fun `a refused, verifier-eligible BES is re-qualified by an appended decision - the refusal is kept`() {
        var now = t0 + 3_600_000L
        val r = refusedRegistry { now }
        val before = r.entries().single()
        val (e, why) = r.requalifyRecorded(manifest, model, sha, seal, verifier(), "operator, Phase 010S")
        assertEquals(emptyList<String>(), why)
        assertEquals("VALID", e!!["status"]); assertEquals(true, e["active"]); assertEquals(BaselineGate.VERSION, e["gate"])
        assertEquals(2, r.entries().size); assertEquals(before, r.entries()[0])            // the refused entry, unchanged
        assertEquals(listOf("acquisition criterion session: status_complete"), (e["supersedes"] as Map<*, *>)["reasons"])
        assertEquals(listOf(2L, 3L), r.events().map { it["seq"] })
        assertEquals("REQUALIFIED", r.events().last()["event"]); assertEquals(2L, r.events().last()["supersedes_event_seq"])
        assertEquals(sha, r.activeSha())
        assertTrue(File(tmp.root, "baselines/$sha.json").isFile)
        val u = r.forInvestigation(cfg, "home-bench-v3x2")
        assertTrue(u.toString(), u is BaselineUse.Usable && u.sha256 == sha)
        val other = r.forInvestigation(cfg, "baseline 2")                                    // an incompatible setup label
        assertTrue(other.toString(), other is BaselineUse.Refused && other.reason.contains("setup_label: baseline home-bench-v3x2 != session baseline 2"))
        now = t0 + 25 * 3_600_000L                                                          // and it expires as any baseline
        assertEquals(BaselineUse.Refused("baseline age 25.0 h exceeds 24 h"), r.forInvestigation(cfg, "home-bench-v3x2"))
        assertTrue(r.requalify().isEmpty())                                                  // the current gate keeps it on load
    }

    @Test fun `re-qualification is refused and writes nothing when anything fails`() {
        val now = t0 + 3_600_000L
        val cases = listOf<Pair<String, () -> Pair<Map<String, Any?>?, List<String>>>>(
            "expired" to { refusedRegistry { t0 + 24 * 3_600_000L + 1 }.requalifyRecorded(manifest, model, sha, seal, verifier(), "x") },
            "verifier FAIL" to { refusedRegistry { now }.requalifyRecorded(manifest, model, sha, seal, verifier("FAIL", eligible = false), "x") },
            "verifier for another model" to { refusedRegistry { now }.requalifyRecorded(manifest, model, sha, seal, verifier(bsha = "0".repeat(64)), "x") },
            "another seal" to { refusedRegistry { now }.requalifyRecorded(manifest, model, sha, "f".repeat(64), verifier(), "x") },
            "tampered model" to { refusedRegistry { now }.requalifyRecorded(manifest, model + ("class_counts" to mapOf("INSUFFICIENT" to 0, "OCCUPIED" to 35)), sha, seal, verifier(), "x") },
            "gap over 30 ms" to { refusedRegistry { now }.requalifyRecorded(GateFixtures.set(manifest, listOf("receivers", "RX-B", "stats", "max_callback_gap_ns"), 30_000_001L), model, sha, seal, verifier(), "x") },
            "incomplete" to { refusedRegistry { now }.requalifyRecorded(manifest + ("status" to M2Status.INCOMPLETE), model, sha, seal, verifier(), "x") },
            "label differs from the session" to { refusedRegistry { now }.requalifyRecorded(manifest + ("analysis" to mapOf("purpose" to "BASELINE",
                "fingerprint" to fp + ("setup_label" to "baseline 2"))), model, sha, seal, verifier(), "x") })
        for ((name, run) in cases) {
            val reg = File(tmp.root, BaselineRegistry.REGISTRY_FILE); val ev = File(tmp.root, BaselineRegistry.EVENTS_FILE)
            val (e, why) = run()
            assertNull(name, e); assertTrue("$name: $why", why.isNotEmpty())
            assertEquals(name, 1, BaselineRegistry(tmp.root).entries().size); assertEquals(name, 1, ev.readLines().size)
            assertFalse(name, File(tmp.root, "baselines/$sha.json").exists())
            assertTrue(name, reg.readText().contains("\"INVALID\""))
        }
    }

    @Test fun `a seal check finds a changed, missing or uncovered file`() {
        val d = tmp.newFolder("S")
        File(d, "a.bin").writeBytes(ByteArray(100) { it.toByte() }); File(d, "b.json").writeText("{}")
        File(d, "seal.json").writeText(Json.write(mapOf("schema" to "deltabox.android.session_seal/1", "covers" to listOf("a.bin", "b.json").associateWith {
            mapOf("bytes" to File(d, it).length(), "sha256" to SealCheck.sha256(File(d, it))) }, "excludes" to listOf("seal.json"))))
        assertEquals(emptyList<String>(), SealCheck.check(d).first)
        File(d, "a.bin").writeBytes(ByteArray(100) { (it + 1).toByte() })
        assertEquals(listOf("a.bin hash differs from the seal"), SealCheck.check(d).first)
        File(d, "b.json").delete(); File(d, "extra.txt").writeText("x")
        assertEquals(setOf("a.bin hash differs from the seal", "b.json missing", "extra.txt not covered by the seal"), SealCheck.check(d).first.toSet())
    }

    // ------------------------------------------------------------------ the 010R hardware session (read-only copy)
    private val r010 = File(GateFixtures.PROCESSED, "phase8_task010r_m42_bes_hw")
    private val s010 = File(r010, "transfer/20261110_000008_android_m4_bes")

    @Test fun `the 010R BES - seal intact, app and verifier agree, the corrected gate finds no reason`() {
        assumeTrue("010R evidence not present", File(s010, "seal.json").isFile)
        val (problems, sealSha) = SealCheck.check(s010)
        assertEquals(emptyList<String>(), problems)
        assertEquals("2d5f84949b6061e5e18f237fe41554e9da2b88163508caca89a6f88e6e448f18", sealSha)
        val m = GateFixtures.json(File(s010, "manifest.json"))
        val ver = GateFixtures.json(File(r010, "verify_dual_m42_bes.json"))
        assertEquals(ver["criteria"], DualAcceptance.evaluate(m, 200).criteria)
        assertEquals("PASS", ver["verdict"])
        assertEquals(emptyList<String>(), BaselineGate.evaluate(m + ("seal_sha256" to sealSha), GateFixtures.json(File(s010, "bes_baseline.json"))))
    }

    /**
     * The re-qualification itself, on the registry the phone holds (copied read-only after 010R) and the hash-verified
     * copy of the session.  Runs only with DELTABOX_RECOVERY_OUT: it writes the proposed registry and event files there,
     * for an authorised transfer to the app; nothing on the phone is touched.
     */
    @Test fun `re-qualify the 010R baseline into a proposed registry (DELTABOX_RECOVERY_OUT only)`() {
        val out = System.getProperty("dbx.recoveryOut")
        assumeTrue("DELTABOX_RECOVERY_OUT not set", out != null && File(s010, "seal.json").isFile)
        val (problems, sealSha) = SealCheck.check(s010)
        check(problems.isEmpty()) { "seal: $problems" }
        val work = File(out).apply { mkdirs() }
        check(work.listFiles()!!.isEmpty()) { "$work is not empty: nothing is overwritten" }
        File(r010, "registry_after_010r.json").copyTo(File(work, BaselineRegistry.REGISTRY_FILE))
        File(r010, "registry_events_after_010r.jsonl").copyTo(File(work, BaselineRegistry.EVENTS_FILE))
        val r = BaselineRegistry(work)
        val (e, why) = r.requalifyRecorded(GateFixtures.json(File(s010, "manifest.json")), GateFixtures.json(File(s010, "bes_baseline.json")),
            "16ca37dd6a1187e36c986803b6e8fe1d66b1893920f69398614268132d6b0fcc", sealSha!!, GateFixtures.json(File(r010, "verify_m4v2_m42_bes.json")),
            "operator authorisation, Phase 010S (host re-evaluation with ${BaselineGate.VERSION}; transfer pending)")
        File(work, "requalification_result.json").writeText(Json.write(mapOf("entry" to e, "reasons" to why, "seal_sha256" to sealSha)))
        assertEquals(emptyList<String>(), why)
    }
}
