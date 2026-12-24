package org.deltabox.android.m3

import org.deltabox.android.m2.AudioSink
import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.FakeRx
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Receiver
import org.deltabox.android.m21.TestJson
import org.deltabox.android.m4.BaselineGateV4
import org.deltabox.android.m4.BaselineQualityVerdict
import org.deltabox.android.m4.Bes
import org.deltabox.android.m4.M4Analysis
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.M4Protocol
import org.deltabox.android.m4.Purpose
import org.deltabox.android.m4.VadEngines
import org.deltabox.android.record.CapacityReading
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Output
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.record.VfsStat
import org.deltabox.android.sb.SpiritBoxProtocol
import org.deltabox.android.stream.ReceiverDriver
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Phase 3 regression tests for continuous independent dual-receiver audio (RX-A + RX-B):
 *  - independent FM demodulation (distinct tones on RX-A vs RX-B, zero mixing, zero substitution)
 *  - speaker playback isolation (RX-A only on speaker; speaker drops separated from recording drops)
 *  - retune boundary muting (exact zeros during muted spans, independent RX-A / RX-B retune timing)
 *  - standalone SB-DS1 chunked long-dwell VAD + BES + VPR compatibility and non-regression
 *  - partial / manual early-stop sessions and storage write failures (fail closed to INCOMPLETE)
 *  - capacity estimation and no internal-storage fallback
 *  - dual-FM DspPreflight serialization and protocol hash preservation
 */
class DualAudioTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000 // audioRate = 64_000 / 32 = 2_000 Hz (Nyquist = 1_000 Hz)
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

    private fun cfg(ms: Long = 3_200, dwellMs: Int = 400): DualConfig = DualConfig(
        base = M21Config(
            sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_300_000, dwellMs = dwellMs),
            rate = rate,
            streamMs = ms,
            recordStartBytes = 0,
            recordBytes = 256_000,
            fftSize = 64,
            bufLen = 4096,
            stopTimeoutMs = 1_000,
        ),
        blockSamples = 640,
        maxStartLatenessMs = 150,
    )

    /**
     * Software receiver whose I/Q stream carries an FM-modulated single tone at [toneHz] with frequency deviation
     * [devHz]. Used to prove RX-A and RX-B demodulate completely independent audio streams with zero mixing.
     */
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

    /** Speaker AudioSink that captures written samples and optionally drops a fraction to simulate AudioTrack loss. */
    private class SpySpeakerSink(
        private val acceptFraction: Double = 1.0,
        override val sampleRate: Int = 2_000,
    ) : AudioSink {
        val captured = ArrayList<Short>()
        override fun write(samples: FloatArray, count: Int): Int {
            val take = (count * acceptFraction).toInt().coerceIn(0, count)
            for (i in 0 until take) {
                captured += Math.round(samples[i].coerceIn(-1f, 1f) * 32767f).toShort()
            }
            return take
        }
        override fun underruns(): Int = if (acceptFraction < 1.0) 7 else 0
        override fun routingChanges(): Int = 0
        override fun close() {}
    }

    private fun readS16Le(file: File): ShortArray {
        val raw = file.readBytes()
        assertEquals("even byte count for ${file.name}", 0, raw.size % 2)
        val bb = ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN)
        return ShortArray(raw.size / 2) { bb.short }
    }

    private fun lines(dir: File, name: String): List<Map<*, *>> =
        File(dir, name).readLines().filter { it.isNotBlank() }.map { TestJson.parse(it) as Map<*, *> }

    @Test
    fun expiredAudioOnEitherReceiverIsSealedMutedAndIncomplete() {
        for (role in listOf("RX-A", "RX-B")) {
            val name = "EXPIRED_$role"
            val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession(name)
            val session = DualSweepSession(
                cfg = cfg(), rxA = FmToneRx(1, rate, 200.0), rxB = FmToneRx(2, rate, 550.0),
                dir = dir, meta = mapOf("run_id" to name, "simulated" to true),
                preflight = Preflight.run(dir, 4096), audio = CountingSink(rate / 32),
                dspPreflight = passDual, engines = DspEngines.KOTLIN, protocol = M4Protocol,
                analysis = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN),
                recordDualAudio = true,
            )
            // Preload a full ring so the first 4096 accepted bytes have already aged out.
            val state = session.states.getValue(role)
            repeat(state.maxHistory + 1) { i ->
                val pos = if (i == 0) 0L else 4096L
                state.add(SlotRecord(i.toLong(), 0, 88100000, 88100000, 0, 88100000,
                    0, 0, 0, pos, pos, pos, pos, pos, SlotStatus.OK))
            }
            val manifest = session.run()
            assertEquals(M2Status.INCOMPLETE, manifest["status"])
            assertTrue(manifest["incomplete_reasons"].toString().contains("$role audio attribution lost"))
            val losses = manifest["loss_accounting"] as Map<*, *>
            val counts = losses["audio_history_expiration"] as Map<*, *>
            val other = if (role == "RX-A") "RX-B" else "RX-A"
            assertEquals(0L, (counts[other] as Map<*, *>)["segments"])
            val folder = File(tmp.root, name)
            val suffix = if (role == "RX-A") "" else "_B"
            val rows = lines(folder, "audio_index$suffix.jsonl").filter { it["interval_kind"] == "muted_history_expired" }
            assertTrue(rows.isNotEmpty())
            assertTrue(rows.all { it["valid"] == false && it["frequency_hz"] == null && (it["slot"] as Number).toLong() == -1L })
            val samples = rows.sumOf { (it["sample_to"] as Number).toLong() - (it["sample_from"] as Number).toLong() }
            assertEquals(64L, samples)
            assertEquals(mapOf("segments" to rows.size.toLong(), "samples" to samples, "duration_ns" to 32000000L), counts[role])
            assertTrue(readS16Le(File(folder, "audio_${role.last()}.s16le")).take(samples.toInt()).all { it == 0.toShort() })
        }
    }

    /** Single-bin DFT magnitude at [targetHz] normalized by sample count. */
    private fun toneMagnitude(samples: ShortArray, sampleRate: Int, targetHz: Double): Double {
        if (samples.isEmpty()) return 0.0
        var re = 0.0
        var im = 0.0
        val w = 2.0 * PI * targetHz / sampleRate
        for (i in samples.indices) {
            val v = samples[i] / 32767.0
            re += v * cos(w * i)
            im -= v * sin(w * i)
        }
        return sqrt(re * re + im * im) / samples.size
    }

    @Test
    fun `independent dual audio records distinct tones, mutes retunes to exact zeros, and sends only RX-A to speaker`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "DUAL_TONES"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val rxA = FmToneRx(seed = 1, rate = rate, toneHz = 200.0, latencyMs = 2)
        val rxB = FmToneRx(seed = 2, rate = rate, toneHz = 550.0, latencyMs = 28) // distinct tone + distinct retune latency
        val speaker = SpySpeakerSink(acceptFraction = 1.0)

        val session = DualSweepSession(
            cfg = cfg(ms = 3_200, dwellMs = 400),
            rxA = rxA,
            rxB = rxB,
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = speaker,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = M4Protocol,
            analysis = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN, besRulesVersion = Bes.RULES_V2_VERSION),
            recordDualAudio = true,
        )
        val manifest = session.run()
        val sdir = File(tmp.root, name)
        System.getProperty("dbx.fixtureOut")?.let { out -> sdir.copyRecursively(File(out, name), true) }
        assertEquals(manifest["incomplete_reasons"].toString(), M2Status.COMPLETE, manifest["status"])

        // Manifest dual_audio metadata
        @Suppress("UNCHECKED_CAST")
        val da = manifest["dual_audio"] as Map<String, Any?>
        assertEquals(M4AudioRecorder.DUAL_AUDIO_SCHEMA, da["schema"])
        assertEquals(false, da["mixed"])
        assertEquals("RX-A", da["speaker_output_receiver"])
        assertTrue(da["independent_clocks_note"].toString().contains("NOT sample-synchronised"))

        // Both audio streams + index + VAD files sealed in seal.json
        val sealText = File(sdir, "seal.json").readText()
        for (f in listOf(
            M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.AUDIO_INDEX_FILE, M4AudioRecorder.VAD_FILE,
            M4AudioRecorder.AUDIO_B_FILE, M4AudioRecorder.AUDIO_INDEX_B_FILE, M4AudioRecorder.VAD_B_FILE,
        )) {
            assertTrue("$f missing on disk", File(sdir, f).isFile)
            assertTrue("$f missing from seal.json", sealText.contains("\"$f\""))
        }

        val pcmA = readS16Le(File(sdir, M4AudioRecorder.AUDIO_FILE))
        val pcmB = readS16Le(File(sdir, M4AudioRecorder.AUDIO_B_FILE))
        val idxA = lines(sdir, M4AudioRecorder.AUDIO_INDEX_FILE)
        val idxB = lines(sdir, M4AudioRecorder.AUDIO_INDEX_B_FILE)

        // Exact sample/byte consistency & contiguous indices for both RX-A and RX-B
        assertEquals(pcmA.size.toLong(), (idxA.last()["sample_to"] as Number).toLong())
        assertEquals(pcmB.size.toLong(), (idxB.last()["sample_to"] as Number).toLong())
        assertTrue(idxA.zipWithNext().all { (x, y) -> x["sample_to"] == y["sample_from"] })
        assertTrue(idxB.zipWithNext().all { (x, y) -> x["sample_to"] == y["sample_from"] })
        assertTrue(idxA.all { it["receiver"] == "RX-A" && (it["frequency_hz"] != null) == it["valid"] })
        assertTrue(idxB.all { it["receiver"] == "RX-B" && (it["frequency_hz"] != null) == it["valid"] })

        // Retune / exclusion spans MUST be exact zeros on both receivers
        fun assertMutedExactZeros(pcm: ShortArray, idx: List<Map<*, *>>, label: String) {
            val mutedSpans = idx.filter { it["valid"] == false }
            assertTrue("$label should have muted spans", mutedSpans.isNotEmpty())
            for (row in mutedSpans) {
                val from = (row["sample_from"] as Number).toInt()
                val to = (row["sample_to"] as Number).toInt()
                assertEquals("muted_retune_or_exclusion", row["interval_kind"])
                for (i in from until to) {
                    assertEquals("$label muted sample $i must be 0", 0.toShort(), pcm[i])
                }
            }
        }
        assertMutedExactZeros(pcmA, idxA, "RX-A")
        assertMutedExactZeros(pcmB, idxB, "RX-B")

        // Extract valid PCM from a middle slot of each receiver and prove zero mixing / zero substitution
        fun validSamplesForSlot(pcm: ShortArray, idx: List<Map<*, *>>, slot: Long): ShortArray {
            val out = ArrayList<Short>()
            for (row in idx) {
                if (row["valid"] == true && (row["slot"] as Number).toLong() == slot) {
                    val f = (row["sample_from"] as Number).toInt()
                    val tIdx = (row["sample_to"] as Number).toInt()
                    for (i in f until tIdx) out += pcm[i]
                }
            }
            // Trim initial FM warmup zeros
            val firstNonZero = out.indexOfFirst { it != 0.toShort() }.coerceAtLeast(0)
            return out.subList(firstNonZero, out.size).toShortArray()
        }
        val audioRate = rate / 32 // 2000 Hz
        val slotA = (idxA.first { it["valid"] == true && (it["slot"] as Number).toLong() >= 1L }["slot"] as Number).toLong()
        val slotB = (idxB.first { it["valid"] == true && (it["slot"] as Number).toLong() >= 1L }["slot"] as Number).toLong()
        val validA = validSamplesForSlot(pcmA, idxA, slotA)
        val validB = validSamplesForSlot(pcmB, idxB, slotB)
        assertTrue("RX-A valid audio too short (${validA.size})", validA.size >= 200)
        assertTrue("RX-B valid audio too short (${validB.size})", validB.size >= 200)

        val aAt200 = toneMagnitude(validA, audioRate, 200.0)
        val aAt550 = toneMagnitude(validA, audioRate, 550.0)
        val bAt200 = toneMagnitude(validB, audioRate, 200.0)
        val bAt550 = toneMagnitude(validB, audioRate, 550.0)
        assertTrue("RX-A should carry 200 Hz tone, not 550 Hz (200=$aAt200, 550=$aAt550)", aAt200 > 5.0 * aAt550 && aAt200 > 0.01)
        assertTrue("RX-B should carry 550 Hz tone, not 200 Hz (200=$bAt200, 550=$bAt550)", bAt550 > 5.0 * bAt200 && bAt550 > 0.01)

        // Speaker receives RX-A samples ONLY (identical length and content to audio_A.s16le)
        assertEquals(pcmA.size, speaker.captured.size)
        for (i in pcmA.indices) {
            assertEquals("speaker sample $i must match RX-A", pcmA[i], speaker.captured[i])
        }
    }

    @Test
    fun `standalone SB-DS1 records independent dual audio with chunked long-dwell VAD`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "SB_DUAL"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val session = DualSweepSession(
            cfg = cfg(ms = 2_600, dwellMs = 600),
            rxA = FmToneRx(10, rate, 200.0),
            rxB = FmToneRx(20, rate, 550.0),
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = CountingSink(rate / 32),
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = SpiritBoxProtocol,
            analysis = null,
            recordStandaloneAudio = true,
            vadEngine = VadEngines.KOTLIN,
            chunkLongVadSlots = true,
            recordDualAudio = true,
        )
        val manifest = session.run()
        val sdir = File(tmp.root, name)
        assertEquals(manifest["incomplete_reasons"].toString(), M2Status.COMPLETE, manifest["status"])
        assertNotNull(manifest["dual_audio"])
        val vadA = lines(sdir, M4AudioRecorder.VAD_FILE)
        val vadB = lines(sdir, M4AudioRecorder.VAD_B_FILE)
        assertTrue("RX-A chunked VAD should emit window_index metadata", vadA.isNotEmpty() && vadA.all { it["window_index"] != null && it["receiver"] == "RX-A" })
        assertTrue("RX-B chunked VAD should emit window_index metadata", vadB.isNotEmpty() && vadB.all { it["window_index"] != null && it["receiver"] == "RX-B" })

        // Verify multi-window chunking directly on RX-B M4AudioRecorder when valid samples exceed maxVadSamples
        val chunkDir = t.createSession("SB_DUAL_CHUNKS")
        val recB = M4AudioRecorder(
            dir = chunkDir,
            rate = rate / 32,
            vad = VadEngines.KOTLIN,
            chunkLongSlots = true,
            maxVadSamples = 256,
            role = "RX-B",
            audioFileName = M4AudioRecorder.AUDIO_B_FILE,
            indexFileName = M4AudioRecorder.AUDIO_INDEX_B_FILE,
            vadFileName = M4AudioRecorder.VAD_B_FILE,
            planFreqHz = { 88_100_000 },
            includeReceiverMetadata = true,
        )
        val samples = FloatArray(700) { i -> (0.25 * sin(2.0 * PI * 200.0 * i / (rate / 32))).toFloat() }
        recB.onSegment(1L, true, 0L, 700L * 64L, samples, samples.size)
        assertTrue(recB.finish())
        recB.audio.close(); recB.index.close(); recB.vadSink.close()
        val chunkedVadB = lines(File(tmp.root, "SB_DUAL_CHUNKS"), M4AudioRecorder.VAD_B_FILE)
        assertEquals(3, chunkedVadB.size) // 256 + 256 + 188
        assertEquals(listOf(0, 1, 2), chunkedVadB.map { (it["window_index"] as Number).toInt() })
        assertTrue(chunkedVadB.all { it["receiver"] == "RX-B" && (it["frequency_hz"] as Number).toInt() == 88_100_000 })
    }

    @Test
    fun `adding RX-B audio preserves BES and VPR RF outcomes, baseline fingerprint, and protocol hashes`() {
        assertEquals("7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790", M3Protocol.sha256)
        assertEquals("b386b888fef88f0afe16835fb9931d9ebc8dda606a58d62e67d8d0df708bae8f", M4Protocol.sha256)

        fun runBes(name: String, dualAudio: Boolean): Pair<Map<String, Any?>, Pair<Map<String, Any?>, String>> {
            val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
            val dir = t.createSession(name)
            val pf = Preflight.run(dir, 4096)
            val an = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN, besRulesVersion = Bes.RULES_V2_VERSION)
            val s = DualSweepSession(
                cfg = cfg(ms = 6_400, dwellMs = 400),
                rxA = FakeRxD(1, rate),
                rxB = FakeRxD(2, rate),
                dir = dir,
                meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
                preflight = pf,
                audio = CountingSink(rate / 32),
                dspPreflight = passDual,
                engines = DspEngines.KOTLIN,
                protocol = M4Protocol,
                analysis = an,
                recordDualAudio = dualAudio,
            )
            val m = s.run()
            assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
            return m to an.produced!!
        }

        val (mSingle, prodSingle) = runBes("BES_SINGLE", dualAudio = false)
        val (mDual, prodDual) = runBes("BES_DUAL", dualAudio = true)
        val (bmSingle, _) = prodSingle
        val (bmDual, bshaDual) = prodDual

        // Baseline fingerprint and per-frequency classifications unchanged
        assertEquals(bmSingle["fingerprint"], bmDual["fingerprint"])
        assertEquals(bmSingle["class_counts"], bmDual["class_counts"])
        assertTrue(mSingle["dual_audio"] == null)
        assertNotNull(mDual["dual_audio"])
        assertFalse(File(File(tmp.root, "BES_SINGLE"), M4AudioRecorder.AUDIO_B_FILE).exists())
        assertTrue(File(File(tmp.root, "BES_DUAL"), M4AudioRecorder.AUDIO_B_FILE).isFile)

        // VPR investigation with dual audio against the dual-audio baseline flags only injected differential channel
        val inj = 88_300_000
        val other = 88_100_000
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val invDir = t.createSession("VPR_DUAL")
        val pfInv = Preflight.run(invDir, 4096)
        val invSession = DualSweepSession(
            cfg = cfg(ms = 3_600, dwellMs = 400),
            rxA = FakeRxD(1, rate),
            rxB = FakeRxD(2, rate, injectHz = inj, injectAmp = 0.5),
            dir = invDir,
            meta = mapOf("run_id" to "VPR_DUAL", "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pfInv,
            audio = CountingSink(rate / 32),
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = M4Protocol,
            analysis = M4Analysis(Purpose.INVESTIGATION, "bench", bmDual, bshaDual, VadEngines.KOTLIN),
            recordDualAudio = true,
        )
        val invMan = invSession.run()
        val invFileDir = File(tmp.root, "VPR_DUAL")
        assertEquals(invMan["incomplete_reasons"].toString(), M2Status.COMPLETE, invMan["status"])
        val vprRows = lines(invFileDir, M4AudioRecorder.VPR_FILE).filter { it["outcome"] != "INCONCLUSIVE" }
        assertTrue(vprRows.filter { (it["hz"] as Number).toInt() == inj }.let { it.isNotEmpty() && it.all { r -> r["outcome"] == "POSITIVE" && r["differential"] == true } })
        assertTrue(vprRows.filter { (it["hz"] as Number).toInt() == other }.let { it.isNotEmpty() && it.all { r -> r["outcome"] == "NEGATIVE" } })
        assertTrue(File(invFileDir, M4AudioRecorder.AUDIO_B_FILE).isFile)
        assertTrue(File(invFileDir, "seal.json").readText().contains("\"${M4AudioRecorder.AUDIO_B_FILE}\""))
    }

    @Test
    fun `manual early stop seals both RX-A and RX-B audio cleanly as INCOMPLETE`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "DUAL_PARTIAL"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val session = DualSweepSession(
            cfg = cfg(ms = 8_000, dwellMs = 400),
            rxA = FmToneRx(3, rate, 200.0),
            rxB = FmToneRx(4, rate, 550.0),
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = CountingSink(rate / 32),
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = M4Protocol,
            analysis = M4Analysis(Purpose.INVESTIGATION, "bench", vad = VadEngines.KOTLIN),
            recordDualAudio = true,
        )
        val stopper = Thread { Thread.sleep(1_300); session.requestStop("operator manual stop") }.apply { start() }
        val manifest = session.run()
        stopper.join()
        val sdir = File(tmp.root, name)
        assertEquals(M2Status.INCOMPLETE, manifest["status"])
        val seal = File(sdir, "seal.json").readText()
        for (f in listOf(
            M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.AUDIO_INDEX_FILE, M4AudioRecorder.VAD_FILE,
            M4AudioRecorder.AUDIO_B_FILE, M4AudioRecorder.AUDIO_INDEX_B_FILE, M4AudioRecorder.VAD_B_FILE,
        )) {
            assertTrue("$f missing from partial seal", seal.contains("\"$f\""))
        }
        val idxA = lines(sdir, M4AudioRecorder.AUDIO_INDEX_FILE)
        val idxB = lines(sdir, M4AudioRecorder.AUDIO_INDEX_B_FILE)
        assertEquals(File(sdir, M4AudioRecorder.AUDIO_FILE).length(), 2L * (idxA.last()["sample_to"] as Number).toLong())
        assertEquals(File(sdir, M4AudioRecorder.AUDIO_B_FILE).length(), 2L * (idxB.last()["sample_to"] as Number).toLong())
    }

    @Test
    fun `storage failure while writing audio_B fails closed to INCOMPLETE without corrupting RX-A`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "DUAL_IO_FAIL"
        val realDir = t.createSession(name)
        val pf = Preflight.run(realDir, 4096)
        val failingDir = object : SessionDir by realDir {
            override fun create(file: String): Output {
                val out = realDir.create(file)
                if (file != M4AudioRecorder.AUDIO_B_FILE) return out
                val wrapped = object : OutputStream() {
                    private var written = 0
                    override fun write(b: Int) { write(byteArrayOf(b.toByte()), 0, 1) }
                    override fun write(b: ByteArray, off: Int, len: Int) {
                        if (written > 256) throw IOException("simulated USB write error on audio_B")
                        out.stream.write(b, off, len)
                        written += len
                    }
                    override fun flush() = out.stream.flush()
                    override fun close() = out.stream.close()
                }
                return Output(wrapped) { out.sync() }
            }
        }
        val session = DualSweepSession(
            cfg = cfg(ms = 2_400, dwellMs = 400),
            rxA = FakeRxD(1, rate),
            rxB = FakeRxD(2, rate),
            dir = failingDir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = CountingSink(rate / 32),
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = M4Protocol,
            analysis = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN),
            recordDualAudio = true,
        )
        val manifest = session.run()
        assertEquals(M2Status.INCOMPLETE, manifest["status"])
        val reasons = (manifest["incomplete_reasons"] as List<*>).joinToString("; ")
        assertTrue("expected RX-B error in incomplete_reasons: $reasons", reasons.contains("RX-B") || reasons.contains("audio_B"))
        // RX-A audio remained intact
        val sdir = File(tmp.root, name)
        val idxA = lines(sdir, M4AudioRecorder.AUDIO_INDEX_FILE)
        assertEquals(File(sdir, M4AudioRecorder.AUDIO_FILE).length(), 2L * (idxA.last()["sample_to"] as Number).toLong())
    }

    @Test
    fun `speaker playback loss does not affect recorded RX-A or RX-B audio and is tracked separately`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val name = "DUAL_SPEAKER_DROP"
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val droppingSpeaker = SpySpeakerSink(acceptFraction = 0.25)
        val session = DualSweepSession(
            cfg = cfg(ms = 2_400, dwellMs = 400),
            rxA = FakeRxD(1, rate),
            rxB = FakeRxD(2, rate),
            dir = dir,
            meta = mapOf("run_id" to name, "simulated" to true, "host" to mapOf("app_version" to "test")),
            preflight = pf,
            audio = droppingSpeaker,
            dspPreflight = passDual,
            engines = DspEngines.KOTLIN,
            protocol = M4Protocol,
            analysis = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN),
            recordDualAudio = true,
        )
        val manifest = session.run()
        assertEquals(M2Status.COMPLETE, manifest["status"])
        @Suppress("UNCHECKED_CAST")
        val da = manifest["dual_audio"] as Map<String, Any?>
        @Suppress("UNCHECKED_CAST")
        val rxAMeta = (da["receivers"] as Map<String, Any?>)["RX-A"] as Map<String, Any?>
        @Suppress("UNCHECKED_CAST")
        val rxBMeta = (da["receivers"] as Map<String, Any?>)["RX-B"] as Map<String, Any?>
        // Recorded samples equal 100% of produced samples on BOTH receivers despite 75% speaker drop
        assertEquals(rxAMeta["samples_produced"], rxAMeta["samples_recorded"])
        assertEquals(rxBMeta["samples_produced"], rxBMeta["samples_recorded"])
        assertEquals(0L, rxAMeta["input_chunks_dropped"])
        assertEquals(0L, rxBMeta["input_chunks_dropped"])
        assertTrue((rxAMeta["speaker_samples_dropped"] as Number).toLong() > 0L)
        assertEquals(0L, (rxBMeta["speaker_samples_dropped"] as Number).toLong())
        assertEquals(false, rxBMeta["speaker_playback_enabled"])
        @Suppress("UNCHECKED_CAST")
        val lossProc = (manifest["loss_accounting"] as Map<String, Any?>)["processing"] as Map<String, Any?>
        assertTrue((lossProc["speaker_playback_samples_dropped"] as Number).toLong() > 0L)
        @Suppress("UNCHECKED_CAST")
        val fmDropsByRx = lossProc["fm_input_chunks_dropped_by_receiver"] as Map<String, Any?>
        assertEquals(0L, fmDropsByRx["RX-A"])
        assertEquals(0L, fmDropsByRx["RX-B"])
    }

    @Test
    fun `capacity estimation scales for dual audio and StoragePolicy refuses insufficient space or internal storage`() {
        val besCfg = DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS)) // 180 s, 1.024 MS/s
        val iqOnly = besCfg.plannedRecordingBytes(recordAudioA = false, recordAudioB = false)
        val singleAudio = besCfg.plannedRecordingBytes(recordAudioA = true, recordAudioB = false)
        val dualAudio = besCfg.plannedRecordingBytes(recordAudioA = true, recordAudioB = true)
        val perRx = besCfg.estimatedAudioBytesPerReceiver()
        assertEquals(80_000L * 180L, perRx) // 64 kB/s PCM + 16 kB/s index/VAD headroom
        assertEquals(iqOnly + perRx, singleAudio)
        assertEquals(iqOnly + 2 * perRx, dualAudio)

        val reqSingle = StoragePolicy.requiredBytes(singleAudio)
        val reqDual = StoragePolicy.requiredBytes(dualAudio)
        assertTrue(reqDual > reqSingle)

        val removableTarget = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "usb")
        val internalTarget = FileStorageTarget(tmp.root, StorageKind.INTERNAL, "internal")

        // Exactly enough for single audio but NOT enough for dual audio -> refused on REMOVABLE
        val tight = CapacityReading(VfsStat(availableBytes = reqSingle, totalBytes = 64L shl 30), "test")
        assertTrue(StoragePolicy.check(removableTarget, singleAudio, allowInternal = false, reading = tight).ok)
        assertFalse(StoragePolicy.check(removableTarget, dualAudio, allowInternal = false, reading = tight).ok)

        // Plenty of space on INTERNAL -> still refused (no internal-storage fallback)
        val plenty = CapacityReading(VfsStat(availableBytes = 100L shl 30, totalBytes = 256L shl 30), "test")
        assertFalse(StoragePolicy.check(internalTarget, dualAudio, allowInternal = false, reading = plenty).ok)
        assertTrue(StoragePolicy.check(removableTarget, dualAudio, allowInternal = false, reading = plenty).ok)
    }

    @Test
    fun `DspPreflight toMap emits dual-FM diagnostics only when fmDemods exceeds 1`() {
        val single = DspPreflight("native", 15.0, 20.0, 66.0, 50.0, true, 1.0, 3.0, 0)
        val singleMap = single.toMap()
        assertFalse(singleMap.containsKey("fm_demods"))
        assertEquals(20.0, singleMap["fm_x_realtime"])

        val dualMap = passDual.toMap()
        assertEquals(2, dualMap["monitors"])
        assertEquals(2, dualMap["fm_demods"])
        assertEquals(listOf(13.5, 12.0), dualMap["fm_x_realtime_per_engine"])
        assertEquals(12.0, dualMap["fm_x_realtime"])
    }
}
