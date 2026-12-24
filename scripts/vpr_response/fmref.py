"""Python port of the app's FM demodulator (android m2/Dsp.kt FmDemod + Dsp.lowPass), float64, and of the M4 audio
quantisation (m4/Vad.kt quantise16 + M4AudioRecorder int16 conversion).

FmDemod, per valid run that starts from reset (the app resets in silence() after every muted span and on a dropped
DSP chunk, so every valid run of the audio index starts from reset):
  x = (u8 - 127.5) / 127.5 for I and Q
  31-tap low-pass h1 (cutoff min(channel / inRate, 0.45)); output every d1-th input (inputs d1-1, 2 d1-1, ...),
      y[n] = sum_t h1[t] x[n - 30 + t], zero history
  discriminator: f = atan2(Im(z conj z_prev), Re(z conj z_prev)) * midRate / (2 pi deviation), z_prev(-1) = 1 + 0j
  de-emphasis de = (1 - a) f + a de_prev, a = exp(-1 / (midRate * tau)); DC blocker y = de - de_prev + r y_prev,
      r = exp(-2 pi 20 / midRate)
  63-tap low-pass h2 (cutoff min(audio / midRate, 0.45)); output every d2-th mid sample
  the first warmup = (31 // d1 + 63) // d2 + 2 outputs after a reset are 0 (muted); others clamped to [-1, 1] -> float32
int16 written by M4AudioRecorder: s = Math.round(quantise16(v) * 32767f) = floor(float32(v) * 32767f + 0.5)
(Java Math.round on float; quantise16 is idempotent on its own output).
"""
import math

import numpy as np
from scipy.signal import lfilter

VERSION = "fmref/1 (port of android FmDemod, 0.4.7-w1 source d8e8488)"


def low_pass(taps, cutoff):
    assert taps % 2 == 1 and 0 < cutoff < 0.5
    m = (taps - 1) // 2
    h = np.empty(taps)
    for i in range(taps):
        n = i - m
        sinc = 2 * cutoff if n == 0 else math.sin(2 * math.pi * cutoff * n) / (math.pi * n)
        h[i] = sinc * (0.54 - 0.46 * math.cos(2 * math.pi * i / (taps - 1)))
    s = 0.0
    for v in h:                       # sequential sum, as DoubleArray.sum()
        s += v
    return h / s


class FmParams:
    def __init__(self, in_rate=1_024_000, d1=4, d2=8, channel_hz=100_000.0, deviation_hz=75_000.0,
                 deemphasis_us=75.0, audio_hz=15_000.0):
        self.in_rate, self.d1, self.d2 = in_rate, d1, d2
        self.channel_hz, self.deviation_hz, self.deemphasis_us, self.audio_hz = channel_hz, deviation_hz, deemphasis_us, audio_hz
        self.mid_rate = in_rate // d1
        self.audio_rate = self.mid_rate // d2
        self.h1 = low_pass(31, min(channel_hz / in_rate, 0.45))
        self.h2 = low_pass(63, min(audio_hz / self.mid_rate, 0.45))
        self.dc_r = math.exp(-2 * math.pi * 20.0 / self.mid_rate)
        self.de_a = math.exp(-1.0 / (self.mid_rate * deemphasis_us * 1e-6))
        self.gain = self.mid_rate / (2 * math.pi * deviation_hz)
        self.warmup = (len(self.h1) // d1 + len(self.h2)) // d2 + 2

    def to_map(self):
        return {"in_rate": self.in_rate, "d1": self.d1, "d2": self.d2, "channel_hz": self.channel_hz,
                "deviation_hz": self.deviation_hz, "deemphasis_us": self.deemphasis_us, "audio_hz": self.audio_hz,
                "audio_rate": self.audio_rate, "warmup_outputs": self.warmup}

    @classmethod
    def from_manifest(cls, manifest):
        c = manifest.get("config", {})
        return cls(in_rate=int(c.get("sample_rate", 1_024_000)), deemphasis_us=float(c.get("deemphasis_us", 75.0)))


def demod_run(iq_u8, p: FmParams):
    """float64 audio of one valid run of u8 I/Q bytes that starts from reset (len even); returns the float outputs
    exactly as FmDemod.process would produce them over the whole run (muted warm-up included as 0.0)"""
    b = np.asarray(iq_u8, dtype=np.float64)
    if len(b) % 2:
        raise ValueError("odd byte count")
    return _demod((b[0::2] - 127.5) / 127.5, (b[1::2] - 127.5) / 127.5, p)


def demod_complex(z, p: FmParams):
    """the same demodulator on complex baseband samples already normalised like the app's u8 conversion (used for
    derived channels, e.g. a capture shifted by an adjacent-channel offset); never applied to source-of-record audio"""
    z = np.asarray(z)
    return _demod(z.real.astype(np.float64), z.imag.astype(np.float64), p)


def iq_to_complex(iq_u8):
    b = np.asarray(iq_u8, dtype=np.float64)
    return (b[0::2] - 127.5) / 127.5 + 1j * (b[1::2] - 127.5) / 127.5


def _demod(xi, xq, p: FmParams):
    n = len(xi)
    if n < p.d1:
        return np.zeros(0)
    h1r = p.h1[::-1]
    si = np.convolve(xi, h1r)[:n][p.d1 - 1::p.d1]
    sq = np.convolve(xq, h1r)[:n][p.d1 - 1::p.d1]
    li = np.concatenate(([1.0], si[:-1]))
    lq = np.concatenate(([0.0], sq[:-1]))
    re = si * li + sq * lq
    im = sq * li - si * lq
    f = np.arctan2(im, re) * p.gain
    de = lfilter([1 - p.de_a], [1, -p.de_a], f)
    dc = lfilter([1.0, -1.0], [1.0, -p.dc_r], de)
    m = len(dc)
    a = np.convolve(dc, p.h2[::-1])[:m][p.d2 - 1::p.d2]
    out = np.clip(a, -1.0, 1.0)
    out[:p.warmup] = 0.0
    return out


def to_int16(v):
    """M4AudioRecorder int16 of float outputs: floor(float32(v) * 32767f + 0.5)"""
    v32 = np.clip(np.asarray(v, dtype=np.float32), np.float32(-1), np.float32(1))
    p = (v32 * np.float32(32767)).astype(np.float64)
    return np.floor(p + 0.5).astype(np.int16)
