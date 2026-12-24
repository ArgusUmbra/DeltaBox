"""SIMULATED IQ only: FM channelizer / demodulator correctness."""
import numpy as np
import pytest

from deltabox.dsp import fm


def fm_tone(rate, n, offset, tone_hz, dev=75_000, phase0=0.0):
    t = np.arange(n) / rate
    inst = offset + dev * np.sin(2 * np.pi * tone_hz * t)
    return np.exp(1j * (phase0 + 2 * np.pi * np.cumsum(inst) / rate)).astype(np.complex64)


def dominant_hz(audio, rate=fm.AUDIO_RATE):
    a = audio[len(audio) // 4:]
    sp = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    return np.fft.rfftfreq(len(a), 1 / rate)[np.argmax(sp)]


@pytest.mark.parametrize("rate", [1_024_000, 2_048_000, 2_400_000])
def test_selects_correct_channel_among_neighbours(rate):
    n = rate // 5
    x = fm_tone(rate, n, 200_000, 1000) + fm_tone(rate, n, -200_000, 3000) + 0.5 * fm_tone(rate, n, 0, 5000)
    d = fm.design(rate)
    assert dominant_hz(fm.demod(x, d, 200_000)) == pytest.approx(1000, abs=10)
    assert dominant_hz(fm.demod(x, d, -200_000)) == pytest.approx(3000, abs=10)


def test_100khz_neighbour_positions_differ_but_both_demodulate():
    """Positions 100 kHz apart on one station: the off-centre one is an
    attenuated/distorted copy - the channelizer must still produce it (no skipping)."""
    rate = 1_024_000
    x = fm_tone(rate, rate // 4, 0, 1000, dev=30_000)
    d = fm.design(rate)
    on = fm.demod(x, d, 0)
    off = fm.demod(x, d, 100_000)
    assert len(on) == len(off) and np.isfinite(off).all()
    assert dominant_hz(on) == pytest.approx(1000, abs=10)


def test_noise_only_channel_produces_noise_not_silence():
    rng = np.random.default_rng(0)
    rate = 1_024_000
    x = (rng.standard_normal(rate // 4) + 1j * rng.standard_normal(rate // 4)).astype(np.complex64)
    a = fm.demod(x, fm.design(rate), 150_000)
    assert a[2000:].std() > 0.05       # off-station hiss is preserved


def test_amplitude_calibration_full_deviation():
    rate = 2_048_000
    x = fm_tone(rate, rate // 4, 0, 400, dev=fm.FM_DEVIATION)
    d = fm.design(rate, deemph_tau=1e-9)            # effectively no de-emphasis
    a = fm.demod(x, d, 0)[5000:]
    assert a.max() == pytest.approx(1.0, abs=0.05)


def test_mixer_phase_continuity_across_segments():
    rate = 1_024_000
    x = fm_tone(rate, 200_000, 120_000, 700)
    d = fm.design(rate)
    whole = fm.extract_channel(x, d, 120_000, 0)
    part = fm.extract_channel(x[80_000:], d, 120_000, 80_000)
    k = 80_000 // d.decim
    m = len(d.ch_taps)
    np.testing.assert_allclose(part[m:5000], whole[k + m:k + 5000], rtol=1e-3, atol=1e-3)


def test_demod_aligned_length_and_delay():
    rate = 1_024_000
    d = fm.design(rate)
    n = rate // 2
    # frequency step at known sample: 1 kHz tone then 3 kHz tone
    x = np.concatenate([fm_tone(rate, n // 2, 0, 1000), fm_tone(rate, n // 2, 0, 3000)])
    pre = int(0.01 * rate)
    a = fm.demod_aligned(x, d, 0, 0, pre, n // 2)
    assert len(a) == round((n // 2 - pre) / rate * fm.AUDIO_RATE)
    b = fm.demod_aligned(x, d, 0, 0, n // 2, n - int(0.01 * rate))
    assert dominant_hz(a) == pytest.approx(1000, abs=10)
    assert dominant_hz(b) == pytest.approx(3000, abs=10)
    assert d.group_delay_s < 0.002
