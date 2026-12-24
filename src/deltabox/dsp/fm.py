"""Wideband FM channel extraction and mono demodulation (scipy reference implementation).

Chain for one sweep position inside a receiver window:
  IQ @ fs  --x exp(-j2*pi*offset*n/fs)-->  FIR LPF (channel)  --decimate D-->  IQ @ fs/D (~240-256 kHz)
  --> quadrature discriminator --> 15 kHz LPF + resample to 48 kHz --> 75 us de-emphasis --> mono audio

The mixer phase uses the absolute stream sample index, so a channel extracted
from any segment is phase-continuous with the same channel elsewhere in the
stream.  Nothing here selects or rejects positions by content.
"""
from dataclasses import dataclass
from fractions import Fraction

import numpy as np
from scipy import signal

AUDIO_RATE = 48_000
FM_DEVIATION = 75_000


@dataclass
class FmDesign:
    rate: int
    decim: int
    ch_rate: int
    ch_taps: np.ndarray
    up: int
    down: int
    au_taps: np.ndarray
    deemph_b: np.ndarray
    deemph_a: np.ndarray

    @property
    def group_delay_s(self):
        """Linear-phase FIR delays (exact); de-emphasis adds ~tau of frequency-dependent delay (not included)."""
        ch = (len(self.ch_taps) - 1) / 2 / self.rate
        au = (len(self.au_taps) - 1) / 2 / (self.ch_rate * self.up)
        return ch + au

    @property
    def impulse_span_s(self):
        """Duration of RF input that influences one audio sample (boundary blur)."""
        return (len(self.ch_taps) / self.rate) + len(self.au_taps) / (self.ch_rate * self.up)


def design(rate, channel_half_hz=100_000, deemph_tau=75e-6, ch_target=256_000):
    decim = max(1, int(round(rate / ch_target)))
    while rate % decim:
        decim -= 1
    ch_rate = rate // decim
    ntaps = int(8 * rate / (ch_rate - 2 * channel_half_hz + 1)) | 1
    ntaps = max(ntaps, 31)
    ch_taps = signal.firwin(ntaps, channel_half_hz, fs=rate, window=("kaiser", 7.0)).astype(np.float32)
    fr = Fraction(AUDIO_RATE, ch_rate).limit_denominator(1000)
    up, down = fr.numerator, fr.denominator
    # anti-alias + mono 15 kHz LPF at the upsampled rate, gain 'up' to keep amplitude
    au_taps = signal.firwin(int(24 * max(up, down)) | 1, 15_000, fs=ch_rate * up, window=("kaiser", 8.0)) * up
    # single-pole de-emphasis via bilinear transform at audio rate
    w = 1.0 / deemph_tau
    b, a = signal.bilinear([w], [1, w], fs=AUDIO_RATE)
    return FmDesign(rate, decim, ch_rate, ch_taps, up, down, au_taps.astype(np.float32), b, a)


def extract_channel(x, d, offset_hz, n_abs0):
    """Mix channel at offset_hz to baseband, filter, decimate.  n_abs0 = absolute index of x[0]."""
    n = np.arange(len(x), dtype=np.float64) + n_abs0
    lo = np.exp(-2j * np.pi * ((offset_hz * n) % d.rate) / d.rate).astype(np.complex64)
    y = signal.upfirdn(d.ch_taps, x * lo, up=1, down=d.decim)
    return y.astype(np.complex64)


def discriminate(y, d):
    ph = np.angle(y[1:] * np.conj(y[:-1]))
    return (ph * d.ch_rate / (2 * np.pi * FM_DEVIATION)).astype(np.float32)


def to_audio(fm, d):
    au = signal.upfirdn(d.au_taps, fm, up=d.up, down=d.down)
    return signal.lfilter(d.deemph_b, d.deemph_a, au).astype(np.float32)


def demod(x, d, offset_hz, n_abs0=0):
    """IQ segment -> 48 kHz mono audio (not delay-trimmed)."""
    return to_audio(discriminate(extract_channel(x, d, offset_hz, n_abs0), d), d)


def demod_aligned(x, d, offset_hz, n_abs0, n_use0, n_use1):
    """Audio for RF samples [n_use0, n_use1) (absolute indices), delay-compensated.

    x must start at absolute index n_abs0 <= n_use0 - preroll and extend past
    n_use1 + group delay; returns exactly round((n_use1-n_use0)*48k/fs) samples.
    """
    au = demod(x, d, offset_hz, n_abs0)
    gd = d.group_delay_s
    a0 = int(round(((n_use0 - n_abs0) / d.rate + gd) * AUDIO_RATE))
    n_out = int(round((n_use1 - n_use0) / d.rate * AUDIO_RATE))
    seg = au[a0:a0 + n_out]
    if len(seg) < n_out:
        raise ValueError("segment too short for requested span + group delay")
    return seg
