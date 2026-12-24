"""Deterministic regression tests for FM polar discriminator branch-cut and FMA contraction behavior.

Documents and reproduces the Phase 4B (20261214_000003_android_sb_ds1, RX-B slot 38, 95.7 MHz)
numerical discrepancy between non-contracted IEEE-754 double arithmetic (Python fmref.py / Kotlin
Dsp.kt) and ARM64 Clang -O2 default FP contraction (fnmul + fmadd in dbx_dsp.c:283), without
modifying or weakening fmref.py's independent verification contract.
"""
from fractions import Fraction
import math
import os
import sys
import unittest

import numpy as np
from scipy.signal import lfilter

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "scripts"))
from vpr_response import fmref


class TestFmrefBranchCut(unittest.TestCase):
    def setUp(self):
        self.params = fmref.FmParams()

    def test_slot38_constant_127_reproduces_arm64_fma_contraction_discrepancy(self):
        """Eight consecutive (127, 127) u8 IQ samples place mid_k=1 exactly on the negative real axis.

        Non-contracted IEEE-754 (fmref.py / Kotlin Dsp.kt) yields im = +0.0 -> atan2 = +pi.
        ARM64 Clang -O2 default FP contraction (fnmul d0, d3, d0; fmadd d0, d2, d4, d0) evaluates
        fma(sq, last_i, -rn(si * last_q)) = -5.86918169130874e-26 -> atan2 = -pi, creating a
        single-sample -2*pi impulse during warmup that decays into audio sample 10 (+272 i16).
        """
        # 640 IQ samples (1280 bytes) -> 20 audio samples (warmup=10 + 10 active samples)
        iq = np.full(1280, 127, dtype=np.uint8)
        b = iq.astype(np.float64)
        xi = (b[0::2] - 127.5) / 127.5
        xq = (b[1::2] - 127.5) / 127.5
        p = self.params

        # Exact sequential FIR (matching dbx_dsp.c / Kotlin Dsp.kt) for mid_k = 0, 1
        h1 = p.h1
        si = np.convolve(xi, h1[::-1])[:len(xi)][p.d1 - 1::p.d1]
        sq = np.convolve(xq, h1[::-1])[:len(xq)][p.d1 - 1::p.d1]

        self.assertEqual(si[0], sq[0])
        self.assertEqual(si[1], sq[1])
        re_1 = si[1] * si[0] + sq[1] * sq[0]
        im_1_non_contracted = sq[1] * si[0] - si[1] * sq[0]
        self.assertLess(re_1, 0.0)
        self.assertEqual(im_1_non_contracted, 0.0)
        self.assertEqual(math.copysign(1.0, im_1_non_contracted), 1.0)
        self.assertAlmostEqual(math.atan2(im_1_non_contracted, re_1), math.pi, places=15)

        # Exact mathematical residual of ARM64 fnmul + fmadd: exact(sq*last_i) - rn(si*last_q)
        prod_rn = si[1] * sq[0]
        im_1_arm64_fma = float(Fraction(sq[1]) * Fraction(si[0]) - Fraction(prod_rn))
        self.assertLess(im_1_arm64_fma, 0.0)
        self.assertAlmostEqual(im_1_arm64_fma, -5.86918169130874e-26, delta=1e-30)
        self.assertAlmostEqual(math.atan2(im_1_arm64_fma, re_1), -math.pi, places=15)

        # Confirm the exact sample-10 i16 delta (~272) induced by the mid_k=1 -2*pi impulse
        ref_i16 = fmref.to_int16(fmref.demod_run(iq, p))
        li = np.concatenate(([1.0], si[:-1]))
        lq = np.concatenate(([0.0], sq[:-1]))
        re = si * li + sq * lq
        im = sq * li - si * lq
        f = np.arctan2(im, re) * p.gain
        f_fma = f.copy()
        f_fma[1] = math.atan2(im_1_arm64_fma, re_1) * p.gain
        de = lfilter([1.0 - p.de_a], [1.0, -p.de_a], f_fma)
        dc = lfilter([1.0, -1.0], [1.0, -p.dc_r], de)
        a = np.convolve(dc, p.h2[::-1])[:len(dc)][p.d2 - 1::p.d2]
        out = np.clip(a, -1.0, 1.0)
        out[:p.warmup] = 0.0
        fma_i16 = fmref.to_int16(out)

        self.assertTrue(np.all(ref_i16[:p.warmup] == 0))
        self.assertTrue(np.all(fma_i16[:p.warmup] == 0))
        self.assertEqual(int(ref_i16[10]) - int(fma_i16[10]), 272)

    def test_signed_zero_and_near_zero_imaginary_on_negative_real_axis(self):
        """IEEE-754 atan2 branch cut distinguishes +0.0/-0.0 and tiny +/- nonzero imaginary parts."""
        re = -5.0e-9
        self.assertAlmostEqual(math.atan2(+0.0, re), +math.pi, places=15)
        self.assertAlmostEqual(math.atan2(-0.0, re), -math.pi, places=15)
        self.assertAlmostEqual(math.atan2(+1e-18, re), +math.pi - 2.0e-10, places=15)
        self.assertAlmostEqual(math.atan2(-1e-18, re), -math.pi + 2.0e-10, places=15)
        # Positive real axis has no branch-cut discontinuity for signed zeros or tiny imaginary values
        self.assertAlmostEqual(math.atan2(+0.0, -re), 0.0, places=15)
        self.assertAlmostEqual(math.atan2(-0.0, -re), 0.0, places=15)
        self.assertAlmostEqual(math.atan2(+1e-18, -re), +2.0e-10, places=15)
        self.assertAlmostEqual(math.atan2(-1e-18, -re), -2.0e-10, places=15)

    def test_ordinary_fm_tone_demodulation_unchanged(self):
        """Ordinary FM-modulated 1 kHz tone recovers the expected frequency cleanly."""
        p = self.params
        n_iq = 32768  # 32 ms at 1.024 MS/s -> 1024 audio samples at 32 kHz
        t = np.arange(n_iq, dtype=np.float64) / p.in_rate
        f_mod = 1000.0
        dev = 25000.0
        phase = (dev / f_mod) * np.sin(2.0 * np.pi * f_mod * t)
        i_u8 = np.clip(np.round(127.5 + 100.0 * np.cos(phase)), 0, 255).astype(np.uint8)
        q_u8 = np.clip(np.round(127.5 + 100.0 * np.sin(phase)), 0, 255).astype(np.uint8)
        iq = np.empty(2 * n_iq, dtype=np.uint8)
        iq[0::2] = i_u8
        iq[1::2] = q_u8

        audio = fmref.demod_run(iq, p)
        i16 = fmref.to_int16(audio)
        self.assertEqual(len(i16), n_iq // (p.d1 * p.d2))
        self.assertTrue(np.all(i16[:p.warmup] == 0))

        # Active region FFT peak must land cleanly at 1000 Hz
        active = audio[p.warmup + 64:]
        spec = np.abs(np.fft.rfft(active * np.hanning(len(active))))
        freqs = np.fft.rfftfreq(len(active), d=1.0 / p.audio_rate)
        peak_hz = freqs[int(np.argmax(spec))]
        self.assertAlmostEqual(peak_hz, f_mod, delta=60.0)


if __name__ == "__main__":
    unittest.main()
