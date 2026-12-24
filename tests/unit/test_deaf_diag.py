"""SIMULATED data only: deaf-sample diagnostics (analysis/deaf.py)."""
import numpy as np
import pytest

from deltabox.analysis import deaf

BUF = 16384
RATE = 1_024_000


def noise_u8(n_bytes, sigma, rng, tone_hz=None):
    z = sigma * (rng.standard_normal(n_bytes // 2) + 1j * rng.standard_normal(n_bytes // 2))
    if tone_hz is not None:
        z += 40 * np.exp(2j * np.pi * tone_hz * np.arange(n_bytes // 2) / RATE)
    a = np.empty(n_bytes)
    a[0::2], a[1::2] = z.real, z.imag
    return np.clip(np.round(a + 127.4), 0, 255).astype(np.uint8)


def floor_u8(n_bytes, rng, p127=0.74):
    return np.where(rng.random(n_bytes) < p127, 127, 128).astype(np.uint8)


def timeline(n_bufs, t0=10.0):
    b = np.arange(1, n_bufs + 1) * BUF
    t = t0 + b / 2 / RATE + 0.0005
    return b, t


def run_classify(raw, ref_floor, cb=None, ref_same=None):
    b, t = cb if cb is not None else timeline(len(raw) // BUF)
    tab = deaf.buffer_table(raw, b)
    rep = deaf.repeated_buffers(tab)
    ks = list(range(len(tab)))
    replay, chance = deaf.replay_score(raw, tab, ks[1:])
    cont = deaf.continuity(b, t, RATE, t[0], t[-1], BUF)
    return deaf.classify(deaf.component_stats(raw), cont, len(rep), replay, chance, ref_floor, ref_same)


def test_component_stats_on_midscale_pair():
    s = deaf.component_stats(floor_u8(BUF * 4, np.random.default_rng(0)))
    assert s["unique_values"] == 2
    assert s["pct_iq_both_127_128"] == 100.0
    assert s["rms_i"] == pytest.approx(0.44, abs=0.02)
    assert s["power_dbfs"] < -45


def test_station_excess_separates_tone_from_noise():
    rng = np.random.default_rng(1)
    assert deaf.station_excess_db(noise_u8(BUF * 8, 3, rng, tone_hz=150_000)) > 20
    assert deaf.station_excess_db(noise_u8(BUF * 8, 3, rng)) < 10


def test_fresh_midscale_far_below_reference_is_adc_floor():
    label, why = run_classify(floor_u8(BUF * 20, np.random.default_rng(2)), ref_floor=5.0)
    assert label == "ADC_FLOOR", why


def test_quiet_noise_near_reference_is_normal_no_station():
    label, why = run_classify(noise_u8(BUF * 20, 4.0, np.random.default_rng(3)), ref_floor=5.0)
    assert label == "NORMAL_NO_STATION", why


def test_quiet_noise_where_station_was_seen_is_not_called_normal():
    ref = {"rms": 20.0, "station_excess_db": 30.0}
    label, _ = run_classify(noise_u8(BUF * 20, 4.0, np.random.default_rng(4)), ref_floor=5.0, ref_same=ref)
    assert label == "AMBIGUOUS"


def test_repeated_buffers_are_stale():
    rng = np.random.default_rng(5)
    one = floor_u8(BUF, rng)
    raw = np.concatenate([floor_u8(BUF * 5, rng)] + [one] * 6)
    label, why = run_classify(raw, ref_floor=5.0)
    assert label == "STALE_OR_MISSING" and any("identical" in w for w in why)


def test_constant_filler_is_stale():
    raw = np.full(BUF * 10, 127, np.uint8)
    label, _ = run_classify(raw, ref_floor=5.0)
    assert label == "STALE_OR_MISSING"


def test_partial_replay_detected():
    rng = np.random.default_rng(6)
    base = floor_u8(BUF, rng)
    bufs = [floor_u8(BUF, rng) for _ in range(4)]
    near = base.copy(); near[:100] = 128            # replayed with a few bytes changed -> not hash-identical
    raw = np.concatenate(bufs + [base, near])
    label, why = run_classify(raw, ref_floor=5.0)
    assert label == "STALE_OR_MISSING" and any("replay" in w for w in why)


def test_byte_deficit_is_missing():
    raw = floor_u8(BUF * 20, np.random.default_rng(7))
    b, t = timeline(20)
    t = t[0] + (t - t[0]) * 1.10                   # arrivals spread 10 % too slowly -> bytes missing
    label, why = run_classify(raw, ref_floor=5.0, cb=(b, t))
    assert label == "STALE_OR_MISSING" and any("deficit" in w for w in why)


def test_no_reference_is_ambiguous():
    label, _ = run_classify(floor_u8(BUF * 10, np.random.default_rng(8)), ref_floor=None)
    assert label == "AMBIGUOUS"


def test_midscale_but_reference_also_near_floor_is_ambiguous():
    """At very low gain the receiver's own quiet level can sit near mid-scale too: no strong claim."""
    label, _ = run_classify(floor_u8(BUF * 10, np.random.default_rng(9)), ref_floor=0.6)
    assert label == "AMBIGUOUS"


def test_visible_station_is_never_adc_floor_or_no_station():
    """Under-gained but live: tiny variance yet a station peak -> AMBIGUOUS, not deaf, not empty."""
    s = deaf.component_stats(floor_u8(BUF * 10, np.random.default_rng(10)))
    s["station_excess_db"] = 18.0
    cont = {"buffers": 10, "uniform_sizes": True, "throughput_ratio": 1.0, "max_gap_ms": 8, "nominal_buffer_ms": 8}
    label, why = deaf.classify(s, cont, 0, 0.6, 0.6, 5.0)
    assert label == "AMBIGUOUS" and any("RF is present" in w for w in why)


def test_same_frequency_reference_alone_can_establish_floor():
    """Receiver-wide quiet level is itself low (very low gain), but this frequency was 20 dB stronger when healthy."""
    s = deaf.component_stats(floor_u8(BUF * 10, np.random.default_rng(11)))
    s["station_excess_db"] = 3.0
    cont = {"buffers": 10, "uniform_sizes": True, "throughput_ratio": 1.0, "max_gap_ms": 8, "nominal_buffer_ms": 8}
    label, _ = deaf.classify(s, cont, 0, 0.6, 0.6, 0.6, {"rms": 5.0, "station_excess_db": 30.0})
    assert label == "ADC_FLOOR"


def test_small_jitter_is_not_missing_data():
    raw = floor_u8(BUF * 60, np.random.default_rng(12))
    b, t = timeline(60)
    t = t + np.random.default_rng(13).uniform(0, 0.002, len(t))     # 0-2 ms delivery jitter
    label, why = run_classify(raw, ref_floor=5.0, cb=(b, t))
    assert label == "ADC_FLOOR", why
