package org.deltabox.android.m2

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.exp
import kotlin.math.log10
import kotlin.math.max
import kotlin.math.sin

/** Small DSP toolkit for M2 (pure Kotlin, deterministic, unit-tested with synthetic signals). */
object Dsp {
    /** windowed-sinc low-pass (Hamming), unity DC gain; [cutoff] as a fraction of the sample rate (0..0.5) */
    fun lowPass(taps: Int, cutoff: Double): DoubleArray {
        require(taps % 2 == 1 && cutoff > 0 && cutoff < 0.5)
        val m = (taps - 1) / 2
        val h = DoubleArray(taps) { i ->
            val n = i - m
            val sinc = if (n == 0) 2 * cutoff else sin(2 * PI * cutoff * n) / (PI * n)
            sinc * (0.54 - 0.46 * cos(2 * PI * i / (taps - 1)))
        }
        val s = h.sum()
        return DoubleArray(taps) { h[it] / s }
    }

    /** in-place radix-2 complex FFT */
    fun fft(re: DoubleArray, im: DoubleArray) {
        val n = re.size
        require(n == im.size && n > 0 && n and (n - 1) == 0)
        var j = 0
        for (i in 1 until n) {
            var bit = n shr 1
            while (j and bit != 0) { j = j xor bit; bit = bit shr 1 }
            j = j xor bit
            if (i < j) { var t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t }
        }
        var len = 2
        while (len <= n) {
            val ang = -2 * PI / len
            val wr = cos(ang); val wi = sin(ang)
            var i = 0
            while (i < n) {
                var cr = 1.0; var ci = 0.0
                for (k in 0 until len / 2) {
                    val a = i + k; val b = a + len / 2
                    val xr = re[b] * cr - im[b] * ci; val xi = re[b] * ci + im[b] * cr
                    re[b] = re[a] - xr; im[b] = im[a] - xi; re[a] += xr; im[a] += xi
                    val nr = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = nr
                }
                i += len
            }
            len = len shl 1
        }
    }

    fun db(x: Double): Double = 10 * log10(max(x, 1e-20))
}

/**
 * Wideband FM broadcast demodulator, mono:
 *   u8 I/Q at [inRate] -> complex low-pass (+-[channelHz]) and decimate by [d1] -> polar discriminator (normalised so
 *   [deviationHz] gives +-1) -> de-emphasis ([deemphasisUs], 75 us in the Americas) -> audio low-pass ([audioHz]) and
 *   decimate by [d2] -> audio at inRate / (d1 * d2).  A 20 Hz DC blocker after de-emphasis removes the constant level a
 *   tuning offset produces.  Filter cutoffs are clamped to 0.45 of their stage's sample rate.
 * [reset] clears all state (used at the start of every valid segment, so a retune never leaks a transient); the first
 * [warmupOutputs] outputs after a reset are muted while the filters fill.
 */
class FmDemod(
    val inRate: Int = 1_024_000, val d1: Int = 4, val d2: Int = 8, val channelHz: Double = 100_000.0,
    val deviationHz: Double = 75_000.0, val deemphasisUs: Double = 75.0, val audioHz: Double = 15_000.0,
) {
    val midRate = inRate / d1
    val audioRate = midRate / d2
    private val h1 = Dsp.lowPass(31, minOf(channelHz / inRate, 0.45))
    private val h2 = Dsp.lowPass(63, minOf(audioHz / midRate, 0.45))
    private val xi = DoubleArray(h1.size); private val xq = DoubleArray(h1.size)
    private val ya = DoubleArray(h2.size)
    private var p1 = 0; private var p2 = 0; private var c1 = 0; private var c2 = 0
    private var lastI = 1.0; private var lastQ = 0.0
    private var de = 0.0
    private var dcX = 0.0; private var dcY = 0.0
    private val dcR = exp(-2 * PI * 20.0 / midRate)
    private val deA = exp(-1.0 / (midRate * deemphasisUs * 1e-6))
    private val gain = midRate / (2 * PI * deviationHz)
    val warmupOutputs = (h1.size / d1 + h2.size) / d2 + 2
    private var sinceReset = 0
    var outputs = 0L; private set
    var mutedOutputs = 0L; private set

    fun reset() {
        xi.fill(0.0); xq.fill(0.0); ya.fill(0.0); p1 = 0; p2 = 0; c1 = 0; c2 = 0
        lastI = 1.0; lastQ = 0.0; de = 0.0; dcX = 0.0; dcY = 0.0; sinceReset = 0
    }

    /** demodulate [len] bytes (an even number) of u8 I/Q starting at [off]; appends audio to [out], returns the count */
    fun process(iq: ByteArray, off: Int, len: Int, out: FloatArray, outOff: Int): Int {
        require(len % 2 == 0)
        var o = outOff
        var k = off
        while (k < off + len) {
            xi[p1] = ((iq[k].toInt() and 0xff) - 127.5) / 127.5
            xq[p1] = ((iq[k + 1].toInt() and 0xff) - 127.5) / 127.5
            p1 = (p1 + 1) % h1.size
            k += 2
            if (++c1 < d1) continue
            c1 = 0
            var si = 0.0; var sq = 0.0
            for (t in h1.indices) { val idx = (p1 + t) % h1.size; si += h1[t] * xi[idx]; sq += h1[t] * xq[idx] }
            // polar discriminator: angle of z[n] * conj(z[n-1])
            val re = si * lastI + sq * lastQ
            val im = sq * lastI - si * lastQ
            lastI = si; lastQ = sq
            val f = atan2(im, re) * gain
            de = (1 - deA) * f + deA * de
            dcY = de - dcX + dcR * dcY; dcX = de                    // DC blocker
            ya[p2] = dcY
            p2 = (p2 + 1) % h2.size
            if (++c2 < d2) continue
            c2 = 0
            var a = 0.0
            for (t in h2.indices) a += h2[t] * ya[(p2 + t) % h2.size]
            sinceReset++
            outputs++
            if (sinceReset <= warmupOutputs) { out[o++] = 0f; mutedOutputs++ } else out[o++] = a.coerceIn(-1.0, 1.0).toFloat()
        }
        return o - outOff
    }

    /** the audio samples a span of [bytes] input bytes corresponds to (for muting invalid spans), and resets state */
    fun silence(bytes: Long, out: FloatArray, outOff: Int, maxOut: Int): Int {
        val inSamples = bytes / 2 + c1 + c2.toLong() * d1
        val n = minOf((inSamples / (d1 * d2)).toInt(), maxOut)
        out.fill(0f, outOff, outOff + n)
        mutedOutputs += n; outputs += n
        reset()
        return n
    }
}

/** One RX-B observation window. Power in dB relative to the 8-bit full scale (dBFS); spectrum bins relative to dBFS. */
data class Observation(
    val index: Long, val fromAccepted: Long, val toAccepted: Long, val tEndNs: Long, val tBasis: String,
    val powerDbfs: Double, val noiseFloorDbfsPerBin: Double, val peakDbfsPerBin: Double, val peakOffsetHz: Double,
    val peakOverFloorDb: Double, val clippedFraction: Double, val complete: Boolean,
    /** M4 (additive): the tuned channel, |f| <= 100 kHz without DC, per-bin dBFS, and its height over the floor */
    val centerDbfs: Double = Double.NaN, val centerOverFloorDb: Double = Double.NaN,
    /** BES v2 (additive): bias-corrected 15th-percentile in-band floor (|f| <= 0.40 * rate, DC +-1 excluded) */
    val robustFloorDbfsPerBin: Double = Double.NaN, val centerOverRobustFloorDb: Double = Double.NaN,
) {
    fun toMap(): Map<String, Any?> = mapOf("index" to index, "from_accepted" to fromAccepted, "to_accepted" to toAccepted,
        "t_end_ns" to tEndNs, "t_basis" to tBasis, "power_dbfs" to r(powerDbfs), "noise_floor_dbfs_per_bin" to r(noiseFloorDbfsPerBin),
        "peak_dbfs_per_bin" to r(peakDbfsPerBin), "peak_offset_hz" to r(peakOffsetHz), "peak_over_floor_db" to r(peakOverFloorDb),
        "clipped_fraction" to clippedFraction, "complete" to complete) +
        (if (centerDbfs.isFinite()) mapOf("center_dbfs_per_bin" to r(centerDbfs), "center_over_floor_db" to r(centerOverFloorDb)) else emptyMap()) +
        (if (robustFloorDbfsPerBin.isFinite()) mapOf("robust_floor_dbfs_per_bin" to r(robustFloorDbfsPerBin)) +
            (if (centerOverRobustFloorDb.isFinite()) mapOf("center_over_robust_floor_db" to r(centerOverRobustFloorDb)) else emptyMap()) else emptyMap())
    private fun r(x: Double) = Math.round(x * 1000) / 1000.0
}

/**
 * RX-B fixed-frequency power observer: consumes the accepted byte stream in order and emits one [Observation] per
 * [windowSamples] complex samples.  Power = mean |z|^2 with z = (u8 - 127.5) / 127.5; spectrum = mean of Hann-windowed
 * [fftSize]-point periodograms; noise floor = median bin (robust against a few strong carriers); peak = strongest bin
 * excluding the DC bin and its neighbours.  It observes ONLY its own instantaneous bandwidth (rate around centre).
 * A gap in the input (a dropped chunk) ends the current window as incomplete; nothing is interpolated.
 */
class PowerMonitor(val rate: Int, val windowSamples: Int = 102_400, val fftSize: Int = 1024) {
    companion object {
        const val CENTER_HZ = 100_000.0
        const val ROBUST_FLOOR_Q = 0.15
        const val ROBUST_INBAND_FRAC = 0.40
        /** Quantile-to-mean bias factor for [segs] averaged complex-Gaussian periodograms at q = 0.15 (as dbx_dsp.c). */
        fun gammaQ15Factor(segs: Int): Double {
            if (segs <= 1) return -kotlin.math.ln(1.0 - ROBUST_FLOOR_Q)
            val k = 2.0 * segs
            val c = 2.0 / (9.0 * k)
            val t = 1.0 - c - 1.0364333894937898 * kotlin.math.sqrt(c)
            return if (t > 0.0) t * t * t else 1.0
        }
    }
    init { require(windowSamples % fftSize == 0) }
    private val win = DoubleArray(fftSize) { 0.5 - 0.5 * cos(2 * PI * it / fftSize) }
    private val winPow = win.sumOf { it * it }
    private val re = DoubleArray(fftSize); private val im = DoubleArray(fftSize)
    private val psd = DoubleArray(fftSize)
    private var fill = 0; private var segs = 0; private var nSamp = 0; private var pSum = 0.0; private var clipped = 0
    private var from = -1L; private var expectedNext = -1L
    private var index = 0L
    var observations = 0L; private set
    var incompleteWindows = 0L; private set

    /** feed bytes starting at accepted position [pos]; [timeOf] maps an accepted position to phone-clock ns */
    fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit) {
        if (expectedNext >= 0 && pos != expectedNext && nSamp > 0) { emitWindow(expectedNext, timeOf, emit, complete = false) }
        if (nSamp == 0) from = pos
        var k = off
        var p = pos
        while (k + 1 < off + len) {
            val bi = iq[k].toInt() and 0xff; val bq = iq[k + 1].toInt() and 0xff
            if (bi == 0 || bi == 255) clipped++
            if (bq == 0 || bq == 255) clipped++
            val i = (bi - 127.5) / 127.5; val q = (bq - 127.5) / 127.5
            pSum += i * i + q * q
            re[fill] = i * win[fill]; im[fill] = q * win[fill]
            fill++; nSamp++; k += 2; p += 2
            if (fill == fftSize) {
                Dsp.fft(re, im)
                for (b in 0 until fftSize) psd[b] += (re[b] * re[b] + im[b] * im[b]) / winPow
                fill = 0; segs++
            }
            if (nSamp == windowSamples) { emitWindow(p, timeOf, emit, complete = true); from = p }
        }
        expectedNext = p
    }

    private fun emitWindow(endPos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit, complete: Boolean) {
        val power = Dsp.db(pSum / maxOf(nSamp, 1))
        var floor = Double.NaN; var peak = Double.NaN; var peakHz = Double.NaN
        if (segs > 0) {
            val bins = DoubleArray(fftSize) { psd[it] / segs / fftSize }
            val sorted = bins.sortedArray()
            floor = Dsp.db(sorted[fftSize / 2])
            var best = -1; var bv = -1.0
            for (b in 0 until fftSize) {
                val shifted = (b + fftSize / 2) % fftSize           // bin b of the shifted spectrum
                if (abs(shifted - fftSize / 2) <= 1) continue       // exclude DC and its neighbours
                if (bins[b] > bv) { bv = bins[b]; best = b }
            }
            peak = Dsp.db(bv)
            val signedBin = if (best >= fftSize / 2) best - fftSize else best
            peakHz = signedBin.toDouble() * rate / fftSize
        }
        // M4 (additive): the tuned channel, |f| <= 100 kHz, DC and its neighbours excluded (as dbx_dsp.c mon_emit)
        // BES v2 (additive): bias-corrected 15th-percentile in-band floor (|f| <= 0.40 * rate, DC +-1 excluded)
        var center = Double.NaN; var centerOverFloor = Double.NaN
        var robustFloor = Double.NaN; var centerOverRobustFloor = Double.NaN
        if (segs > 0) {
            var s = 0.0; var cnt = 0; var inCnt = 0
            val bins = DoubleArray(fftSize) { psd[it] / segs / fftSize }
            val inband = DoubleArray(fftSize)
            val inbandHz = ROBUST_INBAND_FRAC * rate
            for (b in 0 until fftSize) {
                val signedBin = (b + fftSize / 2) % fftSize - fftSize / 2
                val fAbs = abs(signedBin.toDouble() * rate / fftSize)
                if (abs(signedBin) > 1 && fAbs <= inbandHz) inband[inCnt++] = bins[b]
                if (abs(signedBin) <= 1 || fAbs > CENTER_HZ) continue
                s += bins[b]; cnt++
            }
            if (inCnt > 0) {
                val sl = inband.copyOf(inCnt).also { it.sort() }
                val qIdx = minOf(inCnt - 1, (ROBUST_FLOOR_Q * inCnt).toInt())
                robustFloor = Dsp.db(sl[qIdx] / gammaQ15Factor(segs))
            }
            if (cnt > 0) {
                center = Dsp.db(s / cnt); centerOverFloor = center - floor
                if (robustFloor.isFinite()) centerOverRobustFloor = center - robustFloor
            }
        }
        val obs = Observation(index++, from, endPos, timeOf(endPos), "phone CLOCK_BOOTTIME, from the nearest callback anchor ±1 USB transfer",
            power, floor, peak, peakHz, peak - floor, clipped.toDouble() / (2.0 * maxOf(nSamp, 1)), complete,
            center, centerOverFloor, robustFloor, centerOverRobustFloor)
        if (complete) observations++ else incompleteWindows++
        emit(obs)
        psd.fill(0.0); fill = 0; segs = 0; nSamp = 0; pSum = 0.0; clipped = 0
    }
}
