package org.deltabox.android.m4

import org.deltabox.android.m21.NativeDsp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import kotlin.math.PI
import kotlin.math.exp
import kotlin.math.sin
import kotlin.random.Random

/** Synthetic audio at the FM demodulator's output rate (32 kHz). */
object Synth {
    const val RATE = 32_000
    /** a vowel-like voiced sound: harmonics of [f0] shaped by two formants, plus noise at [snrDb] */
    fun vowel(seconds: Double, f0: Double, snrDb: Double = 40.0, seed: Int = 1, amp: Double = 0.3): FloatArray {
        val n = (seconds * RATE).toInt(); val r = Random(seed); val x = FloatArray(n)
        val formants = listOf(700.0 to 120.0, 1200.0 to 150.0)
        var sig = 0.0
        val s = DoubleArray(n) { i ->
            var v = 0.0; var h = 1
            while (h * f0 < 4000) {
                val f = h * f0
                val g = formants.sumOf { (fc, bw) -> exp(-((f - fc) * (f - fc)) / (2 * bw * bw)) } + 0.05
                v += g * sin(2 * PI * f * i / RATE); h++
            }
            v
        }
        val peak = s.maxOf { kotlin.math.abs(it) }
        for (i in 0 until n) { s[i] = s[i] / peak * amp; sig += s[i] * s[i] }
        val noiseRms = kotlin.math.sqrt(sig / n) / Math.pow(10.0, snrDb / 20)
        for (i in 0 until n) x[i] = (s[i] + noiseRms * r.nextGaussian()).toFloat()
        return x
    }
    fun noise(seconds: Double, rms: Double, seed: Int): FloatArray { val r = Random(seed); return FloatArray((seconds * RATE).toInt()) { (rms * r.nextGaussian()).toFloat() } }
    fun tone(seconds: Double, hz: Double, amp: Double = 0.3) = FloatArray((seconds * RATE).toInt()) { (amp * sin(2 * PI * hz * it / RATE)).toFloat() }
    private fun Random.nextGaussian(): Double { var u = 0.0; while (u == 0.0) u = nextDouble(); return kotlin.math.sqrt(-2 * kotlin.math.ln(u)) * kotlin.math.cos(2 * PI * nextDouble()) }
}

class VadTest {
    private val r = Synth.RATE
    private fun cls(x: FloatArray) = Vad.classify(Vad.features(x, x.size, r), r)

    @Test fun `vowel-like voiced audio is VOICE_LIKE with its pitch measured`() {
        for (f0 in listOf(100.0, 140.0, 220.0)) {
            val f = Vad.features(Synth.vowel(0.13, f0), (0.13 * r).toInt(), r)
            assertEquals("f0 $f0: $f", VadClass.VOICE_LIKE, Vad.classify(f, r))
            assertEquals(f0, f.f0MedianHz, f0 * 0.05)
        }
    }

    @Test fun `noise, a 1 kHz tone, silence and short fragments are not voice-like`() {
        assertEquals(VadClass.NOT_VOICE_LIKE, cls(Synth.noise(0.13, 0.1, 3)))
        assertTrue(cls(Synth.tone(0.13, 1000.0)) != VadClass.VOICE_LIKE)            // pitch above 400 Hz
        assertEquals(VadClass.SILENT, cls(FloatArray(4160)))
        assertEquals(VadClass.TOO_SHORT, cls(Synth.vowel(0.04, 140.0)))
    }

    /** false positives / misses on synthetic data (reported; not a validation on real speech or broadcast audio) */
    @Test fun `false-positive and miss rates on synthetic audio`() {
        var fpNoise = 0; val nNoise = 300
        for (i in 0 until nNoise) if (cls(Synth.noise(0.13, listOf(0.01, 0.05, 0.2)[i % 3], 100 + i)) == VadClass.VOICE_LIKE) fpNoise++
        val miss = LinkedHashMap<Double, Int>(); val nV = 60
        for (snr in listOf(30.0, 15.0, 5.0, 0.0)) {
            var m = 0
            for (i in 0 until nV) if (cls(Synth.vowel(0.13, 85.0 + (i * 5) % 300, snr, 500 + i)) != VadClass.VOICE_LIKE) m++
            miss[snr] = m
        }
        var tones = 0
        for (hz in listOf(440.0, 1000.0, 2000.0, 3000.0)) if (cls(Synth.tone(0.13, hz)) == VadClass.VOICE_LIKE) tones++
        println("VAD synthetic: noise false-voice $fpNoise/$nNoise; vowel misses by SNR (of $nV): $miss; tones 440-3000 Hz voice-like $tones/4")
        assertEquals(0, fpNoise)
        // characterisation (reported above): a conservative VAD misses noisy voice; the regression guard is clean voice only
        assertTrue("misses at 30 dB ${miss.getValue(30.0)}", miss.getValue(30.0) <= 3)
    }

    @Test fun `native VAD features equal the Kotlin reference`() {
        val lib = System.getProperty("dbx.hostDspLib"); assumeTrue(lib != null)
        NativeDsp.loadFrom(lib!!)
        for (x in listOf(Synth.vowel(0.13, 140.0), Synth.noise(0.2, 0.05, 7), Synth.tone(0.1, 1000.0), Synth.vowel(0.5, 95.0, 10.0), FloatArray(0), FloatArray(300))) {
            val k = Vad.features(x, x.size, r); val n = VadEngines.NATIVE.features(x, x.size, r)
            assertEquals(k.n, n.n); assertEquals(k.frames, n.frames); assertEquals(k.voicedFrames, n.voicedFrames)
            for ((a, b) in listOf(k.rmsDbfs to n.rmsDbfs, k.voicedFraction to n.voicedFraction, k.f0MedianHz to n.f0MedianHz,
                                  k.bandRatio to n.bandRatio, k.flatness to n.flatness, k.acfPeakMedian to n.acfPeakMedian))
                assertEquals(a, b, 1e-9 * maxOf(1.0, kotlin.math.abs(a)))
        }
    }
}
