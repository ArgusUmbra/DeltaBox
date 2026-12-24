"""SIMULATED IQ only: validates the settling detector against known ground truth."""
import numpy as np
import pytest

from deltabox.dsp.settle import analyze_retunes

RATE = 1_024_000


def fm_carrier(n, offset_hz, rng, dev_hz=60_000):
    audio = np.convolve(rng.standard_normal(n), np.ones(200) / 200, mode="same")
    audio /= np.abs(audio).max() + 1e-9
    phase = 2 * np.pi * np.cumsum(offset_hz + dev_hz * audio) / RATE
    return np.exp(1j * phase)


def to_u8(z):
    iq = np.empty(2 * len(z))
    iq[0::2], iq[1::2] = z.real, z.imag
    return np.clip(np.round(iq + 127.4), 0, 255).astype(np.uint8)


def build(seg_spec, rng, transient_s=0.002, latency_min=0.0003):
    """seg_spec: list of (duration_s, [(offset_hz, amp), ...]); a transient precedes each new segment."""
    parts, switch_n = [], []
    n = 0
    for k, (dur, carriers) in enumerate(seg_spec):
        m = int(dur * RATE)
        z = 3 * (rng.standard_normal(m) + 1j * rng.standard_normal(m))
        for off, amp in carriers:
            z = z + amp * fm_carrier(m, off, rng)
        if k:
            t = int(transient_s * RATE)
            z[:t] = 25 * (rng.standard_normal(t) + 1j * rng.standard_normal(t))
            switch_n.append(n)
        parts.append(z)
        n += m
    z = np.concatenate(parts)
    raw = to_u8(z)
    T0 = 100.0
    buf = 16384
    cb_bytes = np.arange(buf, len(raw) + 1, buf)
    cb_time = T0 + cb_bytes / 2 / RATE + latency_min + rng.exponential(0.0008, len(cb_bytes))
    return raw, cb_bytes, cb_time, switch_n, T0


def rows_for(switch_n, T0, api_s=0.050, lead_s=0.040):
    """Command starts lead_s before the RF switch; returns at start+api_s."""
    rows = [{"seq": 0, "test": "sim", "from_hz": 0, "to_hz": 0, "step_hz": 0, "api_ms": 0, "pll_not_locked": False,
             "t_start": T0 - 1.0, "t_end": T0 + 0.001}]
    for i, n in enumerate(switch_n):
        ts = T0 + n / RATE - lead_s
        rows.append({"seq": i + 1, "test": "sim", "from_hz": i, "to_hz": i + 1, "step_hz": 1, "api_ms": api_s * 1e3,
                     "pll_not_locked": False, "t_start": ts, "t_end": ts + api_s})
    last = rows[-1]["t_start"]
    rows.append(dict(rows[-1], seq=len(rows), t_start=last + 10, t_end=last + 10.05))
    return rows


def test_detects_known_switch_time():
    rng = np.random.default_rng(1)
    spec = [(0.3, [(200_000, 30), (-250_000, 12)]),
            (0.3, [(100_000, 30), (-350_000, 12)]),
            (0.3, [(300_000, 20), (-150_000, 30)])]
    raw, b, t, sw, T0 = build(spec, rng)
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001   # next command at end of capture
    res = analyze_retunes(raw, b, t, RATE, rows)
    ok = [r for r in res if r["status"] == "ok"]
    assert len(ok) == 2
    for r in ok:
        truth_ms = 40.0 + 2.0       # lead + transient after command start
        # conservative bias: >= truth - one frame, <= truth + L_min + jitter + 2 frames
        assert truth_ms - 0.6 <= r["valid_from_start_ms"] <= truth_ms + 1.6, r
        assert r["old_last_from_start_ms"] <= 40.0 + 0.6
        assert r["gap_ms"] >= 1.0


def test_noise_only_windows_are_indeterminate():
    rng = np.random.default_rng(2)
    spec = [(0.3, []), (0.3, []), (0.3, [])]
    raw, b, t, sw, T0 = build(spec, rng)
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001
    res = analyze_retunes(raw, b, t, RATE, rows)
    assert all(r["status"].startswith("indeterminate") for r in res), [r["status"] for r in res]


@pytest.mark.parametrize("transient_ms", [0.0, 5.0, 15.0])
def test_transient_length_tracks_truth(transient_ms):
    rng = np.random.default_rng(3)
    spec = [(0.3, [(200_000, 30)]), (0.3, [(-200_000, 30), (50_000, 10)])]
    raw, b, t, sw, T0 = build(spec, rng, transient_s=transient_ms / 1e3)
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001
    r = analyze_retunes(raw, b, t, RATE, rows)[0]
    assert r["status"] == "ok"
    assert 40 + transient_ms - 0.6 <= r["valid_from_start_ms"] <= 40 + transient_ms + 1.6


def test_nonstationary_modulation_does_not_delay_valid_time():
    """Regression: real programme audio changes deviation over tens of ms; the v1
    absolute-threshold detector reported ~60 ms late settling on hardware data."""
    rng = np.random.default_rng(4)
    raw, b, t, sw, T0 = build([(0.3, [(200_000, 30), (-300_000, 20)]), (0.3, [(100_000, 30), (-400_000, 20)])], rng)
    z = (raw[0::2].astype(float) - 127.4) + 1j * (raw[1::2].astype(float) - 127.4)
    # re-synthesise segment B: noise-like programme audio, deviation ramping 30 -> 70 kHz across the dwell
    n0, m = sw[0] + int(0.002 * RATE), int(0.298 * RATE)
    k = np.arange(m)
    dev = 30_000 + 40_000 * k / m
    audio = np.convolve(rng.standard_normal(m), np.ones(200) / 200, mode="same")
    audio /= np.abs(audio).max()
    zb = 30 * np.exp(1j * 2 * np.pi * np.cumsum(100_000 + dev * audio) / RATE) +         20 * np.exp(1j * 2 * np.pi * np.cumsum(-400_000 + 0.5 * dev * audio) / RATE)
    z[n0:n0 + m] = zb + 3 * (rng.standard_normal(m) + 1j * rng.standard_normal(m))
    raw = to_u8(z)
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001
    r = analyze_retunes(raw, b, t, RATE, rows)[0]
    assert r["status"] == "ok"
    assert 42 - 0.6 <= r["valid_from_start_ms"] <= 42 + 1.6, r
    assert r["freq_aligned_from_start_ms"] <= 42 + 12, r     # 10 ms averaging window


def test_frequency_glide_is_reported_by_alignment_check():
    """A carrier that lands 20 kHz off and glides in (tau 8 ms) must show a later freq-aligned time."""
    rng = np.random.default_rng(5)
    raw, b, t, sw, T0 = build([(0.3, [(250_000, 30)]), (0.3, [(-100_000, 30), (300_000, 15)])], rng)
    z = (raw[0::2].astype(float) - 127.4) + 1j * (raw[1::2].astype(float) - 127.4)
    n0, m = sw[0] + int(0.002 * RATE), int(0.298 * RATE)
    k = np.arange(m)
    err = 20_000 * np.exp(-k / RATE / 0.008)
    z[n0:n0 + m] = (30 * np.exp(1j * 2 * np.pi * np.cumsum(-100_000 + err) / RATE)
                    + 15 * np.exp(1j * 2 * np.pi * np.cumsum(300_000 + err) / RATE)
                    + 3 * (rng.standard_normal(m) + 1j * rng.standard_normal(m)))
    raw = to_u8(z)
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001
    r = analyze_retunes(raw, b, t, RATE, rows)[0]
    assert r["status"] == "ok"
    # command starts 40 ms before the switch, transient 2 ms; 10 ms averaging -> allow -6/+12 ms
    tol_khz = r["freq_tol_hz"] / 1e3
    t_truth = 1e3 * 0.008 * np.log(20 / tol_khz)       # when |err| drops below the reported tolerance
    assert r["freq_aligned_from_start_ms"] >= 42 + t_truth - 6, r
    assert r["freq_aligned_from_start_ms"] <= 42 + t_truth + 12, r
    assert abs(r["freq_resid_hz_median"]) <= 1000


def test_live_to_deaf_retune_is_never_high_confidence():
    """Phase 1 found receivers that go 'deaf' (no RF at the ADC) after a retune. Spectrally a
    live->deaf change is very separable, so the detector alone would call it settled."""
    from deltabox.cli_ext import is_high_confidence
    rng = np.random.default_rng(6)
    raw, b, t, sw, T0 = build([(0.3, [(200_000, 30), (-250_000, 12)]), (0.3, [])], rng)
    n0 = 2 * (sw[0] + int(0.002 * RATE))
    floor = rng.choice(np.array([127, 128], np.uint8), size=len(raw) - n0)   # ADC idle: ~0.5 per component
    raw = raw.copy(); raw[n0:] = floor
    rows = rows_for(sw, T0)
    rows[-1]["t_start"] = T0 + len(raw) / 2 / RATE - 0.001
    r = analyze_retunes(raw, b, t, RATE, rows)[0]
    assert r["b_rms"] < 0.62 <= r["a_rms"]
    assert not is_high_confidence(r)
