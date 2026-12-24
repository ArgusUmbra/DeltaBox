"""Synthetic IQ for the fragment_class/2 tests (011A-M1.3): receiver noise, FM broadcasts with and without a stereo
pilot, an IBOC-like hybrid host (FM plus flat digital sidebands 129.4-198.4 kHz either side) and narrowband tones.
Levels are in dB relative to the receiver-noise power inside 150 kHz (the FM channel), at 1.024 MS/s, unit noise."""
import numpy as np
from scipy import signal

RATE = 1_024_000
NOISE_BW = 150_000.0


def noise(n, rng, sigma=1.0):
    return (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * sigma / np.sqrt(2)


def _amp(level_db, sigma=1.0):
    return np.sqrt(10 ** (level_db / 10) * sigma ** 2 * NOISE_BW / RATE)


def _audio(n, rng, rate=RATE):
    b, a = signal.butter(4, 15_000 / (rate / 2))
    x = signal.lfilter(b, a, rng.standard_normal(n))
    return x / (np.abs(x).max() + 1e-12)


def fm(n, rng, off, level_db, pilot=True, dev=75_000.0):
    t = np.arange(n) / RATE
    comp = 0.9 * _audio(n, rng) + (0.1 * np.cos(2 * np.pi * 19_000 * t) if pilot else 0.0)
    ph = 2 * np.pi * off * t + 2 * np.pi * dev * np.cumsum(comp) / RATE
    return _amp(level_db) * np.exp(1j * ph)


def sidebands(n, rng, host_off, level_db, inner=129_361.0, outer=198_402.0):
    """flat complex noise in host_off +- [inner, outer]; level_db is the power in one sideband relative to noise in
    150 kHz scaled to the sideband width"""
    Z = np.fft.fft(noise(n, rng))
    f = np.fft.fftfreq(n, 1 / RATE)
    d = np.abs(f - host_off)
    Z[(d < inner) | (d > outer)] = 0
    x = np.fft.ifft(Z)
    return x / np.sqrt(np.mean(np.abs(x) ** 2)) * _amp(level_db) * np.sqrt(2 * (outer - inner) / NOISE_BW)


def iboc_host(n, rng, host_off, fm_db=20.0, sb_db=0.0):
    return fm(n, rng, host_off, fm_db) + sidebands(n, rng, host_off, sb_db)


def tone(n, off, level_db):
    return _amp(level_db) * np.exp(2j * np.pi * off * np.arange(n) / RATE)


def to_u8(z, scale=0.05):
    """complex IQ -> interleaved u8 the way the RTL-SDR stores it (127.5 +- 127.5)"""
    out = np.empty(2 * len(z), dtype=np.uint8)
    out[0::2] = np.clip(np.round(127.5 + 127.5 * scale * z.real), 0, 255)
    out[1::2] = np.clip(np.round(127.5 + 127.5 * scale * z.imag), 0, 255)
    return out
