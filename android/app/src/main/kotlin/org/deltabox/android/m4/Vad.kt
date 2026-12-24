package org.deltabox.android.m4

import org.deltabox.android.m2.Dsp
import org.deltabox.android.m21.NativeDsp
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.exp
import kotlin.math.ln
import kotlin.math.sqrt

/** Voice-activity features of one audio segment (definitions in dbx_dsp.h, dbx_vad_features). */
data class VadFeatures(val n: Int, val frames: Int, val voicedFrames: Int, val rmsDbfs: Double, val voicedFraction: Double,
                       val f0MedianHz: Double, val bandRatio: Double, val flatness: Double, val acfPeakMedian: Double) {
    fun toMap(): Map<String, Any?> = mapOf("n" to n, "frames" to frames, "voiced_frames" to voicedFrames, "rms_dbfs" to r6(rmsDbfs),
        "voiced_fraction" to r6(voicedFraction), "f0_median_hz" to r6(f0MedianHz), "band_ratio" to r6(bandRatio),
        "flatness" to r6(flatness), "acf_peak_median" to r6(acfPeakMedian))
    private fun r6(x: Double) = Math.round(x * 1e6) / 1e6
}

/** Conservative, rule-based voice-activity classes.  VOICE_LIKE means "harmonic, voice-band, voiced-frame content":
 *  it does NOT mean speech, words or intelligent communication (music, broadcast speech and tones can qualify). */
enum class VadClass { TOO_SHORT, SILENT, VOICE_LIKE, NOT_VOICE_LIKE, UNCERTAIN, NOT_ANALYSED }

object Vad {
    const val RULES_VERSION = "deltabox.vad_rules/1"
    /** engineering thresholds (PROVISIONAL; not statistically validated on real speech) */
    val RULES: Map<String, Any?> = linkedMapOf("version" to RULES_VERSION, "min_duration_s" to 0.06, "silent_rms_dbfs" to -50.0,
        "voice_min_voiced_fraction" to 0.4, "voice_min_band_ratio" to 0.5, "voice_max_flatness" to 0.35, "voice_f0_hz" to listOf(80.0, 400.0),
        "not_voice_max_voiced_fraction" to 0.1, "not_voice_min_flatness" to 0.6,
        "frame" to "20 ms frames, 10 ms hop; voiced: energy > -50 dBFS, zero-crossing rate <= 0.2, first autocorrelation peak within 90 % of the maximum >= 0.55 at 80-400 Hz",
        "status" to "PROVISIONAL engineering rules; VOICE_LIKE is not speech recognition")

    fun classify(f: VadFeatures, rate: Int): VadClass = when {
        f.n < (0.06 * rate).toInt() -> VadClass.TOO_SHORT
        f.rmsDbfs < -50.0 -> VadClass.SILENT
        f.voicedFraction >= 0.4 && f.bandRatio >= 0.5 && f.flatness <= 0.35 && f.f0MedianHz in 80.0..400.0 -> VadClass.VOICE_LIKE
        f.voicedFraction < 0.1 || f.flatness > 0.6 -> VadClass.NOT_VOICE_LIKE
        else -> VadClass.UNCERTAIN
    }

    /** the Kotlin reference of dbx_vad_features, operation for operation */
    fun features(x: FloatArray, n: Int, rate: Int): VadFeatures {
        require(n in 0..16384 && rate > 0 && rate % 1000 == 0)
        if (n == 0) return VadFeatures(0, 0, 0, Dsp.db(0.0), 0.0, 0.0, 0.0, 0.0, 0.0)
        var mean = 0.0
        for (i in 0 until n) mean += x[i]
        mean /= n
        val y = DoubleArray(n); var e = 0.0
        for (i in 0 until n) { y[i] = x[i] - mean; e += y[i] * y[i] }
        val rms = Dsp.db(e / n)
        val L = rate / 50; val hop = rate / 100; val lmin = rate / 2000; val lmax = rate / 80; val vlo = rate / 400; val vhi = rate / 80
        val nf = if (n >= L) (n - L) / hop + 1 else 0
        val f0s = ArrayList<Double>(); val acfs = ArrayList<Double>()
        for (f in 0 until nf) {
            val o = f * hop
            var fe = 0.0; var zc = 0
            for (i in 0 until L) {
                fe += y[o + i] * y[o + i]
                if (i > 0 && ((y[o + i] >= 0) != (y[o + i - 1] >= 0))) zc++
            }
            val edb = Dsp.db(fe / L); val zcr = zc.toDouble() / (L - 1)
            val top = minOf(lmax, L - 1)
            val rs = DoubleArray(top + 1); var mx = -2.0
            for (l in lmin..top) {
                var c = 0.0; var a = 0.0; var b = 0.0
                var i = 0
                while (i + l < L) { c += y[o + i] * y[o + i + l]; a += y[o + i] * y[o + i]; b += y[o + i + l] * y[o + i + l]; i++ }
                rs[l] = if (a > 0 && b > 0) c / sqrt(a * b) else 0.0
                if (rs[l] > mx) mx = rs[l]
            }
            // the FIRST local peak within 90 % of the maximum: the period, not a multiple of it (octave errors)
            var best = -1; var bv = -2.0
            for (l in lmin..top) if (rs[l] >= 0.9 * mx && (l == lmin || rs[l] >= rs[l - 1]) && (l == top || rs[l] >= rs[l + 1])) { best = l; bv = rs[l]; break }
            if (edb > -50.0 && zcr <= 0.2 && bv >= 0.55 && best >= vlo && best <= vhi) { f0s += rate.toDouble() / best; acfs += bv }
        }
        val nv = f0s.size
        val f0 = if (nv > 0) f0s.sorted()[(nv - 1) / 2] else 0.0
        val acf = if (nv > 0) acfs.sorted()[(nv - 1) / 2] else 0.0
        var N = 1
        while (N < n && N < 8192) N = N shl 1
        val m = minOf(n, N)
        val re = DoubleArray(N) { i -> if (i < m) y[i] * (0.5 - 0.5 * cos(2 * PI * i / (if (m > 1) m - 1 else 1))) else 0.0 }
        val im = DoubleArray(N)
        Dsp.fft(re, im)
        var band = 0.0; var total = 0.0; var lsum = 0.0; var nb = 0
        for (k in 1 until N / 2) {
            val hz = k.toDouble() * rate / N; val p = re[k] * re[k] + im[k] * im[k]
            if (hz >= 50 && hz <= 8000) total += p
            if (hz >= 300 && hz <= 3400) { band += p; lsum += ln(p + 1e-20); nb++ }
        }
        return VadFeatures(n, nf, nv, rms, if (nf > 0) nv.toDouble() / nf else 0.0, f0,
            if (total > 0) band / total else 0.0, if (nb > 0 && band > 0) exp(lsum / nb) / (band / nb) else 0.0, acf)
    }
}

/** How a session computes voice-activity features (native on the device, the reference in JVM tests). */
fun interface VadEngine { fun features(x: FloatArray, n: Int, rate: Int): VadFeatures }

object VadEngines {
    val KOTLIN = VadEngine { x, n, rate -> Vad.features(x, n, rate) }
    val NATIVE = VadEngine { x, n, rate ->
        val o = DoubleArray(9)
        val r = NativeDsp.nativeVad(x, n, rate, o)
        check(r == 0) { "native VAD failed ($r)" }
        VadFeatures(o[0].toInt(), o[1].toInt(), o[2].toInt(), o[3], o[4], o[5], o[6], o[7], o[8])
    }
}

/** 16-bit quantisation applied before the audio is recorded AND before the VAD, so the verifier recomputes the VAD
 *  from the recorded audio exactly */
fun quantise16(v: Float): Float = Math.round(v.coerceIn(-1f, 1f) * 32767f) / 32767f

