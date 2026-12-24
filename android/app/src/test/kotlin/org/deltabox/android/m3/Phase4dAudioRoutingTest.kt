package org.deltabox.android.m3

import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m2.AudioMonitoringUiMapper
import org.deltabox.android.m2.AudioOutputDeviceInfo
import org.deltabox.android.m2.AudioOutputDeviceKind
import org.deltabox.android.m2.AudioRoutingStore
import org.deltabox.android.m2.DualAudioPlaybackRouter
import org.deltabox.android.m2.M2Status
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
import org.deltabox.android.ui.shell.KeyValueStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Phase 4D targeted automated tests for selectable four-mode audio routing:
 *  - RX-A Only (L=A, R=A), RX-B Only (L=B, R=B), Comparative Stereo (L=A, R=B), Silent Recording
 *  - channel-swap prevention & retune-muting preservation
 *  - stale-audio buffer flush on live mode transitions
 *  - skew guard, backpressure accounting, single-RX fallback, and concurrent mode-switching stress
 *  - end-to-end DualSweepSession verification: live mode switching & full Silent Recording leave
 *    recorded RX-A and RX-B audio_A.s16le / audio_B.s16le completely unchanged and deltabox.dual_audio/1 intact
 *  - preference persistence and Simple/Advanced UI state & output-device guidance mapping
 */
class Phase4dAudioRoutingTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000 // audioRate = 64_000 / 32 = 2_000 Hz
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

    private class SpyStereoOutput(
        override val sampleRate: Int = 2_000,
        private val acceptFraction: Double = 1.0,
        private var dev: AudioOutputDeviceInfo = AudioOutputDeviceInfo.SPEAKER,
        private val captureSamples: Boolean = true,
    ) : StereoAudioOutput {
        override var volume: Float = 0.5f
        val left = ArrayList<Float>()
        val right = ArrayList<Float>()
        var totalFramesSeen = 0L
        var channelSwapsDetected = 0L
        var flushCount = 0
        var silentTransitions = ArrayList<Boolean>()
        var silentState = false
        var routingCount = 0
        var closed = false

        @Synchronized
        override fun writeStereo(interleaved: FloatArray, frameCount: Int): Int {
            if (closed || silentState || frameCount <= 0) return 0
            val accept = (frameCount * acceptFraction).toInt().coerceIn(0, frameCount)
            for (i in 0 until accept) {
                val l = interleaved[2 * i]
                val r = interleaved[2 * i + 1]
                totalFramesSeen++
                if (l != r && !(l >= 0f && r <= 0f)) channelSwapsDetected++
                if (captureSamples) {
                    left += l
                    right += r
                }
            }
            return accept
        }

        @Synchronized
        override fun setSilent(silent: Boolean) {
            silentState = silent
            silentTransitions += silent
        }

        @Synchronized
        override fun flush() {
            flushCount++
        }

        override fun underruns(): Int = if (acceptFraction < 1.0) 3 else 0
        override fun routingChanges(): Int = routingCount
        override fun currentDevice(): AudioOutputDeviceInfo = dev
        @Synchronized
        override fun close() { closed = true }

        @Synchronized
        fun clearCaptured() {
            left.clear()
            right.clear()
        }
    }

    private class MemoryStore : KeyValueStore {
        private val map = LinkedHashMap<String, String>()
        override fun getString(key: String): String? = map[key]
        override fun putString(key: String, value: String) { map[key] = value }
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

    private fun readS16Le(file: File): ShortArray {
        val raw = file.readBytes()
        assertEquals(0, raw.size % 2)
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN)
        return ShortArray(raw.size / 2) { bb.short }
    }

    private fun lines(dir: File, name: String): List<Map<*, *>> =
        File(dir, name).readLines().filter { it.isNotBlank() }.map { TestJson.parse(it) as Map<*, *> }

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

    // 1. Exact channel assignment across all four listening modes
    @Test
    fun fourModesAssignChannelsDeterministicallyWithZeroChannelSwap() {
        val a = floatArrayOf(0.25f, 0.50f, 0.75f, 1.00f)
        val b = floatArrayOf(-0.20f, -0.40f, -0.60f, -0.80f)

        // Mode 1: RX-A Only -> L=A, R=A; RX-B ignored
        val outA = SpyStereoOutput()
        val rA = DualAudioPlaybackRouter(outA, initialMode = AudioListeningMode.RX_A_ONLY)
        assertEquals(4, rA.rxBSink.write(b, 4)) // routed away cleanly, never emitted
        assertEquals(0, outA.left.size)
        assertEquals(4, rA.rxASink.write(a, 4))
        assertEquals(a.toList(), outA.left)
        assertEquals(a.toList(), outA.right)
        assertEquals(0L, rA.totalPlaybackDrops())

        // Mode 2: RX-B Only -> L=B, R=B; RX-A ignored
        val outB = SpyStereoOutput()
        val rB = DualAudioPlaybackRouter(outB, initialMode = AudioListeningMode.RX_B_ONLY)
        assertEquals(4, rB.rxASink.write(a, 4)) // routed away cleanly, never emitted
        assertEquals(0, outB.left.size)
        assertEquals(4, rB.rxBSink.write(b, 4))
        assertEquals(b.toList(), outB.left)
        assertEquals(b.toList(), outB.right)
        assertEquals(0L, rB.totalPlaybackDrops())

        // Mode 3: Comparative Stereo -> L=A strictly, R=B strictly
        val outS = SpyStereoOutput()
        val rS = DualAudioPlaybackRouter(outS, initialMode = AudioListeningMode.COMPARATIVE_STEREO)
        assertEquals(4, rS.rxASink.write(a, 4))
        assertEquals(0, outS.left.size) // waiting briefly for RX-B pair
        assertEquals(4, rS.rxBSink.write(b, 4))
        assertEquals(a.toList(), outS.left)  // RX-A strictly Left
        assertEquals(b.toList(), outS.right) // RX-B strictly Right
        assertEquals(0 to 0, rS.bufferedSamples())

        // Mode 4: Silent Recording -> hardware paused immediately, zero frames written
        val outM = SpyStereoOutput()
        val rM = DualAudioPlaybackRouter(outM, initialMode = AudioListeningMode.SILENT)
        assertTrue(outM.silentState)
        assertEquals(4, rM.rxASink.write(a, 4))
        assertEquals(4, rM.rxBSink.write(b, 4))
        assertEquals(0, outM.left.size)
        assertEquals(0, outM.right.size)
        assertEquals(4L, rM.silentSuppressedA)
        assertEquals(4L, rM.silentSuppressedB)
        assertEquals(0L, rM.totalPlaybackDrops())
    }

    // 2. Mode switching flushes stale buffers and prevents cross-mode audio bleed
    @Test
    fun modeSwitchingClearsPendingRingsAndFlushesHardwareOutput() {
        val out = SpyStereoOutput()
        val router = DualAudioPlaybackRouter(out, initialMode = AudioListeningMode.COMPARATIVE_STEREO)

        // Stage unpaired RX-A samples in ringA (simulating 10 ms arrival lead before switch)
        val staleA = floatArrayOf(0.99f, 0.98f, 0.97f)
        router.rxASink.write(staleA, staleA.size)
        assertEquals(3 to 0, router.bufferedSamples())

        // Switch to RX-B Only: must immediately clear ringA and flush hardware
        assertTrue(router.setMode(AudioListeningMode.RX_B_ONLY))
        assertEquals(0 to 0, router.bufferedSamples())
        assertEquals(1, out.flushCount)
        assertFalse(out.silentState)

        val freshB = floatArrayOf(-0.33f, -0.44f)
        router.rxBSink.write(freshB, freshB.size)
        assertEquals(freshB.toList(), out.left)
        assertEquals(freshB.toList(), out.right)

        // Switch to Silent Recording: pauses hardware and suppresses writes
        out.clearCaptured()
        assertTrue(router.setMode(AudioListeningMode.SILENT))
        assertTrue(out.silentState)
        router.rxASink.write(staleA, staleA.size)
        router.rxBSink.write(freshB, freshB.size)
        assertEquals(0, out.left.size)

        // Switch from Silent back to Comparative Stereo: flushes, resumes, pairs only fresh audio
        assertTrue(router.setMode(AudioListeningMode.COMPARATIVE_STEREO))
        assertFalse(out.silentState)
        assertTrue(out.flushCount >= 2)
        val newA = floatArrayOf(0.11f, 0.22f)
        val newB = floatArrayOf(-0.55f, -0.66f)
        router.rxASink.write(newA, 2)
        router.rxBSink.write(newB, 2)
        assertEquals(newA.toList(), out.left)
        assertEquals(newB.toList(), out.right)
        assertEquals(3, router.modeSwitches)
        assertEquals(4, router.modeHistory().size)
    }

    // 3. Independent retune muting preserved on live stereo playback
    @Test
    fun retuneMutingRemainsExactZerosPerChannelInComparativeStereo() {
        val out = SpyStereoOutput()
        val router = DualAudioPlaybackRouter(out, initialMode = AudioListeningMode.COMPARATIVE_STEREO)

        // RX-A is retuning (exact zeros) while RX-B is valid
        val rxAMuted = FloatArray(8) { 0f }
        val rxBValid = FloatArray(8) { -0.5f }
        router.rxASink.write(rxAMuted, 8)
        router.rxBSink.write(rxBValid, 8)
        assertTrue(out.left.all { it == 0f })
        assertTrue(out.right.all { it == -0.5f })

        // Now RX-A is valid while RX-B is retuning (exact zeros)
        out.clearCaptured()
        val rxAValid = FloatArray(8) { 0.4f }
        val rxBMuted = FloatArray(8) { 0f }
        router.rxASink.write(rxAValid, 8)
        router.rxBSink.write(rxBMuted, 8)
        assertTrue(out.left.all { it == 0.4f })
        assertTrue(out.right.all { it == 0f })
    }

    // 4. Skew guard, backpressure accounting, and single-RX (Mode 2) fallback
    @Test
    fun skewGuardBoundsLatencyAndSingleRxModeNeverStalls() {
        // Skew guard in stereo when RX-B lags/stalls
        val out = SpyStereoOutput()
        val router = DualAudioPlaybackRouter(
            out,
            initialMode = AudioListeningMode.COMPARATIVE_STEREO,
            hasRxBSource = true,
            maxBufferSamples = 32,
            skewLimitSamples = 8,
        )
        val burst = FloatArray(20) { 0.3f }
        router.rxASink.write(burst, 20)
        // Excess (20 - 8 = 12 frames) emitted with L=RX-A, R=0f; 8 remain queued for RX-B
        assertEquals(12, out.left.size)
        assertTrue(out.left.all { it == 0.3f })
        assertTrue(out.right.all { it == 0f })
        assertEquals(8 to 0, router.bufferedSamples())

        // Backpressure accounting when hardware only accepts 50%
        val halfOut = SpyStereoOutput(acceptFraction = 0.5)
        val halfRouter = DualAudioPlaybackRouter(halfOut, initialMode = AudioListeningMode.RX_A_ONLY)
        val accepted = halfRouter.rxASink.write(FloatArray(10) { 0.2f }, 10)
        assertEquals(5, accepted)
        assertEquals(5L, halfRouter.framesWritten)
        assertEquals(5L, halfRouter.framesDropped)
        assertEquals(5L, halfRouter.totalPlaybackDrops())

        // Single-RX mode (hasRxBSource = false, e.g. Mode 2): stereo plays L=A / R=0 immediately without waiting
        val m2Out = SpyStereoOutput()
        val m2Router = DualAudioPlaybackRouter(m2Out, initialMode = AudioListeningMode.COMPARATIVE_STEREO, hasRxBSource = false)
        assertEquals(4, m2Router.rxASink.write(floatArrayOf(0.1f, 0.2f, 0.3f, 0.4f), 4))
        assertEquals(listOf(0.1f, 0.2f, 0.3f, 0.4f), m2Out.left)
        assertEquals(listOf(0f, 0f, 0f, 0f), m2Out.right)
    }

    // 5. Concurrent rapid mode-switching stress test (zero deadlocks, crashes, or channel swaps)
    @Test
    fun concurrentRapidModeSwitchingIsThreadSafeAndCrashFree() {
        val out = SpyStereoOutput(sampleRate = 32_000, captureSamples = false)
        val router = DualAudioPlaybackRouter(out, initialMode = AudioListeningMode.RX_A_ONLY)
        val stop = AtomicBoolean(false)
        val err = AtomicReference<Throwable?>(null)
        val started = CountDownLatch(2)

        val tA = Thread {
            started.countDown()
            val buf = FloatArray(128) { 0.25f } // RX-A always positive
            try {
                while (!stop.get()) {
                    router.rxASink.write(buf, buf.size)
                    Thread.yield()
                }
            } catch (t: Throwable) { err.compareAndSet(null, t) }
        }
        val tB = Thread {
            started.countDown()
            val buf = FloatArray(128) { -0.25f } // RX-B always negative
            try {
                while (!stop.get()) {
                    router.rxBSink.write(buf, buf.size)
                    Thread.yield()
                }
            } catch (t: Throwable) { err.compareAndSet(null, t) }
        }
        tA.start(); tB.start()
        assertTrue(started.await(2, TimeUnit.SECONDS))

        val modes = AudioListeningMode.entries
        for (i in 0 until 80) {
            router.setMode(modes[i % modes.size])
            Thread.sleep(2)
        }
        stop.set(true)
        tA.join(2_000); tB.join(2_000)
        router.close()

        assertNull("unexpected error during concurrent mode switching: ${err.get()}", err.get())
        assertTrue(out.closed)
        assertTrue("expected stereo frames emitted during stress test", out.totalFramesSeen > 0L)
        assertEquals("channel swap detected during concurrent mode switching", 0L, out.channelSwapsDetected)
    }

    // 6. End-to-end DualSweepSession: live mode switching leaves recorded audio_A and audio_B completely unchanged
    @Test
    fun liveModeSwitchingDuringDualSweepPreservesIndependentRecordedAudioAndDualAudioSchema() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "PHASE4D_LIVE_SWITCH"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val stereoOut = SpyStereoOutput(sampleRate = rate / 32)
        val router = DualAudioPlaybackRouter(
            output = stereoOut,
            initialMode = AudioListeningMode.RX_A_ONLY,
            hasRxBSource = true,
        )
        val cfg = DualConfig(
            base = M21Config(
                sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400),
                rate = rate,
                streamMs = 3_200,
                recordStartBytes = 0,
                recordBytes = 256_000,
                fftSize = 64,
                bufLen = 4096,
                stopTimeoutMs = 1_000,
            ),
            blockSamples = 640,
            maxStartLatenessMs = 150,
        )
        val session = DualSweepSession(
            cfg = cfg,
            rxA = FmToneRx(seed = 11, rate = rate, toneHz = 200.0, latencyMs = 2),
            rxB = FmToneRx(seed = 22, rate = rate, toneHz = 550.0, latencyMs = 20),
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

        // Switch through all 4 modes mid-acquisition
        val switcher = Thread {
            Thread.sleep(600); router.setMode(AudioListeningMode.RX_B_ONLY)
            Thread.sleep(600); router.setMode(AudioListeningMode.COMPARATIVE_STEREO)
            Thread.sleep(600); router.setMode(AudioListeningMode.SILENT)
            Thread.sleep(600); router.setMode(AudioListeningMode.RX_A_ONLY)
        }.apply { start() }

        val manifest = session.run()
        switcher.join(3_000)
        router.close()

        val sdir = File(tmp.root, name)
        assertEquals(manifest["incomplete_reasons"].toString(), M2Status.COMPLETE, manifest["status"])

        // Backward-compatible deltabox.dual_audio/1 preserved
        @Suppress("UNCHECKED_CAST")
        val da = manifest["dual_audio"] as Map<String, Any?>
        assertEquals(M4AudioRecorder.DUAL_AUDIO_SCHEMA, da["schema"])
        assertEquals(false, da["mixed"])
        assertEquals("RX-A", da["speaker_output_receiver"])

        // Additive deltabox.audio_monitoring/1 accurately records live mode transitions
        @Suppress("UNCHECKED_CAST")
        val mon = manifest["audio_monitoring"] as Map<String, Any?>
        assertEquals(DualAudioPlaybackRouter.SCHEMA, mon["schema"])
        assertEquals("RX_A_ONLY", mon["initial_mode"])
        assertEquals("RX_A_ONLY", mon["final_mode"])
        assertEquals(4, mon["mode_switches"])
        assertEquals(true, mon["recorded_audio_unaffected"])
        assertTrue((mon["playback_frames_written"] as Number).toLong() > 0L)
        assertTrue((mon["silent_samples_suppressed_rx_a"] as Number).toLong() > 0L)
        assertTrue((mon["silent_samples_suppressed_rx_b"] as Number).toLong() > 0L)

        // Recorded PCM files carry completely independent pure tones (200 Hz on RX-A, 550 Hz on RX-B)
        // and exact zeros on every muted retune span despite 4 live listening-mode switches
        val pcmA = readS16Le(File(sdir, M4AudioRecorder.AUDIO_FILE))
        val pcmB = readS16Le(File(sdir, M4AudioRecorder.AUDIO_B_FILE))
        val idxA = lines(sdir, M4AudioRecorder.AUDIO_INDEX_FILE)
        val idxB = lines(sdir, M4AudioRecorder.AUDIO_INDEX_B_FILE)
        assertEquals(pcmA.size.toLong(), (idxA.last()["sample_to"] as Number).toLong())
        assertEquals(pcmB.size.toLong(), (idxB.last()["sample_to"] as Number).toLong())

        fun assertMutedZeros(pcm: ShortArray, idx: List<Map<*, *>>) {
            val muted = idx.filter { it["valid"] == false }
            assertTrue(muted.isNotEmpty())
            for (row in muted) {
                val f = (row["sample_from"] as Number).toInt()
                val to = (row["sample_to"] as Number).toInt()
                for (i in f until to) assertEquals(0.toShort(), pcm[i])
            }
        }
        assertMutedZeros(pcmA, idxA)
        assertMutedZeros(pcmB, idxB)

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

    // 7. End-to-end Silent Recording session writes ZERO speaker frames while recording 100% of RX-A & RX-B
    @Test
    fun silentRecordingModeEmitsZeroSpeakerAudioWhileRecordingBothReceiversCompletely() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "PHASE4D_SILENT"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val stereoOut = SpyStereoOutput(sampleRate = rate / 32)
        val router = DualAudioPlaybackRouter(
            output = stereoOut,
            initialMode = AudioListeningMode.SILENT,
            hasRxBSource = true,
        )
        val cfg = DualConfig(
            base = M21Config(
                sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = 400),
                rate = rate,
                streamMs = 2_400,
                recordStartBytes = 0,
                recordBytes = 192_000,
                fftSize = 64,
                bufLen = 4096,
                stopTimeoutMs = 1_000,
            ),
            blockSamples = 640,
            maxStartLatenessMs = 150,
        )
        val session = DualSweepSession(
            cfg = cfg,
            rxA = FmToneRx(seed = 31, rate = rate, toneHz = 200.0),
            rxB = FmToneRx(seed = 41, rate = rate, toneHz = 550.0),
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
        val manifest = session.run()
        router.close()

        assertEquals(manifest["incomplete_reasons"].toString(), M2Status.COMPLETE, manifest["status"])
        assertEquals(0, stereoOut.left.size)
        assertEquals(0, stereoOut.right.size)
        assertTrue(stereoOut.silentState)

        // No bogus playback drop degradation in Silent Recording, and verify_android_dual_sweep audio criterion stays satisfied
        @Suppress("UNCHECKED_CAST")
        val audioMeta = manifest["audio"] as Map<String, Any?>
        assertEquals(audioMeta["samples_produced"], audioMeta["samples_written"])
        assertEquals(0L, audioMeta["samples_dropped_at_output"])

        @Suppress("UNCHECKED_CAST")
        val mon = manifest["audio_monitoring"] as Map<String, Any?>
        assertEquals("SILENT", mon["initial_mode"])
        assertEquals("SILENT", mon["final_mode"])
        assertEquals(0L, mon["playback_frames_written"])
        assertTrue((mon["silent_samples_suppressed_rx_a"] as Number).toLong() > 0L)
        assertTrue((mon["silent_samples_suppressed_rx_b"] as Number).toLong() > 0L)

        // Both audio files recorded completely
        val sdir = File(tmp.root, name)
        assertTrue(File(sdir, M4AudioRecorder.AUDIO_FILE).length() > 4_000)
        assertTrue(File(sdir, M4AudioRecorder.AUDIO_B_FILE).length() > 4_000)
    }

    // 8. Preference persistence & UI presentation mapper (headphone guidance, silent state, single-RX fallback)
    @Test
    fun audioRoutingStorePersistsModesAndUiMapperReflectsDeviceAndModeAccurately() {
        val backing = MemoryStore()
        val store = AudioRoutingStore(backing)
        assertEquals(AudioListeningMode.RX_A_ONLY, store.get()) // default preserves existing behavior

        for (mode in AudioListeningMode.entries) {
            store.set(mode)
            assertEquals(mode, AudioRoutingStore(backing).get())
        }
        backing.putString(AudioRoutingStore.KEY_MODE, "CORRUPTED_VALUE")
        assertEquals(AudioListeningMode.RX_A_ONLY, AudioRoutingStore(backing).get())

        val speaker = AudioOutputDeviceInfo.SPEAKER
        val headphones = AudioOutputDeviceInfo(AudioOutputDeviceKind.WIRED_HEADSET, "Wired headphones (stereo)", true)

        // Comparative Stereo on speaker -> shows headphone tip; on headphones -> no tip
        val stereoSpeaker = AudioMonitoringUiMapper.map(AudioListeningMode.COMPARATIVE_STEREO, speaker, 65)
        assertEquals("STEREO A/B", stereoSpeaker.badgeText)
        assertNotNull(stereoSpeaker.stereoTipLine)
        assertTrue(stereoSpeaker.stereoTipLine!!.contains("headphones"))
        assertTrue(stereoSpeaker.volumeEnabled)

        val stereoPhones = AudioMonitoringUiMapper.map(AudioListeningMode.COMPARATIVE_STEREO, headphones, 65)
        assertNull(stereoPhones.stereoTipLine)
        assertTrue(stereoPhones.outputDeviceLine.contains("Wired headphones"))

        // Silent Recording -> disables volume control and marks muted clearly
        val silentUi = AudioMonitoringUiMapper.map(AudioListeningMode.SILENT, headphones, 65)
        assertEquals("SILENT REC", silentUi.badgeText)
        assertFalse(silentUi.volumeEnabled)
        assertTrue(silentUi.volumeLabel.contains("Muted"))
        assertTrue(silentUi.compactLiveLine.contains("Silent Recording"))

        // Active Mode 2 (no RX-B FM) with RX-B Only selected -> honest notice
        val noRxB = AudioMonitoringUiMapper.map(
            AudioListeningMode.RX_B_ONLY,
            headphones,
            50,
            hasRxBSource = false,
            isSessionActive = true,
        )
        assertNotNull(noRxB.stereoTipLine)
        assertTrue(noRxB.channelMapLine.contains("unavailable"))
    }
}
