package org.deltabox.android.m4

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Json
import org.deltabox.android.record.StorageKind
import org.deltabox.android.ui.baseline.BaselineLabMapper
import org.deltabox.android.ui.baseline.BaselineLifecycleStatus
import org.deltabox.android.ui.baseline.ChannelCoverageFilter
import org.deltabox.android.ui.baseline.ChannelOccupancyFilter
import org.deltabox.android.ui.baseline.StripGestureController
import org.deltabox.android.ui.shell.BaselineHistoryInspector
import org.deltabox.android.ui.shell.BaselineHistoryState
import org.deltabox.android.ui.shell.BaselineHistoryStatus
import org.deltabox.android.usb.BaselineReceiverSuggestion
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * Phase 4F — Baseline Lab unit & concurrency regression suite.
 *
 * Covers:
 * 1. Baseline overview mapping (authoritative provenance, SHA-256, age, coverage, receivers, audio history, explicit UNAVAILABLE).
 * 2. Channel selection, occupancy/coverage filtering, frequency ordering, and unit-explicit RX-A/RX-B inspection.
 * 3. Non-100-channel models (12-channel, 160-channel, single-channel).
 * 4. Missing, malformed, corrupt, hash-mismatched, and incompatible model data.
 * 5. Read-only historical model inspection without activation.
 * 6. Activation eligibility, explicit operator approval, and actionable refusal reasons.
 * 7. Concurrent activation/rejection race prevention.
 * 8. Persistence failure & durable-success semantics (fsync + atomic replacement; failed write never presents as active).
 * 9. Stale asynchronous read/inspection result suppression.
 * 10. Lifecycle callback invalidation and restart recovery.
 * 11. Preservation of BES/VPR/calibration scientific results and historical registry records.
 */
class Phase4fBaselineLabTest {
    @get:Rule
    val tmp = TemporaryFolder()

    private val t0 = Instant.parse("2026-12-20T20:00:00Z").toEpochMilli()
    private var now = t0
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(
        cfg,
        mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)),
        "home-bench-v3x2",
        "0.11.0-p4f",
    )

    private fun statsMap(med: Double, mad: Double = 0.25, spread: Double = 0.8, p10: Double = med - 0.4, p90: Double = med + 0.4, min: Double = med - 0.7, max: Double = med + 0.7, n: Int = 9): Map<String, Any?> =
        linkedMapOf("n" to n, "median" to med, "mad" to mad, "spread" to spread, "p10" to p10, "p90" to p90, "min" to min, "max" to max)

    private fun channelObj(
        hz: Int,
        cls: String,
        covLabel: String = "FULL",
        rxAPower: Double = -45.2,
        rxBPower: Double = -46.0,
        rxAFloor: Double = -62.5,
        rxBFloor: Double = -63.1,
        excl: Int = 0,
        reasons: List<String> = emptyList(),
    ): Map<String, Any?> = linkedMapOf(
        "hz" to hz,
        "class" to cls,
        "reasons" to reasons,
        "coverage" to linkedMapOf(
            "planned_visits" to 9,
            "valid_visits_rx_a" to (9 - excl),
            "valid_visits_rx_b" to (9 - excl),
            "valid_shared_visits" to (9 - excl),
            "excluded_visits_acquisition" to excl,
            "valid_coverage_fraction" to ((9 - excl) / 9.0),
            "coverage_label" to covLabel,
        ),
        "receivers" to linkedMapOf(
            "RX-A" to linkedMapOf(
                "n_slots" to (9 - excl),
                "power_dbfs" to statsMap(rxAPower),
                "floor_dbfs_median" to rxAFloor,
                "legacy_median_floor_dbfs_median" to (rxAFloor + 1.2),
                "center_over_floor_db" to statsMap(if (cls == "OCCUPIED") 18.4 else 1.1),
            ),
            "RX-B" to linkedMapOf(
                "n_slots" to (9 - excl),
                "power_dbfs" to statsMap(rxBPower),
                "floor_dbfs_median" to rxBFloor,
                "legacy_median_floor_dbfs_median" to (rxBFloor + 1.1),
                "center_over_floor_db" to statsMap(if (cls == "OCCUPIED") 17.8 else 0.9),
            ),
        ),
        "ab_diff_db" to statsMap(rxAPower - rxBPower, mad = 0.12, spread = 0.35),
    )

    private fun richModel(
        id: String,
        channelCount: Int = 100,
        startHz: Int = 88_100_000,
        stepHz: Int = 200_000,
        createdMs: Long = t0,
        setupLabel: String = "home-bench-v3x2",
        insufficientCount: Int = 0,
    ): Map<String, Any?> {
        val freqs = (0 until channelCount).map { i ->
            val hz = startHz + i * stepHz
            val cls = when {
                i < insufficientCount -> "INSUFFICIENT"
                i % 4 == 0 -> "OCCUPIED"
                i % 4 == 1 -> "QUIET"
                i % 4 == 2 -> "UNCERTAIN"
                else -> "UNSTABLE"
            }
            val cov = when {
                cls == "INSUFFICIENT" -> "INSUFFICIENT"
                i % 7 == 0 -> "REDUCED"
                else -> "FULL"
            }
            val excl = if (cov == "REDUCED") 2 else if (cov == "INSUFFICIENT") 7 else 0
            channelObj(
                hz = hz,
                cls = cls,
                covLabel = cov,
                rxAPower = -50.0 + (i % 15),
                rxBPower = -51.0 + (i % 15),
                excl = excl,
                reasons = if (cls == "UNCERTAIN") listOf("borderline carrier") else emptyList(),
            )
        }
        val classCounts = linkedMapOf<String, Int>()
        for (c in listOf("OCCUPIED", "QUIET", "UNCERTAIN", "UNSTABLE", "INSUFFICIENT")) {
            classCounts[c] = freqs.count { it["class"] == c }
        }
        val covSummary = linkedMapOf<String, Any?>(
            "frequencies_total" to channelCount,
            "full" to freqs.count { (it["coverage"] as Map<*, *>)["coverage_label"] == "FULL" },
            "reduced" to freqs.count { (it["coverage"] as Map<*, *>)["coverage_label"] == "REDUCED" },
            "insufficient" to freqs.count { (it["coverage"] as Map<*, *>)["coverage_label"] == "INSUFFICIENT" },
            "insufficient_fraction" to (freqs.count { (it["coverage"] as Map<*, *>)["coverage_label"] == "INSUFFICIENT" }.toDouble() / channelCount.coerceAtLeast(1)),
            "excluded_slots_total" to freqs.sumOf { ((it["coverage"] as Map<*, *>)["excluded_visits_acquisition"] as Int) },
            "planned_scored_slots" to (channelCount * 9),
            "excluded_slot_fraction" to 0.01,
        )
        return linkedMapOf(
            "schema" to Bes.SCHEMA,
            "rules" to Bes.RULES,
            "baseline_id" to id,
            "created" to Instant.ofEpochMilli(createdMs).toString(),
            "fingerprint" to (fp + ("setup_label" to setupLabel)),
            "source_files" to linkedMapOf("vad_slots.jsonl" to "a".repeat(64)),
            "class_counts" to classCounts,
            "coverage_summary" to covSummary,
            "floor_reference_dbfs" to linkedMapOf("RX-A" to -62.5, "RX-B" to -63.1),
            "frequencies" to freqs,
            "limits" to listOf("test model"),
        )
    }

    private fun validManifest(id: String, modelFp: Map<String, Any?> = fp): Map<String, Any?> =
        GateFixtures.manifest(id, modelFp) + mapOf("status" to "COMPLETE", "incomplete_reasons" to emptyList<String>())

    // ------------------------------------------------------------------ 1. Baseline overview mapping
    @Test
    fun `baseline overview maps authoritative provenance, SHA, age, coverage, receivers, and explicit unavailable states`() {
        val m = richModel("20261220_000001_android_m4_bes", channelCount = 100)
        val sha = Bes.sha256(m)
        val entry = linkedMapOf<String, Any?>(
            "baseline_id" to "20261220_000001_android_m4_bes",
            "sha256" to sha,
            "status" to "VALID",
            "quality_verdict" to "ELIGIBLE",
            "active" to true,
            "source" to "session 20261220_000001_android_m4_bes seal 9f8e7d6c5b4a3210",
            "gate" to BaselineGate.VERSION_V4,
            "warnings" to listOf("1 reduced channel"),
            "reasons" to emptyList<String>(),
            "excluded_slot_count" to 30,
            "activation" to linkedMapOf("at" to "2026-12-20T20:10:00Z", "by" to "operator"),
        )
        val channels = BaselineLabMapper.parseChannels(m)
        val hist = BaselineHistoryState(
            status = BaselineHistoryStatus.AVAILABLE,
            baselineId = "20261220_000001_android_m4_bes",
            baselineSha = sha,
            storageFolder = "DeltaBox",
            detail = "Authenticated (899 baseline VAD rows)",
        )
        val rxSug = BaselineReceiverSuggestion("20261220_000001_android_m4_bes", "00000001", "DEMO0002")
        val ov = BaselineLabMapper.buildOverview(
            entry = entry,
            modelResult = ModelLoadResult.Verified(m, sha),
            channels = channels,
            cfg = cfg,
            currentSetupLabel = "home-bench-v3x2",
            historyState = hist,
            receiverSuggestion = rxSug,
            nowMs = t0 + 2 * 3_600_000L,
        )

        assertTrue(ov.hasSelection)
        assertTrue(ov.isActiveCalibration)
        assertEquals(BaselineLifecycleStatus.ACTIVE, ov.lifecycleStatus)
        assertEquals("20261220_000001_android_m4_bes", ov.baselineId)
        assertEquals("20261220_000001_android_m4_bes", ov.sourceSession)
        assertEquals("9f8e7d6c5b4a3210", ov.sourceSeal)
        assertEquals(sha, ov.fullSha256)
        assertEquals(sha.take(12), ov.shortSha256)
        assertEquals("2026-12-20T20:10:00Z", ov.activationAtIso)
        assertEquals("operator", ov.activationBy)
        assertFalse(ov.isExpired)
        assertTrue(ov.freshnessLabel.startsWith("FRESH"))
        assertEquals("ELIGIBLE", ov.eligibilityVerdict)
        assertEquals("COMPATIBLE", ov.compatibilityStatus)
        assertEquals("AVAILABLE", ov.audioHistoryStatus)
        assertEquals("00000001", ov.rxASerial)
        assertEquals("DEMO0002", ov.rxBSerial)
        assertEquals(100, ov.totalChannels)
        assertEquals(25, ov.classCounts["OCCUPIED"])
        assertEquals(25, ov.classCounts["QUIET"])
        assertEquals(25, ov.classCounts["UNCERTAIN"])
        assertEquals(25, ov.classCounts["UNSTABLE"])
        assertEquals(100, ov.coverageFrequenciesTotal)
        assertEquals(30, ov.excludedSlotsTotal)
        assertEquals(listOf("1 reduced channel"), ov.warnings)

        // When receiver manifest is unavailable, serials must explicitly report UNAVAILABLE (never fabricated!)
        val ovNoRx = BaselineLabMapper.buildOverview(
            entry = entry,
            modelResult = ModelLoadResult.Verified(m, sha),
            channels = channels,
            cfg = cfg,
            currentSetupLabel = "home-bench-v3x2",
            historyState = null,
            receiverSuggestion = null,
            nowMs = t0 + 2 * 3_600_000L,
        )
        assertEquals(BaselineLabMapper.UNAVAILABLE, ovNoRx.rxASerial)
        assertEquals(BaselineLabMapper.UNAVAILABLE, ovNoRx.rxBSerial)
        assertEquals(BaselineLabMapper.UNAVAILABLE, ovNoRx.audioHistoryStatus)
    }

    // ------------------------------------------------------------------ 2. Channel selection, filtering & units
    @Test
    fun `channel selection and filtering preserve frequency order and format exact RF units and VAD history`() {
        val m = richModel("ch_test", channelCount = 20)
        val vadByHz = mapOf(
            88_100_000 to mapOf("analysed" to 9, "VOICE_LIKE" to 2, "UNCERTAIN" to 1, "NOT_VOICE_LIKE" to 5, "SILENT" to 1),
        )
        val all = BaselineLabMapper.parseChannels(m, vadByHz = vadByHz, vadStatusDetail = "Authenticated")
        assertEquals(20, all.size)
        // Frequency order strictly preserved
        assertEquals(all.map { it.hz }.sorted(), all.map { it.hz })

        val occOnly = BaselineLabMapper.filterChannels(all, ChannelOccupancyFilter.OCCUPIED, ChannelCoverageFilter.ALL)
        assertTrue(occOnly.isNotEmpty())
        assertTrue(occOnly.all { it.classification == "OCCUPIED" })
        assertEquals(occOnly.map { it.hz }.sorted(), occOnly.map { it.hz })

        val reducedOnly = BaselineLabMapper.filterChannels(all, ChannelOccupancyFilter.ALL, ChannelCoverageFilter.REDUCED)
        assertTrue(reducedOnly.isNotEmpty())
        assertTrue(reducedOnly.all { it.effectiveCoverageLabel == "REDUCED" })

        val combined = BaselineLabMapper.filterChannels(all, ChannelOccupancyFilter.OCCUPIED, ChannelCoverageFilter.REDUCED)
        assertTrue(combined.all { it.classification == "OCCUPIED" && it.effectiveCoverageLabel == "REDUCED" })

        // Selection resolves coherently and steps deterministically
        val firstHz = BaselineLabMapper.resolveSelectedHz(occOnly, null)
        assertEquals(occOnly.first().hz, firstHz)
        assertEquals(occOnly[1].hz, BaselineLabMapper.stepSelectedHz(occOnly, firstHz, +1))
        assertEquals(occOnly.first().hz, BaselineLabMapper.stepSelectedHz(occOnly, firstHz, -1))
        // If current selection is filtered out, resolveSelectedHz falls back to first visible
        val quietHz = all.first { it.classification == "QUIET" }.hz
        assertEquals(occOnly.first().hz, BaselineLabMapper.resolveSelectedHz(occOnly, quietHz))

        // Detailed inspector formatting distinguishes dBFS, dBFS/bin, and relative dB
        val ch0 = all.first()
        val rxAText = BaselineLabMapper.formatReceiverBlock(ch0.rxA)
        assertTrue(rxAText, rxAText.contains("dBFS") && rxAText.contains("dBFS/bin") && rxAText.contains("Center/floor:") && rxAText.contains("dB"))
        val diffVadText = BaselineLabMapper.formatDifferentialAndVad(ch0)
        assertTrue(diffVadText, diffVadText.contains("RX-A − RX-B, relative dB"))
        assertTrue(diffVadText, diffVadText.contains("VOICE_LIKE=2") && diffVadText.contains("analysed=9"))

        // Channel without VAD history reports UNAVAILABLE explicitly
        val ch1 = all[1]
        assertFalse(ch1.vadHistory.available)
        assertTrue(BaselineLabMapper.formatDifferentialAndVad(ch1).contains("UNAVAILABLE"))
    }

    // ------------------------------------------------------------------ 3. Non-100-channel models
    @Test
    fun `non-100-channel models (1, 12, and 160 channels) parse and map without hardcoding 100`() {
        for (n in listOf(1, 12, 160)) {
            val m = richModel("bes_${n}ch", channelCount = n, startHz = 90_000_000, stepHz = 125_000)
            val channels = BaselineLabMapper.parseChannels(m)
            assertEquals(n, channels.size)
            assertEquals(90_000_000, channels.first().hz)
            assertEquals(90_000_000 + (n - 1) * 125_000, channels.last().hz)
            // 125 kHz step formats cleanly with 3 decimals when not on 0.1 MHz grid
            if (n >= 2) assertEquals("90.125 MHz", channels[1].mhzLabel)

            val ov = BaselineLabMapper.buildOverview(
                entry = mapOf("baseline_id" to "bes_${n}ch", "sha256" to Bes.sha256(m), "status" to "VALID", "active" to true),
                modelResult = ModelLoadResult.Verified(m, Bes.sha256(m)),
                channels = channels,
                cfg = cfg,
                currentSetupLabel = "home-bench-v3x2",
                historyState = null,
                receiverSuggestion = null,
                nowMs = t0,
            )
            assertEquals(n, ov.totalChannels)
            assertTrue(ov.acquisitionConfigSummary, ov.acquisitionConfigSummary.contains("$n ch"))
        }
    }

    // ------------------------------------------------------------------ 4. Missing, malformed & incompatible data
    @Test
    fun `missing, corrupt, hash-mismatched, and incompatible models fail closed without fabricating values`() {
        val reg = BaselineRegistry(tmp.root) { now }
        // Missing model
        assertTrue(reg.inspectModel("f".repeat(64)) is ModelLoadResult.Missing)

        // Corrupt JSON model
        val modelsDir = File(tmp.root, "baselines").apply { mkdirs() }
        val corruptSha = "1".repeat(64)
        File(modelsDir, "$corruptSha.json").writeText("{not-valid-json")
        assertTrue(reg.inspectModel(corruptSha) is ModelLoadResult.Corrupt)

        // Hash mismatch model
        val good = richModel("tampered_bes", channelCount = 10)
        val goodSha = Bes.sha256(good)
        File(modelsDir, "$goodSha.json").writeText(Bes.canonical(good).replace("\"OCCUPIED\": 3", "\"OCCUPIED\": 4"))
        assertTrue(reg.inspectModel(goodSha) is ModelLoadResult.HashMismatch)

        // Malformed channels inside a map: non-map entries & missing sub-objects never crash or fabricate
        val partialModel = linkedMapOf<String, Any?>(
            "schema" to "deltabox.bes_baseline/1",
            "baseline_id" to "partial_v1",
            "frequencies" to listOf(
                "bad-entry",
                mapOf("hz" to 92_500_000, "class" to "QUIET"),
                mapOf("no_hz" to true),
            ),
        )
        val parsed = BaselineLabMapper.parseChannels(partialModel)
        assertEquals(1, parsed.size)
        assertEquals(92_500_000, parsed[0].hz)
        assertNull(parsed[0].rxA)
        assertNull(parsed[0].coverage)
        assertTrue(BaselineLabMapper.formatReceiverBlock(parsed[0].rxA).contains("UNAVAILABLE"))

        // Incompatible candidate (different setup_label) reports INCOMPATIBLE and actionable refusal reason
        val wrongSetupModel = richModel("wrong_setup", channelCount = 100, setupLabel = "roof-antenna")
        val wrongSha = Bes.sha256(wrongSetupModel)
        val candEntry = mapOf(
            "baseline_id" to "wrong_setup",
            "sha256" to wrongSha,
            "status" to "CANDIDATE",
            "active" to false,
            "gate" to BaselineGate.VERSION_V4,
        )
        val ov = BaselineLabMapper.buildOverview(
            entry = candEntry,
            modelResult = ModelLoadResult.Verified(wrongSetupModel, wrongSha),
            channels = BaselineLabMapper.parseChannels(wrongSetupModel),
            cfg = cfg,
            currentSetupLabel = "home-bench-v3x2",
            historyState = null,
            receiverSuggestion = null,
            nowMs = t0,
        )
        assertEquals("INCOMPATIBLE", ov.compatibilityStatus)
        assertFalse(ov.canActivate)
        assertTrue(ov.activationRefusalReasons.toString(), ov.activationRefusalReasons.any { "setup_label" in it })
    }

    // ------------------------------------------------------------------ 5 & 6. Historical inspection without activation + explicit approval
    @Test
    fun `historical inspection is strictly read-only and never activates or replaces the active calibration model`() {
        val reg = BaselineRegistry(tmp.root) { now }
        val m1 = richModel("bes_active_1", channelCount = 100)
        val sha1 = Bes.sha256(m1)
        reg.consider(validManifest("bes_active_1"), m1, sha1)
        assertEquals(emptyList<String>(), reg.activateCandidate("bes_active_1", sha1, "operator", cfg = cfg, setupLabel = "home-bench-v3x2").second)

        val m2 = richModel("bes_cand_2", channelCount = 100, createdMs = t0 + 60_000L)
        val sha2 = Bes.sha256(m2)
        reg.consider(validManifest("bes_cand_2"), m2, sha2)

        val m3 = richModel("bes_rej_3", channelCount = 100, createdMs = t0 + 120_000L)
        val sha3 = Bes.sha256(m3)
        reg.consider(validManifest("bes_rej_3"), m3, sha3)
        assertEquals(emptyList<String>(), reg.rejectCandidate("bes_rej_3", sha3, "high interference", "operator").second)

        val m4 = richModel("bes_invalid_4", channelCount = 100, insufficientCount = 50)
        val sha4 = Bes.sha256(m4)
        reg.consider(validManifest("bes_invalid_4"), m4, sha4)

        val ctrl = AsyncBaselineRegistryController(reg, nowMs = { now })
        try {
            val initDone = CountDownLatch(1)
            ctrl.initializeAsync(cfg, "home-bench-v3x2") { initDone.countDown() }
            assertTrue(initDone.await(5, TimeUnit.SECONDS))
            assertEquals(sha1, ctrl.snapshot.activeSha)
            assertEquals(4, ctrl.snapshot.entries.size)

            // Inspect candidate (index 1), rejected (index 2), and invalid (index 3) — NONE may activate!
            for (idx in listOf(1, 2, 3)) {
                val latch = CountDownLatch(1)
                ctrl.inspectEntryAsync(idx, cfg, "home-bench-v3x2") { latch.countDown() }
                assertTrue(latch.await(5, TimeUnit.SECONDS))
                assertEquals(idx, ctrl.snapshot.inspectedIndex)
                assertEquals(sha1, ctrl.snapshot.activeSha) // active model NEVER changed!
                assertEquals(sha1, reg.activeSha())
            }

            // History items clearly distinguish active calibration vs currently inspected
            val items = BaselineLabMapper.buildHistoryItems(ctrl.snapshot.entries, ctrl.snapshot.activeSha, ctrl.snapshot.inspectedKey, ctrl::entryKey)
            assertEquals(4, items.size)
            assertEquals(1, items.count { it.isActiveCalibration })
            assertEquals(1, items.count { it.isCurrentlyInspected })
            assertEquals("bes_active_1", items.single { it.isActiveCalibration }.baselineId)
            assertEquals("bes_invalid_4", items.single { it.isCurrentlyInspected }.baselineId)

            // Explicit activation of rejected/invalid fails with actionable reasons; active stays bes_active_1
            val rejActLatch = CountDownLatch(1)
            val rejOutcome = AtomicReference<BaselineOpOutcome>()
            ctrl.activateCandidateAsync("bes_rej_3", sha3, "operator", cfg = cfg, setupLabel = "home-bench-v3x2") { o, _ ->
                rejOutcome.set(o)
                rejActLatch.countDown()
            }
            assertTrue(rejActLatch.await(5, TimeUnit.SECONDS))
            assertFalse(rejOutcome.get().success)
            assertTrue(rejOutcome.get().reasons.any { "REJECTED" in it })
            assertEquals(sha1, reg.activeSha())

            // Explicit activation of valid pending candidate bes_cand_2 succeeds and supersedes bes_active_1
            now = t0 + 180_000L
            val actLatch = CountDownLatch(1)
            val actOutcome = AtomicReference<BaselineOpOutcome>()
            ctrl.activateCandidateAsync("bes_cand_2", sha2, "operator", note = "verified in lab", cfg = cfg, setupLabel = "home-bench-v3x2") { o, _ ->
                actOutcome.set(o)
                actLatch.countDown()
            }
            assertTrue(actLatch.await(5, TimeUnit.SECONDS))
            assertTrue(actOutcome.get().success)
            assertEquals(sha2, ctrl.snapshot.activeSha)
            assertEquals(sha2, reg.activeSha())
            // Superseded entry is preserved in history (never deleted!)
            val postItems = BaselineLabMapper.buildHistoryItems(ctrl.snapshot.entries, ctrl.snapshot.activeSha, ctrl.snapshot.inspectedKey, ctrl::entryKey)
            assertEquals(BaselineLifecycleStatus.SUPERSEDED, postItems.first { it.baselineId == "bes_active_1" }.lifecycleStatus)
        } finally {
            ctrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 7. Concurrent activation requests
    @Test
    fun `concurrent activation requests are rejected while a mutation is in flight without racing`() {
        val enterWrite = CountDownLatch(1)
        val allowFinish = CountDownLatch(1)
        val atomicWrites = AtomicInteger(0)
        val blockingWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE && atomicWrites.incrementAndGet() >= 2) {
                    // Block during activation write (2nd registry write after consider)
                    enterWrite.countDown()
                    assertTrue(allowFinish.await(5, TimeUnit.SECONDS))
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }

            override fun appendLine(target: File, line: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.appendLine(target, line)

            override fun deleteIfExists(target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.deleteIfExists(target)

            override fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)

            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }
        val reg = BaselineRegistry.withWriter(tmp.root, { now }, blockingWriter)
        val m1 = richModel("bes_race_1", channelCount = 100)
        val sha1 = Bes.sha256(m1)
        reg.consider(validManifest("bes_race_1"), m1, sha1)

        val ctrl = AsyncBaselineRegistryController(reg, nowMs = { now })
        try {
            val firstDone = CountDownLatch(1)
            val firstOutcome = AtomicReference<BaselineOpOutcome>()
            val started1 = ctrl.activateCandidateAsync("bes_race_1", sha1, "operator", cfg = cfg, setupLabel = "home-bench-v3x2") { o, _ ->
                firstOutcome.set(o)
                firstDone.countDown()
            }
            assertTrue(started1)
            assertTrue(enterWrite.await(5, TimeUnit.SECONDS))
            assertTrue(ctrl.snapshot.mutationInFlight)

            // Concurrent second activation and rejection MUST be immediately rejected
            val dupOutcome = AtomicReference<BaselineOpOutcome>()
            val started2 = ctrl.activateCandidateAsync("bes_race_1", sha1, "operator", cfg = cfg, setupLabel = "home-bench-v3x2") { o, _ ->
                dupOutcome.set(o)
            }
            assertFalse(started2)
            assertFalse(dupOutcome.get().success)
            assertTrue(dupOutcome.get().message, dupOutcome.get().message.contains("REGISTRY_MUTATION_ACTIVE"))

            val rejStarted = ctrl.rejectCandidateAsync("bes_race_1", sha1, "nope", "operator", cfg = cfg, setupLabel = "home-bench-v3x2")
            assertFalse(rejStarted)

            // Release the in-flight durable write
            allowFinish.countDown()
            assertTrue(firstDone.await(5, TimeUnit.SECONDS))
            assertTrue(firstOutcome.get().success)
            assertFalse(ctrl.snapshot.mutationInFlight)
            assertEquals(sha1, reg.activeSha())
            // Exactly ONE ACTIVATED event was written (no duplicate!)
            assertEquals(1, reg.events().count { it["event"] == "ACTIVATED" })
        } finally {
            ctrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 8. Persistence failure & durable-success semantics
    @Test
    fun `persistence failure during activation never reports success and preserves prior active baseline`() {
        val failNextRegistryWrite = AtomicBoolean(false)
        val syncWrites = AtomicInteger(0)
        val faultWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE && failNextRegistryWrite.get()) {
                    throw AtomicReplaceFailedException("simulated ENOSPC during baseline_registry.json atomic replace")
                }
                syncWrites.incrementAndGet()
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }

            override fun appendLine(target: File, line: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.appendLine(target, line)

            override fun deleteIfExists(target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.deleteIfExists(target)

            override fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)

            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }
        val reg = BaselineRegistry.withWriter(tmp.root, { now }, faultWriter)
        val m1 = richModel("bes_good_1", channelCount = 100)
        val sha1 = Bes.sha256(m1)
        reg.consider(validManifest("bes_good_1"), m1, sha1)
        assertEquals(emptyList<String>(), reg.activateCandidate("bes_good_1", sha1, "operator", cfg = cfg, setupLabel = "home-bench-v3x2").second)
        assertTrue(syncWrites.get() >= 2)

        val m2 = richModel("bes_fail_2", channelCount = 100, createdMs = t0 + 60_000L)
        val sha2 = Bes.sha256(m2)
        now = t0 + 120_000L
        reg.consider(validManifest("bes_fail_2"), m2, sha2)

        // Inject storage persistence failure on activation!
        failNextRegistryWrite.set(true)
        val ctrl = AsyncBaselineRegistryController(reg, nowMs = { now })
        try {
            val done = CountDownLatch(1)
            val outcome = AtomicReference<BaselineOpOutcome>()
            val snapAfter = AtomicReference<BaselineRegistrySnapshot>()
            ctrl.activateCandidateAsync("bes_fail_2", sha2, "operator", cfg = cfg, setupLabel = "home-bench-v3x2") { o, s ->
                outcome.set(o)
                snapAfter.set(s)
                done.countDown()
            }
            assertTrue(done.await(5, TimeUnit.SECONDS))
            assertFalse(outcome.get().success)
            assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, outcome.get().persistenceStatus)
            assertTrue(outcome.get().message, outcome.get().message.contains("simulated ENOSPC"))
            assertNotNull(snapAfter.get().lastError)
            // Prior active baseline MUST remain active both on disk and in published UI snapshot, with ZERO phantom events!
            assertEquals(sha1, reg.activeSha())
            assertEquals(sha1, snapAfter.get().activeSha)
            assertEquals("bes_good_1", snapAfter.get().activeEntry?.get("baseline_id"))
            assertEquals(0, reg.events().count { it["baseline_id"] == "bes_fail_2" && it["event"] == "ACTIVATED" })
            assertEquals(0, reg.events().count { it["event"] == "SUPERSEDED" })
            assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        } finally {
            ctrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 9. Stale asynchronous results
    @Test
    fun `stale asynchronous inspection completions are discarded when a newer selection arrives`() {
        val reg = BaselineRegistry(tmp.root) { now }
        val m1 = richModel("bes_s1", channelCount = 20)
        val m2 = richModel("bes_s2", channelCount = 20, createdMs = t0 + 60_000L)
        reg.consider(validManifest("bes_s1"), m1, Bes.sha256(m1))
        reg.consider(validManifest("bes_s2"), m2, Bes.sha256(m2))

        // Manual queued executor to reorder/interleave tasks deterministically
        val queued = ArrayList<Runnable>()
        val manualExec = object : java.util.concurrent.AbstractExecutorService() {
            override fun execute(command: Runnable) { queued += command }
            override fun shutdown() {}
            override fun shutdownNow(): MutableList<Runnable> = mutableListOf()
            override fun isShutdown(): Boolean = false
            override fun isTerminated(): Boolean = false
            override fun awaitTermination(timeout: Long, unit: TimeUnit): Boolean = true
        }
        val ctrl = AsyncBaselineRegistryController(reg, executor = manualExec, nowMs = { now })
        ctrl.initializeAsync(cfg, "home-bench-v3x2")
        queued.removeAt(0).run()

        val staleCalled = AtomicBoolean(false)
        val freshCalled = AtomicBoolean(false)
        // Enqueue selection of index 0, then immediately supersede with index 1 BEFORE index 0 runs
        ctrl.inspectEntryAsync(0, cfg, "home-bench-v3x2") { staleCalled.set(true) }
        ctrl.inspectEntryAsync(1, cfg, "home-bench-v3x2") { freshCalled.set(true) }
        assertEquals(2, queued.size)

        // Run index 1 first, then stale index 0 — stale index 0 must be completely ignored!
        queued[1].run()
        assertTrue(freshCalled.get())
        assertEquals(1, ctrl.snapshot.inspectedIndex)

        queued[0].run()
        assertFalse(staleCalled.get())
        assertEquals(1, ctrl.snapshot.inspectedIndex)
        assertEquals("bes_s2", ctrl.snapshot.inspectedEntry?.get("baseline_id"))
    }

    // ------------------------------------------------------------------ 10. Lifecycle changes & restart recovery
    @Test
    fun `lifecycle callback invalidation suppresses detached UI callbacks while preserving durable restart recovery`() {
        val reg = BaselineRegistry(tmp.root) { now }
        val m1 = richModel("bes_restart_1", channelCount = 100)
        val sha1 = Bes.sha256(m1)
        reg.consider(validManifest("bes_restart_1"), m1, sha1)

        val enterWrite = CountDownLatch(1)
        val allowFinish = CountDownLatch(1)
        val delayedWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    enterWrite.countDown()
                    assertTrue(allowFinish.await(5, TimeUnit.SECONDS))
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }
            override fun appendLine(target: File, line: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.deleteIfExists(target)

            override fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult =
                DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)

            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult =
                DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }
        val regDelayed = BaselineRegistry.withWriter(tmp.root, { now }, delayedWriter)
        val snapUpdates = CountDownLatch(1)
        val ctrl = AsyncBaselineRegistryController(
            registry = regDelayed,
            nowMs = { now },
            onSnapshot = { if (it.activeSha == sha1) snapUpdates.countDown() },
        )
        try {
            val uiCallbackInvoked = AtomicBoolean(false)
            ctrl.activateCandidateAsync("bes_restart_1", sha1, "operator", cfg = cfg, setupLabel = "home-bench-v3x2") { _, _ ->
                uiCallbackInvoked.set(true)
            }
            assertTrue(enterWrite.await(5, TimeUnit.SECONDS))
            // Simulate Activity onDestroy / rotation while write is in flight
            ctrl.invalidatePendingCallbacks()
            allowFinish.countDown()

            assertTrue(snapUpdates.await(5, TimeUnit.SECONDS))
            // Detached Activity callback was NOT invoked, yet durable activation completed cleanly!
            assertFalse(uiCallbackInvoked.get())
            assertEquals(sha1, ctrl.snapshot.activeSha)
        } finally {
            ctrl.shutdown()
        }

        // Simulate full app process restart with brand-new BaselineRegistry + AsyncBaselineRegistryController
        val restartedReg = BaselineRegistry(tmp.root) { now + 60_000L }
        val restartedCtrl = AsyncBaselineRegistryController(restartedReg, nowMs = { now + 60_000L })
        try {
            val initLatch = CountDownLatch(1)
            restartedCtrl.initializeAsync(cfg, "home-bench-v3x2") { initLatch.countDown() }
            assertTrue(initLatch.await(5, TimeUnit.SECONDS))
            assertEquals(sha1, restartedCtrl.snapshot.activeSha)
            assertTrue(restartedCtrl.snapshot.activeUse is BaselineUse.Usable)
            assertEquals(1, restartedCtrl.snapshot.entries.size)
            assertTrue(restartedCtrl.snapshot.events.any { it["event"] == "ACTIVATED" })
        } finally {
            restartedCtrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 11. Scientific preservation & authenticated per-channel VAD
    @Test
    fun `BaselineHistoryInspector computes authenticated per-frequency VAD for non-100-channel models without altering VPR`() {
        val channels = listOf(90_100_000, 90_300_000, 90_500_000, 90_700_000)
        val vadJsonl = buildString {
            append("""{"slot":1,"class":"VOICE_LIKE"}""" + "\n")
            append("""{"slot":2,"class":"SILENT"}""" + "\n")
            append("""{"slot":5,"class":"UNCERTAIN"}""" + "\n")
        }.toByteArray(Charsets.UTF_8)
        val vadSha = org.deltabox.android.record.hex(java.security.MessageDigest.getInstance("SHA-256").digest(vadJsonl))
        val m = linkedMapOf<String, Any?>(
            "schema" to Bes.SCHEMA,
            "rules" to Bes.RULES,
            "baseline_id" to "bes_4ch_vad",
            "created" to Instant.ofEpochMilli(t0).toString(),
            "fingerprint" to fp,
            "source_files" to linkedMapOf(M4AudioRecorder.VAD_FILE to vadSha),
            "frequencies" to channels.map { hz -> channelObj(hz, "QUIET") },
        )
        val storageDir = tmp.newFolder("storage")
        val sessDir = File(storageDir, "bes_4ch_vad").apply { mkdirs() }
        File(sessDir, M4AudioRecorder.VAD_FILE).writeBytes(vadJsonl)
        val fakeStorage = FileStorageTarget(storageDir, StorageKind.REMOVABLE, "DeltaBox")

        val state = BaselineHistoryInspector.inspect(fakeStorage, m, Bes.sha256(m))
        assertEquals(BaselineHistoryStatus.AVAILABLE, state.status)
        assertNotNull(state.perFrequencyVad)
        // Slot 1 % 4 == 1 -> 90_300_000 (VOICE_LIKE=1, UNCERTAIN=1 from slot 5 % 4 == 1)
        val ch903 = state.perFrequencyVad!![90_300_000]!!
        assertEquals(2, ch903["analysed"])
        assertEquals(1, ch903["VOICE_LIKE"])
        assertEquals(1, ch903["UNCERTAIN"])
        // Slot 2 % 4 == 2 -> 90_500_000 (SILENT=1)
        val ch905 = state.perFrequencyVad!![90_500_000]!!
        assertEquals(1, ch905["SILENT"])

        // Verify BaselineLabMapper surfaces the authenticated per-channel VAD accurately
        val parsed = BaselineLabMapper.parseChannels(m, vadByHz = state.perFrequencyVad, vadStatusDetail = state.detail)
        assertEquals(1, parsed[1].vadHistory.voiceLike)
        assertEquals(1, parsed[1].vadHistory.uncertain)
        assertEquals(1, parsed[2].vadHistory.silent)
        assertFalse(parsed[0].vadHistory.available)
    }

    // ------------------------------------------------------------------ 12. Phase 4F UI correction: stepper boundaries & touch-slop gestures
    @Test
    fun `channel stepper state enables and disables Prev and Next cleanly across first, middle, last, single and empty bounds`() {
        val m = richModel("bes_step_bounds", channelCount = 5)
        val channels = BaselineLabMapper.parseChannels(m)
        assertEquals(5, channels.size)

        // First boundary: Prev disabled, Next enabled
        val first = BaselineLabMapper.stepperState(channels, channels.first().hz)
        assertFalse(first.prevEnabled)
        assertTrue(first.nextEnabled)
        assertEquals("88.1 MHz (1/5)", first.label)

        // Middle: both Prev and Next enabled
        val mid = BaselineLabMapper.stepperState(channels, channels[2].hz)
        assertTrue(mid.prevEnabled)
        assertTrue(mid.nextEnabled)
        assertEquals("88.5 MHz (3/5)", mid.label)

        // Last boundary: Prev enabled, Next disabled
        val last = BaselineLabMapper.stepperState(channels, channels.last().hz)
        assertTrue(last.prevEnabled)
        assertFalse(last.nextEnabled)
        assertEquals("88.9 MHz (5/5)", last.label)

        // Single-channel filtered view: both disabled
        val single = BaselineLabMapper.stepperState(listOf(channels[2]), channels[2].hz)
        assertFalse(single.prevEnabled)
        assertFalse(single.nextEnabled)
        assertEquals("88.5 MHz (1/1)", single.label)

        // Empty filtered view: both disabled, honest "No match"
        val empty = BaselineLabMapper.stepperState(emptyList(), null)
        assertFalse(empty.prevEnabled)
        assertFalse(empty.nextEnabled)
        assertEquals("No match", empty.label)
    }

    @Test
    fun `occupancy strip gesture controller distinguishes taps, horizontal scrub, vertical scroll and cancellation`() {
        val g = StripGestureController(touchSlopPx = 20f)

        // 1. Clean tap (movement within touch slop) selects on UP and performs click without blocking parent scroll on DOWN
        val dDown = g.onDown(200f, 100f)
        assertTrue(dDown.consumed)
        assertFalse(dDown.disallowParentIntercept)
        assertNull(dDown.selectX)
        assertEquals(StripGestureController.State.PENDING, g.state)

        val dSmallMove = g.onMove(206f, 105f)
        assertTrue(dSmallMove.consumed)
        assertFalse(dSmallMove.disallowParentIntercept)
        assertNull(dSmallMove.selectX)

        val dTapUp = g.onUp(206f)
        assertTrue(dTapUp.consumed)
        assertFalse(dTapUp.disallowParentIntercept)
        assertEquals(206f, dTapUp.selectX)
        assertTrue(dTapUp.performClick)
        assertEquals(StripGestureController.State.IDLE, g.state)

        // 2. Horizontal drag claims parent intercept and scrubs continuously until UP
        g.onDown(100f, 100f)
        val dHoriz = g.onMove(135f, 108f) // dx=35 > 20, dx >= dy
        assertTrue(dHoriz.consumed)
        assertTrue(dHoriz.disallowParentIntercept)
        assertEquals(135f, dHoriz.selectX)
        assertEquals(StripGestureController.State.HORIZONTAL_SCRUB, g.state)

        val dHoriz2 = g.onMove(260f, 140f) // remains horizontal scrub even if finger drifts vertically slightly
        assertTrue(dHoriz2.consumed)
        assertTrue(dHoriz2.disallowParentIntercept)
        assertEquals(260f, dHoriz2.selectX)

        val dHorizUp = g.onUp(260f)
        assertTrue(dHorizUp.consumed)
        assertFalse(dHorizUp.disallowParentIntercept)
        assertEquals(260f, dHorizUp.selectX)
        assertTrue(dHorizUp.performClick)
        assertEquals(StripGestureController.State.IDLE, g.state)

        // 3. Vertical drag yields immediately to parent NestedScrollView without selecting a channel
        g.onDown(300f, 100f)
        val dVert = g.onMove(308f, 135f) // dy=35 > 20, dy > dx
        assertFalse(dVert.consumed)
        assertFalse(dVert.disallowParentIntercept)
        assertNull(dVert.selectX)
        assertEquals(StripGestureController.State.VERTICAL_SCROLL, g.state)

        val dVert2 = g.onMove(350f, 220f) // stays yielded until gesture ends
        assertFalse(dVert2.consumed)
        assertFalse(dVert2.disallowParentIntercept)
        assertNull(dVert2.selectX)

        val dVertUp = g.onUp(350f)
        assertFalse(dVertUp.consumed)
        assertNull(dVertUp.selectX)
        assertFalse(dVertUp.performClick)
        assertEquals(StripGestureController.State.IDLE, g.state)

        // 4. Cancellation (e.g., parent intercept or system gesture) resets cleanly with zero selection
        g.onDown(400f, 100f)
        g.onMove(430f, 100f)
        assertEquals(StripGestureController.State.HORIZONTAL_SCRUB, g.state)
        val dCancel = g.onCancel()
        assertFalse(dCancel.consumed)
        assertFalse(dCancel.disallowParentIntercept)
        assertNull(dCancel.selectX)
        assertFalse(dCancel.performClick)
        assertEquals(StripGestureController.State.IDLE, g.state)

        // 5. Subsequent tap after cancel works cleanly
        g.onDown(150f, 80f)
        val dPostCancel = g.onUp(150f)
        assertTrue(dPostCancel.consumed)
        assertEquals(150f, dPostCancel.selectX)
        assertTrue(dPostCancel.performClick)
    }
}
