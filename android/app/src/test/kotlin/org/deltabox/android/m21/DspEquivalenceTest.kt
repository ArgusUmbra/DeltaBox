package org.deltabox.android.m21

import org.deltabox.android.m2.FmDemod
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.PowerMonitor
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.sin

/**
 * M2.1 native DSP against the unchanged Kotlin references (m2.PowerMonitor, m2.FmDemod) on one deterministic operation
 * sequence at the production geometry (1.024 MS/s, 102 400-sample windows, 1024-point FFT): FM-modulated carrier plus
 * noise with some clipped samples, uneven chunk sizes, one input gap, muted spans and a reset.
 *
 * Predeclared tolerances (docs/M21_DSP_EQUIVALENCE.md): window index, positions, completeness, peak bin and clipped
 * fraction exact; dB quantities within 1e-9 dB; audio sample counts exact and samples within 1e-6.
 *
 * The native side runs here through the real JNI bridge when a desktop build is given (dbx.hostDspLib, from
 * native-test/build_host_dsp_jni.sh); the same reference outputs are exported (dbx.dspFixtureOut) for
 * native-test/dsp_check, which repeats the comparison on the host and on the phone.
 */
class DspEquivalenceTest {
    private val rate = 1_024_000
    private val window = 102_400
    private val fft = 1024

    /** deterministic u8 I/Q: FM carrier (1 kHz tone, 60 kHz deviation, +35 kHz offset), noise, occasional clipping */
    private fun signal(bytes: Int): ByteArray {
        val out = ByteArray(bytes); var ph = 0.0; var lcg = 987_654_321L
        for (i in 0 until bytes / 2) {
            val f = 35_000.0 + 60_000.0 * sin(2 * PI * 1000.0 * i / rate)
            ph += 2 * PI * f / rate
            lcg = (lcg * 6364136223846793005L + 1442695040888963407L)
            val noise = ((lcg ushr 56).toInt() - 127.5) / 127.5 * 0.08
            val amp = if (i % 7919 < 40) 1.2 else 0.55                                   // short bursts that clip
            out[2 * i] = (127.5 + 127.5 * (amp * cos(ph) + noise)).toInt().coerceIn(0, 255).toByte()
            out[2 * i + 1] = (127.5 + 127.5 * (amp * sin(ph) - noise)).toInt().coerceIn(0, 255).toByte()
        }
        return out
    }

    private sealed class Op {
        data class Mon(val off: Int, val len: Int, val pos: Long) : Op()
        data class FmP(val off: Int, val len: Int) : Op()
        data class FmS(val bytes: Long) : Op()
        object FmR : Op()
    }

    private val iq = signal(2_600_000)                                                  // about 12.7 RX-B windows
    private val ops: List<Op> = buildList {
        val sizes = intArrayOf(32_768, 16_384, 49_152, 8_192, 65_536, 32_768, 24_576)
        var off = 0; var pos = 0L; var k = 0
        while (off + 65_536 <= iq.size) {                                                // RX-B stream with one gap
            val n = sizes[k % sizes.size]
            add(Op.Mon(off, n, pos)); off += n; pos += n
            if (k == 9) pos += 32_768                                                    // a dropped chunk
            k++
        }
        off = 0; k = 0
        while (off + 65_536 <= iq.size) {                                                // RX-A demodulation with mutes
            val n = sizes[(k + 3) % sizes.size]
            when (k % 6) {
                2 -> add(Op.FmS(n.toLong()))
                4 -> { add(Op.FmP(off, n / 2)); add(Op.FmS((n / 2).toLong())) }
                else -> add(Op.FmP(off, n))
            }
            if (k == 11) add(Op.FmR)
            off += n; k++
        }
    }

    private data class Run(val obs: List<Observation>, val counts: List<Int>, val audio: FloatArray, val monCounters: Pair<Long, Long>,
                           val fmCounters: Pair<Long, Long>)

    private fun run(mon: MonitorEngine, fm: FmEngine): Run {
        val obs = ArrayList<Observation>(); val counts = ArrayList<Int>(); val audio = ArrayList<Float>()
        val out = FloatArray(1 shl 16)
        for (op in ops) when (op) {
            is Op.Mon -> mon.feed(iq, op.off, op.len, op.pos, { it }) { obs += it }
            is Op.FmP -> fm.process(iq, op.off, op.len, out, 0).also { n -> counts += n; for (i in 0 until n) audio += out[i] }
            is Op.FmS -> fm.silence(op.bytes, out, 0, out.size).also { n -> counts += n; for (i in 0 until n) audio += out[i] }
            Op.FmR -> fm.reset()
        }
        return Run(obs, counts, audio.toFloatArray(), mon.observations to mon.incompleteWindows, fm.outputs to fm.mutedOutputs)
    }

    private fun reference() = run(KotlinMonitorEngine(rate, window, fft), KotlinFmEngine(rate, 75.0))

    @Test fun `the Kotlin engine adapters are exactly the M2 references`() {
        val r = reference()
        val m = PowerMonitor(rate, window, fft); val obs = ArrayList<Observation>()
        for (op in ops) if (op is Op.Mon) m.feed(iq, op.off, op.len, op.pos, { it }) { obs += it }
        assertEquals(obs, r.obs)
        val d = FmDemod(inRate = rate); val out = FloatArray(1 shl 16); val audio = ArrayList<Float>()
        for (op in ops) when (op) {
            is Op.FmP -> { val n = d.process(iq, op.off, op.len, out, 0); for (i in 0 until n) audio += out[i] }
            is Op.FmS -> { val n = d.silence(op.bytes, out, 0, out.size); for (i in 0 until n) audio += out[i] }
            Op.FmR -> d.reset()
            else -> Unit
        }
        assertTrue(audio.toFloatArray().contentEquals(r.audio))
        // the fixture exercises what it should: complete and incomplete windows, clipping, muted and demodulated audio
        assertTrue(r.obs.count { it.complete } >= 4 && r.obs.count { !it.complete } == 1)
        assertTrue(r.obs.any { it.clippedFraction > 0 })
        assertTrue(r.fmCounters.second > 0 && r.fmCounters.first > r.fmCounters.second)
    }

    @Test fun `export the reference fixture for the native checks`() {
        val dirName = System.getProperty("dbx.dspFixtureOut") ?: return
        val dir = File(dirName).apply { mkdirs() }
        val r = reference()
        File(dir, "iq.u8").writeBytes(iq)
        File(dir, "mon_ref.txt").writeText(r.obs.joinToString("") { o ->
            listOf(o.index.toDouble(), o.fromAccepted.toDouble(), o.toAccepted.toDouble(), o.powerDbfs, o.noiseFloorDbfsPerBin,
                o.peakDbfsPerBin, o.peakOffsetHz, o.peakOverFloorDb, o.clippedFraction, if (o.complete) 1.0 else 0.0)
                .joinToString(" ") + "\n" })
        val bb = ByteBuffer.allocate(4 * r.audio.size).order(ByteOrder.LITTLE_ENDIAN)
        r.audio.forEach { bb.putFloat(it) }
        File(dir, "fm_ref.f32").writeBytes(bb.array())
        var c = 0
        File(dir, "ops.txt").writeText(buildString {
            append("CFG $rate $window $fft\n")
            for (op in ops) when (op) {
                is Op.Mon -> append("MON ${op.off} ${op.len} ${op.pos}\n")
                is Op.FmP -> append("FMP ${op.off} ${op.len} ${r.counts[c++]}\n")
                is Op.FmS -> append("FMS ${op.bytes} ${r.counts[c++]}\n")
                Op.FmR -> append("FMR\n")
            }
            append("END ${r.monCounters.first} ${r.monCounters.second} ${r.fmCounters.first} ${r.fmCounters.second}\n")
        })
    }

    @Test fun `native engines through JNI agree with the Kotlin references within the predeclared tolerances`() {
        val lib = System.getProperty("dbx.hostDspLib")
        assumeTrue("no desktop build of the native DSP (dbx.hostDspLib)", lib != null)
        NativeDsp.loadFrom(lib!!)
        val ref = reference()
        val mon = NativeMonitorEngine(rate, window, fft); val fm = NativeFmEngine(rate, 75.0)
        val nat = try { run(mon, fm) } finally { mon.close(); fm.close() }
        assertEquals(ref.obs.size, nat.obs.size)
        var maxDb = 0.0
        for ((a, b) in ref.obs.zip(nat.obs)) {
            assertEquals(a.index, b.index); assertEquals(a.fromAccepted, b.fromAccepted); assertEquals(a.toAccepted, b.toAccepted)
            assertEquals(a.complete, b.complete); assertEquals(a.peakOffsetHz, b.peakOffsetHz, 0.0)
            assertEquals(a.clippedFraction, b.clippedFraction, 0.0); assertEquals(a.tEndNs, b.tEndNs); assertEquals(a.tBasis, b.tBasis)
            for ((x, y) in listOf(a.powerDbfs to b.powerDbfs, a.noiseFloorDbfsPerBin to b.noiseFloorDbfsPerBin,
                                  a.peakDbfsPerBin to b.peakDbfsPerBin, a.peakOverFloorDb to b.peakOverFloorDb)) {
                if (x.isNaN() || y.isNaN()) { assertTrue(x.isNaN() && y.isNaN()); continue }
                maxDb = maxOf(maxDb, abs(x - y)); assertEquals(x, y, 1e-9)
            }
        }
        assertEquals(ref.counts, nat.counts)
        assertEquals(ref.monCounters, nat.monCounters); assertEquals(ref.fmCounters, nat.fmCounters)
        var maxAudio = 0.0
        for (i in ref.audio.indices) { val d = abs(ref.audio[i].toDouble() - nat.audio[i]); maxAudio = maxOf(maxAudio, d); assertTrue("sample $i: $d", d <= 1e-6) }
        println("DSP equivalence (JNI, host): ${ref.obs.size} windows, ${ref.audio.size} audio samples; max |d| ${"%.3g".format(maxDb)} dB, " +
                "audio ${"%.3g".format(maxAudio)}")
    }

    @Test fun `the native engines refuse unsupported geometry instead of misbehaving`() {
        val lib = System.getProperty("dbx.hostDspLib")
        assumeTrue(lib != null)
        NativeDsp.loadFrom(lib!!)
        assertTrue(runCatching { NativeMonitorEngine(rate, 1000, 1024) }.isFailure)        // window not a multiple of the FFT
        val m = NativeMonitorEngine(rate, window, fft)
        try {
            assertTrue(runCatching { m.feed(ByteArray(300_000), 0, 300_000, 0, { it }) {} }.isFailure)   // over the fixed buffer
            assertEquals(0L, m.observations)
        } finally { m.close() }
    }

    @Test fun `native FM through JNI matches Kotlin reference on negative-real-axis branch-cut quiet IQ`() {
        val lib = System.getProperty("dbx.hostDspLib")
        assumeTrue("no desktop build of the native DSP (dbx.hostDspLib)", lib != null)
        NativeDsp.loadFrom(lib!!)
        for ((iByte, qByte) in listOf(127 to 127, 128 to 128, 127 to 128)) {
            val quiet = ByteArray(1280) { idx -> (if (idx % 2 == 0) iByte else qByte).toByte() }
            val kOut = FloatArray(32); val nOut = FloatArray(32)
            val kFm = KotlinFmEngine(rate, 75.0)
            val nFm = NativeFmEngine(rate, 75.0)
            try {
                val kn = kFm.process(quiet, 0, quiet.size, kOut, 0)
                val nn = nFm.process(quiet, 0, quiet.size, nOut, 0)
                assertEquals(20, kn); assertEquals(20, nn)
                for (i in 0 until 20) {
                    val d = abs(kOut[i].toDouble() - nOut[i].toDouble())
                    assertTrue("($iByte,$qByte) sample $i diff $d", d <= 1e-6)
                }
            } finally { nFm.close() }
        }
    }
}
