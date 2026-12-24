package org.deltabox.android.m4

import org.deltabox.android.m2.Attribution
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m2.SweepState
import org.deltabox.android.m21.CtrlSummary
import org.deltabox.android.m21.PllObservation
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.m21.SlotTiming
import org.deltabox.android.m21.TunerStateObservation
import org.deltabox.android.m3.Block
import org.deltabox.android.m3.BlockBoundaryTracker
import org.deltabox.android.m3.CompactTimelineRow
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualOverlap
import org.deltabox.android.m3.DualPlan
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.OverlapParams
import org.deltabox.android.m3.PllSummaryAccumulator
import org.deltabox.android.m3.RxSlot
import org.deltabox.android.m3.StreamingBlockAnalyzer
import org.deltabox.android.m3.StreamingBlockParser
import org.deltabox.android.m3.StreamingEvidenceException
import org.deltabox.android.m3.TimelineEvent
import org.deltabox.android.m3.TunerStateSummaryAccumulator
import org.deltabox.android.r1.HealthRules
import org.deltabox.android.r1.R1Shadow
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.deltabox.android.stream.DeliveryTiming
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.BufferedOutputStream
import java.io.BufferedReader
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream
import java.io.InputStreamReader
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.abs
import kotlin.math.sin

/**
 * Phase 4F.3 (0.12.4-p4f3) Endurance Memory Scalability, Concurrency, Streaming Parity, and Fail-Closed Tests.
 */
class Phase4f3EnduranceMemoryTest {

    // ------------------------------------------------------------------ 1. SweepState concurrency & bounded history

    @Test
    fun sweepStateConcurrentStress120kRetunesZeroAttributionLeaks() {
        val exclusion = 86_016L
        val slotStrideBytes = 409_600L // 200 ms at 2.048 MB/s
        val retuneBytes = 65_536L      // 32 ms retune duration
        val totalRetunes = 120_000
        val state = SweepState(exclusion, DualSweepSession.SWEEP_STATE_MAX_HISTORY)
        val channels = SweepPlan(dwellMs = 200).channels

        // Initial slot 0
        state.add(SlotRecord(0L, 0L, channels[0], channels[0], 0, channels[0].toLong(), 0L, 0L, 0L, 0L, 0L, 0L, 0L, exclusion, SlotStatus.INITIAL))

        // Shared monotonic accepted-byte cursor updated by writer right before beginRetune / add
        val acceptedPos = AtomicLong(slotStrideBytes)
        val latestSlotCommitted = AtomicLong(0L)
        val done = AtomicBoolean(false)
        val violation = AtomicReference<String?>(null)
        val readerChecks = AtomicLong()
        val markChecks = AtomicLong()
        val startLatch = CountDownLatch(1)

        // Two concurrent AudioThread-like readers classifying chunks right around the active retune frontier
        val readers = (0 until 2).map { rid ->
            Thread({
                startLatch.await()
                var localChecks = 0L
                while (!done.get() && violation.get() == null) {
                    val curPos = acceptedPos.get()
                    val chunkStart = maxOf(0L, curPos - 32_768L * (1 + (rid % 2)))
                    val chunkEnd = chunkStart + 32_768L
                    val segs = state.classify(chunkStart, chunkEnd)
                    localChecks++
                    for (seg in segs) {
                        if (!seg.valid) continue
                        // Every valid segment MUST lie strictly outside the retune + exclusion interval of its slot!
                        val slotReq = seg.slot * slotStrideBytes
                        val slotValidFrom = slotReq + retuneBytes + exclusion
                        val nextReq = (seg.slot + 1L) * slotStrideBytes
                        if (seg.slot > 0L && (seg.from < slotValidFrom || seg.to > nextReq)) {
                            violation.compareAndSet(
                                null,
                                "Audio attribution leak on slot ${seg.slot}: valid seg [${seg.from}, ${seg.to}) outside [$slotValidFrom, $nextReq)"
                            )
                        }
                        if (seg.hz != channels[(seg.slot % channels.size).toInt()]) {
                            violation.compareAndSet(null, "Wrong frequency ${seg.hz} for slot ${seg.slot}")
                        }
                    }
                    // Also exercise atomic operator mark snapshot
                    val (latest, pf) = state.latestSnapshot()
                    markChecks.incrementAndGet()
                    if (latest != null && pf != Long.MAX_VALUE && pf < latest.acceptedAtRequest) {
                        violation.compareAndSet(null, "Impossible snapshot: pendingFrom=$pf < latest.acceptedAtRequest=${latest.acceptedAtRequest}")
                    }
                }
                readerChecks.addAndGet(localChecks)
            }, "test-sweep-reader-$rid")
        }
        readers.forEach { it.start() }

        val writer = Thread({
            startLatch.countDown()
            for (k in 1..totalRetunes) {
                val reqByte = k.toLong() * slotStrideBytes
                val ackByte = reqByte + retuneBytes
                val validFrom = ackByte + exclusion
                val hz = channels[k % channels.size]
                // Sequence mirrors DualSweepSession Worker: beginRetune(acceptedAtRequest) -> execute -> add(rec)
                acceptedPos.set(reqByte)
                state.beginRetune(reqByte)
                // Simulate in-flight bytes arriving while retune is in progress
                acceptedPos.set(ackByte)
                val rec = SlotRecord(
                    slot = k.toLong(), cycle = (k / channels.size).toLong(),
                    plannedHz = hz, requestedHz = hz, rc = 0, readbackHz = hz.toLong(),
                    tNominalNs = k.toLong() * 200_000_000L, tRequestNs = k.toLong() * 200_000_000L,
                    tAckNs = k.toLong() * 200_000_000L + 32_000_000L,
                    acceptedAtRequest = reqByte, acceptedAtAck = ackByte,
                    deliveredAtRequest = reqByte, deliveredAtAck = ackByte,
                    validFromAccepted = validFrom, status = SlotStatus.OK,
                )
                state.add(rec)
                latestSlotCommitted.set(k.toLong())
                acceptedPos.set(validFrom + 32_768L)
            }
            done.set(true)
        }, "test-sweep-writer")

        writer.start()
        writer.join(30_000)
        readers.forEach { it.join(10_000) }

        assertNull("Concurrency invariant violated: ${violation.get()}", violation.get())
        assertTrue("Writer did not complete all $totalRetunes retunes", latestSlotCommitted.get() == totalRetunes.toLong())
        assertTrue("Expected bounded history <= 256, got ${state.historySize()}", state.historySize() <= DualSweepSession.SWEEP_STATE_MAX_HISTORY)
        assertTrue("Expected substantial slot evictions, got ${state.evictedSlotCount.get()}", state.evictedSlotCount.get() > 119_000L)
        assertTrue("Expected reader checks > 1000, got ${readerChecks.get()}", readerChecks.get() > 1000L)
        assertTrue("Expected mark snapshot checks > 1000, got ${markChecks.get()}", markChecks.get() > 1000L)
    }

    @Test
    fun sweepStateBoundedHistoryEvictionFailsClosedNeverFabricatesValidAttribution() {
        val exclusion = 86_016L
        val stride = 409_600L
        val state = SweepState(exclusion, maxHistory = 8)
        val channels = SweepPlan(dwellMs = 200).channels

        // Add 20 slots (slots 0..19); oldest 12 slots (0..11) are evicted; slots 12..19 retained
        for (k in 0..19) {
            val req = k.toLong() * stride
            val hz = channels[k % channels.size]
            state.add(SlotRecord(
                slot = k.toLong(), cycle = 0L, plannedHz = hz, requestedHz = hz, rc = 0, readbackHz = hz.toLong(),
                tNominalNs = k * 200_000_000L, tRequestNs = k * 200_000_000L, tAckNs = k * 200_000_000L + 30_000_000L,
                acceptedAtRequest = req, acceptedAtAck = req + 65_536L,
                deliveredAtRequest = req, deliveredAtAck = req + 65_536L,
                validFromAccepted = req + 65_536L + exclusion,
                status = if (k == 0) SlotStatus.INITIAL else SlotStatus.OK,
            ))
        }
        assertEquals(8, state.historySize())
        assertEquals(12L, state.evictedSlotCount.get())
        assertTrue(state.classifyDisplay(0L, stride).single().historyExpired)
        assertEquals(1L, state.expiredDisplayQueries.get())
        assertEquals(0L, state.expiredAudioSegments.get())

        // 1. Delayed chunk strictly inside evicted slot 5 MUST fail closed (valid=false, hz=null, slot=-1)
        val evictedChunk = state.classify(5L * stride + 200_000L, 5L * stride + 265_536L)
        assertEquals(1, evictedChunk.size)
        assertFalse("Evicted history must never return valid=true", evictedChunk[0].valid)
        assertNull(evictedChunk[0].hz)
        assertEquals(-1L, evictedChunk[0].slot)
        assertEquals(1L, state.expiredAudioSegments.get())

        // 2. Chunk straddling the eviction boundary (slot 11 -> slot 12) must fail closed on slot 11 portion and mute slot 12 retune
        val boundaryByte = 12L * stride
        val straddle = state.classify(boundaryByte - 16_384L, boundaryByte + 16_384L)
        assertTrue(straddle.all { !it.valid && it.hz == null })
        assertEquals(2L, state.expiredAudioSegments.get())

        // 3. Chunk inside retained slot 15 valid window MUST classify accurately
        val s15ValidStart = 15L * stride + 65_536L + exclusion
        val retained = state.classify(s15ValidStart + 10_000L, s15ValidStart + 42_768L)
        assertEquals(1, retained.size)
        assertTrue(retained[0].valid)
        assertEquals(15L, retained[0].slot)
        assertEquals(channels[15], retained[0].hz)

        // 4. Pending retune boundary on slot 19 clips validity atomically
        val pendingPos = 19L * stride + 200_000L
        state.beginRetune(pendingPos)
        val clipped = state.classify(pendingPos - 10_000L, pendingPos + 10_000L)
        assertEquals(2, clipped.size)
        assertTrue(clipped[0].valid && clipped[0].to == pendingPos)
        assertFalse(clipped[1].valid)
        assertNull(clipped[1].hz)
        assertEquals(pendingPos, clipped[1].from)
    }

    // ------------------------------------------------------------------ 2. Streaming parser fail-closed checks

    @Test
    fun streamingBlockParserAndAnalyzerFailClosedOnMalformedOrTruncatedEvidence() {
        val dst = org.deltabox.android.m3.MutableBlockRecord()
        val badLines = listOf(
            "not json",
            "{}",
            "{\"from_accepted\":0,\"to_accepted\":20480", // truncated
            "{\"from_accepted\":0,\"to_accepted\":20480,\"t_end_ns\":1000,\"power_dbfs\":-50.0,\"noise_floor_dbfs_per_bin\":-75.0,\"peak_over_floor_db\":5.0,\"clipped_fraction\":0.0}", // missing complete
            "{\"from_accepted\":20480,\"to_accepted\":10240,\"t_end_ns\":1000,\"power_dbfs\":-50.0,\"noise_floor_dbfs_per_bin\":-75.0,\"peak_over_floor_db\":5.0,\"clipped_fraction\":0.0,\"complete\":true}", // to < from
            "{\"from_accepted\":0,\"to_accepted\":20480,\"t_end_ns\":1000,\"power_dbfs\":NaN,\"noise_floor_dbfs_per_bin\":-75.0,\"peak_over_floor_db\":5.0,\"clipped_fraction\":0.0,\"complete\":true}", // non-finite
            "{\"from_accepted\":0,\"to_accepted\":20480,\"t_end_ns\":1000,\"power_dbfs\":-50.0,\"noise_floor_dbfs_per_bin\":-75.0,\"peak_over_floor_db\":5.0,\"clipped_fraction\":0.0,\"complete\":true} GARBAGE", // trailing
        )
        for ((idx, line) in badLines.withIndex()) {
            try {
                StreamingBlockParser.parseLine(line, idx.toLong() + 1L, "blocks_A.jsonl", dst)
                fail("Expected StreamingEvidenceException for bad line #$idx: $line")
            } catch (_: StreamingEvidenceException) {
                // expected fail-closed
            }
        }

        // Test count mismatch / truncated file fail-closed in StreamingBlockAnalyzer
        val tmpRoot = Files.createTempDirectory("dbx_stream_fail_").toFile()
        try {
            val target = FileStorageTarget(tmpRoot, StorageKind.REMOVABLE, "test")
            val dir = target.createSession("trunc_test")
            val cfg = DualConfig(compactPlan = true)
            val sinkA = RecordingSink(dir, "blocks_A.jsonl")
            val sinkB = RecordingSink(dir, "blocks_B.jsonl")
            val validLine = mapOf(
                "index" to 0, "from_accepted" to 0L, "to_accepted" to 20_480L, "t_end_ns" to 10_000_000L,
                "power_dbfs" to -60.0, "noise_floor_dbfs_per_bin" to -75.0, "peak_over_floor_db" to 5.0,
                "clipped_fraction" to 0.0, "complete" to true,
            )
            SessionFiles.writeLine(sinkA, validLine); sinkA.close()
            SessionFiles.writeLine(sinkB, validLine); sinkB.close()
            try {
                StreamingBlockAnalyzer.analyze(
                    dir = dir, plan = cfg.plan,
                    rowsByRole = mapOf("RX-A" to emptyList(), "RX-B" to emptyList()),
                    endBytesByRole = mapOf("RX-A" to 20_480L, "RX-B" to 20_480L),
                    stopNsByRole = mapOf("RX-A" to 10_000_000L, "RX-B" to 10_000_000L),
                    overlapParams = cfg.overlapParams, maxSlot = 1L,
                    computeDual = true, computeBesMeasures = true, computeR1Dwells = true,
                    expectedTotalBlocksByRole = mapOf("RX-A" to 2L, "RX-B" to 1L), // expects 2, file has 1 -> truncated!
                )
                fail("Expected StreamingEvidenceException on truncated block count")
            } catch (e: StreamingEvidenceException) {
                assertTrue(e.message!!.contains("truncated") || e.message!!.contains("mismatch"))
            }
        } finally {
            tmpRoot.deleteRecursively()
        }
    }

    // ------------------------------------------------------------------ 3. BlockBoundaryTracker & Accumulator exact parity

    @Test
    fun blockBoundaryTrackerAndPllTunerAccumulatorsMatchLegacyBitExact() {
        // Leading + trailing incomplete only -> true
        val t1 = BlockBoundaryTracker()
        t1.onBlock(0L, false); t1.onBlock(20_480L, true); t1.onBlock(40_960L, true); t1.onBlock(61_440L, false)
        assertTrue(t1.incompleteTrailingOnly(2L))
        assertFalse(t1.incompleteTrailingOnly(1L)) // reported mismatch

        // Interior incomplete -> false
        val t2 = BlockBoundaryTracker()
        t2.onBlock(0L, true); t2.onBlock(20_480L, false); t2.onBlock(40_960L, true)
        assertFalse(t2.incompleteTrailingOnly(1L))

        // PLL & TunerState incremental accumulators vs batch summary
        val pllRows = listOf(
            Triple(1L, 88_100_000, PllObservation(1, true, true, 0x40, 0x40, 0)),
            Triple(2L, 88_300_000, PllObservation(2, false, true, 0x00, 0x40, 0)),
            Triple(3L, 88_500_000, PllObservation(2, false, false, 0x00, 0x00, 1)),
            Triple(4L, 88_700_000, PllObservation.UNOBSERVED),
        )
        val pllAcc = PllSummaryAccumulator()
        pllRows.forEach { pllAcc.record(it.first, it.second, it.third) }
        assertEquals(Json.write(PllObservation.summary(pllRows)), Json.write(pllAcc.toMap()))

        val tunerRows = listOf(
            Triple(1L, 88_100_000, TunerStateObservation(1, listOf(0x69, 0, 0x15, 0, 0x08), 0, 1, listOf(0x40, 0, 0, 0, 0x10, 0x01, 0x02), 0, 0, null)),
            Triple(2L, 88_300_000, TunerStateObservation(1, listOf(0x69, 0, 0x2A, 0, 0x0C), 0, 1, listOf(0x60, 0, 0, 0, 0x12, 0x03, 0x04), 0, 1, 0x12)),
            Triple(3L, 88_500_000, TunerStateObservation.UNOBSERVED),
        )
        val tunerAcc = TunerStateSummaryAccumulator()
        tunerRows.forEach { tunerAcc.record(it.first, it.second, it.third) }
        assertEquals(Json.write(TunerStateObservation.summary(tunerRows)), Json.write(tunerAcc.toMap()))
    }

    // ------------------------------------------------------------------ 4. BES Counter-only M4AudioRecorder parity

    @Test
    fun besCounterOnlyAudioRecorderMatchesFullMapRecorderBitExact() {
        for (chunkLong in listOf(false, true)) {
            val tmpRoot = Files.createTempDirectory("dbx_vad_parity_").toFile()
            try {
                val target = FileStorageTarget(tmpRoot, StorageKind.REMOVABLE, "test")
                val dirFull = target.createSession("full_$chunkLong")
                val dirSlim = target.createSession("slim_$chunkLong")
                val rate = 32_000
                val recFull = M4AudioRecorder(dirFull, rate, VadEngines.KOTLIN, chunkLongSlots = chunkLong, retainPerSlotMaps = true)
                val recSlim = M4AudioRecorder(dirSlim, rate, VadEngines.KOTLIN, chunkLongSlots = chunkLong, retainPerSlotMaps = false)

                val nSamples = if (chunkLong) 24_000 else 3_840 // 750 ms (2 windows) vs 120 ms (1 window)
                val tone = FloatArray(nSamples) { i -> (0.25 * sin(2.0 * Math.PI * 220.0 * i / rate)).toFloat() }
                val silence = FloatArray(1024)
                var pos = 0L
                for (slot in 1L..12L) {
                    recFull.onSegment(slot, false, pos, pos + 65_536L, silence.copyOf(), silence.size)
                    recSlim.onSegment(slot, false, pos, pos + 65_536L, silence.copyOf(), silence.size)
                    pos += 65_536L
                    val buf = if (slot % 3L == 0L) FloatArray(nSamples) else tone.copyOf()
                    recFull.onSegment(slot, true, pos, pos + 200_000L, buf.copyOf(), buf.size)
                    recSlim.onSegment(slot, true, pos, pos + 200_000L, buf.copyOf(), buf.size)
                    pos += 200_000L
                    if (chunkLong) Thread.sleep(20) // pace synthetic burst below 16-entry bounded VAD queue
                }
                assertTrue(recFull.finish())
                assertTrue(recSlim.finish())
                assertEquals(0L, recFull.droppedSlots.get())
                assertEquals(0L, recSlim.droppedSlots.get())
                val shaFullVad = recFull.vadSink.close()
                val shaSlimVad = recSlim.vadSink.close()
                val shaFullIdx = recFull.index.close()
                val shaSlimIdx = recSlim.index.close()
                val shaFullPcm = recFull.audio.close()
                val shaSlimPcm = recSlim.audio.close()

                assertEquals("vad_slots.jsonl must be bit-exact (chunkLong=$chunkLong)", shaFullVad, shaSlimVad)
                assertEquals("audio_index.jsonl must be bit-exact (chunkLong=$chunkLong)", shaFullIdx, shaSlimIdx)
                assertEquals("audio_A.s16le must be bit-exact (chunkLong=$chunkLong)", shaFullPcm, shaSlimPcm)
                assertEquals("vadSummary() must match (chunkLong=$chunkLong)", Json.write(recFull.vadSummary()), Json.write(recSlim.vadSummary()))
                assertEquals("BES slim recorder must retain zero results entries", 0, recSlim.results.size)
                assertEquals("BES slim recorder must retain zero sampleRanges entries", 0, recSlim.sampleRanges.size)
                assertTrue("Full recorder must retain results for VPR", recFull.results.size == 12)
            } finally {
                tmpRoot.deleteRecursively()
            }
        }
    }

    // ------------------------------------------------------------------ 5. DeliveryTiming v2 overflow fail-closed in Gate/4

    @Test
    fun deliveryTimingV2ExplicitOverflowFailsClosedInBaselineGateV4() {
        val dtClean = DeliveryTiming(
            seconds = listOf(longArrayOf(63, 16_000_000, 15_000_000, 0, 0)),
            largest = emptyList(), lateGapMs = 30L, bufLen = 32_768L, rate = 1_024_000,
            perSecondCapacity = 7500, secMaxIndex = 0L, secOverflowCallbacks = 0L,
        ).toMap("RX-A")
        assertEquals(DeliveryTiming.DELIVERY_TIMING_SCHEMA, dtClean["schema"])
        assertEquals("NONE_EXPLICIT_OVERFLOW", dtClean["per_second_folding"])
        assertEquals(false, (dtClean["per_second_overflow"] as Map<*, *>)["overflow"])

        val dtOverflow = DeliveryTiming(
            seconds = listOf(longArrayOf(63, 16_000_000, 15_000_000, 0, 0)),
            largest = emptyList(), lateGapMs = 30L, bufLen = 32_768L, rate = 1_024_000,
            perSecondCapacity = 7500, secMaxIndex = 7505L, secOverflowCallbacks = 12L, secOverflowLate = 1L,
            secOverflowMaxGapNs = 42_000_000L, secOverflowMaxFillBytes = 65_536L,
        ).toMap("RX-A")
        val ovMap = dtOverflow["per_second_overflow"] as Map<*, *>
        assertEquals(true, ovMap["overflow"])
        assertEquals(12L, ovMap["callbacks"])
        assertEquals(1L, ovMap["late"])
        assertEquals(7505L, ovMap["max_second_index"])
        assertEquals(1L, dtOverflow["late_total"])

        // Verify BaselineGateV4 rejects a manifest carrying per_second_overflow.overflow == true
        val minimalManifest = linkedMapOf<String, Any?>(
            "seal_sha256" to "abc",
            "simulated" to false,
            "status" to "COMPLETE",
            "aborted" to false,
            "protocol" to mapOf("id" to M4BesExtendedProtocol.ID, "definition_sha256" to M4BesExtendedProtocol.sha256),
            "analysis" to mapOf("purpose" to "BASELINE", "fingerprint" to mapOf("dwell_ms" to 200)),
            "clock" to mapOf("consistent" to true),
            "config" to mapOf("block_samples" to 10_240L, "stream_ms" to 180_000L),
            "files" to emptyMap<String, Any?>(),
            "receivers" to mapOf(
                "RX-A" to mapOf("delivery_timing" to dtOverflow, "stats" to mapOf("max_callback_gap_ns" to 16_000_000L)),
                "RX-B" to mapOf("delivery_timing" to dtClean, "stats" to mapOf("max_callback_gap_ns" to 16_000_000L)),
            ),
            "sweep" to emptyMap<String, Any?>(),
            "dual" to mapOf("slots_analysed" to 899L),
        )
        val minimalModel = mapOf(
            "schema" to Bes.SCHEMA_V2, "rules" to mapOf("version" to Bes.RULES_V2_VERSION),
            "fingerprint" to mapOf("dwell_ms" to 200),
            "class_counts" to mapOf("INSUFFICIENT" to 0, "QUIET" to 100),
            "frequencies" to emptyList<Any>(),
        )
        val assessment = BaselineGateV4.evaluate(minimalManifest, minimalModel)
        assertFalse(assessment.eligible)
        assertTrue(
            "Expected explicit per_second overflow failure in Level 1: ${assessment.level1Failures}",
            assessment.level1Failures.any { "per_second delivery telemetry overflowed capacity" in it }
        )
    }

    // ------------------------------------------------------------------ 6. Synthetic 60-min & 120-min Endurance Stress Tests

    private fun runSyntheticEnduranceBenchmark(label: String, durationMin: Int, dwellMs: Int) {
        val totalSec = durationMin * 60
        val slots = (totalSec * 1_000L / dwellMs).toInt() // slot 0..slots-1; scored 1..slots-1
        val blocksPerSec = 100
        val totalBlocksPerRx = totalSec * blocksPerSec
        val tmpRoot = Files.createTempDirectory("dbx_endurance_${durationMin}m_${dwellMs}ms_").toFile()
        try {
            val target = FileStorageTarget(tmpRoot, StorageKind.REMOVABLE, "synthetic-endurance")
            val dir = target.createSession("synth_${durationMin}m_${dwellMs}ms")
            val plan = DualPlan(SweepPlan(dwellMs = dwellMs), streamMs = totalSec * 1_000L, compact = true)
            val cfg = DualConfig(base = org.deltabox.android.m21.M21Config(sweep = SweepPlan(dwellMs = dwellMs), streamMs = totalSec * 1_000L), compactPlan = true)
            val bytesPerBlock = 20_480L // 10 ms at 2.048 MB/s
            val bytesPerSlot = dwellMs.toLong() * 2_048L
            val exclusionBytes = cfg.exclusionBytes // 86,016 B
            val retuneBytes = 65_536L

            // Build compact timeline rows (as TimelineWriter now retains in memory)
            val rowsA = ArrayList<CompactTimelineRow>(slots)
            val rowsB = ArrayList<CompactTimelineRow>(slots)
            val epochNs = 1_000_000_000_000L
            for (k in 0 until slots) {
                val hz = plan.frequencyOfSlot(k.toLong())
                val reqByte = k.toLong() * bytesPerSlot
                val ackByte = reqByte + retuneBytes
                val validFrom = ackByte + exclusionBytes
                val tNom = epochNs + k.toLong() * dwellMs * 1_000_000L
                val status = if (k == 0) "INITIAL" else "OK"
                val row = CompactTimelineRow(
                    slot = k.toLong(), status = status, plannedHz = hz, hasRec = true, readbackHz = hz.toLong(),
                    tNomNs = tNom, tRequestNs = tNom + 1_000_000L, tAckNs = tNom + 32_000_000L,
                    acceptedAtRequest = reqByte, validFromAccepted = validFrom,
                    ctrlCount = 11L, ctrlErrors = 0L, ctrlSumNs = 28_000_000L, ctrlMaxNs = 4_000_000L,
                    clockBracketOk = 1, pllStatusCode = 1, tunerStateCode = 1, tunerDivNum = 2, tunerFineTune = 2,
                    tunerDetailOverride = null,
                )
                rowsA += row
                rowsB += row
            }

            // Stream blocks_A.jsonl and blocks_B.jsonl directly to disk (zero in-memory retention!)
            val genStartNs = System.nanoTime()
            for (role in listOf("RX-A", "RX-B")) {
                val out = dir.create(DualSweepSession.obsFile(role))
                BufferedOutputStream(out.stream, 65_536).use { bos ->
                    val sb = StringBuilder(320)
                    val rxBias = if (role == "RX-A") 0.0 else -1.8
                    for (b in 0 until totalBlocksPerRx) {
                        val fromB = b.toLong() * bytesPerBlock
                        val toB = fromB + bytesPerBlock
                        val tEndNs = epochNs + (b + 1L) * 10_000_000L
                        val chIdx = ((b * 10L) / dwellMs) % 100L
                        val occupied = (chIdx % 3L == 0L)
                        val pwr = (if (occupied) -35.0 else -68.0) + rxBias + ((b % 7) - 3) * 0.1
                        val fl = -75.0 + rxBias
                        val cen = (if (occupied) -45.0 else -74.0) + rxBias
                        val pof = if (occupied) 30.0 else 5.0
                        sb.setLength(0)
                        sb.append("{\"index\":").append(b)
                            .append(",\"from_accepted\":").append(fromB)
                            .append(",\"to_accepted\":").append(toB)
                            .append(",\"t_end_ns\":").append(tEndNs)
                            .append(",\"power_dbfs\":").append(pwr)
                            .append(",\"noise_floor_dbfs_per_bin\":").append(fl)
                            .append(",\"peak_over_floor_db\":").append(pof)
                            .append(",\"clipped_fraction\":0.0")
                            .append(",\"center_dbfs_per_bin\":").append(cen)
                            .append(",\"robust_floor_dbfs_per_bin\":").append(fl)
                            .append(",\"complete\":true}\n")
                        bos.write(sb.toString().toByteArray(StandardCharsets.UTF_8))
                    }
                }
            }
            val genMs = (System.nanoTime() - genStartNs) / 1_000_000L

            // Measure live retained heap BEFORE finalization (represents end of acquisition)
            System.gc(); Thread.sleep(40); System.gc()
            val rt = Runtime.getRuntime()
            val liveBeforeFinMb = (rt.totalMemory() - rt.freeMemory()) / (1024.0 * 1024.0)

            // Execute full streaming finalization: DualOverlap + Bes.slotMeasures + Bes.buildV2 + R1Shadow.evaluateStreaming
            val cpuTimeMsFn: () -> Long = {
                runCatching {
                    val mf = Class.forName("java.lang.management.ManagementFactory")
                    val tb = mf.getMethod("getThreadMXBean").invoke(null)
                    val iface = Class.forName("java.lang.management.ThreadMXBean")
                    (iface.getMethod("getCurrentThreadCpuTime").invoke(tb) as Long) / 1_000_000L
                }.getOrDefault(-1L)
            }
            val cpuStartMs = cpuTimeMsFn()
            val finStartNs = System.nanoTime()
            val endByte = totalBlocksPerRx.toLong() * bytesPerBlock
            val stopNs = epochNs + totalSec.toLong() * 1_000_000_000L
            val dualSink = RecordingSink(dir, DualSweepSession.DUAL_FILE)
            val rowsByRole = mapOf("RX-A" to rowsA, "RX-B" to rowsB)

            val streamed = StreamingBlockAnalyzer.analyze(
                dir = dir, plan = plan, rowsByRole = rowsByRole,
                endBytesByRole = mapOf("RX-A" to endByte, "RX-B" to endByte),
                stopNsByRole = mapOf("RX-A" to stopNs, "RX-B" to stopNs),
                overlapParams = cfg.overlapParams, maxSlot = (slots - 1).toLong(),
                computeDual = true, computeBesMeasures = true, computeR1Dwells = true,
                expectedTotalBlocksByRole = mapOf("RX-A" to totalBlocksPerRx.toLong(), "RX-B" to totalBlocksPerRx.toLong()),
                dualSink = dualSink,
            )
            dualSink.close()

            val ab = streamed.dualSummaries.filter { it.sharedValid && it.powerDiffDb != null }
                .groupBy({ it.plannedHz }, { it.powerDiffDb!! })
            val model = Bes.buildV2(
                runId = "synth_${durationMin}m_${dwellMs}ms", created = "2026-12-22T00:00:00Z",
                frequencies = plan.sweep.channels, measures = streamed.measures, abDiffs = ab,
                fingerprint = mapOf("dwell_ms" to dwellMs), sourceFiles = emptyMap(),
                plannedScoredSlots = slots - 1,
            )
            val bSha = Bes.sha256(model)

            // Run typed streaming R1Shadow over the entire 60m / 120m session!
            val manifest = linkedMapOf<String, Any?>(
                "status" to "COMPLETE", "aborted" to false, "protocol" to M4BesExtendedProtocol.toMap(),
                "clock" to mapOf("consistent" to true),
                "receivers" to mapOf(
                    "RX-A" to mapOf("stats" to mapOf("ring_capacity" to 16_777_216L, "first_callback_ns" to epochNs)),
                    "RX-B" to mapOf("stats" to mapOf("ring_capacity" to 16_777_216L, "first_callback_ns" to epochNs)),
                ),
            )
            val r1Rec = R1Shadow.evaluateStreaming(
                manifest = manifest, timeline = rowsByRole,
                dwells = streamed.dwells, maxClipBySlot = streamed.maxClipBySlot,
                dualSlots = streamed.dualSummaries, vprCalibrated = null, baselineModel = null,
                dwellMs = dwellMs, scanMode = "LEGACY_BES", baselineComparable = null, enabled = true,
            )
            val peakFinMb = (rt.totalMemory() - rt.freeMemory()) / (1024.0 * 1024.0)
            System.gc(); Thread.sleep(40); System.gc()
            val retainedAfterFinMb = (rt.totalMemory() - rt.freeMemory()) / (1024.0 * 1024.0)
            val finMs = (System.nanoTime() - finStartNs) / 1_000_000L
            val cpuEndMs = cpuTimeMsFn()
            val cpuMs = if (cpuStartMs >= 0L && cpuEndMs >= 0L) (cpuEndMs - cpuStartMs) else -1L

            assertNotNull(r1Rec)
            assertEquals(slots - 1, streamed.dualSummaries.size)
            assertEquals(totalBlocksPerRx.toLong(), streamed.blocksReadByRole["RX-A"])
            assertEquals(totalBlocksPerRx.toLong(), streamed.blocksReadByRole["RX-B"])
            assertEquals(100, (model["frequencies"] as List<*>).size)
            assertEquals(0, (model["class_counts"] as Map<*, *>)["INSUFFICIENT"])
            assertEquals(64, bSha.length)

            val blocksBytes = File(File(tmpRoot, "synth_${durationMin}m_${dwellMs}ms"), "blocks_A.jsonl").length() * 2L
            println(
                "[ENDURANCE $label] slots=${slots - 1} blocks=${totalBlocksPerRx * 2} " +
                    "disk_blocks=${"%.1f".format(blocksBytes / 1e6)}MB gen=${genMs}ms fin=${finMs}ms cpu=${cpuMs}ms " +
                    "live_pre_fin=${"%.1f".format(liveBeforeFinMb)}MiB peak_uncollected=${"%.1f".format(peakFinMb)}MiB " +
                    "retained_post_fin=${"%.1f".format(retainedAfterFinMb)}MiB"
            )
            assertTrue(
                "[$label] Retained post-finalization heap ${"%.1f".format(retainedAfterFinMb)} MiB exceeded 80 MiB budget",
                retainedAfterFinMb < 80.0
            )
        } finally {
            tmpRoot.deleteRecursively()
        }
    }

    @Test
    fun synthetic60Min200msEnduranceBoundedMemory() {
        runSyntheticEnduranceBenchmark("60m_200ms", durationMin = 60, dwellMs = 200)
    }

    @Test
    fun synthetic60Min1000msEnduranceBoundedMemory() {
        runSyntheticEnduranceBenchmark("60m_1000ms", durationMin = 60, dwellMs = 1000)
    }

    @Test
    fun synthetic120Min200msEnduranceBoundedMemory() {
        runSyntheticEnduranceBenchmark("120m_200ms", durationMin = 120, dwellMs = 200)
    }

    // ------------------------------------------------------------------ 7. Sealed Real-Hardware Session Bit-Exact Replay Parity

    private fun readOnlySessionDir(folder: File): SessionDir = object : SessionDir {
        override val name = folder.name
        override fun create(file: String) = throw UnsupportedOperationException("read-only replay dir")
        override fun openRead(file: String): InputStream = FileInputStream(File(folder, file))
        override fun exists(file: String) = File(folder, file).isFile
        override fun capacityOf(file: String) = throw UnsupportedOperationException("read-only")
    }

    @Suppress("UNCHECKED_CAST")
    private fun replaySealedHardwareSession(sessDir: File, derivedR1Out: File? = null) {
        val manifest = JsonRead.parse(File(sessDir, "manifest.json").readText()) as Map<String, Any?>
        val planMap = JsonRead.parse(File(sessDir, "dual_sweep_plan.json").readText()) as Map<String, Any?>
        val sweepMap = planMap["sweep"] as Map<String, Any?>
        val dwellMs = (planMap["dwell_ms"] as Number).toInt()
        val cfgMap = manifest["config"] as Map<String, Any?>
        val streamMs = (cfgMap["stream_ms"] as Number).toLong()
        val compact = planMap["schema"] == "deltabox.android.dual_sweep_plan/2"
        val plan = DualPlan(
            SweepPlan(
                startHz = (sweepMap["start_hz"] as Number).toInt(),
                stopHz = (sweepMap["stop_hz"] as Number).toInt(),
                stepHz = (sweepMap["step_hz"] as Number).toInt(),
                dwellMs = dwellMs,
                settleMs = (sweepMap["settle_ms"] as Number).toInt(),
            ),
            streamMs = streamMs,
            compact = compact,
        )
        val dualCfg = DualConfig(
            base = org.deltabox.android.m21.M21Config(
                sweep = plan.sweep,
                rate = (cfgMap["sample_rate"] as Number).toInt(),
                streamMs = streamMs,
                bufLen = (cfgMap["usb_buf_len"] as Number).toInt(),
            ),
            blockSamples = (cfgMap["block_samples"] as Number).toInt(),
            compactPlan = compact,
        )

        val rowsByRole = LinkedHashMap<String, List<CompactTimelineRow>>()
        for (role in listOf("RX-A", "RX-B")) {
            val tlFile = File(sessDir, DualSweepSession.timelineFile(role))
            val list = ArrayList<CompactTimelineRow>()
            BufferedReader(InputStreamReader(FileInputStream(tlFile), StandardCharsets.UTF_8), 65_536).use { br ->
                while (true) {
                    val line = br.readLine() ?: break
                    if (line.isBlank()) continue
                    val rowMap = JsonRead.parse(line) as Map<String, Any?>
                    list += CompactTimelineRow.fromTimelineMap(rowMap)
                }
            }
            rowsByRole[role] = list
        }

        val receivers = manifest["receivers"] as Map<String, Any?>
        val endBytes = listOf("RX-A", "RX-B").associateWith { ((receivers[it] as Map<*, *>)["stats"] as Map<*, *>)["bytes_accepted"].let { v -> (v as Number).toLong() } }
        val stopNs = listOf("RX-A", "RX-B").associateWith { ((receivers[it] as Map<*, *>)["stats"] as Map<*, *>)["last_callback_ns"].let { v -> (v as Number).toLong() } }
        val dualMeta = manifest["dual"] as Map<String, Any?>
        val maxSlot = (dualMeta["slots_issued"] as Number).toLong()

        // Verify CompactTimelineRow.validAttributedBytes matches sealed manifest bit-exact!
        val sweepMeta = manifest["sweep"] as Map<String, Any?>
        for (role in listOf("RX-A", "RX-B")) {
            val expValid = ((sweepMeta[role] as Map<*, *>)["valid_attributed_bytes"] as Number).toLong()
            val gotValid = CompactTimelineRow.validAttributedBytes(rowsByRole.getValue(role), endBytes.getValue(role))
            assertEquals("${sessDir.name} $role valid_attributed_bytes mismatch", expValid, gotValid)
        }

        val tmpOut = Files.createTempDirectory("dbx_replay_${sessDir.name}_").toFile()
        try {
            val outDir = FileStorageTarget(tmpOut, StorageKind.REMOVABLE, "replay").createSession("out")
            val dualSink = RecordingSink(outDir, DualSweepSession.DUAL_FILE)
            val profile = org.deltabox.android.record.BesDiagnostics.current.get()
            val streamingStart = System.nanoTime()
            val streamed = StreamingBlockAnalyzer.analyze(
                dir = readOnlySessionDir(sessDir),
                plan = plan,
                rowsByRole = rowsByRole,
                endBytesByRole = endBytes,
                stopNsByRole = stopNs,
                overlapParams = dualCfg.overlapParams,
                maxSlot = maxSlot,
                computeDual = true,
                computeBesMeasures = true,
                computeR1Dwells = true,
                dualSink = dualSink,
            )
            profile?.add(org.deltabox.android.record.BesDiagnostics.Stage.STREAM, streamingStart)
            val replayedDualSha = dualSink.close()
            val origDualSha = hex(MessageDigest.getInstance("SHA-256").digest(File(sessDir, "dual_slots.jsonl").readBytes()))
            assertEquals("${sessDir.name}: dual_slots.jsonl MUST be bit-exact!", origDualSha, replayedDualSha)

            // Replay BES v2 baseline model bit-exact!
            val origModelFile = File(sessDir, "bes_baseline.json")
            val origModel = JsonRead.parse(origModelFile.readText()) as Map<String, Any?>
            val origModelSha = hex(MessageDigest.getInstance("SHA-256").digest(origModelFile.readBytes()))
            val rxMaps = listOf("RX-A", "RX-B").associateWith { receivers[it] as Map<*, *> }
            val tlAcq = listOf("RX-A", "RX-B").associateWith { role ->
                rowsByRole.getValue(role).filter { !it.isCancelled }.map { it.toTimelineRowAcq(plan.frequencyOfSlot(it.slot)) }
            }
            val acqExcl = BesAcquisitionExclusions.compute(rxMaps, tlAcq)
            val besAcq = manifest["bes_acquisition"] as? Map<*, *>
            val isCont = besAcq?.get("duration_mode") == "CONTINUOUS"
            val plannedScored = if (isCont) maxSlot.toInt() else maxOf(0, plan.slots - 1)
            val plannedPerHz = (1..plannedScored).groupingBy { plan.frequencyOfSlot(it.toLong()) }.eachCount()
            val exclIds = acqExcl.excludedSlots.keys
            val exclHzBySlot = exclIds.associateWith { plan.frequencyOfSlot(it) }
            val ab = streamed.dualSummaries.filter { it.sharedValid && it.powerDiffDb != null && it.slot !in exclIds }
                .groupBy({ it.plannedHz }, { it.powerDiffDb!! })
            val besStart = System.nanoTime()
            val replayedModel = Bes.buildV2(
                runId = origModel["baseline_id"].toString(),
                created = origModel["created"].toString(),
                frequencies = plan.sweep.channels,
                measures = streamed.measures,
                abDiffs = ab,
                fingerprint = origModel["fingerprint"] as Map<String, Any?>,
                sourceFiles = origModel["source_files"] as Map<String, Any?>,
                excludedSlots = acqExcl.excludedSlots,
                excludedHzBySlot = exclHzBySlot,
                plannedVisitsPerHz = plannedPerHz,
                plannedScoredSlots = plannedScored,
                exclusionsMeta = acqExcl.toMap(plannedScored),
            )
            profile?.add(org.deltabox.android.record.BesDiagnostics.Stage.BES, besStart)
            val replayedModelSha = Bes.sha256(replayedModel)
            assertEquals("${sessDir.name}: bes_baseline.json MUST be bit-exact!", origModelSha, replayedModelSha)

            // Replay R1Shadow via typed streaming engine!
            val r1Start = System.nanoTime()
            val replayedR1 = R1Shadow.evaluateStreaming(
                manifest = manifest,
                timeline = rowsByRole,
                dwells = streamed.dwells,
                maxClipBySlot = streamed.maxClipBySlot,
                dualSlots = streamed.dualSummaries,
                vprCalibrated = null,
                baselineModel = null,
                dwellMs = dwellMs,
                scanMode = "LEGACY_BES",
                baselineComparable = null,
                enabled = true,
            )!!
            profile?.add(org.deltabox.android.record.BesDiagnostics.Stage.R1, r1Start)
            val origR1File = File(sessDir, R1Shadow.FILE)
            if (origR1File.isFile) {
                val origR1Json = origR1File.readText()
                val replayedR1Json = Json.write(replayedR1)
                assertEquals("${sessDir.name}: r1_health_shadow.json MUST match bit-exact!", origR1Json, replayedR1Json)
                println("[REPLAY PARITY PASS] ${sessDir.name}: dual_slots SHA=$replayedDualSha, bes_baseline SHA=$replayedModelSha, r1_health_shadow=BIT-EXACT")
            } else {
                // 32-min protective-stop session: R1Shadow previously OOM'd; emit as separate derived research artifact!
                derivedR1Out?.let { outF ->
                    outF.parentFile?.mkdirs()
                    outF.writeText(Json.write(replayedR1))
                }
                println("[REPLAY PARITY PASS + DERIVED R1] ${sessDir.name}: dual_slots SHA=$replayedDualSha, bes_baseline SHA=$replayedModelSha, derived_r1_would_decide=${replayedR1["would_decide"]}, counts=${replayedR1["slot_class_counts"]}")
            }
        } finally {
            tmpOut.deleteRecursively()
        }
    }

    @Test
    fun replaySealedHardwareSessionsBitExactParityIfProvided() {
        val spec = System.getProperty("dbx.replaySessions") ?: return
        val derivedOut = System.getProperty("dbx.derivedR1Out")?.let { File(it) }
        val dirs = spec.split(';').map { it.trim() }.filter { it.isNotEmpty() }.map { File(it) }
        assertTrue("dbx.replaySessions specified but empty", dirs.isNotEmpty())
        for (d in dirs) {
            assertTrue("Replay session directory missing: ${d.absolutePath}", d.isDirectory)
            val r1Target = if (!File(d, R1Shadow.FILE).isFile && derivedOut != null) {
                File(derivedOut, "${d.name}_derived_r1_health_shadow.json")
            } else null
            val start = System.nanoTime()
            replaySealedHardwareSession(d, r1Target)
            val baselineNs = System.nanoTime() - start
            if (d.name == "20261223_000001_android_m4_bes") {
                val profiler = org.deltabox.android.record.BesDiagnostics()
                org.deltabox.android.record.BesDiagnostics.current.set(profiler)
                val profiledStart = System.nanoTime()
                try {
                    replaySealedHardwareSession(d, r1Target)
                    println("[HOST ONLY] baseline_ns=$baselineNs profiled_ns=${System.nanoTime() - profiledStart} " +
                        "stages=${profiler.summary(d.name)["stages"]}")
                } finally {
                    org.deltabox.android.record.BesDiagnostics.current.remove()
                }
            }
        }
    }
}
