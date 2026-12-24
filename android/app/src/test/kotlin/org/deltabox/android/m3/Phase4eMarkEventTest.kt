package org.deltabox.android.m3

import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m2.AudioOutputDeviceInfo
import org.deltabox.android.m2.DualAudioPlaybackRouter
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.StereoAudioOutput
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Receiver
import org.deltabox.android.m21.TestJson
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.VadEngines
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.deltabox.android.sb.SpiritBoxProtocol
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.ui.SessionPhase
import org.deltabox.android.ui.rf.LiveRfEvaluator
import org.deltabox.android.ui.rf.ReceiverObsState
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
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.CyclicBarrier
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Phase 4E + 4E.1 targeted automated tests for MARK EVENT:
 *  - rapid repeated taps and strict monotonic timestamp / sequence ordering
 *  - uncertainty preservation when receiver observations are retuning, stale, invalid, or unavailable
 *  - live monotonic observation capture directly at mark time (retune, slot transition, monotonic staleness)
 *  - race-free SessionMarkRecorder finalization locking under concurrent marking, annotation, and sealing
 *  - bounded queue overflow accounting & explicit reporting
 *  - injected storage write failures for both session `operator_marks.jsonl` and app-private companion ledger
 *  - ledger persistence state transitions (PENDING / SAVED / FAILED) & restart reload
 *  - end-to-end DualSweepSession integration: sealed integrity + untouched RX-A/RX-B audio & RF evidence
 */
class Phase4eMarkEventTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000
    private val passDual = DspPreflight(
        engine = "test: 2 monitors + 2 FM",
        monitorFactor = 14.0,
        fmFactor = 12.0,
        monitorWallMs = 70.0,
        fmWallMs = 83.0,
        bothCompleted = true,
        inputSeconds = 1.0,
        requiredFactor = 3.0,
        rc = 0,
        monitors = 2,
        fmDemods = 2,
        fmFactors = listOf(13.5, 12.0),
        fmWallMsList = listOf(74.0, 83.0),
    )

    private class NoopStereoOutput(override val sampleRate: Int = 2_000) : StereoAudioOutput {
        override var volume: Float = 0.5f
        override fun writeStereo(interleaved: FloatArray, frameCount: Int): Int = frameCount
        override fun setSilent(silent: Boolean) {}
        override fun flush() {}
        override fun currentDevice(): AudioOutputDeviceInfo = AudioOutputDeviceInfo.SPEAKER
    }

    private class FmToneRx(
        private val toneHz: Double,
        private val devHz: Double = 6_000.0,
        private val delegate: FakeRxD,
    ) : M21Receiver, ReceiverDriver by delegate {
        constructor(seed: Int, rate: Int, toneHz: Double, devHz: Double = 6_000.0, latencyMs: Long = 2) :
            this(toneHz, devHz, FakeRxD(seed, rate, latencyMs = latencyMs))
        private var sampleIdx = 0L
        override val clockDomain: String get() = delegate.clockDomain
        override fun clockNs(): Long = delegate.clockNs()
        override fun retuneInstrumented(centerHz: Int) = delegate.retuneInstrumented(centerHz)
        override fun read(dst: ByteBuffer, timeoutMs: Int): Int {
            val n = delegate.read(dst, timeoutMs)
            val beta = devHz / toneHz
            val w = 2.0 * PI * toneHz / delegate.rate
            for (i in 0 until n step 2) {
                val phi = beta * sin(w * sampleIdx)
                val iqI = (127.5 + 90.0 * cos(phi)).toInt().coerceIn(0, 255)
                val iqQ = (127.5 + 90.0 * sin(phi)).toInt().coerceIn(0, 255)
                dst.put(i, iqI.toByte())
                dst.put(i + 1, iqQ.toByte())
                sampleIdx++
            }
            return n
        }
    }

    private fun rxMap(
        role: String,
        observedHz: Int? = 94_100_000,
        obsHz: Int? = 94_100_000,
        slot: Long? = 30L,
        retuning: Boolean = false,
        obsValid: Boolean = true,
        powerDbfs: Double? = -21.5,
        obsAgeMs: Long? = 18L,
    ): Map<String, Any?> = mapOf(
        "role" to role,
        "observed_hz" to observedHz,
        "active_slot" to slot,
        "retuning" to retuning,
        "monitor_active" to true,
        "obs_valid" to obsValid,
        "obs_hz" to obsHz,
        "obs_slot" to slot,
        "obs_index" to 10L,
        "obs_t_end_ns" to 5_000_000_000L,
        "obs_age_ms" to obsAgeMs,
        "power_dbfs" to powerDbfs,
        "noise_floor_dbfs_per_bin" to -44.0,
        "ring_drops" to 0L,
        "usb_lost" to 0L,
        "monitor_drops" to 0L,
        "retune_failures" to 0L,
        "missed_slots" to 0L,
    )

    private fun dualLive(rxA: Map<String, Any?>, rxB: Map<String, Any?>): Map<String, Any?> = mapOf(
        "mode" to "dual",
        "rx_a_hz" to rxA["observed_hz"],
        "rx_b_hz" to rxB["observed_hz"],
        "elapsed_ms" to 8_200L,
        "planned_duration_ms" to 30_000L,
        "swept_frequency" to true,
        "protocol_id" to "SB-DS1",
        "dual_audio" to true,
        "receivers" to linkedMapOf("RX-A" to rxA, "RX-B" to rxB),
    )

    private fun sha256Hex(file: File): String =
        MessageDigest.getInstance("SHA-256").digest(file.readBytes()).joinToString("") { "%02x".format(it) }

    private fun readJsonl(file: File): List<Map<*, *>> =
        file.readLines().filter { it.isNotBlank() }.map { TestJson.parse(it) as Map<*, *> }

    private fun readS16Le(file: File): ShortArray {
        val raw = file.readBytes()
        assertEquals(0, raw.size % 2)
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN)
        return ShortArray(raw.size / 2) { bb.short }
    }

    private fun toneMagnitude(samples: ShortArray, sampleRate: Int, targetHz: Double): Double {
        if (samples.isEmpty()) return 0.0
        var re = 0.0; var im = 0.0
        val w = 2.0 * PI * targetHz / sampleRate
        for (i in samples.indices) {
            val v = samples[i] / 32767.0
            re += v * cos(w * i)
            im -= v * sin(w * i)
        }
        return sqrt(re * re + im * im) / samples.size
    }

    private fun testDualConfig(streamMs: Long = 3_000L) = DualConfig(
        base = M21Config(
            sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400),
            rate = rate,
            streamMs = streamMs,
            recordStartBytes = 0,
            recordBytes = 192_000,
            fftSize = 64,
            bufLen = 4096,
            stopTimeoutMs = 1_000,
        ),
        blockSamples = 640,
        maxStartLatenessMs = 150,
    )

    // 1. Rapid repeated taps preserve strict sequence and non-decreasing monotonic timestamp ordering
    @Test
    fun rapidRepeatedTapsMaintainStrictOrderingAndUniqueEventIds() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = target.createSession("RAPID_MARKS")
        val startNs = 1_000_000_000L
        val clockSteps = longArrayOf(
            1_010_000_000L, 1_015_000_000L, 1_012_000_000L, // deliberate backward glitch clamped monotonically
            1_020_000_000L, 1_020_000_000L, // equal-ns burst
        )
        val idx = AtomicLong(0L)
        val clock: () -> Long = {
            val k = idx.getAndIncrement().toInt()
            if (k < clockSteps.size) clockSteps[k] else startNs + 50_000_000L + k * 2_000_000L
        }
        val recorder = SessionMarkRecorder(dir, "RAPID_MARKS", "test_boottime_ns", clock, startNs)
        val validSnap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(rxMap("RX-A"), rxMap("RX-B", powerDbfs = -24.0)),
            1_000L,
            1_020L,
        )

        val records = (1..50).map {
            val r = recorder.recordMark(validSnap, AudioListeningMode.COMPARATIVE_STEREO, "USB headphones")
            assertNotNull("mark #$it should be accepted", r)
            r!!
        }
        val fin = recorder.finish()
        assertTrue(fin.fullyDrained)
        assertNotNull(fin.sink)
        fin.sink!!.close()

        assertEquals(50L, recorder.marksAccepted.get())
        assertEquals(0L, recorder.marksDropped.get())
        assertEquals(0L, fin.unwrittenRecords)
        assertEquals(50, records.map { it.eventId }.distinct().size)
        assertEquals((1L..50L).toList(), records.map { it.seq })
        assertTrue(records.zipWithNext().all { (a, b) -> b.monotonicNs >= a.monotonicNs && b.elapsedMs >= a.elapsedMs })

        val rows = readJsonl(File(File(tmp.root, "RAPID_MARKS"), OperatorMarkLog.FILE))
        assertEquals(50, rows.size)
        assertEquals((1L..50L).toList(), rows.map { (it["seq"] as Number).toLong() })
        assertTrue(rows.all { it["schema"] == OperatorMarkLog.SCHEMA && it["record_type"] == "MARK" })
        assertTrue(rows.all { it["listening_mode"] == "COMPARATIVE_STEREO" && it["session_id"] == "RAPID_MARKS" })
    }

    // 2. Uncertainty preservation when receiver observations are retuning, stale, invalid, or unavailable
    @Test
    fun uncertaintyIsExplicitlyPreservedForRetuningStaleInvalidAndUnavailableObservations() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = target.createSession("UNCERTAIN_MARKS")
        val recorder = SessionMarkRecorder(dir, "UNCERTAIN_MARKS", "test_boottime_ns", { 2_500_000_000L }, 1_000_000_000L)

        // (a) Null snapshot (mark fired before first telemetry tick) -> both UNAVAILABLE, observedHz=null
        val rNull = recorder.recordMark(null, AudioListeningMode.RX_A_ONLY, "Phone speaker")!!
        assertTrue(rNull.uncertaintyPresent)
        assertEquals("UNAVAILABLE", rNull.receivers["RX-A"]?.obsState)
        assertNull(rNull.receivers["RX-A"]?.observedHz)
        assertNotNull(rNull.receivers["RX-A"]?.uncertainty)

        // (b) RX-A retuning, RX-B stale -> neither reports an observed frequency or power
        val mixedSnap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = null, obsHz = null, retuning = true, obsValid = false),
                rxMap("RX-B", obsAgeMs = LiveRfEvaluator.STALE_OBS_MS + 400L),
            ),
            1_000L,
            1_020L,
        )
        val rMixed = recorder.recordMark(mixedSnap, AudioListeningMode.RX_B_ONLY, "Wired headphones")!!
        assertTrue(rMixed.uncertaintyPresent)
        assertEquals("RETUNING", rMixed.receivers["RX-A"]?.obsState)
        assertNull(rMixed.receivers["RX-A"]?.observedHz)
        assertNull(rMixed.receivers["RX-A"]?.powerDbfs)
        assertTrue(rMixed.receivers["RX-A"]!!.uncertainty!!.contains("retune"))
        assertEquals("STALE", rMixed.receivers["RX-B"]?.obsState)
        assertNull(rMixed.receivers["RX-B"]?.observedHz)
        assertTrue(rMixed.receivers["RX-B"]!!.uncertainty!!.contains("stale"))

        // (c) Both fresh VALID -> certain, exact frequencies and dBFS power preserved
        val validSnap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 98_500_000, obsHz = 98_500_000, powerDbfs = -16.2),
                rxMap("RX-B", observedHz = 98_500_000, obsHz = 98_500_000, powerDbfs = -22.8),
            ),
            1_000L,
            1_020L,
        )
        val rValid = recorder.recordMark(validSnap, AudioListeningMode.SILENT, "USB headphones")!!
        assertFalse(rValid.uncertaintyPresent)
        assertEquals(98_500_000, rValid.receivers["RX-A"]?.observedHz)
        assertEquals(-16.2, rValid.receivers["RX-A"]?.powerDbfs!!, 1e-6)
        assertNull(rValid.receivers["RX-A"]?.uncertainty)

        assertEquals(2L, recorder.uncertaintyMarks.get())
        val fin = recorder.finish()
        assertTrue(fin.fullyDrained); fin.sink?.close()
    }

    // 3. Non-blocking isolation under slow storage (UI caller returns immediately without waiting for I/O)
    @Test
    fun slowStorageDoesNotBlockMarkEventCallerThread() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = target.createSession("SLOW_IO_MARKS")
        val recorder = SessionMarkRecorder(
            dir = dir,
            sessionId = "SLOW_IO_MARKS",
            clockDomain = "test_boottime_ns",
            clock = { System.nanoTime() },
            sessionStartNs = System.nanoTime(),
            beforeWrite = { Thread.sleep(15) }, // simulate slow SAF write
        )
        val t0 = System.nanoTime()
        repeat(15) {
            assertNotNull(recorder.recordMark(null, AudioListeningMode.RX_A_ONLY, "Speaker"))
        }
        val tapElapsedMs = (System.nanoTime() - t0) / 1_000_000L
        assertTrue("15 rapid marks should return immediately without blocking on 15x15ms=225ms I/O (took ${tapElapsedMs}ms)", tapElapsedMs < 100L)

        val fin = recorder.finish(timeoutMs = 5_000L)
        assertTrue(fin.fullyDrained)
        fin.sink!!.close()
        assertEquals(15, readJsonl(File(File(tmp.root, "SLOW_IO_MARKS"), OperatorMarkLog.FILE)).size)
    }

    // 4. Persistent ledger survives reloads, supports category/note editing, and preserves sealed immutability
    @Test
    fun persistentLedgerSupportsFilteringPostSealNotesAndRestartReload() {
        val ledgerFile = File(tmp.root, OperatorMarkLog.LEDGER_FILE)
        val ledger1 = OperatorEventLedger(ledgerFile)
        val m1 = OperatorMarkRecord(
            eventId = "uuid-0001",
            seq = 1L,
            sessionId = "20261220_060000_android_sb_ds1",
            clockDomain = "android_CLOCK_BOOTTIME_ns",
            monotonicNs = 10_000_000_000L,
            elapsedMs = 4_200L,
            utcTimestamp = "2026-12-20T06:00:04Z",
            listeningMode = AudioListeningMode.COMPARATIVE_STEREO.name,
            outputDevice = "USB headphones",
            receivers = ReceiverMarkSnapshot.fromLiveSnapshot(null),
        )
        val m2 = m1.copy(eventId = "uuid-0002", seq = 2L, elapsedMs = 12_800L, listeningMode = AudioListeningMode.SILENT.name)
        val mOther = m1.copy(eventId = "uuid-0003", seq = 1L, sessionId = "20261220_061000_android_m4_inv", elapsedMs = 20_000L)
        assertTrue(ledger1.persistMark(m1).isSuccess)
        assertTrue(ledger1.persistMark(m2).isSuccess)
        assertTrue(ledger1.persistMark(mOther).isSuccess)
        assertEquals(3, ledger1.savedCount())
        assertEquals(0, ledger1.pendingCount())
        assertEquals(0, ledger1.failedCount())

        assertTrue(ledger1.markSessionFinalized("20261220_060000_android_sb_ds1", "COMPLETE", "abcdef0123456789", marksSealedOk = true).isSuccess)
        ledger1.annotate("uuid-0001", OperatorEventCategory.VOICE_RESPONSE, "Clear word on RX-B right ear", postSeal = true)
        ledger1.annotate("uuid-0003", OperatorEventCategory.RF_ANOMALY, "Sudden carrier jump", postSeal = false)

        // Append a malformed trailing line to confirm fault-tolerant reload
        ledgerFile.appendText("{corrupt_partial_line\n")

        // Reload fresh ledger instance (simulating app restart)
        val ledger2 = OperatorEventLedger(ledgerFile)
        assertEquals(3, ledger2.allEvents().size)
        assertEquals(3, ledger2.savedCount())
        assertEquals(0, ledger2.failedCount())
        val reloaded1 = ledger2.eventsForSession("20261220_060000_android_sb_ds1").first { it.eventId == "uuid-0001" }
        assertEquals(OperatorEventCategory.VOICE_RESPONSE, reloaded1.category)
        assertEquals("Clear word on RX-B right ear", reloaded1.note)
        assertTrue(reloaded1.annotationPostSeal)
        assertEquals("COMPLETE", reloaded1.sessionStatus)
        assertEquals("abcdef012345", reloaded1.sessionSealPrefix)
        assertEquals(true, reloaded1.sessionMarksSealedOk)
        assertEquals(LedgerPersistenceState.SAVED, reloaded1.persistenceState)

        // Filtering by category and session
        val voiceOnly = ledger2.filteredEvents(category = OperatorEventCategory.VOICE_RESPONSE)
        assertEquals(listOf("uuid-0001"), voiceOnly.map { it.eventId })
        val invOnly = ledger2.filteredEvents(sessionId = "20261220_061000_android_m4_inv")
        assertEquals(listOf("uuid-0003"), invOnly.map { it.eventId })
    }

    // 5. End-to-end DualSweepSession: live monotonic marks + pre-seal note survive finalization, are sealed, and leave audio/RF intact
    @Test
    fun liveMarksDuringDualSweepAreCoveredBySealWithoutAffectingAudioOrRfEvidence() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "PHASE4E_SEALED_MARKS"
        val dir = target.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val router = DualAudioPlaybackRouter(NoopStereoOutput(rate / 32), AudioListeningMode.COMPARATIVE_STEREO, hasRxBSource = true)
        val cfg = testDualConfig(streamMs = 3_000L)
        val session = DualSweepSession(
            cfg = cfg,
            rxA = FmToneRx(seed = 51, rate = rate, toneHz = 200.0, latencyMs = 2),
            rxB = FmToneRx(seed = 61, rate = rate, toneHz = 550.0, latencyMs = 18),
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = router.rxASink,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            analysis = null,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            chunkLongVadSlots = true,
            recordDualAudio = true,
            audioRouter = router,
        )

        val marked = ArrayList<OperatorMarkRecord>()
        val markerThread = Thread {
            Thread.sleep(600)
            for (i in 1..10) {
                val res = session.tryMarkEvent(router.mode, "USB headphones")
                if (res.accepted) synchronized(marked) { marked += res.record!! }
                Thread.sleep(80)
            }
            val firstId = synchronized(marked) { marked.firstOrNull()?.eventId }
            if (firstId != null) {
                assertTrue(session.annotateMark(firstId, OperatorEventCategory.OPERATOR_NOTE, "Pre-seal live note"))
            }
        }.apply { start() }

        val manifest = session.run()
        markerThread.join(3_000)
        router.close()

        val sdir = File(tmp.root, name)
        assertEquals(manifest["incomplete_reasons"].toString(), M2Status.COMPLETE, manifest["status"])
        assertEquals(10, marked.size)

        // Verify operator_marks.jsonl exists, matches seal.json SHA-256 & byte count, and contains all 10 marks + 1 annotation
        val marksFile = File(sdir, OperatorMarkLog.FILE)
        assertTrue("operator_marks.jsonl missing", marksFile.isFile)
        val seal = TestJson.parse(File(sdir, DualSweepSession.SEAL_FILE).readText()) as Map<*, *>
        val covers = seal["covers"] as Map<*, *>
        val sealEntry = covers[OperatorMarkLog.FILE] as Map<*, *>
        assertEquals(marksFile.length(), (sealEntry["bytes"] as Number).toLong())
        assertEquals(sha256Hex(marksFile), sealEntry["sha256"])

        val rows = readJsonl(marksFile)
        val markRows = rows.filter { it["record_type"] == "MARK" }
        val annRows = rows.filter { it["record_type"] == "ANNOTATION" }
        assertEquals(10, markRows.size)
        assertEquals(1, annRows.size)
        assertEquals("Pre-seal live note", annRows.first()["note"])
        assertEquals(false, annRows.first()["post_seal"])
        assertEquals((1L..10L).toList(), markRows.map { (it["seq"] as Number).toLong() })
        assertTrue(markRows.all { it["observation_source"] == "LIVE_MONOTONIC" })
        assertTrue(markRows.zipWithNext().all { (a, b) -> (b["monotonic_ns"] as Number).toLong() >= (a["monotonic_ns"] as Number).toLong() })
        // At least one mark must have observed a valid settled frequency from live monotonic state
        assertTrue(
            "expected at least one settled VALID live monotonic receiver observation",
            marked.any { rec -> rec.receivers["RX-A"]?.isCertain == true && rec.receivers["RX-A"]?.obsEndNs != null },
        )

        @Suppress("UNCHECKED_CAST")
        val omMeta = manifest["operator_marks"] as Map<String, Any?>
        assertEquals(OperatorMarkLog.SCHEMA, omMeta["schema"])
        assertEquals(OperatorMarkLog.FILE, omMeta["file"])
        assertEquals(true, omMeta["file_written"])
        assertEquals(true, omMeta["sealed_ok"])
        assertEquals(10L, (omMeta["mark_count"] as Number).toLong())
        assertEquals(1L, (omMeta["annotation_count"] as Number).toLong())
        assertEquals(0L, (omMeta["dropped_marks"] as Number).toLong())
        assertEquals(0L, (omMeta["unwritten_records"] as Number).toLong())
        assertNull(omMeta["writer_error"])

        // Original independent RX-A (200 Hz) & RX-B (550 Hz) recorded audio remains completely unaffected
        val pcmA = readS16Le(File(sdir, M4AudioRecorder.AUDIO_FILE))
        val pcmB = readS16Le(File(sdir, M4AudioRecorder.AUDIO_B_FILE))
        val idxA = readJsonl(File(sdir, M4AudioRecorder.AUDIO_INDEX_FILE))
        val idxB = readJsonl(File(sdir, M4AudioRecorder.AUDIO_INDEX_B_FILE))
        assertEquals(pcmA.size.toLong(), (idxA.last()["sample_to"] as Number).toLong())
        assertEquals(pcmB.size.toLong(), (idxB.last()["sample_to"] as Number).toLong())

        fun validSlotAudio(pcm: ShortArray, idx: List<Map<*, *>>): ShortArray {
            val slot = (idx.first { it["valid"] == true && (it["slot"] as Number).toLong() >= 1L }["slot"] as Number).toLong()
            val out = ArrayList<Short>()
            for (row in idx) {
                if (row["valid"] == true && (row["slot"] as Number).toLong() == slot) {
                    for (i in (row["sample_from"] as Number).toInt() until (row["sample_to"] as Number).toInt()) out += pcm[i]
                }
            }
            val firstNonZero = out.indexOfFirst { it != 0.toShort() }.coerceAtLeast(0)
            return out.subList(firstNonZero, out.size).toShortArray()
        }
        val audioRate = rate / 32
        val validA = validSlotAudio(pcmA, idxA)
        val validB = validSlotAudio(pcmB, idxB)
        assertTrue(toneMagnitude(validA, audioRate, 200.0) > 5.0 * toneMagnitude(validA, audioRate, 550.0))
        assertTrue(toneMagnitude(validB, audioRate, 550.0) > 5.0 * toneMagnitude(validB, audioRate, 200.0))
    }

    // 6. Early-stop partial INCOMPLETE session seals marks cleanly, and 0-mark session writes no operator_marks.jsonl
    @Test
    fun earlyStopSealsQueuedMarksAndZeroMarkSessionCreatesNoExtraFile() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val cfg = testDualConfig(streamMs = 6_000L)

        // (a) Early stop after 3 marks -> INCOMPLETE session still seals operator_marks.jsonl
        val pName = "PHASE4E_PARTIAL_MARKS"
        val pDir = target.createSession(pName)
        val pSession = DualSweepSession(
            cfg = cfg,
            rxA = FakeRxD(71, rate),
            rxB = FakeRxD(72, rate),
            dir = pDir,
            meta = mapOf("run_id" to pName, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(pDir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            recordDualAudio = true,
        )
        val trigger = Thread {
            Thread.sleep(700)
            repeat(3) { pSession.markEvent(AudioListeningMode.SILENT, "Speaker") }
            pSession.requestStop("operator early stop")
        }.apply { start() }
        val pMan = pSession.run()
        trigger.join(3_000)

        assertEquals(M2Status.INCOMPLETE, pMan["status"])
        val pFile = File(File(tmp.root, pName), OperatorMarkLog.FILE)
        assertTrue(pFile.isFile)
        assertEquals(3, readJsonl(pFile).size)
        val pSeal = TestJson.parse(File(File(tmp.root, pName), DualSweepSession.SEAL_FILE).readText()) as Map<*, *>
        val pCovers = pSeal["covers"] as Map<*, *>
        assertEquals(sha256Hex(pFile), (pCovers[OperatorMarkLog.FILE] as Map<*, *>)["sha256"])

        // (b) Zero-mark session -> no operator_marks.jsonl created (backward-compatible)
        val zName = "PHASE4E_ZERO_MARKS"
        val zDir = target.createSession(zName)
        val zSession = DualSweepSession(
            cfg = testDualConfig(streamMs = 1_600L),
            rxA = FakeRxD(81, rate),
            rxB = FakeRxD(82, rate),
            dir = zDir,
            meta = mapOf("run_id" to zName, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(zDir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            recordDualAudio = true,
        )
        val zMan = zSession.run()
        assertEquals(M2Status.COMPLETE, zMan["status"])
        assertFalse(File(File(tmp.root, zName), OperatorMarkLog.FILE).exists())
        assertNull(zMan["operator_marks"])
    }

    // 7. Regression (Audit Finding 1A): racing the very first mark against finish() never leaks an unsealed file or misses worker
    @Test
    fun concurrentFirstMarkAndFinishNeverDropsWriterOrLeaksUnsealedFile() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        for (iter in 1..40) {
            val sName = "RACE_FIRST_$iter"
            val dir = target.createSession(sName)
            val rec = SessionMarkRecorder(dir, sName, "test_boottime_ns", { System.nanoTime() }, System.nanoTime())
            val barrier = CyclicBarrier(2)
            val markOutcome = AtomicReference<MarkAttemptResult>()
            val finOutcome = AtomicReference<SessionMarkFinishResult>()

            val tMark = Thread {
                barrier.await(2, TimeUnit.SECONDS)
                markOutcome.set(rec.tryRecordMark(null, AudioListeningMode.RX_A_ONLY, "Speaker"))
            }
            val tFin = Thread {
                barrier.await(2, TimeUnit.SECONDS)
                finOutcome.set(rec.finish(timeoutMs = 3_000L))
            }
            tMark.start(); tFin.start()
            tMark.join(3_000); tFin.join(3_000)

            val m = markOutcome.get()
            val f = finOutcome.get()
            assertNotNull(m); assertNotNull(f)
            assertTrue("iteration $iter failed to drain cleanly", f.fullyDrained)
            assertEquals("iteration $iter unwritten mismatch", 0L, f.unwrittenRecords)
            f.sink?.close()

            val file = File(File(tmp.root, sName), OperatorMarkLog.FILE)
            if (m.accepted) {
                assertEquals(1L, rec.marksAccepted.get())
                assertEquals(1L, f.writtenRecords)
                assertNotNull("accepted mark must have non-null sink (iter $iter)", f.sink)
                assertTrue("accepted mark must exist on disk (iter $iter)", file.isFile)
                assertEquals(1, readJsonl(file).size)
            } else {
                assertEquals(MarkAttemptStatus.SESSION_INACTIVE, m.status)
                assertEquals(0L, rec.marksAccepted.get())
                assertEquals(0L, f.writtenRecords)
                assertNull("unaccepted mark must not create sink (iter $iter)", f.sink)
                // Brief pause to confirm no stray daemon thread lazily creates an unsealed file after finish()
                Thread.sleep(10)
                assertFalse("no stray unsealed file may appear after finish() (iter $iter)", file.exists())
            }
        }
    }

    // 8. Regression (Audit Finding 1B): heavy concurrent marking + pre-seal annotations vs finish() never loses an accepted record
    @Test
    fun concurrentMarkingAnnotationAndFinalizationMaintainsExactAccounting() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        for (iter in 1..10) {
            val sName = "RACE_MULTI_$iter"
            val dir = target.createSession(sName)
            val rec = SessionMarkRecorder(
                dir = dir,
                sessionId = sName,
                clockDomain = "test_boottime_ns",
                clock = { System.nanoTime() },
                sessionStartNs = System.nanoTime(),
                queueCapacity = 512,
            )
            val acceptedIds = java.util.Collections.synchronizedList(ArrayList<String>())
            val acceptedMarks = AtomicInteger(0)
            val acceptedAnns = AtomicInteger(0)
            val startBarrier = CyclicBarrier(5)

            val workers = (1..4).map { idx ->
                Thread {
                    startBarrier.await(2, TimeUnit.SECONDS)
                    for (k in 1..50) {
                        val r = rec.tryRecordMark(null, AudioListeningMode.COMPARATIVE_STEREO, "USB headphones")
                        if (r.accepted) {
                            acceptedMarks.incrementAndGet()
                            acceptedIds += r.record!!.eventId
                            if (k % 3 == 0) {
                                val a = rec.tryAnnotatePreSeal(r.record.eventId, OperatorEventCategory.OPERATOR_NOTE, "t$idx-$k")
                                if (a.status == MarkAttemptStatus.ACCEPTED) acceptedAnns.incrementAndGet()
                            }
                        } else {
                            assertEquals(MarkAttemptStatus.SESSION_INACTIVE, r.status)
                            break
                        }
                    }
                }
            }
            val finRef = AtomicReference<SessionMarkFinishResult>()
            val finisher = Thread {
                startBarrier.await(2, TimeUnit.SECONDS)
                Thread.sleep(iter.toLong())
                finRef.set(rec.finish(timeoutMs = 5_000L))
            }
            workers.forEach { it.start() }; finisher.start()
            workers.forEach { it.join(5_000) }; finisher.join(5_000)

            val fin = finRef.get()
            assertTrue("iter $iter finish did not drain cleanly", fin.fullyDrained)
            assertEquals("iter $iter unwritten records must be 0", 0L, fin.unwrittenRecords)
            assertEquals(acceptedMarks.get().toLong(), rec.marksAccepted.get())
            assertEquals(acceptedAnns.get().toLong(), rec.annotationsAccepted.get())
            assertEquals((acceptedMarks.get() + acceptedAnns.get()).toLong(), fin.writtenRecords)
            fin.sink?.close()

            val file = File(File(tmp.root, sName), OperatorMarkLog.FILE)
            if (fin.writtenRecords > 0L) {
                val rows = readJsonl(file)
                assertEquals(fin.writtenRecords.toInt(), rows.size)
                val markSeqs = rows.filter { it["record_type"] == "MARK" }.map { (it["seq"] as Number).toLong() }
                assertEquals((1L..acceptedMarks.get().toLong()).toList(), markSeqs)
            } else {
                assertFalse(file.exists())
            }
        }
    }

    // 9. Regression (Audit Finding 2 + Queue Overflow): bounded overflow is explicitly reported in result, manifest, and loss_accounting
    @Test
    fun boundedQueueOverflowExplicitlyReportsDropsInResultManifestAndLossAccounting() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "PHASE4E_QUEUE_OVERFLOW"
        val dir = target.createSession(name)
        val firstWriteEntered = CountDownLatch(1)
        val releaseWriter = CountDownLatch(1)

        val session = DualSweepSession(
            cfg = testDualConfig(streamMs = 2_400L),
            rxA = FakeRxD(91, rate),
            rxB = FakeRxD(92, rate),
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(dir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            recordDualAudio = true,
            markQueueCapacity = 16,
            beforeMarkWrite = {
                firstWriteEntered.countDown()
                releaseWriter.await(3, TimeUnit.SECONDS)
            },
        )

        val accepted = ArrayList<OperatorMarkRecord>()
        val overflowCount = AtomicInteger(0)
        val annOverflow = AtomicBoolean(false)
        val markerThread = Thread {
            Thread.sleep(500)
            // First mark starts writer thread and blocks on releaseWriter
            val first = session.tryMarkEvent(AudioListeningMode.RX_A_ONLY, "USB headphones")
            assertTrue(first.accepted)
            accepted += first.record!!
            assertTrue(firstWriteEntered.await(2, TimeUnit.SECONDS))

            // Fill remaining 16 slots + push 6 overflow marks (total 23 attempts -> 17 accepted, 6 dropped)
            for (i in 1..22) {
                val res = session.tryMarkEvent(AudioListeningMode.RX_A_ONLY, "USB headphones")
                if (res.accepted) accepted += res.record!!
                else if (res.status == MarkAttemptStatus.QUEUE_OVERFLOW) overflowCount.incrementAndGet()
            }
            // Pre-seal annotation while queue is full must report QUEUE_OVERFLOW
            val annRes = session.tryAnnotateMark(accepted.first().eventId, OperatorEventCategory.RF_ANOMALY, "overflow note")
            if (annRes.status == MarkAttemptStatus.QUEUE_OVERFLOW) annOverflow.set(true)
            releaseWriter.countDown()
        }.apply { start() }

        val manifest = session.run()
        markerThread.join(4_000)

        assertTrue("expected queue overflow drops", overflowCount.get() >= 5)
        assertTrue("expected pre-seal annotation overflow", annOverflow.get())
        // Sequence numbers of accepted marks remain contiguous with zero gaps despite dropped taps
        assertEquals((1L..accepted.size.toLong()).toList(), accepted.map { it.seq })
        assertEquals(M2Status.INCOMPLETE, manifest["status"])

        val reasons = (manifest["incomplete_reasons"] as List<*>).map { it.toString() }
        assertTrue("reasons must explicitly report dropped marks: $reasons", reasons.any { it.contains("dropped") })
        val degradations = (manifest["degradations"] as List<*>).map { it.toString() }
        assertTrue("degradations must explicitly report dropped marks: $degradations", degradations.any { it.contains("dropped") })

        @Suppress("UNCHECKED_CAST")
        val om = manifest["operator_marks"] as Map<String, Any?>
        assertEquals(accepted.size.toLong(), (om["mark_count"] as Number).toLong())
        assertEquals(overflowCount.get().toLong(), (om["dropped_marks"] as Number).toLong())
        assertEquals(1L, (om["dropped_annotations"] as Number).toLong())
        assertEquals(0L, (om["unwritten_records"] as Number).toLong())
        assertEquals(true, om["file_written"])
        assertEquals(false, om["sealed_ok"])

        @Suppress("UNCHECKED_CAST")
        val evLoss = ((manifest["loss_accounting"] as Map<*, *>)["evidence_recording"] as Map<String, Any?>)
        assertEquals(overflowCount.get().toLong(), (evLoss["operator_marks_dropped"] as Number).toLong())
        assertEquals(1L, (evLoss["operator_annotations_dropped"] as Number).toLong())

        // Every accepted mark actually made it into sealed operator_marks.jsonl
        val rows = readJsonl(File(File(tmp.root, name), OperatorMarkLog.FILE))
        assertEquals(accepted.size, rows.size)
    }

    // 10. Regression (Audit Finding 2): injected session storage write failures mark session INCOMPLETE and stop falsely accepting marks
    @Test
    fun injectedSessionMarkStorageFailureMarksSessionIncompleteAndRefusesFurtherMarks() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")

        // (a) Failure opening RecordingSink on first mark (sink == null)
        val failOpenName = "PHASE4E_FAIL_OPEN"
        val failOpenDir = target.createSession(failOpenName)
        val writerErrorNotified = CountDownLatch(1)
        val lateAttempt = AtomicReference<MarkAttemptResult>()

        val sOpen = DualSweepSession(
            cfg = testDualConfig(streamMs = 2_000L),
            rxA = FakeRxD(101, rate),
            rxB = FakeRxD(102, rate),
            dir = failOpenDir,
            meta = mapOf("run_id" to failOpenName, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(failOpenDir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            recordDualAudio = true,
            markSinkFactory = { _, _ -> throw IOException("simulated SanDisk write failure on open") },
            onMarkWriterError = { writerErrorNotified.countDown() },
        )
        val tOpen = Thread {
            Thread.sleep(500)
            val first = sOpen.tryMarkEvent(AudioListeningMode.RX_A_ONLY, "USB headphones")
            assertTrue(first.accepted)
            assertTrue("onMarkWriterError should fire immediately", writerErrorNotified.await(2, TimeUnit.SECONDS))
            // Subsequent tap MUST fail explicitly with WRITER_FAILED instead of falsely accepting
            lateAttempt.set(sOpen.tryMarkEvent(AudioListeningMode.RX_A_ONLY, "USB headphones"))
        }.apply { start() }
        val mOpen = sOpen.run()
        tOpen.join(3_000)

        assertEquals(MarkAttemptStatus.WRITER_FAILED, lateAttempt.get().status)
        assertEquals(M2Status.INCOMPLETE, mOpen["status"])
        val openReasons = (mOpen["incomplete_reasons"] as List<*>).map { it.toString() }
        assertTrue("incomplete reasons must report writer failure: $openReasons", openReasons.any { it.contains("operator mark writer failed") })

        @Suppress("UNCHECKED_CAST")
        val omOpen = mOpen["operator_marks"] as Map<String, Any?>
        assertNull("file must be null when operator_marks.jsonl was not sealed", omOpen["file"])
        assertEquals(false, omOpen["file_written"])
        assertEquals(false, omOpen["sealed_ok"])
        assertEquals(1L, (omOpen["unwritten_records"] as Number).toLong())
        assertEquals(1L, (omOpen["failed_marks"] as Number).toLong())
        assertTrue(omOpen["writer_error"].toString().contains("simulated SanDisk write failure"))
        assertFalse(File(File(tmp.root, failOpenName), OperatorMarkLog.FILE).exists())

        // (b) Mid-session write failure on 3rd mark after 2 rows succeeded -> partial file sealed cleanly, session INCOMPLETE
        val failMidName = "PHASE4E_FAIL_MID"
        val failMidDir = target.createSession(failMidName)
        val writeCounter = AtomicInteger(0)
        val midErrLatch = CountDownLatch(1)
        val sMid = DualSweepSession(
            cfg = testDualConfig(streamMs = 2_000L),
            rxA = FakeRxD(103, rate),
            rxB = FakeRxD(104, rate),
            dir = failMidDir,
            meta = mapOf("run_id" to failMidName, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(failMidDir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            recordDualAudio = true,
            beforeMarkWrite = {
                if (writeCounter.incrementAndGet() == 3) throw IOException("simulated mid-write ENOSPC")
            },
            onMarkWriterError = { midErrLatch.countDown() },
        )
        val tMid = Thread {
            Thread.sleep(500)
            repeat(3) {
                sMid.tryMarkEvent(AudioListeningMode.COMPARATIVE_STEREO, "USB headphones")
                Thread.sleep(40)
            }
            midErrLatch.await(2, TimeUnit.SECONDS)
        }.apply { start() }
        val mMid = sMid.run()
        tMid.join(3_000)

        assertEquals(M2Status.INCOMPLETE, mMid["status"])
        @Suppress("UNCHECKED_CAST")
        val omMid = mMid["operator_marks"] as Map<String, Any?>
        assertEquals(2, (omMid["written_records"] as Number).toInt())
        assertEquals(1L, (omMid["unwritten_records"] as Number).toLong())
        assertEquals(false, omMid["sealed_ok"])
        assertTrue(omMid["writer_error"].toString().contains("ENOSPC"))
        // Partial file on disk MUST still be covered by seal.json so no unsealed stray file breaks seal integrity
        val midFile = File(File(tmp.root, failMidName), OperatorMarkLog.FILE)
        assertTrue(midFile.isFile)
        assertEquals(2, readJsonl(midFile).size)
        val midSeal = TestJson.parse(File(File(tmp.root, failMidName), DualSweepSession.SEAL_FILE).readText()) as Map<*, *>
        val midCovers = midSeal["covers"] as Map<*, *>
        assertEquals(sha256Hex(midFile), (midCovers[OperatorMarkLog.FILE] as Map<*, *>)["sha256"])
    }

    // 11. Regression (Audit Finding 3): live monotonic observation snapshot captures exact retune, slot-change, and stale uncertainty
    @Test
    fun liveMonotonicObservationSnapshotCapturesExactRetuneSlotChangeAndStaleUncertainty() {
        val target = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "PHASE4E_LIVE_MONOTONIC"
        val dir = target.createSession(name)
        val rxA = FakeRxD(111, rate)
        val rxB = FakeRxD(112, rate)
        val session = DualSweepSession(
            cfg = testDualConfig(streamMs = 2_000L),
            rxA = rxA,
            rxB = rxB,
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = Preflight.run(dir, 4096),
            audio = null,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
        )

        val excl = session.states.getValue("RX-A").exclusionBytes()
        val slot1Start = 0L
        val slot1Valid = excl
        val slot1 = SlotRecord(
            slot = 1L, cycle = 0, plannedHz = 91_500_000, requestedHz = 91_500_000,
            rc = 0, readbackHz = 91_500_000L, tNominalNs = 1_000_000_000L,
            tRequestNs = 1_000_000_000L, tAckNs = 1_005_000_000L,
            acceptedAtRequest = slot1Start, acceptedAtAck = slot1Start,
            deliveredAtRequest = slot1Start, deliveredAtAck = slot1Start,
            validFromAccepted = slot1Valid, status = SlotStatus.OK,
        )
        session.states.getValue("RX-A").add(slot1)
        session.states.getValue("RX-B").add(slot1)

        // Inject live monitors via reflection-free helper check? Wait: test directly during active session or attach mock liveMonitors
        // Set up live MonitorThreads in liveMonitors using the package-internal field isn't needed if we run live assertions,
        // so use a lightweight live monitor thread that stays alive for this test.
        val stopLatch = CountDownLatch(1)
        val dummyMonA = org.deltabox.android.m21.MonitorThread(
            org.deltabox.android.m21.ChunkPool(2, 1024),
            DspEngines.KOTLIN.monitor(rate, 640, 64),
            { 0L }, {}, {}, "test-mon-A",
        )
        val dummyMonB = org.deltabox.android.m21.MonitorThread(
            org.deltabox.android.m21.ChunkPool(2, 1024),
            DspEngines.KOTLIN.monitor(rate, 640, 64),
            { 0L }, {}, {}, "test-mon-B",
        )
        val monField = DualSweepSession::class.java.getDeclaredField("liveMonitors").apply { isAccessible = true }
        monField.set(session, mapOf("RX-A" to dummyMonA, "RX-B" to dummyMonB))
        dummyMonA.start(); dummyMonB.start()
        try {
            // Advance accepted bytes past validFromAccepted on FakeRxD? FakeRxD stats()["bytes_accepted"] starts at 0.
            // To avoid settling=true from accepted=0 < validFromAccepted, use slot with validFromAccepted=0 for VALID checks!
            val settledSlot = slot1.copy(slot = 2L, plannedHz = 94_700_000, requestedHz = 94_700_000, readbackHz = 94_700_000L, validFromAccepted = 0L)
            session.states.getValue("RX-A").add(settledSlot)
            session.states.getValue("RX-B").add(settledSlot)

            val obsTs = 2_000_000_000L
            val validObs = Observation(
                index = 5L, fromAccepted = 0L, toAccepted = 1280L, tEndNs = obsTs,
                tBasis = "test_boottime_ns",
                powerDbfs = -19.4, noiseFloorDbfsPerBin = -46.0,
                peakDbfsPerBin = -34.0, peakOffsetHz = 12_000.0,
                peakOverFloorDb = 12.0, clippedFraction = 0.0, complete = true,
                centerDbfs = -19.4, centerOverFloorDb = 26.6,
            )
            dummyMonA.last = validObs
            dummyMonB.last = validObs.copy(powerDbfs = -25.1)

            // (a) Fresh settled VALID observation at monoNs = obsTs + 25 ms -> exact frequency & monotonic age
            val snapValid = session.captureLiveObservations(obsTs + 25_000_000L)
            val aValid = snapValid.getValue("RX-A")
            assertEquals(ReceiverObsState.VALID.name, aValid.obsState)
            assertEquals(94_700_000, aValid.observedHz)
            assertEquals(2L, aValid.obsSlot)
            assertEquals(25L, aValid.obsAgeMs)
            assertEquals(obsTs, aValid.obsEndNs)
            assertEquals(-19.4, aValid.powerDbfs!!, 1e-6)
            assertNull(aValid.uncertainty)

            // (b) Monotonic staleness: monoNs = obsTs + 900 ms (> 600 ms limit) -> STALE, observedHz=null (zero wall-clock dependence!)
            val snapStale = session.captureLiveObservations(obsTs + 900_000_000L)
            val aStale = snapStale.getValue("RX-A")
            assertEquals(ReceiverObsState.STALE.name, aStale.obsState)
            assertNull(aStale.observedHz)
            assertNull(aStale.powerDbfs)
            assertEquals(900L, aStale.obsAgeMs)
            assertTrue(aStale.uncertainty!!.contains("stale"))

            // (c) Immediate retune transition on RX-A (`beginRetune`) -> RETUNING, observedHz=null even though validObs is only 10 ms old!
            session.states.getValue("RX-A").beginRetune(0L)
            val snapRetune = session.captureLiveObservations(obsTs + 10_000_000L)
            val aRetune = snapRetune.getValue("RX-A")
            val bStillValid = snapRetune.getValue("RX-B")
            assertEquals(ReceiverObsState.RETUNING.name, aRetune.obsState)
            assertNull("must NEVER substitute previous or scheduled frequency during retune", aRetune.observedHz)
            assertNull(aRetune.powerDbfs)
            assertTrue(aRetune.uncertainty!!.contains("retune"))
            assertEquals(ReceiverObsState.VALID.name, bStillValid.obsState)
            assertEquals(94_700_000, bStillValid.observedHz)

            // (d) New slot #3 settled on RX-A while monitor still holds slot #2 block -> INVALID with explicit slot-change uncertainty!
            val slot3 = settledSlot.copy(
                slot = 3L, plannedHz = 99_900_000, requestedHz = 99_900_000, readbackHz = 99_900_000L,
                acceptedAtRequest = 2000L, acceptedAtAck = 2000L, validFromAccepted = 0L,
            )
            session.states.getValue("RX-A").add(slot3)
            val snapSlotLag = session.captureLiveObservations(obsTs + 15_000_000L)
            val aLag = snapSlotLag.getValue("RX-A")
            assertEquals(ReceiverObsState.INVALID.name, aLag.obsState)
            assertNull("must NEVER substitute scheduled slot #3 or stale slot #2 frequency", aLag.observedHz)
            assertTrue(aLag.uncertainty!!.contains("slot #3"))
            assertTrue(aLag.uncertainty!!.contains("slot #2"))
        } finally {
            stopLatch.countDown()
            dummyMonA.interrupt(); dummyMonB.interrupt()
            val pField = org.deltabox.android.m21.MonitorThread::class.java.getDeclaredField("pool").apply { isAccessible = true }
            (pField.get(dummyMonA) as org.deltabox.android.m21.ChunkPool).queue.offer(org.deltabox.android.m21.ChunkPool.END)
            (pField.get(dummyMonB) as org.deltabox.android.m21.ChunkPool).queue.offer(org.deltabox.android.m21.ChunkPool.END)
            dummyMonA.join(1_000); dummyMonB.join(1_000)
        }
    }

    // 12. Regression (Audit Finding 4): companion ledger distinguishes PENDING, SAVED, and FAILED on injected I/O errors
    @Test
    fun companionLedgerDistinguishesPendingSavedAndFailedEventsOnInjectedIoFailure() {
        val ledgerFile = File(tmp.root, OperatorMarkLog.LEDGER_FILE)
        val failWrites = AtomicBoolean(true)
        val ledger = OperatorEventLedger(
            file = ledgerFile,
            lineWriter = { f, bytes ->
                if (failWrites.get()) throw IOException("injected companion storage ENOSPC")
                f.parentFile?.mkdirs()
                f.appendBytes(bytes)
            },
        )
        val m1 = OperatorMarkRecord(
            eventId = "ev-fail-1",
            seq = 1L,
            sessionId = "20261220_070000_android_sb_ds1",
            clockDomain = "android_CLOCK_BOOTTIME_ns",
            monotonicNs = 5_000_000_000L,
            elapsedMs = 3_000L,
            utcTimestamp = "2026-12-20T07:00:03Z",
            listeningMode = AudioListeningMode.COMPARATIVE_STEREO.name,
            outputDevice = "USB headphones",
            receivers = ReceiverMarkSnapshot.fromLiveSnapshot(null),
        )

        // Step 1: Queued in memory -> PENDING
        val pending = ledger.addPendingInMemory(m1)
        assertEquals(LedgerPersistenceState.PENDING, pending.persistenceState)
        assertEquals(1, ledger.pendingCount())
        assertEquals(0, ledger.savedCount())
        assertEquals(0, ledger.failedCount())

        // Step 2: Disk append fails -> FAILED with visible error (never falsely SAVED)
        val resFail = ledger.persistMarkLine(m1)
        assertTrue(resFail.isFailure)
        val afterFail = ledger.findById("ev-fail-1")!!
        assertEquals(LedgerPersistenceState.FAILED, afterFail.persistenceState)
        assertTrue(afterFail.ledgerError!!.contains("ENOSPC"))
        assertEquals(0, ledger.pendingCount())
        assertEquals(0, ledger.savedCount())
        assertEquals(1, ledger.failedCount())
        assertEquals(1L, ledger.writeFailures.get())
        assertNotNull(ledger.lastWriteError)

        // Step 3: Annotation write fails -> stays FAILED and increments writeFailures
        val annFail = ledger.persistAnnotationLine("ev-fail-1", m1.sessionId, OperatorEventCategory.VOICE_RESPONSE, "test note", postSeal = true)
        assertTrue(annFail.isFailure)
        assertEquals(LedgerPersistenceState.FAILED, ledger.findById("ev-fail-1")!!.persistenceState)
        assertEquals(2L, ledger.writeFailures.get())

        // Step 4: Storage recovers -> retry mark + annotation transitions cleanly to SAVED and clears lastWriteError
        failWrites.set(false)
        assertTrue(ledger.persistMarkLine(m1).isSuccess)
        assertTrue(ledger.persistAnnotationLine("ev-fail-1", m1.sessionId, OperatorEventCategory.VOICE_RESPONSE, "recovered note", postSeal = true).isSuccess)
        val saved = ledger.findById("ev-fail-1")!!
        assertEquals(LedgerPersistenceState.SAVED, saved.persistenceState)
        assertNull(saved.ledgerError)
        assertEquals(1, ledger.savedCount())
        assertEquals(0, ledger.failedCount())
        assertNull(ledger.lastWriteError)

        // Step 5: Session finalization with failed session mark sealing persists sessionMarksSealedOk=false across reload
        assertTrue(
            ledger.markSessionFinalized(
                sessionId = m1.sessionId,
                status = "INCOMPLETE",
                sealSha256 = "1234567890abcdef",
                marksSealedOk = false,
                sessionMarksError = "writer_error=simulated SanDisk error",
            ).isSuccess,
        )
        val reloaded = OperatorEventLedger(ledgerFile)
        val rEv = reloaded.findById("ev-fail-1")!!
        assertEquals(LedgerPersistenceState.SAVED, rEv.persistenceState)
        assertEquals(false, rEv.sessionMarksSealedOk)
        assertEquals("writer_error=simulated SanDisk error", rEv.sessionMarksError)
    }
}
