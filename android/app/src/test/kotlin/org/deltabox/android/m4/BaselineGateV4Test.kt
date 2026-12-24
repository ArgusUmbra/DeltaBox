package org.deltabox.android.m4

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.stream.DeliveryTiming
import org.deltabox.android.stream.LateCallbackEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.time.Instant

/**
 * Targeted tests for Phase 2.2 four-level BES quality gate (deltabox.baseline_gate/4),
 * bounded late-callback telemetry, Level 2 acquisition-only exclusions, Level 3 per-frequency coverage,
 * playback independence, environmental RF immunity, and historical gate/3 compatibility.
 */
class BaselineGateV4Test {
    @get:Rule val tmp = TemporaryFolder()
    private val t0 = Instant.parse("2026-12-10T06:45:00Z").toEpochMilli()
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(cfg, mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)), "bench", "0.5.2-p22")
    private val channels = (0 until 100).map { 88_100_000 + it * 200_000 }

    private fun perSecondRows(totalSeconds: Int, lateMap: Map<Int, Double>): Map<String, Any?> {
        val rows = (0 until totalSeconds).map { k ->
            val g = lateMap[k]
            if (g != null) listOf(63L, g, 0.107, 1L, 32768L)
            else listOf(62L, 18.2, 13.8, 0L, 0L)
        }
        return linkedMapOf(
            "source" to "test",
            "late_threshold_ms" to 30L,
            "seconds" to totalSeconds,
            "late_total" to lateMap.size.toLong(),
            "late_seconds" to lateMap.keys.sorted(),
            "per_second" to linkedMapOf(
                "columns" to listOf("callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"),
                "rows" to rows,
            ),
            "late_callback_events" to linkedMapOf(
                "schema" to DeliveryTiming.LATE_EVENTS_SCHEMA,
                "capacity" to 64,
                "total_observed" to lateMap.size.toLong(),
                "recorded" to lateMap.size,
                "overflow" to false,
                "overflow_count" to 0L,
            ),
        )
    }

    private fun manifestWithTiming(
        id: String = "BES_V4",
        rxBGapNs: Long = 24_000_000L,
        rxBLateSecs: Map<Int, Double> = emptyMap(),
        totalSeconds: Int = 181,
        includePerSecond: Boolean = true,
        lateOverflow: Boolean = false,
    ): Map<String, Any?> {
        var m = GateFixtures.manifest(id, fp)
        m = GateFixtures.set(m, listOf("config", "stream_ms"), 180_000L)
        for (r in GateFixtures.ROLES) {
            m = GateFixtures.set(m, listOf("receivers", r, "stats", "first_callback_ns"), 1_000_000_000L)
            m = GateFixtures.set(m, listOf("receivers", r, "stats", "last_callback_ns"), 181_000_000_000L)
            m = GateFixtures.set(m, listOf("sweep", r, "max_consecutive_missed_or_failed"), 0)
            m = GateFixtures.set(m, listOf("sweep", r, "blocks_incomplete_trailing_only"), true)
        }
        m = GateFixtures.set(m, listOf("receivers", "RX-B", "stats", "max_callback_gap_ns"), rxBGapNs)
        if (includePerSecond) {
            m = GateFixtures.set(m, listOf("receivers", "RX-A", "delivery_timing"), perSecondRows(totalSeconds, emptyMap()))
            var dtB = perSecondRows(totalSeconds, rxBLateSecs)
            if (lateOverflow) {
                @Suppress("UNCHECKED_CAST")
                val le = (dtB["late_callback_events"] as Map<String, Any?>) + mapOf("overflow" to true, "total_observed" to 70L, "recorded" to 64)
                dtB = dtB + ("late_callback_events" to le)
            }
            m = GateFixtures.set(m, listOf("receivers", "RX-B", "delivery_timing"), dtB)
        }
        return m
    }

    private fun modelV2(
        id: String = "BES_V4",
        insufficient: Int = 0,
        excludedSlots: Map<Long, List<String>> = emptyMap(),
        lateApplied: Boolean = true,
    ): Map<String, Any?> {
        val freqs = channels.mapIndexed { idx, hz ->
            val cls = if (idx < insufficient) "INSUFFICIENT" else "QUIET"
            val covLabel = if (cls == "INSUFFICIENT") "INSUFFICIENT" else "FULL"
            linkedMapOf<String, Any?>(
                "hz" to hz, "class" to cls,
                "coverage" to linkedMapOf("planned_visits" to 9, "valid_visits_rx_a" to if (cls == "INSUFFICIENT") 3 else 9,
                    "valid_visits_rx_b" to if (cls == "INSUFFICIENT") 3 else 9, "valid_shared_visits" to if (cls == "INSUFFICIENT") 2 else 9,
                    "excluded_visits_acquisition" to 0, "valid_coverage_fraction" to if (cls == "INSUFFICIENT") 0.222 else 1.0,
                    "coverage_label" to covLabel),
            )
        }
        val out = linkedMapOf<String, Any?>(
            "schema" to Bes.SCHEMA_V2, "rules" to Bes.RULES_V2, "baseline_id" to id,
            "created" to Instant.ofEpochMilli(t0).toString(), "fingerprint" to fp,
            "class_counts" to linkedMapOf("INSUFFICIENT" to insufficient, "OCCUPIED" to 33, "QUIET" to (67 - insufficient), "UNSTABLE" to 0, "UNCERTAIN" to 0),
            "frequencies" to freqs,
        )
        if (excludedSlots.isNotEmpty() || lateApplied) {
            out["acquisition_exclusions"] = linkedMapOf(
                "schema" to "deltabox.bes_acquisition_exclusions/1",
                "basis" to "acquisition_integrity_telemetry_only",
                "excluded_slot_count" to excludedSlots.size,
                "planned_scored_slots" to 899,
                "late_second_exclusions_applied" to lateApplied,
                "excluded_slots" to excludedSlots.toSortedMap().mapKeys { it.key.toString() },
            )
        }
        return out
    }

    @Test fun `callback gap boundaries - 30 ms clean, 30_001 to 80 ms with telemetry eligible with warnings, above 80 ms or missing telemetry ineligible`() {
        // Exactly 30.000 ms -> ELIGIBLE cleanly
        val at30 = BaselineGateV4.evaluate(manifestWithTiming(rxBGapNs = 30_000_000L), modelV2())
        assertEquals(BaselineQualityVerdict.ELIGIBLE, at30.verdict)

        // 33.296 ms (exact Dec 10 scenario) with complete per_second & Level 2 exclusions -> ELIGIBLE_WITH_WARNINGS
        val sec170Slots = (850L..855L).associateWith { listOf("RX-B: late_callback_second_170 (> 30.0 ms)") }
        val at33 = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 33_296_428L, rxBLateSecs = mapOf(170 to 33.296)),
            modelV2(excludedSlots = sec170Slots),
        )
        assertEquals(at33.reasons.toString(), BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, at33.verdict)
        assertEquals(6, at33.excludedSlotCount)
        assertTrue(at33.warnings.any { "33.296 ms" in it })

        // Exactly 80.000 ms with complete per_second & exclusions -> ELIGIBLE_WITH_WARNINGS
        val at80 = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 80_000_000L, rxBLateSecs = mapOf(100 to 80.0)),
            modelV2(excludedSlots = mapOf(500L to listOf("RX-B: late_callback_second_100 (> 30.0 ms)"))),
        )
        assertEquals(at80.reasons.toString(), BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, at80.verdict)

        // 80.001 ms -> INELIGIBLE (systemic stall cap)
        val over80 = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 80_001_000L, rxBLateSecs = mapOf(100 to 80.001)),
            modelV2(excludedSlots = mapOf(500L to listOf("RX-B: late_callback_second_100 (> 30.0 ms)"))),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, over80.verdict)
        assertTrue(over80.reasons.any { "max_callback_gap_le_80ms" in it })

        // Missing delivery_timing.per_second -> INELIGIBLE (never silently relaxed!)
        val missingTel = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 33_296_428L, includePerSecond = false),
            modelV2(excludedSlots = sec170Slots),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, missingTel.verdict)
        assertTrue(missingTel.reasons.any { "lacks delivery_timing.per_second" in it })

        // Late-callback event overflow -> INELIGIBLE
        val overflowed = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 35_000_000L, rxBLateSecs = mapOf(50 to 35.0), lateOverflow = true),
            modelV2(excludedSlots = mapOf(250L to listOf("RX-B: late_callback_second_50 (> 30.0 ms)"))),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, overflowed.verdict)
        assertTrue(overflowed.reasons.any { "overflow" in it })

        // Model without Level 2 exclusions applied despite >30 ms gap -> INELIGIBLE
        val unexcluded = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 33_296_428L, rxBLateSecs = mapOf(170 to 33.296)),
            modelV2(excludedSlots = emptyMap(), lateApplied = false),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, unexcluded.verdict)
        assertTrue(unexcluded.reasons.any { "lacks verified Level 2" in it })
    }

    @Test fun `late-second fraction, consecutive late seconds, sample loss, missed-failed, trailing blocks, and exclusion caps`() {
        // 3/150 = 2.00% non-consecutive -> ELIGIBLE_WITH_WARNINGS
        val threeOf150 = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 35_000_000L, rxBLateSecs = mapOf(10 to 35.0, 50 to 34.0, 100 to 33.0), totalSeconds = 150),
            modelV2(excludedSlots = mapOf(50L to listOf("RX-B: late_callback_second_10 (> 30.0 ms)"),
                250L to listOf("RX-B: late_callback_second_50 (> 30.0 ms)"),
                500L to listOf("RX-B: late_callback_second_100 (> 30.0 ms)"))),
        )
        assertEquals(threeOf150.reasons.toString(), BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, threeOf150.verdict)

        // 4/181 = 2.21% > 2% -> INELIGIBLE
        val fourOf181 = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 35_000_000L, rxBLateSecs = mapOf(10 to 35.0, 40 to 34.0, 80 to 33.0, 120 to 32.0)),
            modelV2(excludedSlots = mapOf(50L to listOf("RX-B: late_callback_second_10 (> 30.0 ms)"))),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, fourOf181.verdict)
        assertTrue(fourOf181.reasons.any { "late-second fraction" in it })

        // Consecutive late seconds [20, 21] -> INELIGIBLE
        val consecLate = BaselineGateV4.evaluate(
            manifestWithTiming(rxBGapNs = 35_000_000L, rxBLateSecs = mapOf(20 to 35.0, 21 to 34.0)),
            modelV2(excludedSlots = mapOf(100L to listOf("RX-B: late_callback_second_20 (> 30.0 ms)"))),
        )
        assertEquals(BaselineQualityVerdict.INELIGIBLE, consecLate.verdict)
        assertTrue(consecLate.reasons.any { "consecutive late seconds" in it })

        // Actual sample loss ALWAYS fails Level 1
        assertEquals(BaselineQualityVerdict.INELIGIBLE,
            BaselineGateV4.evaluate(GateFixtures.set(manifestWithTiming(), listOf("receivers", "RX-A", "stats", "drop_chunks"), 1L), modelV2()).verdict)
        assertEquals(BaselineQualityVerdict.INELIGIBLE,
            BaselineGateV4.evaluate(GateFixtures.set(manifestWithTiming(), listOf("receivers", "RX-B", "stats", "xfer_lost"), 1L), modelV2()).verdict)
        assertEquals(BaselineQualityVerdict.INELIGIBLE,
            BaselineGateV4.evaluate(GateFixtures.set(manifestWithTiming(), listOf("receivers", "RX-A", "derived", "delivered_over_expected"), 0.9989), modelV2()).verdict)
        assertEquals(BaselineQualityVerdict.INELIGIBLE,
            BaselineGateV4.evaluate(GateFixtures.set(manifestWithTiming(), listOf("audio", "input_chunks_dropped"), 1L), modelV2()).verdict)

        // Combined missed/failed: 8/899 (0.89%) max_cons=2 -> ELIGIBLE_WITH_WARNINGS; 9/899 (>1%) or max_cons=3 -> INELIGIBLE
        val mfOk = GateFixtures.set(
            GateFixtures.set(
                GateFixtures.set(manifestWithTiming(), listOf("sweep", "RX-A", "slots_missed"), 5L),
                listOf("sweep", "RX-A", "slots_failed"), 3L),
            listOf("sweep", "RX-A", "max_consecutive_missed_or_failed"), 2)
        assertEquals(BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, BaselineGateV4.evaluate(mfOk, modelV2()).verdict)
        val mfOverPct = GateFixtures.set(mfOk, listOf("sweep", "RX-A", "slots_missed"), 6L) // 9/899 = 1.001%
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(mfOverPct, modelV2()).verdict)
        val mfOverCons = GateFixtures.set(mfOk, listOf("sweep", "RX-A", "max_consecutive_missed_or_failed"), 3)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(mfOverCons, modelV2()).verdict)
        // Missing max_consecutive telemetry when combined > 2 -> INELIGIBLE
        val mfMissingCons = GateFixtures.set(mfOk, listOf("sweep", "RX-A", "max_consecutive_missed_or_failed"), null)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(mfMissingCons, modelV2()).verdict)

        // Trailing/boundary incomplete blocks: <= 2 trailing ok; non-trailing or 3 -> INELIGIBLE
        val inc2Ok = GateFixtures.set(manifestWithTiming(), listOf("sweep", "RX-B", "blocks_incomplete"), 2L)
        assertEquals(BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, BaselineGateV4.evaluate(inc2Ok, modelV2()).verdict)
        val inc2Interior = GateFixtures.set(inc2Ok, listOf("sweep", "RX-B", "blocks_incomplete_trailing_only"), false)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(inc2Interior, modelV2()).verdict)
        val inc3 = GateFixtures.set(inc2Ok, listOf("sweep", "RX-B", "blocks_incomplete"), 3L)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(inc3, modelV2()).verdict)

        // Combined exclusion cap: 17/899 (1.89%) ok vs 18/899 (2.002%) INELIGIBLE
        val excl17 = (1L..17L).associateWith { listOf("RX-A: missed_slot") }
        val excl18 = (1L..18L).associateWith { listOf("RX-A: missed_slot") }
        assertEquals(BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, BaselineGateV4.evaluate(manifestWithTiming(), modelV2(excludedSlots = excl17)).verdict)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(manifestWithTiming(), modelV2(excludedSlots = excl18)).verdict)

        // Coverage cap: 5/100 INSUFFICIENT ok vs 6/100 INELIGIBLE
        assertEquals(BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, BaselineGateV4.evaluate(manifestWithTiming(), modelV2(insufficient = 5)).verdict)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, BaselineGateV4.evaluate(manifestWithTiming(), modelV2(insufficient = 6)).verdict)
    }

    @Test fun `speaker AudioTrack drop warns without rejecting BES RF while DSP input loss still rejects`() {
        val noSpeaker = GateFixtures.set(manifestWithTiming(), listOf("audio", "samples_written"), 0L)
        val res = BaselineGateV4.evaluate(noSpeaker, modelV2())
        assertEquals(res.reasons.toString(), BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, res.verdict)
        assertTrue(res.speakerPlaybackWarning != null && "AudioTrack" in res.speakerPlaybackWarning!!)

        val dspDropped = GateFixtures.set(noSpeaker, listOf("audio", "input_chunks_dropped"), 1L)
        val resBad = BaselineGateV4.evaluate(dspDropped, modelV2())
        assertEquals(BaselineQualityVerdict.INELIGIBLE, resBad.verdict)
        assertTrue(resBad.reasons.any { "no_dsp_input_loss" in it })
    }

    @Test fun `environmental RF instability and unusual audio never trigger acquisition exclusions or gate rejection`() {
        // Construct clean acquisition timelines, then feed wildly unstable RF power (+-12 dB fading -> UNSTABLE)
        val tlRows = (1L..36L).map { s ->
            BesAcquisitionExclusions.TimelineRowAcq(s, "OK", channels[(s - 1).toInt() % 4].toLong(),
                channels[(s - 1).toInt() % 4].toLong(), 1_000_000_000L + s * 200_000_000L, true, "LOCKED")
        }
        val cleanRx = mapOf(
            "RX-A" to mapOf("stats" to mapOf("first_callback_ns" to 1_000_000_000L, "last_callback_ns" to 10_000_000_000L),
                "delivery_timing" to perSecondRows(10, emptyMap())),
            "RX-B" to mapOf("stats" to mapOf("first_callback_ns" to 1_000_000_000L, "last_callback_ns" to 10_000_000_000L),
                "delivery_timing" to perSecondRows(10, emptyMap())),
        )
        val excl = BesAcquisitionExclusions.compute(cleanRx, mapOf("RX-A" to tlRows, "RX-B" to tlRows))
        assertEquals(0, excl.excludedSlotCount)

        // Build BES v2 with extreme environmental fading (spread > 10 dB -> UNSTABLE) and verify 0 excluded visits
        val fourCh = channels.take(4)
        val unstableMeasures = listOf("RX-A", "RX-B").associateWith {
            (0 until 9).flatMap { cyc ->
                fourCh.mapIndexed { idx, hz ->
                    val fade = -36.0 + cyc * 3.0 // 24 dB environmental fading ramp (spread ~ 8.9 dB -> UNSTABLE)
                    SlotMeasure(cyc * 4L + idx + 1L, hz, 10, fade, -75.0, -70.0, 5.0, -75.0, 5.0)
                }
            }
        }
        val ab = fourCh.associateWith { List(9) { 0.2 } }
        val built = Bes.buildV2("ENV_TEST", Instant.ofEpochMilli(t0).toString(), fourCh, unstableMeasures, ab, fp, emptyMap(),
            excludedSlots = excl.excludedSlots, plannedVisitsPerHz = fourCh.associateWith { 9 }, plannedScoredSlots = 36,
            exclusionsMeta = excl.toMap(36))
        @Suppress("UNCHECKED_CAST")
        val counts = built["class_counts"] as Map<String, Int>
        assertEquals(4, counts["UNSTABLE"])
        assertEquals(0, counts["INSUFFICIENT"])
        val assessed = BaselineGateV4.evaluate(manifestWithTiming("ENV_TEST"), built)
        assertEquals(assessed.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, assessed.verdict)
    }

    @Test fun `registry preserves gate3 baselines, persists gate4 verdicts across restart, and never auto-activates`() {
        val reg1 = BaselineRegistry(tmp.root) { t0 }
        // 1. Seed a historical VALID gate/3 baseline and verify requalify() does NOT demote it
        val mOld = modelV2("HIST_G3")
        val shaOld = Bes.sha256(mOld)
        val rOld = reg1.consider(manifestWithTiming("HIST_G3"), mOld, shaOld)
        assertEquals("CANDIDATE", rOld["status"])
        assertEquals(emptyList<String>(), reg1.activateCandidate("HIST_G3", shaOld, "operator").second)
        // Rewrite its gate label to gate/3 to emulate pre-Phase-2.2 phone state
        val regFile = java.io.File(tmp.root, BaselineRegistry.REGISTRY_FILE)
        regFile.writeText(regFile.readText().replace(BaselineGateV4.VERSION, BaselineGate.VERSION_V3))
        val regReloaded = BaselineRegistry(tmp.root) { t0 }
        assertEquals(emptyList<Any>(), regReloaded.requalify())
        assertEquals(shaOld, regReloaded.activeSha())
        assertTrue(regReloaded.forInvestigation(cfg, "bench") is BaselineUse.Usable)

        // 2. Record an ELIGIBLE_WITH_WARNINGS candidate -> CANDIDATE (never auto-activated), survives reload
        val sec170Slots = (850L..855L).associateWith { listOf("RX-B: late_callback_second_170 (> 30.0 ms)") }
        val mWarn = modelV2("WARN_G4", excludedSlots = sec170Slots)
        val shaWarn = Bes.sha256(mWarn)
        val eWarn = regReloaded.consider(
            manifestWithTiming("WARN_G4", rxBGapNs = 33_296_428L, rxBLateSecs = mapOf(170 to 33.296)),
            mWarn, shaWarn,
        )
        assertEquals("CANDIDATE", eWarn["status"])
        assertEquals("ELIGIBLE_WITH_WARNINGS", eWarn["quality_verdict"])
        assertEquals(false, eWarn["active"])
        assertEquals(shaOld, regReloaded.activeSha()) // active baseline untouched!

        // Reload registry (simulating app restart) and verify pending candidate & latest outcome survive
        val regRestart = BaselineRegistry(tmp.root) { t0 }
        val cand = regRestart.latestPendingCandidate()!!
        assertEquals("WARN_G4", cand["baseline_id"])
        assertEquals("ELIGIBLE_WITH_WARNINGS", cand["quality_verdict"])
        assertEquals(6L, (cand["excluded_slot_count"] as Number).toLong())

        // 3. Record an INELIGIBLE session -> INVALID persisted across restart with exact reasons
        val mBad = modelV2("BAD_G4")
        val shaBad = Bes.sha256(mBad)
        val eBad = regRestart.consider(
            manifestWithTiming("BAD_G4", rxBGapNs = 95_000_000L, rxBLateSecs = mapOf(10 to 95.0)),
            mBad, shaBad,
        )
        assertEquals("INVALID", eBad["status"])
        assertEquals("INELIGIBLE", eBad["quality_verdict"])
        val regRestart2 = BaselineRegistry(tmp.root) { t0 }
        val latest = regRestart2.entries().last()
        assertEquals("BAD_G4", latest["baseline_id"])
        assertEquals("INELIGIBLE", latest["quality_verdict"])
        assertTrue(latest["reasons"].toString().contains("max_callback_gap_le_80ms"))
    }

    @Test fun `DeliveryTiming exports bounded late_callback_events with receiver role, byte index, and overflow reporting`() {
        val ev = LateCallbackEvent(tNs = 199_598_000_000L, gapNs = 33_296_428L, atAccepted = 349_409_280L, atDelivered = 349_409_280L, ringFillBytes = 32_768L)
        val dt = DeliveryTiming(
            seconds = listOf(longArrayOf(63L, 33_296_428L, 107_000L, 1L, 32_768L)),
            largest = listOf(longArrayOf(ev.tNs, ev.gapNs, ev.atDelivered, ev.ringFillBytes)),
            lateGapMs = 30L, bufLen = 32_768L, rate = 1_024_000,
            lateEvents = listOf(ev), lateEventsTotal = 70L, lateEventsCapacity = 64,
        )
        val m = dt.toMap("RX-B")
        @Suppress("UNCHECKED_CAST")
        val le = m["late_callback_events"] as Map<String, Any?>
        assertEquals(DeliveryTiming.LATE_EVENTS_SCHEMA, le["schema"])
        assertEquals("RX-B", le["receiver_role"])
        assertEquals(true, le["overflow"])
        assertEquals(69L, le["overflow_count"])
        assertEquals(70L, le["total_observed"])
        assertEquals(1, le["recorded"])
        assertTrue(le["attribution_note"].toString().contains("not exact ADC sample arrival"))
        @Suppress("UNCHECKED_CAST")
        val first = (le["events"] as List<Map<String, Any?>>).single()
        assertEquals("RX-B", first["receiver_role"])
        assertEquals(349_409_280L, first["accepted_byte_index"])
        assertEquals(33.296, first["gap_ms"])
    }

    @Test fun `VPR stays INCONCLUSIVE on INSUFFICIENT frequencies in a partial baseline`() {
        val mPartial = modelV2("PARTIAL", insufficient = 3)
        assertEquals(BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS, BaselineGateV4.evaluate(manifestWithTiming("PARTIAL"), mPartial).verdict)
        val dualSlots = listOf(
            DualSlotLite(1L, channels[0], true, null, -25.0, -25.0, 0.0, 100L, 200L), // INSUFFICIENT channel
            DualSlotLite(4L, channels[3], true, null, -25.0, -25.0, 0.0, 300L, 400L), // QUIET channel (no dist -> INCONCLUSIVE)
        )
        val vpr = Vpr.analyze(dualSlots, mapOf("RX-A" to emptyList(), "RX-B" to emptyList()), emptyMap(), mPartial, emptyList())
        assertEquals("INCONCLUSIVE", vpr[0].outcome)
        assertTrue(vpr[0].reasons.any { "insufficiently observed" in it })
    }

    @Test fun `dual_audio RX-B DSP input drop fails Level 1 while zero-drop dual_audio stays ELIGIBLE`() {
        val clean = manifestWithTiming("BES_DUAL_OK") + ("dual_audio" to linkedMapOf(
            "schema" to M4AudioRecorder.DUAL_AUDIO_SCHEMA,
            "receivers" to linkedMapOf(
                "RX-A" to linkedMapOf("input_chunks_dropped" to 0L),
                "RX-B" to linkedMapOf("input_chunks_dropped" to 0L),
            ),
        ))
        assertEquals(BaselineQualityVerdict.ELIGIBLE, BaselineGateV4.evaluate(clean, modelV2("BES_DUAL_OK")).verdict)

        val droppedB = manifestWithTiming("BES_DUAL_DROP_B") + ("dual_audio" to linkedMapOf(
            "schema" to M4AudioRecorder.DUAL_AUDIO_SCHEMA,
            "receivers" to linkedMapOf(
                "RX-A" to linkedMapOf("input_chunks_dropped" to 0L),
                "RX-B" to linkedMapOf("input_chunks_dropped" to 1L),
            ),
        ))
        val res = BaselineGateV4.evaluate(droppedB, modelV2("BES_DUAL_DROP_B"))
        assertEquals(BaselineQualityVerdict.INELIGIBLE, res.verdict)
        assertTrue(res.level1Failures.any { "audio RX-B: no_dsp_input_loss" in it })
    }
}
