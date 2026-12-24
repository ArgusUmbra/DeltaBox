package org.deltabox.android.sb

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.TestJson
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.FakeRxD
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.m4.BaselineRegistry
import org.deltabox.android.m4.BaselineUse
import org.deltabox.android.m4.Bes
import org.deltabox.android.m4.M4Analyzer
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.Synth
import org.deltabox.android.m4.VadEngines
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant

/**
 * Simulated JVM unit tests for Phase 2 configurable spirit-box engine (SB-DS1).
 * These verify configuration safety, planning, persistence, fingerprinting, baseline compatibility refusal,
 * long-dwell VAD windowing, and software-receiver acquisition/sealing (NOT live hardware validation).
 */
class SpiritBoxTest {
    @get:Rule val tmp = TemporaryFolder()

    private val passDsp = DspPreflight("test: 2 monitors + FM", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)

    private fun lines(d: File, f: String): List<Map<*, *>> =
        File(d, f).readLines().filter { it.isNotBlank() }.map { TestJson.parse(it) as Map<*, *> }

    // ------------------------------------------------------------ 1. Ascending, descending & legacy preset
    @Test fun `legacy preset matches validated M3 plan and ascending vs descending plans order accurately`() {
        val legacy = SpiritBoxConfig.LEGACY_FM
        val lv = legacy.validate()
        assertTrue(lv.errors.toString(), lv.ok)
        assertEquals(SpiritBoxValidation.STATUS_VALIDATED_LEGACY, lv.hardwareValidationStatus)
        assertEquals(100, lv.activeChannelsHz.size)
        assertEquals(88_100_000, lv.orderedSequenceHz.first())
        assertEquals(107_900_000, lv.orderedSequenceHz.last())
        assertEquals(300, lv.slots)

        // Legacy preset maps to identical DualPlan SHA-256 as M3-DS1 default DualConfig
        val legacyDual = legacy.toDualConfig()
        assertNull(legacyDual.sequenceHz)
        assertEquals(DualConfig().plan.sha256, legacyDual.plan.sha256)

        // Descending preset reverses the sequence and is explicitly PROVISIONAL
        val rev = SpiritBoxConfig.forPreset(SweepPreset.FM_REVERSE)
        val rv = rev.validate()
        assertTrue(rv.ok)
        assertEquals(SpiritBoxValidation.STATUS_PROVISIONAL, rv.hardwareValidationStatus)
        assertEquals(lv.orderedSequenceHz.reversed(), rv.orderedSequenceHz)
        val revDual = rev.toDualConfig()
        assertEquals(lv.orderedSequenceHz.reversed(), revDual.sequenceHz)
        assertEquals(107_900_000, revDual.plan.frequencyOfSlot(0))
        assertEquals(107_700_000, revDual.plan.frequencyOfSlot(1))
    }

    // ------------------------------------------------------------ 2. Deterministic randomized sequences
    @Test fun `randomized sweep is deterministic per seed and distinct across seeds`() {
        val r1a = SpiritBoxConfig.forPreset(SweepPreset.FM_RANDOM, seed = 42L)
        val r1b = SpiritBoxConfig.forPreset(SweepPreset.FM_RANDOM, seed = 42L)
        val r2 = SpiritBoxConfig.forPreset(SweepPreset.FM_RANDOM, seed = 99L)
        val v1a = r1a.validate(); val v1b = r1b.validate(); val v2 = r2.validate()
        assertTrue(v1a.ok && v1b.ok && v2.ok)
        assertEquals(v1a.orderedSequenceHz, v1b.orderedSequenceHz)
        assertNotEquals(v1a.orderedSequenceHz, v2.orderedSequenceHz)
        assertEquals(v1a.activeChannelsHz.toSet(), v1a.orderedSequenceHz.toSet())
        assertNotEquals(v1a.activeChannelsHz, v1a.orderedSequenceHz)
        assertEquals(42L, r1a.toMap()["random_seed"])
        assertNull(SpiritBoxConfig.LEGACY_FM.toMap()["random_seed"])
    }

    // ------------------------------------------------------------ 3. Frequency exclusions
    @Test fun `frequency exclusions remove channels, warn on off-raster, and reject fewer than two channels`() {
        val (excl, err) = SpiritBoxConfig.parseExclusionsMhz("88.3, 88.7-89.1/0.2")
        assertNull(err)
        assertEquals(listOf(88_300_000, 88_700_000, 88_900_000, 89_100_000), excl)

        val cfg = SpiritBoxConfig(startHz = 88_100_000, stopHz = 89_300_000, stepHz = 200_000, exclusionsHz = excl)
        val v = cfg.validate()
        assertTrue(v.ok)
        assertEquals(listOf(88_100_000, 88_500_000, 89_300_000), v.activeChannelsHz)
        assertEquals(listOf(88_100_000, 88_500_000, 89_300_000), cfg.toDualConfig().sequenceHz)

        // Off-raster exclusion produces a clear warning
        val off = cfg.copy(exclusionsHz = listOf(88_200_000))
        assertTrue(off.validate().warnings.any { "do not fall on the active sweep raster" in it })

        // Excluding all but 1 channel is rejected
        val tooFew = SpiritBoxConfig(startHz = 88_100_000, stopHz = 88_300_000, stepHz = 200_000, exclusionsHz = listOf(88_300_000))
        assertFalse(tooFew.validate().ok)
        assertTrue(tooFew.validate().errors.any { "active channel" in it })

        // Invalid exclusion text reports parse error cleanly
        val (_, badErr) = SpiritBoxConfig.parseExclusionsMhz("99.1-98.0")
        assertTrue(badErr != null)
    }

    // ------------------------------------------------------------ 4. Frequency & gain validation
    @Test fun `frequency bounds, step alignment and independent R820T gain validation`() {
        // Out of R820T range
        assertFalse(SpiritBoxConfig(startHz = 10_000_000, stopHz = 20_000_000).validate().ok)
        assertFalse(SpiritBoxConfig(startHz = 1_800_000_000, stopHz = 1_802_000_000).validate().ok)
        // Stop < start
        assertFalse(SpiritBoxConfig(startHz = 100_000_000, stopHz = 99_000_000).validate().ok)
        // Non-whole steps
        assertFalse(SpiritBoxConfig(startHz = 88_100_000, stopHz = 88_400_000, stepHz = 200_000).validate().ok)
        // Step too small / too large
        assertFalse(SpiritBoxConfig(startHz = 88_100_000, stopHz = 88_200_000, stepHz = 5_000).validate().ok)
        assertFalse(SpiritBoxConfig(startHz = 88_000_000, stopHz = 92_000_000, stepHz = 2_000_000).validate().ok)

        // Independent supported R820T gains accepted (as PROVISIONAL)
        val indGain = SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbA = 166, gainTenthDbB = 297)
        val gv = indGain.validate()
        assertTrue(gv.errors.toString(), gv.ok)
        assertEquals(SpiritBoxValidation.STATUS_PROVISIONAL, gv.hardwareValidationStatus)
        val dual = indGain.toDualConfig()
        assertEquals(166, dual.base.gainTenthDbA)
        assertEquals(297, dual.base.gainTenthDbB)

        // Unsupported intermediate gain values rejected
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbA = 50).validate().ok)
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbB = 500).validate().ok)
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbA = -1).validate().ok)
    }

    // ------------------------------------------------------------ 5. Dwell & duration validation
    @Test fun `dwell safety rejects unsafe speeds and distinguishes provisional from hardware-validated`() {
        // Below 150 ms rejected (cannot satisfy 90 ms worst exclusion + 50 ms overlap + 3x10 ms blocks)
        val fast = SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 100)
        val fv = fast.validate()
        assertFalse(fv.ok)
        assertEquals(SpiritBoxValidation.STATUS_REJECTED, fv.hardwareValidationStatus)
        assertTrue(fv.errors.any { "below safe minimum 150 ms" in it })

        // 149 ms rejected, 150 ms accepted as PROVISIONAL (never claimed hardware-validated)
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 149).validate().ok)
        val p150 = SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 150).validate()
        assertTrue(p150.ok)
        assertEquals(SpiritBoxValidation.STATUS_PROVISIONAL, p150.hardwareValidationStatus)
        assertTrue(p150.warnings.any { "PROVISIONAL" in it })

        // Long dwell > 512 ms explicitly flags chunked VAD windowing
        val longDwell = SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 2_000, durationSec = 60).validate()
        assertTrue(longDwell.ok)
        assertTrue(longDwell.exceedsSingleVadWindow)
        assertTrue(longDwell.vadWindowsPerSlotEstimate >= 4)
        assertTrue(longDwell.warnings.any { "16384-sample" in it && "chunked VAD" in it })

        // Exceeding MAX_DWELL_MS rejected
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 31_000, durationSec = 120).validate().ok)

        // Duration bounds and >= 2 dwells check
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(durationSec = 4).validate().ok)
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(durationSec = 3601).validate().ok)
        assertFalse(SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 5_000, durationSec = 8).validate().ok)
        // Short valid session adjusts IQ window safely inside stream duration
        val shortCfg = SpiritBoxConfig.LEGACY_FM.copy(durationSec = 10)
        val (recStart, recBytes) = shortCfg.iqWindowBytes()
        assertTrue(recStart > 0 && recStart + recBytes < 2L * shortCfg.sampleRate * shortCfg.durationSec)
    }

    // ------------------------------------------------------------ 6. Configuration persistence
    @Test fun `configuration persists across restarts and falls back safely on corrupt input`() {
        val backing = HashMap<String, String>()
        val store = object : StringStore {
            override fun getString(key: String): String? = backing[key]
            override fun putString(key: String, value: String) { backing[key] = value }
        }
        val prefs1 = SpiritBoxPrefs(store)
        assertEquals(SpiritBoxConfig.LEGACY_FM, prefs1.load())

        val custom = SpiritBoxConfig(
            preset = SweepPreset.CUSTOM,
            startHz = 90_100_000,
            stopHz = 95_100_000,
            stepHz = 100_000,
            dwellMs = 250,
            direction = SweepDirection.RANDOMIZED,
            durationSec = 120,
            gainTenthDbA = 125,
            gainTenthDbB = 207,
            exclusionsHz = listOf(91_500_000, 93_300_000),
            seed = 777L,
            setupLabel = "field-kit-1",
            recordAudio = true,
        )
        prefs1.save(custom)

        // Simulate app restart with fresh SpiritBoxPrefs instance over same backing store
        val prefs2 = SpiritBoxPrefs(store)
        assertEquals(custom, prefs2.load())

        // Corrupt JSON recovers cleanly to LEGACY_FM without crashing
        backing[SpiritBoxPrefs.KEY_CONFIG_JSON] = "{not valid json"
        assertEquals(SpiritBoxConfig.LEGACY_FM, prefs2.load())
    }

    // ------------------------------------------------------------ 7. Configuration fingerprint sensitivity
    @Test fun `configuration fingerprint changes whenever any measurement-relevant setting changes`() {
        val base = SpiritBoxConfig.LEGACY_FM
        val baseSha = base.fingerprintSha256()
        val variants = listOf(
            "start/stop" to base.copy(startHz = 88_300_000),
            "step" to base.copy(stepHz = 100_000),
            "direction" to base.copy(direction = SweepDirection.DESCENDING),
            "random seed" to base.copy(direction = SweepDirection.RANDOMIZED, seed = 2L),
            "exclusions" to base.copy(exclusionsHz = listOf(99_100_000)),
            "dwell" to base.copy(dwellMs = 250),
            "settle" to base.copy(settleMs = 15),
            "gain A" to base.copy(gainTenthDbA = 77),
            "gain B" to base.copy(gainTenthDbB = 77),
            "setup label" to base.copy(setupLabel = "bench-2"),
        )
        for ((name, cfg) in variants) {
            assertNotEquals("fingerprint must change for $name", baseSha, cfg.fingerprintSha256())
        }
        // Seed difference in randomized mode changes fingerprint; different seed when ASCENDING does not alter sequence
        val rand1 = base.copy(direction = SweepDirection.RANDOMIZED, seed = 1L)
        val rand2 = base.copy(direction = SweepDirection.RANDOMIZED, seed = 2L)
        assertNotEquals(rand1.fingerprintSha256(), rand2.fingerprintSha256())
    }

    // ------------------------------------------------------------ 8. Incompatible baseline refusal
    @Test fun `incompatible sweep settings cannot silently reuse an active BES baseline`() {
        val baseCfg = DualConfig()
        val fp = M4Analyzer.fingerprint(baseCfg, emptyMap(), "bench", "test")
        val model = linkedMapOf<String, Any?>(
            "schema" to Bes.SCHEMA_V2,
            "rules" to Bes.RULES_V2,
            "baseline_id" to "20261209_000000_android_m4_bes",
            "created" to Instant.now().toString(),
            "fingerprint" to fp,
            "class_counts" to mapOf("QUIET" to 100, "INSUFFICIENT" to 0),
            "frequencies" to emptyList<Any>(),
        )
        val sha = Bes.sha256(model)
        // Check Bes.incompatibilities directly against modified DualConfigs
        val incompatCases = listOf(
            "descending sequence" to SpiritBoxConfig.forPreset(SweepPreset.FM_REVERSE).toDualConfig(),
            "randomized sequence" to SpiritBoxConfig.forPreset(SweepPreset.FM_RANDOM, seed = 7L).toDualConfig(),
            "excluded channel" to SpiritBoxConfig.LEGACY_FM.copy(exclusionsHz = listOf(99_100_000)).toDualConfig(),
            "changed dwell" to SpiritBoxConfig.LEGACY_FM.copy(dwellMs = 250).toDualConfig(),
            "changed gain A" to SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbA = 77).toDualConfig(),
            "changed gain B" to SpiritBoxConfig.LEGACY_FM.copy(gainTenthDbB = 125).toDualConfig(),
            "changed step" to SpiritBoxConfig.LEGACY_FM.copy(stepHz = 100_000).toDualConfig(),
        )
        for ((label, modCfg) in incompatCases) {
            val modFp = M4Analyzer.fingerprint(modCfg, emptyMap(), "bench", "test")
            val diff = Bes.incompatibilities(model, modFp)
            assertTrue("expected refusal for $label, got $diff", diff.isNotEmpty())
        }

        // Also verify through BaselineRegistry.forInvestigation with a real VALID active entry
        val regDir = tmp.newFolder("reg")
        val now = Instant.parse("2026-12-09T12:00:00Z").toEpochMilli()
        val reg = BaselineRegistry(regDir, nowMs = { now })
        val freshModel = model + ("created" to Instant.ofEpochMilli(now - 60_000).toString())
        val freshSha = Bes.sha256(freshModel)
        File(regDir, "baselines").mkdirs()
        File(regDir, "baselines/$freshSha.json").writeText(Bes.canonical(freshModel))
        File(regDir, BaselineRegistry.REGISTRY_FILE).writeText(
            org.deltabox.android.record.Json.write(mapOf(
                "schema" to BaselineRegistry.SCHEMA,
                "entries" to listOf(mapOf(
                    "baseline_id" to freshModel["baseline_id"],
                    "sha256" to freshSha,
                    "status" to "VALID",
                    "active" to true,
                    "gate" to org.deltabox.android.m4.BaselineGate.VERSION,
                ))
            ))
        )
        // Compatible legacy config succeeds
        assertTrue(reg.forInvestigation(baseCfg, "bench") is BaselineUse.Usable)
        // Incompatible descending / gain / dwell / setup configs are all refused
        for ((label, modCfg) in incompatCases) {
            val use = reg.forInvestigation(modCfg, "bench")
            assertTrue("BaselineRegistry must refuse $label, got $use", use is BaselineUse.Refused)
        }
        assertTrue(reg.forInvestigation(baseCfg, "other-setup") is BaselineUse.Refused)
    }

    // ------------------------------------------------------------ 9. Long-dwell VAD 16 384-sample handling
    @Test fun `long dwell VAD chunks without silent truncation and legacy mode flags truncation explicitly`() {
        val storage = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val longAudio = Synth.vowel(1.2, 140.0) // 38 400 samples > 2 x 16 384 at 32 kHz
        assertTrue(longAudio.size > 2 * M4AudioRecorder.VAD_MAX_SAMPLES)

        // Chunked mode (SB-DS1): splits into 3 windows (16384, 16384, 5632), zero truncation
        val dirChunk = storage.createSession("VAD_CHUNKED")
        val recChunk = M4AudioRecorder(dirChunk, Synth.RATE, VadEngines.KOTLIN, chunkLongSlots = true)
        var pos = 0
        while (pos < longAudio.size) {
            val len = minOf(4096, longAudio.size - pos)
            val slice = longAudio.copyOfRange(pos, pos + len)
            recChunk.onSegment(1L, true, pos.toLong() * 64L, (pos + len).toLong() * 64L, slice, len)
            pos += len
        }
        assertTrue(recChunk.finish())
        recChunk.audio.close(); recChunk.index.close(); recChunk.vadSink.close()
        assertEquals(0L, recChunk.truncatedSlots.get())
        assertEquals(3L, recChunk.windowsAnalyzed.get())
        val chunkRows = lines(File(tmp.root, "VAD_CHUNKED"), M4AudioRecorder.VAD_FILE)
        assertEquals(3, chunkRows.size)
        assertEquals(listOf(0, 1, 2), chunkRows.map { (it["window_index"] as Number).toInt() })
        assertEquals(listOf(16384, 16384, longAudio.size - 32768), chunkRows.map { (it["samples"] as Number).toInt() })
        assertTrue(chunkRows.all { it["truncated"] == false && (it["vad_max_samples"] as Number).toInt() == 16384 })
        // Audio file itself retains every single sample
        assertEquals(longAudio.size.toLong(), recChunk.totalSamples)

        // Non-chunked mode (legacy M4 safety): NEVER truncates silently — counts 1 truncated slot & writes explicit metadata
        val dirLegacy = storage.createSession("VAD_LEGACY_TRUNC")
        val recLegacy = M4AudioRecorder(dirLegacy, Synth.RATE, VadEngines.KOTLIN, chunkLongSlots = false)
        pos = 0
        while (pos < longAudio.size) {
            val len = minOf(4096, longAudio.size - pos)
            val slice = longAudio.copyOfRange(pos, pos + len)
            recLegacy.onSegment(1L, true, pos.toLong() * 64L, (pos + len).toLong() * 64L, slice, len)
            pos += len
        }
        assertTrue(recLegacy.finish())
        recLegacy.audio.close(); recLegacy.index.close(); recLegacy.vadSink.close()
        assertEquals(1L, recLegacy.truncatedSlots.get()) // counted once per slot, not per segment
        val legRows = lines(File(tmp.root, "VAD_LEGACY_TRUNC"), M4AudioRecorder.VAD_FILE)
        assertEquals(1, legRows.size)
        assertEquals(true, legRows[0]["truncated"])
        assertEquals(16384, (legRows[0]["samples"] as Number).toInt())
        assertEquals(longAudio.size, (legRows[0]["total_valid_samples"] as Number).toInt())
        assertEquals(16384, (legRows[0]["vad_max_samples"] as Number).toInt())
    }

    // ------------------------------------------------------------ 10. Standalone SB-DS1 acquisition & sealing
    @Test fun `standalone spirit-box runs randomized sweep with exclusions, independent gains, audio attribution and no BES`() {
        val sbCfg = SpiritBoxConfig(
            preset = SweepPreset.CUSTOM,
            startHz = 88_100_000,
            stopHz = 88_900_000,
            stepHz = 200_000,
            dwellMs = 400, // JVM timer-safe dwell (production floor is 150 ms, validated 200 ms)
            direction = SweepDirection.RANDOMIZED,
            durationSec = 5,
            gainTenthDbA = 166,
            gainTenthDbB = 297,
            exclusionsHz = listOf(88_500_000),
            seed = 12345L,
            recordAudio = true,
        )
        val v = sbCfg.validate()
        assertTrue(v.errors.toString(), v.ok)
        assertFalse(88_500_000 in v.orderedSequenceHz)

        // Build lightweight JVM-rate DualConfig preserving the exact sequence, gains and exclusions
        val rate = 64_000
        val baseDual = sbCfg.toDualConfig()
        val testDual = baseDual.copy(
            base = baseDual.base.copy(rate = rate, streamMs = 3_000L, recordStartBytes = 12_800L, recordBytes = 25_600L,
                fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640,
            maxStartLatenessMs = 150,
        )
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate, scale = 0.5)
        val storage = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = storage.createSession("SB_RANDOM_RUN")
        val pf = Preflight.run(dir, 4096)
        val s = DualSweepSession(
            cfg = testDual,
            rxA = a,
            rxB = b,
            dir = dir,
            meta = mapOf("run_id" to "SB_RANDOM_RUN", "simulated" to true,
                "host" to mapOf("app_version" to "0.4.8-p2", "app_version_code" to 13L)),
            preflight = pf,
            audio = CountingSink(2_000),
            dspPreflight = passDsp,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            analysis = null,
            r1ShadowEnabled = true, // verify shadow mode marks NOT_APPLICABLE and keeps enforcement DISABLED
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            chunkLongVadSlots = true,
            extraManifestProvider = { rb -> SpiritBoxProtocol.sessionMetadata(sbCfg, rb, "0.4.8-p2") },
        )
        val m = s.run()
        val runDir = File(tmp.root, "SB_RANDOM_RUN")

        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(SpiritBoxProtocol.SESSION_SCHEMA, m["schema"])
        assertNull("standalone sweep must not emit M4 analysis section", m["analysis"])

        // Executed sequence matches deterministic seeded order and skips excluded 88.5 MHz
        assertEquals(testDual.plan.frequencyOfSlot(0), a.configuredHz)
        assertEquals(testDual.plan.frequencyOfSlot(0), b.configuredHz)
        assertTrue(a.retunes.size >= 4)
        assertEquals((1..a.retunes.size).map { testDual.plan.frequencyOfSlot(it.toLong()) }, a.retunes)
        assertEquals(a.retunes, b.retunes)
        assertFalse(88_500_000 in a.retunes)

        // Independent receiver gains recorded in manifest config and tuner readback
        @Suppress("UNCHECKED_CAST") val cfgMap = m["config"] as Map<String, Any?>
        @Suppress("UNCHECKED_CAST") val gainsMap = cfgMap["gain_tenth_db"] as Map<String, Any?>
        assertEquals(166, gainsMap["RX-A"])
        assertEquals(297, gainsMap["RX-B"])

        // Spirit-box metadata & fingerprint present
        @Suppress("UNCHECKED_CAST") val sbMeta = m["spirit_box"] as Map<String, Any?>
        assertEquals("STANDALONE_NO_BASELINE", sbMeta["baseline_mode"])
        assertEquals(12345L, sbMeta["random_seed"])
        assertEquals(v.orderedSequenceHz, sbMeta["executed_sequence_hz"])
        assertEquals(SpiritBoxValidation.STATUS_PROVISIONAL, sbMeta["hardware_validation_status"])
        assertTrue((sbMeta["configuration_fingerprint_sha256"] as String).length == 64)

        // R1 shadow stays disabled/observation-only and marks non-legacy SB-DS1 as NOT_APPLICABLE
        @Suppress("UNCHECKED_CAST") val shadow = m["r1_health_shadow"] as Map<String, Any?>
        assertEquals("SHADOW_ONLY", shadow["mode"])
        assertEquals("DISABLED", shadow["enforcement"])
        assertEquals("NOT_APPLICABLE", shadow["would_decide"])

        // Audio attribution, measurement intervals, timelines and seal all intact
        val sealText = File(runDir, DualSweepSession.SEAL_FILE).readText()
        for (req in listOf("dual_sweep_plan.json", "session_plan.json", "timeline_A.jsonl", "timeline_B.jsonl",
            "blocks_A.jsonl", "blocks_B.jsonl", "dual_slots.jsonl", "rx_A.iq.u8", "rx_B.iq.u8",
            M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.AUDIO_INDEX_FILE, M4AudioRecorder.VAD_FILE, "manifest.json")) {
            assertTrue("missing from seal: $req", sealText.contains("\"$req\""))
        }
        val audioIdx = lines(runDir, M4AudioRecorder.AUDIO_INDEX_FILE)
        assertTrue(audioIdx.isNotEmpty())
        assertEquals(File(runDir, M4AudioRecorder.AUDIO_FILE).length(), 2L * (audioIdx.last()["sample_to"] as Number).toLong())
        val tlA = lines(runDir, "timeline_A.jsonl")
        assertTrue(tlA.drop(1).all { (it["valid_from_accepted"] as Number).toLong() > (it["accepted_at_request"] as Number).toLong() })
        val blA = lines(runDir, "blocks_A.jsonl")
        assertTrue(blA.isNotEmpty() && blA.all { it["robust_floor_dbfs_per_bin"] != null })
    }

    // ------------------------------------------------------------ 11. Early termination & sealing
    @Test fun `early operator stop on configurable spirit-box terminates cleanly and seals partial evidence`() {
        val sbCfg = SpiritBoxConfig.forPreset(SweepPreset.FM_REVERSE, durationSec = 10)
        val rate = 64_000
        val testDual = sbCfg.toDualConfig().copy(
            base = sbCfg.toDualConfig().base.copy(
                sweep = org.deltabox.android.m2.SweepPlan(startHz = 88_100_000, stopHz = 88_900_000, dwellMs = 400),
                rate = rate, streamMs = 8_000L, recordStartBytes = 12_800L, recordBytes = 25_600L,
                fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000,
            ),
            blockSamples = 640,
            maxStartLatenessMs = 150,
            sequenceHz = listOf(88_900_000, 88_700_000, 88_500_000, 88_300_000, 88_100_000),
        )
        val storage = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = storage.createSession("SB_EARLY_STOP")
        val pf = Preflight.run(dir, 4096)
        val progressEvents = ArrayList<Map<String, Any?>>()
        val s = DualSweepSession(
            cfg = testDual,
            rxA = FakeRxD(1, rate),
            rxB = FakeRxD(2, rate),
            dir = dir,
            meta = mapOf("run_id" to "SB_EARLY_STOP", "simulated" to true),
            preflight = pf,
            audio = CountingSink(2_000),
            dspPreflight = passDsp,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            analysis = null,
            onProgress = { synchronized(progressEvents) { progressEvents += it } },
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            chunkLongVadSlots = true,
            extraManifestProvider = { rb -> SpiritBoxProtocol.sessionMetadata(sbCfg, rb, "test") },
        )
        val stopper = Thread { Thread.sleep(1_200); s.requestStop("operator stop") }.apply { start() }
        val m = s.run(); stopper.join()

        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue((m["incomplete_reasons"] as List<*>).any { "operator stop" in it.toString() })
        assertTrue(m["seal_sha256"] != null)
        assertTrue(File(tmp.root, "SB_EARLY_STOP/seal.json").isFile)
        assertTrue(progressEvents.any { ((it["elapsed_ms"] as? Number)?.toLong() ?: 0L) > 0L && (it["planned_duration_ms"] as? Number)?.toLong() == 8_000L })
    }
}
