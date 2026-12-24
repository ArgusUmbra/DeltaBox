package org.deltabox.android.m4

import org.deltabox.android.m2.PowerMonitor
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.stream.DeliveryTiming
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.pow
import kotlin.math.sin
import kotlin.math.sqrt
import kotlin.random.Random

/**
 * Mandatory Environmental Neutrality regression tests (Phase 4F.3 / 0.12.3-p4f3).
 *
 * Exercises the ACTUAL measurement-building and eligibility pipeline:
 *   Synthetic u8 IQ -> [PowerMonitor] (10 ms blocks + inband_p15_gamma_corrected robust floor)
 *   -> [Bes.slotMeasures] -> [BesAcquisitionExclusions.compute] -> [Bes.buildV2]
 *   -> [BaselineGateV4.evaluate] -> [BaselineRegistry] / [VprCalibration.vadHistory]
 *
 * Permanent principle verified:
 *   DeltaBox measures the environment as it exists, never rejecting legitimate environmental RF/audio
 *   characteristics while continuing to fail closed on genuine Category-A instrument failures.
 */
class EnvironmentalNeutralityTest {
    @get:Rule val tmp = TemporaryFolder()

    private val rate = 1_024_000
    private val blockSamples = 10_240
    private val fftSize = 1024
    private val channels = (0 until 10).map { 88_100_000 + it * 200_000 }
    private val cycles = 9
    private val totalSlots = channels.size * cycles // 90 scored slots (1..90)
    private val t0 = Instant.parse("2026-12-22T06:00:00Z").toEpochMilli()
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val fp = M4Analyzer.fingerprint(
        cfg,
        mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)),
        "env-neutrality-bench",
        "0.12.3-p4f3",
    )

    private fun gauss(r: Random): Double {
        var u = 0.0
        while (u == 0.0) u = r.nextDouble()
        return sqrt(-2.0 * ln(u)) * cos(2.0 * PI * r.nextDouble())
    }

    /** Generate u8 IQ for [nBlocks] 10 ms blocks: complex white noise + optional FM carriers (offsetHz -> amplitude). */
    private fun synthIq(
        nBlocks: Int,
        noiseSigma: Double,
        carriers: List<Pair<Double, Double>>,
        seed: Int,
    ): ByteArray {
        val nSamples = nBlocks * blockSamples
        val r = Random(seed)
        val out = ByteArray(2 * nSamples)
        val ph = DoubleArray(carriers.size)
        for (i in 0 until nSamples) {
            var re = noiseSigma * gauss(r)
            var im = noiseSigma * gauss(r)
            val t = i.toDouble() / rate
            for ((k, c) in carriers.withIndex()) {
                val (offHz, amp) = c
                val f = offHz + 75_000.0 * sin(2.0 * PI * 1_000.0 * t + k * 0.5)
                ph[k] += 2.0 * PI * f / rate
                re += amp * cos(ph[k])
                im += amp * sin(ph[k])
            }
            out[2 * i] = (127.5 + 127.5 * re).toInt().coerceIn(0, 255).toByte()
            out[2 * i + 1] = (127.5 + 127.5 * im).toInt().coerceIn(0, 255).toByte()
        }
        return out
    }

    private data class PipelineOutput(
        val manifest: Map<String, Any?>,
        val model: Map<String, Any?>,
        val exclusions: BesAcquisitionExclusions.Result,
        val assessment: BaselineGateV4.Assessment,
        val measuresA: List<SlotMeasure>,
        val measuresB: List<SlotMeasure>,
    )

    /**
     * Runs synthetic per-slot IQ through the REAL PowerMonitor -> Bes.slotMeasures ->
     * BesAcquisitionExclusions -> Bes.buildV2 -> BaselineGateV4 pipeline.
     */
    private fun runRealBesPipeline(
        runId: String,
        numCycles: Int = cycles,
        perSlotSignal: (role: String, cycle: Int, chIdx: Int) -> Pair<Double, List<Pair<Double, Double>>>,
        timelineMutator: ((role: String, slot: Long, hz: Int) -> Triple<String, Long, String>)? = null,
        manifestMutator: ((Map<String, Any?>) -> Map<String, Any?>)? = null,
    ): PipelineOutput {
        val nScored = channels.size * numCycles
        val blocksPerSlot = 6 // >= 3 blocks per slot required by Bes.slotMeasures
        val bytesPerBlock = blockSamples * 2L
        val slotStrideBytes = (blocksPerSlot + 2) * bytesPerBlock

        val rowsLite = LinkedHashMap<String, MutableList<RxRowLite>>()
        val tlAcq = LinkedHashMap<String, MutableList<BesAcquisitionExclusions.TimelineRowAcq>>()
        val blocksMap = LinkedHashMap<String, MutableList<BlockLite>>()
        val measures = LinkedHashMap<String, List<SlotMeasure>>()

        for ((roleIdx, role) in listOf("RX-A", "RX-B").withIndex()) {
            val mon = PowerMonitor(rate, blockSamples, fftSize)
            val rLite = ArrayList<RxRowLite>()
            val rAcq = ArrayList<BesAcquisitionExclusions.TimelineRowAcq>()
            val bl = ArrayList<BlockLite>()

            // Slot 0 = INITIAL
            rLite += RxRowLite(slot = 0L, hz = channels[0], tuned = true, executed = true, acceptedAtRequest = 0L, validFrom = bytesPerBlock)
            rAcq += BesAcquisitionExclusions.TimelineRowAcq(0L, "INITIAL", channels[0].toLong(), channels[0].toLong(), 1_000_000_000L, true, "LOCKED")

            var slot = 1L
            for (cyc in 0 until numCycles) {
                for ((ci, hz) in channels.withIndex()) {
                    val reqByte = slot * slotStrideBytes
                    val validByte = reqByte + bytesPerBlock
                    val tReqNs = 1_000_000_000L + slot * 200_000_000L
                    val mut = timelineMutator?.invoke(role, slot, hz)
                    val status = mut?.first ?: "OK"
                    val readbackHz = mut?.second ?: hz.toLong()
                    val pll = mut?.third ?: "LOCKED"

                    val tuned = (status == "OK" && readbackHz == hz.toLong())
                    val executed = status in setOf("OK", "RETUNE_FAILED")
                    rLite += RxRowLite(slot, hz, tuned, executed, reqByte, validByte)
                    rAcq += BesAcquisitionExclusions.TimelineRowAcq(slot, status, hz.toLong(), readbackHz, tReqNs, true, pll)

                    val (sigma, carriers) = perSlotSignal(role, cyc, ci)
                    val iq = synthIq(blocksPerSlot, sigma, carriers, seed = roleIdx * 100_000 + slot.toInt())
                    mon.feed(iq, 0, iq.size, validByte, { b -> tReqNs + ((b - validByte) * 1_000_000_000L) / (2L * rate) }) { obs ->
                        bl += BlockLite(
                            from = obs.fromAccepted,
                            to = obs.toAccepted,
                            tEndNs = obs.tEndNs,
                            powerDbfs = obs.powerDbfs,
                            floorDbfs = obs.noiseFloorDbfsPerBin,
                            centerDbfs = obs.centerDbfs,
                            centerOverFloorDb = obs.centerOverFloorDb,
                            complete = obs.complete,
                            robustFloorDbfs = obs.robustFloorDbfsPerBin,
                            centerOverRobustFloorDb = obs.centerOverRobustFloorDb,
                        )
                    }
                    slot++
                }
            }
            rowsLite[role] = rLite
            tlAcq[role] = rAcq
            blocksMap[role] = bl
            measures[role] = Bes.slotMeasures(rLite, bl)
        }

        // Build clean acquisition manifest matching nScored slots
        var manifest = buildHealthyManifest(runId, nScored)
        if (manifestMutator != null) manifest = manifestMutator(manifest)

        @Suppress("UNCHECKED_CAST")
        val rxMap = manifest["receivers"] as Map<String, Map<String, Any?>>
        val excl = BesAcquisitionExclusions.compute(rxMap, tlAcq)
        val exclIds = excl.excludedSlots.keys

        val mABySlot = measures.getValue("RX-A").associateBy { it.slot }
        val mBBySlot = measures.getValue("RX-B").associateBy { it.slot }
        val abDiffs = LinkedHashMap<Int, MutableList<Double>>()
        for (s in 1L..nScored.toLong()) {
            if (s in exclIds) continue
            val a = mABySlot[s]; val b = mBBySlot[s]
            if (a != null && b != null) {
                abDiffs.getOrPut(a.hz) { ArrayList() } += (a.powerDb - b.powerDb)
            }
        }
        val plannedPerHz = channels.associateWith { numCycles }
        val exclHzBySlot = exclIds.associateWith { channels[((it - 1L) % channels.size).toInt()] }

        val model = Bes.buildV2(
            runId = runId,
            created = Instant.ofEpochMilli(t0).toString(),
            frequencies = channels,
            measures = measures,
            abDiffs = abDiffs,
            fingerprint = fp,
            sourceFiles = mapOf(M4AudioRecorder.VAD_FILE to "a".repeat(64)),
            excludedSlots = excl.excludedSlots,
            excludedHzBySlot = exclHzBySlot,
            plannedVisitsPerHz = plannedPerHz,
            plannedScoredSlots = nScored,
            exclusionsMeta = excl.toMap(nScored),
        )
        val assessment = BaselineGateV4.evaluate(manifest, model)
        return PipelineOutput(manifest, model, excl, assessment, measures.getValue("RX-A"), measures.getValue("RX-B"))
    }

    private fun buildHealthyManifest(runId: String, nScored: Int): Map<String, Any?> {
        var m = GateFixtures.manifest(runId, fp)
        m = GateFixtures.set(m, listOf("config", "stream_ms"), nScored * 200L)
        val secs = (nScored * 200 / 1000) + 1
        val perSecRows = (0 until secs).map { listOf(62L, 18.2, 13.8, 0L, 0L) }
        val dt = linkedMapOf<String, Any?>(
            "source" to "test",
            "late_threshold_ms" to 30L,
            "seconds" to secs,
            "late_total" to 0L,
            "late_seconds" to emptyList<Int>(),
            "per_second" to linkedMapOf("columns" to listOf("callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"), "rows" to perSecRows),
            "late_callback_events" to linkedMapOf("schema" to DeliveryTiming.LATE_EVENTS_SCHEMA, "capacity" to 64, "total_observed" to 0L, "recorded" to 0, "overflow" to false, "overflow_count" to 0L),
        )
        for (r in GateFixtures.ROLES) {
            m = GateFixtures.set(m, listOf("receivers", r, "derived", "callback_span_s_phone_clock"), (nScored + 1) * 0.2)
            m = GateFixtures.set(m, listOf("receivers", r, "stats", "first_callback_ns"), 1_000_000_000L)
            m = GateFixtures.set(m, listOf("receivers", r, "stats", "last_callback_ns"), 1_000_000_000L + secs * 1_000_000_000L)
            m = GateFixtures.set(m, listOf("receivers", r, "stats", "max_callback_gap_ns"), 22_000_000L)
            m = GateFixtures.set(m, listOf("receivers", r, "delivery_timing"), dt)
            m = GateFixtures.set(m, listOf("sweep", r, "slots_executed"), nScored.toLong())
            m = GateFixtures.set(m, listOf("sweep", r, "slots_failed"), 0L)
            m = GateFixtures.set(m, listOf("sweep", r, "slots_missed"), 0L)
            m = GateFixtures.set(m, listOf("sweep", r, "max_consecutive_missed_or_failed"), 0)
            m = GateFixtures.set(m, listOf("sweep", r, "blocks_incomplete"), 0L)
            m = GateFixtures.set(m, listOf("sweep", r, "blocks_incomplete_trailing_only"), true)
        }
        m = GateFixtures.set(m, listOf("dual", "slots_analysed"), nScored.toLong())
        m = GateFixtures.set(m, listOf("dual", "shared_valid_fraction"), 1.0)
        return m
    }

    @Suppress("UNCHECKED_CAST")
    private fun classCounts(model: Map<String, Any?>) = model["class_counts"] as Map<String, Int>

    @Suppress("UNCHECKED_CAST")
    private fun covSummary(model: Map<String, Any?>) = model["coverage_summary"] as Map<String, Any?>

    @Test fun `100 percent OCCUPIED band passes real PowerMonitor, robust-floor, and Gate4 cleanly`() {
        // Every channel has a strong on-center FM carrier (+20+ dB over floor) plus adjacent carriers.
        // Verifies PowerMonitor robust floor stays finite/valid on every block and never rejects an occupied band.
        val out = runRealBesPipeline("ENV_ALL_OCCUPIED", perSlotSignal = { _, _, _ ->
            0.015 to listOf(0.0 to 0.16, -200_000.0 to 0.10, 200_000.0 to 0.10)
        })
        assertEquals(0, out.exclusions.excludedSlotCount)
        assertEquals(totalSlots, out.measuresA.size)
        assertEquals(totalSlots, out.measuresB.size)
        assertTrue("all RX-A slots must have finite robustFloorDb", out.measuresA.all { it.robustFloorDb != null && it.robustFloorDb!!.isFinite() })
        assertTrue("all RX-B slots must have finite robustFloorDb", out.measuresB.all { it.robustFloorDb != null && it.robustFloorDb!!.isFinite() })
        val zero = mapOf("segments" to 0L, "samples" to 0L, "duration_ns" to 0L)
        fun assess(rxB: Map<String, Long>) = BaselineGateV4.evaluate(out.manifest + ("loss_accounting" to mapOf(
            "display_history_expired_queries" to mapOf("RX-A" to 15L, "RX-B" to 0L),
            "audio_history_expiration" to mapOf("RX-A" to zero, "RX-B" to rxB),
        )), out.model)
        assertTrue(assess(zero).eligible)
        val lost = assess(zero + ("segments" to 1L))
        assertFalse(lost.eligible)
        assertTrue(lost.level1Failures.any { "RX-B audio history" in it })
        assertEquals(channels.size, classCounts(out.model)["OCCUPIED"])
        assertEquals(0, classCounts(out.model)["INSUFFICIENT"])
        assertEquals(channels.size, covSummary(out.model)["full"])
        assertEquals(out.assessment.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, out.assessment.verdict)
    }

    @Test fun `100 percent QUIET band passes real PowerMonitor and Gate4 cleanly`() {
        val out = runRealBesPipeline("ENV_ALL_QUIET", perSlotSignal = { _, _, _ ->
            0.012 to emptyList()
        })
        assertEquals(0, out.exclusions.excludedSlotCount)
        assertEquals(channels.size, classCounts(out.model)["QUIET"])
        assertEquals(0, classCounts(out.model)["INSUFFICIENT"])
        assertEquals(channels.size, covSummary(out.model)["full"])
        assertEquals(out.assessment.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, out.assessment.verdict)
    }

    @Test fun `band-wide noise-floor jump during BES preserves all observations and remains ELIGIBLE`() {
        // Ambient noise floor rises +10 dB across the entire band on cycles 4..8 (legitimate environmental RFI change).
        val out = runRealBesPipeline("ENV_BANDWIDE_FLOOR_JUMP", perSlotSignal = { _, cyc, _ ->
            val sigma = if (cyc < 4) 0.010 else 0.032 // +10.1 dB band-wide noise rise
            sigma to emptyList()
        })
        assertEquals(0, out.exclusions.excludedSlotCount)
        assertEquals(totalSlots, out.measuresA.size)
        assertEquals(totalSlots, out.measuresB.size)
        assertTrue(out.measuresA.all { it.robustFloorDb != null && it.robustFloorDb!!.isFinite() })
        assertEquals(0, classCounts(out.model)["INSUFFICIENT"])
        assertEquals(channels.size, covSummary(out.model)["full"])
        assertEquals(out.assessment.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, out.assessment.verdict)
    }

    @Test fun `legitimate 18 dB inter-receiver difference is learned without exclusions or gate rejection`() {
        // RX-A has +18 dB higher signal/noise level than RX-B (e.g., antenna/cable/attenuator difference).
        val ratio = 10.0.pow(-18.0 / 20.0) // ~0.1259 amplitude (-18 dB power)
        val out = runRealBesPipeline("ENV_18DB_RX_DIFF", perSlotSignal = { role, _, _ ->
            if (role == "RX-A") 0.040 to listOf(0.0 to 0.25)
            else (0.040 * ratio) to listOf(0.0 to 0.25 * ratio)
        })
        assertEquals(0, out.exclusions.excludedSlotCount)
        assertEquals(0, classCounts(out.model)["INSUFFICIENT"])
        assertEquals(channels.size, covSummary(out.model)["full"])
        assertEquals(out.assessment.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, out.assessment.verdict)

        @Suppress("UNCHECKED_CAST")
        val freqs = out.model["frequencies"] as List<Map<String, Any?>>
        for (f in freqs) {
            val abMed = ((f["ab_diff_db"] as Map<*, *>)["median"] as Number).toDouble()
            assertTrue("expected ~18 dB learned A-B median, got $abMed", abs(abMed - 18.0) < 1.5)
        }
    }

    @Test fun `100 percent UNSTABLE rapid fading ramp through real PowerMonitor passes Gate4 cleanly`() {
        // Each cycle varies signal amplitude across a >15 dB range (heavy fading -> spread > 3 dB -> UNSTABLE).
        val out = runRealBesPipeline("ENV_ALL_UNSTABLE", perSlotSignal = { _, cyc, _ ->
            val dbOffset = -6.0 + cyc * 2.5 // 20 dB ramp across 9 cycles
            val amp = 0.06 * 10.0.pow(dbOffset / 20.0)
            0.015 to listOf(0.0 to amp.coerceAtMost(0.45))
        })
        assertEquals(0, out.exclusions.excludedSlotCount)
        assertEquals(0, classCounts(out.model)["INSUFFICIENT"])
        assertTrue("expected UNSTABLE channels from fading ramp, got ${classCounts(out.model)}",
            (classCounts(out.model)["UNSTABLE"] ?: 0) + (classCounts(out.model)["OCCUPIED"] ?: 0) == channels.size)
        // Verify pure fading noise+moderate carrier case specifically produces 100% UNSTABLE and ELIGIBLE
        val outUnstable = runRealBesPipeline("ENV_PURE_UNSTABLE", perSlotSignal = { _, cyc, _ ->
            val sigma = 0.008 * 10.0.pow((cyc * 2.4) / 20.0) // 19.2 dB pure ambient level swing, COF ~ 0 dB -> UNSTABLE
            sigma to emptyList()
        })
        assertEquals(0, outUnstable.exclusions.excludedSlotCount)
        assertEquals(channels.size, classCounts(outUnstable.model)["UNSTABLE"])
        assertEquals(0, classCounts(outUnstable.model)["INSUFFICIENT"])
        assertEquals(channels.size, covSummary(outUnstable.model)["full"])
        assertEquals(outUnstable.assessment.reasons.toString(), BaselineQualityVerdict.ELIGIBLE, outUnstable.assessment.verdict)
    }

    @Test fun `persistent VOICE_LIKE audio history never invalidates BES and is preserved for VPR calibration`() {
        // Synthesize periodic voiced 180 Hz harmonic waveform with speech-band formants (32 kHz, 120 ms) and run REAL Vad.analyze()
        val audioRate = 32_000
        val n = (0.12 * audioRate).toInt()
        val voicedPcm = FloatArray(n) { i ->
            val t = i.toDouble() / audioRate
            (0.14 * sin(2.0 * PI * 180.0 * t) +
                0.25 * sin(2.0 * PI * 360.0 * t) +
                0.22 * sin(2.0 * PI * 540.0 * t) +
                0.16 * sin(2.0 * PI * 720.0 * t) +
                0.10 * sin(2.0 * PI * 900.0 * t)).toFloat()
        }
        val vadCls = Vad.classify(Vad.features(voicedPcm, n, audioRate), audioRate)
        assertEquals("synthetic voiced waveform must classify VOICE_LIKE", VadClass.VOICE_LIKE, vadCls)

        // Build clean quiet-RF BES where EVERY slot has VOICE_LIKE audio
        val out = runRealBesPipeline("ENV_PERSISTENT_SPEECH", perSlotSignal = { _, _, _ ->
            0.012 to emptyList()
        })
        assertEquals(BaselineQualityVerdict.ELIGIBLE, out.assessment.verdict)
        assertEquals(0, out.exclusions.excludedSlotCount)

        // Build authenticated baseline VAD rows (100% VOICE_LIKE) and verify VprCalibration preserves them cleanly
        val vadRows = (1L..totalSlots.toLong()).map { slot -> slot to vadCls.name }
        val hist = VprCalibration.vadHistory(vadRows, channels, out.exclusions.excludedSlots.keys)
        assertEquals(channels.size, hist.size)
        for (hz in channels) {
            assertEquals(cycles, hist.getValue(hz)["analysed"])
            assertEquals(cycles, hist.getValue(hz)["VOICE_LIKE"])
        }
    }

    @Test fun `two materially different environmental baselines both qualify and coexist without contamination`() {
        // Baseline 1: 100% QUIET, low ambient noise
        val quietOut = runRealBesPipeline("ENV_BASE_QUIET", perSlotSignal = { _, _, _ ->
            0.010 to emptyList()
        })
        // Baseline 2: 100% OCCUPIED, +12 dB higher ambient floor + strong carriers
        val occOut = runRealBesPipeline("ENV_BASE_OCCUPIED", perSlotSignal = { _, _, _ ->
            0.040 to listOf(0.0 to 0.35)
        })
        assertEquals(BaselineQualityVerdict.ELIGIBLE, quietOut.assessment.verdict)
        assertEquals(BaselineQualityVerdict.ELIGIBLE, occOut.assessment.verdict)

        val sha1 = Bes.sha256(quietOut.model)
        val sha2 = Bes.sha256(occOut.model)
        assertNotEquals(sha1, sha2)

        val reg = BaselineRegistry(tmp.root) { t0 }
        // Record & explicitly activate Baseline 1
        val c1 = reg.considerDetailed(quietOut.manifest, quietOut.model, sha1)
        assertEquals(BaselinePersistenceStatus.COMMITTED, c1.status)
        assertEquals("CANDIDATE", c1.entry?.get("status"))
        val a1 = reg.activateCandidateDetailed("ENV_BASE_QUIET", sha1, "operator")
        assertEquals(BaselinePersistenceStatus.COMMITTED, a1.status)
        assertEquals(sha1, reg.activeSha())

        // Snapshot exact bytes of Baseline 1 model on disk before adding Baseline 2
        val f1 = File(tmp.root, "baselines/$sha1.json")
        val f1BytesBefore = f1.readBytes()

        // Record Baseline 2 (radically different RF environment): MUST qualify as CANDIDATE without auto-activating or altering Baseline 1
        val c2 = reg.considerDetailed(occOut.manifest, occOut.model, sha2)
        assertEquals(BaselinePersistenceStatus.COMMITTED, c2.status)
        assertEquals("CANDIDATE", c2.entry?.get("status"))
        assertEquals("ELIGIBLE", c2.entry?.get("quality_verdict"))
        assertEquals(sha1, reg.activeSha()) // Active baseline untouched!
        assertTrue(f1BytesBefore.contentEquals(f1.readBytes()))

        // Explicitly activate Baseline 2; Baseline 1 stays preserved byte-for-byte on disk and readable
        val a2 = reg.activateCandidateDetailed("ENV_BASE_OCCUPIED", sha2, "operator")
        assertEquals(BaselinePersistenceStatus.COMMITTED, a2.status)
        assertEquals(sha2, reg.activeSha())
        assertTrue(f1BytesBefore.contentEquals(f1.readBytes()))
        val m1Reload = reg.inspectModel(sha1) as? ModelLoadResult.Verified
        val m2Reload = reg.inspectModel(sha2) as? ModelLoadResult.Verified
        assertNotNull(m1Reload); assertNotNull(m2Reload)
        assertEquals(channels.size, (classCounts(m1Reload!!.model)["QUIET"] as Number).toInt())
        assertEquals(channels.size, (classCounts(m2Reload!!.model)["OCCUPIED"] as Number).toInt())
    }

    @Test fun `equivalent environmental scenarios with genuine instrument failures still fail closed`() {
        // Use the exact same healthy 100% OCCUPIED signal as the passing test, then inject real Category-A faults.
        val occSignal: (String, Int, Int) -> Pair<Double, List<Pair<Double, Double>>> = { _, _, _ ->
            0.015 to listOf(0.0 to 0.16, -200_000.0 to 0.10, 200_000.0 to 0.10)
        }

        // 1. Genuine USB sample drop (drop_chunks = 1) -> INELIGIBLE
        val usbDrop = runRealBesPipeline("FAIL_USB_DROP", perSlotSignal = occSignal, manifestMutator = { m ->
            GateFixtures.set(m, listOf("receivers", "RX-A", "stats", "drop_chunks"), 1L)
        })
        assertEquals(BaselineQualityVerdict.INELIGIBLE, usbDrop.assessment.verdict)

        // 2. Genuine USB transfer loss (xfer_lost = 1) -> INELIGIBLE
        val xferLost = runRealBesPipeline("FAIL_XFER_LOST", perSlotSignal = occSignal, manifestMutator = { m ->
            GateFixtures.set(m, listOf("receivers", "RX-B", "stats", "xfer_lost"), 1L)
        })
        assertEquals(BaselineQualityVerdict.INELIGIBLE, xferLost.assessment.verdict)

        // 3. Genuine systemic USB callback stall (> 80 ms) -> INELIGIBLE
        val stall = runRealBesPipeline("FAIL_STALL_85MS", perSlotSignal = occSignal, manifestMutator = { m ->
            GateFixtures.set(m, listOf("receivers", "RX-B", "stats", "max_callback_gap_ns"), 85_000_000L)
        })
        assertEquals(BaselineQualityVerdict.INELIGIBLE, stall.assessment.verdict)

        // 4. Genuine PLL NOT_LOCKED on 3 slots (> 2% of 90 scored slots) -> excluded by Level 2 and rejected by Level 4!
        val pllFail = runRealBesPipeline("FAIL_PLL_UNLOCK", perSlotSignal = occSignal, timelineMutator = { role, slot, hz ->
            if (role == "RX-B" && slot in 1L..3L) Triple("OK", hz.toLong(), "NOT_LOCKED")
            else Triple("OK", hz.toLong(), "LOCKED")
        })
        assertEquals(3, pllFail.exclusions.excludedSlotCount)
        assertEquals(BaselineQualityVerdict.INELIGIBLE, pllFail.assessment.verdict)
        assertTrue(pllFail.assessment.reasons.any { "excluded" in it.lowercase() })

        // 5. Genuine insufficient coverage (only 4 cycles < 5 minimum visits/ch) -> 100% INSUFFICIENT -> INELIGIBLE
        val lowCov = runRealBesPipeline("FAIL_INSUFF_COV", numCycles = 4, perSlotSignal = occSignal)
        assertEquals(channels.size, classCounts(lowCov.model)["INSUFFICIENT"])
        assertEquals(BaselineQualityVerdict.INELIGIBLE, lowCov.assessment.verdict)

        // 6. Genuine DSP audio input loss -> INELIGIBLE
        val dspLoss = runRealBesPipeline("FAIL_DSP_INPUT_DROP", perSlotSignal = occSignal, manifestMutator = { m ->
            GateFixtures.set(m, listOf("audio", "input_chunks_dropped"), 1L)
        })
        assertEquals(BaselineQualityVerdict.INELIGIBLE, dspLoss.assessment.verdict)
    }
}
