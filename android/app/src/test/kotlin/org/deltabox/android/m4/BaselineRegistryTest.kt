package org.deltabox.android.m4

import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m21.M21Config
import org.deltabox.android.record.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant

/**
 * 010N: a BES session that fails acquisition or coverage never becomes the active baseline; the last valid baseline
 * is kept; VPR is refused, with the reason, without a valid, intact, recent, compatible baseline.
 */
class BaselineRegistryTest {
    @get:Rule val tmp = TemporaryFolder()
    private val t0 = Instant.parse("2026-11-10T06:00:00Z").toEpochMilli()
    private var now = t0
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(cfg, mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)), "bench", "0.4.1-m4")

    private fun model(id: String, insufficient: Int, created: Long = t0): Map<String, Any?> = linkedMapOf("schema" to Bes.SCHEMA, "rules" to Bes.RULES,
        "baseline_id" to id, "created" to Instant.ofEpochMilli(created).toString(), "fingerprint" to fp,
        "class_counts" to linkedMapOf("INSUFFICIENT" to insufficient, "OCCUPIED" to 30, "QUIET" to 20, "UNSTABLE" to 10, "UNCERTAIN" to 40 - insufficient),
        "frequencies" to (0 until 100).map { mapOf("hz" to 88_100_000 + it * 200_000) })

    /** 010Q: a complete manifest meeting every M4-DS1 criterion (GateFixtures), with the changes a test names */
    private fun manifest(id: String, missed: Long = 0, status: String = "COMPLETE", shared: Double = 0.97, reasons: List<String> = emptyList()): Map<String, Any?> {
        var m = GateFixtures.manifest(id, fp) + mapOf("status" to status, "incomplete_reasons" to reasons)
        for (r in GateFixtures.ROLES) m = GateFixtures.set(m, listOf("sweep", r, "slots_missed"), missed)
        return GateFixtures.set(m, listOf("dual", "shared_valid_fraction"), shared)
    }

    /** the 010N session 20261110_000003_android_m4_bes as its manifest recorded it */
    private val failedManifest = manifest("20261110_000003_android_m4_bes", missed = 413, shared = 0.0024154589371980675) +
        mapOf("dual" to mapOf("slots_analysed" to 414L, "shared_valid_fraction" to 0.0024154589371980675, "request_skew_ms" to mapOf("abs_p99" to 0.105265),
            "completion_skew_ms" to mapOf("abs_p99" to 0.479289), "overlap_ms_p50" to 180368.87879))
    private val failedModel = model("20261110_000003_android_m4_bes", insufficient = 100) + mapOf("class_counts" to mapOf("INSUFFICIENT" to 100))

    private fun reg() = BaselineRegistry(tmp.root) { now }

    @Test fun `the failed 010N BES is refused promotion with its precise reasons`() {
        val why = BaselineGate.evaluate(failedManifest, failedModel)
        assertTrue(why.toString(), why.contains("acquisition criterion RX-A: no_missed_slots (413)") && why.contains("acquisition criterion RX-B: no_missed_slots (413)"))
        assertTrue(why.toString(), why.any { it.startsWith("acquisition criterion synchronisation: shared_valid_slots_ge_90pct") } &&
            why.any { it.startsWith("coverage: 100/100 frequencies INSUFFICIENT") })
        val r = reg()
        val e = r.consider(failedManifest, failedModel, Bes.sha256(failedModel))
        assertEquals("INVALID", e["status"]); assertEquals(false, e["active"])
        assertEquals(null, r.activeSha())
        val u = r.forInvestigation(cfg, "bench")
        assertTrue(u is BaselineUse.Refused && u.reason.startsWith("no valid baseline: the last baseline (20261110_000003_android_m4_bes) is INVALID"))
        assertTrue(!File(tmp.root, "baselines/${Bes.sha256(failedModel)}.json").exists())      // an invalid model is never stored for use
    }

    @Test fun `a failed BES does not replace the last valid baseline`() {
        val r = reg(); val good = model("good", 2)
        assertEquals("CANDIDATE", r.consider(manifest("good"), good, Bes.sha256(good))["status"])
        assertEquals(null, r.activeSha())
        assertEquals(emptyList<String>(), r.activateCandidate("good", Bes.sha256(good), "operator").second)
        assertEquals(Bes.sha256(good), r.activeSha())
        r.consider(failedManifest, failedModel, Bes.sha256(failedModel))
        r.consider(manifest("stalled", status = "INCOMPLETE", reasons = listOf("stopped early: sweep_stalled: both receivers")), model("stalled", 0), Bes.sha256(model("stalled", 0)))
        assertEquals(Bes.sha256(good), r.activeSha())
        val u = r.forInvestigation(cfg, "bench")
        assertTrue(u.toString(), u is BaselineUse.Usable && u.baselineId == "good" && u.sha256 == Bes.sha256(good))
        assertEquals(listOf("VALID", "INVALID", "INVALID"), r.entries().map { it["status"] })
        assertTrue(r.entries()[2]["reasons"].toString().contains("sweep_stalled"))
    }

    @Test fun `explicit operator approval required - candidates never auto-activate and rejection is distinct`() {
        val r = reg()
        val m1 = model("bes1", 0); val sha1 = Bes.sha256(m1)
        val c1 = r.consider(manifest("bes1"), m1, sha1)
        assertEquals("CANDIDATE", c1["status"]); assertEquals(false, c1["active"])
        assertEquals(null, r.activeSha())
        // VPR is refused while candidate awaits operator confirmation
        val waitUse = r.forInvestigation(cfg, "bench")
        assertTrue(waitUse.toString(), waitUse is BaselineUse.Refused && waitUse.reason.contains("awaits explicit operator activation"))
        // Operator activates candidate 1
        val (act1, why1) = r.activateCandidate("bes1", sha1, by = "operator", note = "verified bench", cfg = cfg, setupLabel = "bench")
        assertEquals(emptyList<String>(), why1)
        assertEquals("VALID", act1!!["status"]); assertEquals(true, act1["active"])
        assertEquals("operator", (act1["activation"] as Map<*, *>)["by"])
        assertEquals(sha1, r.activeSha())

        // A second passing BES becomes a CANDIDATE without silently replacing active bes1
        val m2 = model("bes2", 1); val sha2 = Bes.sha256(m2)
        val c2 = r.consider(manifest("bes2"), m2, sha2)
        assertEquals("CANDIDATE", c2["status"]); assertEquals(false, c2["active"])
        assertEquals(sha1, r.activeSha())                                        // bes1 stays active!
        // Operator rejects candidate 2: distinguishable from VALID and INVALID, active bes1 stays untouched
        val (rej2, whyRej) = r.rejectCandidate("bes2", sha2, reason = "local interference noted", by = "operator")
        assertEquals(emptyList<String>(), whyRej)
        assertEquals("REJECTED", rej2!!["status"]); assertEquals(false, rej2["active"])
        assertEquals(sha1, r.activeSha())
        assertTrue(File(tmp.root, "baselines/$sha2.json").isFile)                // kept for audit
        // Rejected candidate cannot later be activated
        assertTrue(r.activateCandidate("bes2", sha2, "operator").second.any { "REJECTED" in it })

        // Incompatible, expired, tampered, or interrupted baselines cannot be activated
        val m3 = model("bes3", 0); val sha3 = Bes.sha256(m3)
        r.consider(manifest("bes3"), m3, sha3)
        assertTrue(r.activateCandidate("bes3", sha3, "operator", cfg = cfg, setupLabel = "other-setup").second.any { "incompatible" in it })
        assertEquals(sha1, r.activeSha())                                        // still bes1
        val m4 = model("bes4", 0); val sha4 = Bes.sha256(m4)
        r.consider(manifest("bes4"), m4, sha4)
        val f4 = File(tmp.root, "baselines/$sha4.json")
        f4.writeText(f4.readText().replace("\"OCCUPIED\": 30", "\"OCCUPIED\": 31"))
        assertTrue(r.activateCandidate("bes4", sha4, "operator").second.any { "integrity" in it })
        // Interrupted session -> INVALID, never promotable
        val mInt = model("interrupted", 0); val shaInt = Bes.sha256(mInt)
        assertEquals("INVALID", r.consider(manifest("interrupted", status = "INCOMPLETE", reasons = listOf("operator stop")), mInt, shaInt)["status"])
        assertTrue(r.activateCandidate("interrupted", shaInt, "operator").second.any { "INVALID" in it })
        // Operator explicitly promotes valid candidate bes3 -> supersedes bes1 with audit trail
        val (act3, why3) = r.activateCandidate("bes3", sha3, by = "operator", cfg = cfg, setupLabel = "bench")
        assertEquals(emptyList<String>(), why3)
        assertEquals("VALID", act3!!["status"]); assertEquals(true, act3["active"])
        assertEquals(sha3, r.activeSha())
        val evTypes = r.events().map { it["event"] }
        assertTrue(evTypes.toString(), listOf("CANDIDATE_RECORDED", "ACTIVATED", "REJECTED", "SUPERSEDED").all { it in evTypes })
    }

    @Test fun `VPR is refused - no baseline, a legacy baseline, tampering, age, another setup`() {
        assertEquals(BaselineUse.Refused("no valid baseline: none has been recorded"), reg().forInvestigation(cfg, "bench"))
        // the pre-010N app kept the failed baseline as bes_latest.json: kept on disk, recorded INVALID, never used
        File(tmp.root, BaselineRegistry.LEGACY_FILE).writeText(Json.write(failedModel))
        val r = reg(); r.migrateLegacy(); r.migrateLegacy()
        assertEquals(1, r.entries().size); assertEquals("INVALID", r.entries()[0]["status"])
        assertTrue(r.entries()[0]["reasons"].toString().contains("INSUFFICIENT=100"))
        assertTrue(File(tmp.root, BaselineRegistry.LEGACY_FILE).isFile)
        assertTrue(r.forInvestigation(cfg, "bench") is BaselineUse.Refused)
        val good = model("good", 0); r.consider(manifest("good"), good, Bes.sha256(good))
        assertEquals(emptyList<String>(), r.activateCandidate("good", Bes.sha256(good), "operator").second)
        assertTrue(r.forInvestigation(cfg, "bench") is BaselineUse.Usable)
        // another setup label, another gain: the configuration it was measured with no longer applies
        val other = r.forInvestigation(cfg, "roof-antenna")
        assertTrue(other.toString(), other is BaselineUse.Refused && other.reason.contains("setup_label: baseline bench != session roof-antenna"))
        val gain = r.forInvestigation(DualConfig(base = M21Config(streamMs = 60_000, gainTenthDbB = 197)), "bench")
        assertTrue(gain.toString(), gain is BaselineUse.Refused && gain.reason.contains("gain_tenth_db_rx_b"))
        now = t0 + 25 * 3_600_000L
        assertEquals(BaselineUse.Refused("baseline age 25.0 h exceeds 24 h"), r.forInvestigation(cfg, "bench"))
        now = t0 + 3_600_000L
        val f = File(tmp.root, "baselines/${Bes.sha256(good)}.json")
        f.writeText(f.readText().replace("\"OCCUPIED\": 30", "\"OCCUPIED\": 31"))
        val tampered = r.forInvestigation(cfg, "bench")
        assertTrue(tampered.toString(), tampered is BaselineUse.Refused && tampered.reason.startsWith("active baseline integrity"))
    }

    @Test fun `a baseline whose fingerprint differs from its own session, or that is not sealed, is not promoted`() {
        val good = model("x", 0)
        assertTrue(BaselineGate.evaluate(manifest("x") + mapOf("seal_sha256" to null), good).contains("session not sealed"))
        val wrong = manifest("x") + mapOf("analysis" to mapOf("purpose" to "BASELINE", "fingerprint" to fp + ("setup_label" to "other")))
        assertTrue(BaselineGate.evaluate(wrong, good).contains("model fingerprint differs from the session's"))
        assertTrue(BaselineGate.evaluate(manifest("x"), good).isEmpty())
        assertTrue(BaselineGate.evaluate(manifest("x"), model("x", 6)).single().startsWith("coverage: 6/100"))
    }

    // ------------------------------------------------------------------ 010Q: re-qualification, demotion, the audit trail
    /** the registry as the 0.4.1-m4 app left it after 010P: one INVALID legacy entry, then a VALID, active entry without a gate */
    private fun write041Registry(good: Map<String, Any?>) {
        File(tmp.root, "baselines").mkdirs()
        File(tmp.root, "baselines/${Bes.sha256(good)}.json").writeText(Bes.canonical(good))
        File(tmp.root, BaselineRegistry.REGISTRY_FILE).writeText(Json.write(mapOf("schema" to BaselineRegistry.SCHEMA, "entries" to listOf(
            mapOf("baseline_id" to "20261110_000003_android_m4_bes", "sha256" to "5".repeat(64), "status" to "INVALID", "active" to false,
                "source" to "bes_latest.json", "reasons" to listOf("promoted before the 010N gate"), "recorded" to "2026-11-10T06:30:00.697Z"),
            mapOf("baseline_id" to "20261110_000005_android_m4_bes", "sha256" to Bes.sha256(good), "status" to "VALID", "active" to true,
                "source" to "session 20261110_000005_android_m4_bes seal 487791bd", "reasons" to emptyList<String>(), "recorded" to "2026-11-10T18:00:00.497Z")))))
    }

    @Test fun `a baseline promoted by the old gate is never used - VPR refused until it is re-qualified, then demoted on load`() {
        val good = model("20261110_000005_android_m4_bes", 0)
        write041Registry(good)
        val r = reg()
        val before = r.forInvestigation(cfg, "bench")                  // even before requalify(): an old-gate entry is refused
        assertTrue(before.toString(), before is BaselineUse.Refused && before.reason.contains("deltabox.baseline_gate/1") && before.reason.contains("re-qualified"))
        val demoted = r.requalify()
        assertEquals(listOf("20261110_000005_android_m4_bes"), demoted.map { it["baseline_id"] })
        assertEquals(emptyList<Any>(), r.requalify())                  // idempotent
        assertEquals(null, r.activeSha())
        val e = r.entries()[1]
        assertEquals("INVALID", e["status"]); assertEquals(false, e["active"])
        assertEquals("VALID", (e["promoted"] as Map<*, *>)["status"])
        assertTrue(e["reasons"].toString().contains("re-qualification under ${BaselineGate.VERSION}"))
        val u = r.forInvestigation(cfg, "bench")
        assertTrue(u.toString(), u is BaselineUse.Refused && u.reason.startsWith("no valid baseline: the last baseline (20261110_000005_android_m4_bes) is INVALID"))
        assertTrue(File(tmp.root, "baselines/${Bes.sha256(good)}.json").isFile)  // the model is kept
        val ev = r.events()
        assertEquals(listOf(1L), ev.map { it["seq"] }); assertEquals("DEMOTED", ev[0]["event"]); assertEquals(Bes.sha256(good), ev[0]["sha256"])
        assertEquals(1L, (e["demoted"] as Map<*, *>)["event_seq"])
    }

    @Test fun `a verifier failure is recorded by demotion - the entry, the model and the earlier entries are kept`() {
        val r = reg(); val a = model("a", 0); val b = model("b", 1)
        r.consider(manifest("a"), a, Bes.sha256(a)); r.activateCandidate("a", Bes.sha256(a), "operator")
        r.consider(manifest("b"), b, Bes.sha256(b)); r.activateCandidate("b", Bes.sha256(b), "operator")
        assertEquals(Bes.sha256(b), r.activeSha())
        assertEquals(false, r.demote("b", "0".repeat(64), "wrong hash", "operator"))     // only an existing VALID entry
        assertTrue(r.demote("b", Bes.sha256(b), "verify_android_m4_session/2 FAIL: RX-B max_callback_gap_le_30ms", "operator"))
        assertEquals(false, r.demote("b", Bes.sha256(b), "again", "operator"))
        assertEquals(null, r.activeSha())                               // the earlier valid baseline is NOT silently reactivated
        assertTrue(r.forInvestigation(cfg, "bench") is BaselineUse.Refused)
        assertEquals(listOf("VALID", "INVALID"), r.entries().map { it["status"] })
        assertEquals(listOf("CANDIDATE_RECORDED", "ACTIVATED", "CANDIDATE_RECORDED", "SUPERSEDED", "ACTIVATED", "DEMOTED"), r.events().map { it["event"] })
        assertEquals((1L..6L).toList(), r.events().map { it["seq"] })
        assertTrue(File(tmp.root, "baselines/${Bes.sha256(b)}.json").isFile)
    }

    @Test fun `the registry the phone holds after the 010Q demotion - nothing active, the trail continues`() {
        val src = File(GateFixtures.PROCESSED, "phase8_task010q_m42_correction")
        org.junit.Assume.assumeTrue("010Q registry record not present", File(src, "registry_after_demotion.json").isFile)
        File(src, "registry_after_demotion.json").copyTo(File(tmp.root, BaselineRegistry.REGISTRY_FILE))
        File(src, "registry_events_after_demotion.jsonl").copyTo(File(tmp.root, BaselineRegistry.EVENTS_FILE))
        val r = reg()
        assertEquals(null, r.activeSha()); assertEquals(emptyList<Any>(), r.requalify())
        assertEquals(listOf("INVALID", "INVALID"), r.entries().map { it["status"] })
        val u = r.forInvestigation(cfg, "home-bench-v3x2")
        assertTrue(u.toString(), u is BaselineUse.Refused && u.reason.contains("20261110_000005_android_m4_bes") && u.reason.contains("max_callback_gap_le_30ms"))
        val good = model("next", 0); r.consider(manifest("next"), good, Bes.sha256(good))
        assertEquals(listOf(1L, 2L), r.events().map { it["seq"] })     // the device's first event (the demotion) is kept
    }

    @Test fun `setup identity - blank and placeholder labels refused, a different label is never compatible`() {
        assertEquals("no setup label declared", SetupIdentity.problem("  "))
        assertEquals("'default-setup' is a placeholder, not a declared setup", SetupIdentity.problem("default-setup"))
        assertTrue(SetupIdentity.problem("x".repeat(65))!!.contains("longer"))
        assertTrue(SetupIdentity.problem("bench/roof")!!.contains("only letters"))
        assertEquals(null, SetupIdentity.problem("home-bench-v3x2"))
        val r = reg(); val good = model("good", 0); r.consider(manifest("good"), good, Bes.sha256(good))
        assertEquals(emptyList<String>(), r.activateCandidate("good", Bes.sha256(good), "operator").second)
        for (other in listOf("home-bench-v3x2", "Bench", "default-setup")) {
            val u = r.forInvestigation(cfg, other)
            assertTrue("$other: $u", u is BaselineUse.Refused && u.reason.contains("setup_label: baseline bench != session $other"))
        }
    }
}
