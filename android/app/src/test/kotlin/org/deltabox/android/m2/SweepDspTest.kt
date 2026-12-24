package org.deltabox.android.m2

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

class SweepDspTest {
    @Test fun `default plan is the 100-channel FM raster, deterministic and hashed`() {
        val p = SweepPlan()
        assertEquals(100, p.channels.size)
        assertEquals(88_100_000, p.channels.first()); assertEquals(107_900_000, p.channels.last())
        assertTrue(p.channels.zipWithNext().all { (a, b) -> b - a == 200_000 })
        assertEquals(p.sha256, SweepPlan().sha256)
        assertNotEquals(p.sha256, SweepPlan(dwellMs = 150).sha256)
        assertEquals(88_100_000, p.frequencyOfSlot(100)); assertEquals(1, p.cycleOfSlot(100))
        assertFalse(runCatching { SweepPlan(stopHz = 107_950_000) }.isSuccess)          // not a whole number of steps
    }

    private fun slot(k: Long, req: Long, ack: Long, ok: Boolean = true, hz: Int = 88_100_000 + 200_000 * k.toInt(), excl: Long = 100) =
        SlotRecord(k, 0, hz, hz, if (ok) 0 else -5, if (ok) hz.toLong() else 0L, 0, 0, 0, req, ack, req, ack, ack + excl,
                   if (k == 0L) SlotStatus.INITIAL else if (ok) SlotStatus.OK else SlotStatus.RETUNE_FAILED)

    @Test fun `attribution marks retune and settling invalid and a failed retune unknown`() {
        val slots = listOf(slot(0, 0, 0), slot(1, 1000, 1010), slot(2, 2000, 2010, ok = false), slot(3, 3000, 3020))
        val seg = Attribution.segments(slots, 4000)
        assertEquals(0L, seg.first().from); assertEquals(4000L, seg.last().to)
        assertTrue(seg.zipWithNext().all { (a, b) -> a.to == b.from })                     // contiguous, no overlap
        fun at(pos: Long) = seg.first { pos >= it.from && pos < it.to }
        assertFalse(at(50).valid)                                                         // initial settling
        assertEquals(88_100_000, at(500).hz)
        assertFalse(at(1050).valid); assertEquals(88_300_000, at(1200).hz)                // after ack + exclusion
        assertNull(at(2500).hz); assertFalse(at(2500).valid)                             // failed: never substituted
        assertFalse(at(3100).valid); assertEquals(88_700_000, at(3500).hz)
        assertEquals(1000 - 100L + 1000 - 110 + 1000 - 120, seg.filter { it.valid }.sumOf { it.to - it.from })
    }

    @Test fun `pending retune mutes everything after its request position`() {
        val st = SweepState(100)
        st.add(slot(0, 0, 0))
        st.beginRetune(5000)
        val seg = st.classify(4000, 6000)
        assertTrue(seg.first { 4500L in it.from until it.to }.valid)
        assertFalse(seg.first { 5500L in it.from until it.to }.valid)
        assertEquals(4000L, seg.first().from); assertEquals(6000L, seg.last().to)
    }

    @Test fun `exclusion covers two USB transfers plus settling`() =
        assertEquals(2 * 32_768L + 2L * 1_024_000 * 10 / 1000, Attribution.exclusionBytes(32_768, 1_024_000, 10))

    /** u8 I/Q of a carrier at [offsetHz], frequency-modulated by a [toneHz] tone at [devHz] deviation */
    private fun fmIq(seconds: Double, rate: Int = 1_024_000, offsetHz: Double = 0.0, toneHz: Double = 1000.0, devHz: Double = 75_000.0,
                     amp: Double = 0.6): ByteArray {
        val n = (seconds * rate).toInt(); val out = ByteArray(2 * n); var ph = 0.0
        for (i in 0 until n) {
            val f = offsetHz + devHz * sin(2 * PI * toneHz * i / rate)
            ph += 2 * PI * f / rate
            out[2 * i] = (127.5 + 127.5 * amp * cos(ph)).toInt().coerceIn(0, 255).toByte()
            out[2 * i + 1] = (127.5 + 127.5 * amp * sin(ph)).toInt().coerceIn(0, 255).toByte()
        }
        return out
    }

    /** amplitude of the [hz] component (Goertzel-style projection) */
    private fun tone(a: FloatArray, from: Int, n: Int, hz: Double, rate: Int): Double {
        var c = 0.0; var s = 0.0
        for (i in 0 until n) { c += a[from + i] * cos(2 * PI * hz * i / rate); s += a[from + i] * sin(2 * PI * hz * i / rate) }
        return 2 * sqrt(c * c + s * s) / n
    }

    @Test fun `FM demodulation recovers a 1 kHz tone at the expected level`() {
        val d = FmDemod()
        assertEquals(256_000, d.midRate); assertEquals(32_000, d.audioRate)
        val iq = fmIq(0.5)
        val out = FloatArray(iq.size / 2 / 32 + 16)
        val n = d.process(iq, 0, iq.size, out, 0)
        assertEquals(iq.size / 2 / 32, n)
        val from = n / 4; val len = 16_000 / 2                                        // skip warm-up, 0.25 s
        val a1k = tone(out, from, len, 1000.0, 32_000)
        // 75 kHz deviation -> full scale before de-emphasis; the 75 us de-emphasis attenuates 1 kHz by about 1.1 dB
        assertTrue("1 kHz amplitude $a1k", a1k in 0.75..1.0)
        val other = listOf(300.0, 2_500.0, 5_000.0).maxOf { tone(out, from, len, it, 32_000) }
        assertTrue("spurious $other", other < 0.05 * a1k)
        assertEquals(d.warmupOutputs.toLong(), d.mutedOutputs)
    }

    @Test fun `unmodulated carrier and offset carrier give near-silence`() {
        val d = FmDemod()
        val iq = fmIq(0.25, devHz = 0.0, offsetHz = 20_000.0)
        val out = FloatArray(iq.size / 64 + 16)
        val n = d.process(iq, 0, iq.size, out, 0)
        val rms = sqrt((n / 2 until n).sumOf { out[it].toDouble() * out[it] } / (n / 2))
        assertTrue("rms $rms", rms < 0.02)                                             // offset gives only a DC term, low-passed
    }

    @Test fun `silence for invalid spans resets state and accounts the right number of samples`() {
        val d = FmDemod()
        val out = FloatArray(10_000)
        val n = d.silence(2L * 32 * 1000, out, 0, out.size)                              // 32 000 input samples
        assertEquals(1000, n)
        assertTrue(out.take(n).all { it == 0f })
        assertEquals(1000L, d.mutedOutputs)
    }

    @Test fun `power monitor measures a known tone, a flat noise floor and its offset`() {
        val rate = 1_024_000
        val m = PowerMonitor(rate, windowSamples = 102_400, fftSize = 1024)
        val iq = fmIq(0.2, offsetHz = 125_000.0, devHz = 0.0, amp = 0.5)                 // pure tone at +125 kHz
        val obs = ArrayList<Observation>()
        m.feed(iq, 0, iq.size, 0L, { it * 1000 }) { obs += it }
        assertEquals(2, obs.size)
        val o = obs[0]
        assertTrue(o.complete)
        assertEquals(20 * kotlin.math.log10(0.5), o.powerDbfs, 0.3)                     // |z|^2 = amp^2  -> -6.02 dB
        assertEquals(125_000.0, o.peakOffsetHz, rate / 1024.0)
        assertTrue(o.peakOverFloorDb > 30)
        assertEquals(0L, o.fromAccepted); assertEquals(204_800L, o.toAccepted)
        assertEquals(204_800_000L, o.tEndNs)
        assertEquals(0.0, o.clippedFraction, 1e-12)
    }

    @Test fun `a gap in the RX-B input ends the window as incomplete, nothing is interpolated`() {
        val m = PowerMonitor(1_024_000, windowSamples = 2048, fftSize = 1024)
        val iq = fmIq(0.002, offsetHz = 10_000.0, devHz = 0.0)
        val obs = ArrayList<Observation>()
        m.feed(iq, 0, 2000, 0L, { it }) { obs += it }
        m.feed(iq, 0, 2000, 10_000L, { it }) { obs += it }                              // 8 000 bytes missing
        assertEquals(1, obs.size); assertFalse(obs[0].complete)
        assertEquals(1L, m.incompleteWindows); assertEquals(0L, m.observations)
    }

    @Test fun `fft of a single bin tone`() {
        val n = 64; val re = DoubleArray(n) { cos(2 * PI * 5 * it / n) }; val im = DoubleArray(n) { sin(2 * PI * 5 * it / n) }
        Dsp.fft(re, im)
        assertEquals(n.toDouble(), re[5], 1e-9)
        assertTrue((0 until n).filter { it != 5 }.all { abs(re[it]) < 1e-9 && abs(im[it]) < 1e-9 })
    }
}
