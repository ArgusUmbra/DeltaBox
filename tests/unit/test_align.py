"""SIMULATED data only: Phase 3 Task 002B delay / CFO / drift estimators against exact ground truth.

Signals come from deltabox.dsp.fmsim (closed-form FM phase), so every delay, fractional delay and
sample-rate offset below is exact.  Tolerances are stated per test and were fixed before any
hardware recording was analysed.  Deterministic seeds; signals <= 2 s at 512 kS/s.
"""
import numpy as np
import pytest

from deltabox.dsp import align as A
from deltabox.dsp import fmsim as S

FS = 512_000
SEARCH = 0.020
M = int(SEARCH * FS)


def pair(dur=1.0, delay_samples=0.0, rate_ppm=0.0, cfo=0.0, phase0=0.0, snr=20.0, paths=((0.0, 1.0),),
         drops_s=(), drops_r=(), seed=1, seed_s=None, prog_kw=None):
    """Reference and surveillance with s[n] ~ r[n + D(n)], D(n) = delay_samples + n (1/(1+e) - 1)."""
    n = int(dur * FS)
    pr = S.program(seed, **(prog_kw or {}))
    ps = pr if seed_s is None else S.program(seed_s, **(prog_kw or {}))
    r = S.receive(pr, n, FS, snr_db=snr, seed=100 + seed, drops=drops_r)
    s = S.receive(ps, n, FS, start_s=delay_samples / FS, rate_ppm=rate_ppm, cfo_hz=cfo, phase0=phase0, paths=paths,
                  snr_db=snr, seed=200 + seed, drops=drops_s)
    return s, r


def disc_all(s, r):
    ds, dr = A.discriminator(s, FS), A.discriminator(r, FS)
    return ds, dr, A.highpass(ds, FS), A.highpass(dr, FS)


def coarse(s, r, win=0.2, block=0.05):
    ds, dr, dsh, drh = disc_all(s, r)
    return A.track_coarse(s, r, ds, dr, dsh, drh, FS, win, SEARCH, block, (0, len(s)), (0, len(r)))


def true_delay(delay_samples, rate_ppm, n):
    return delay_samples + n * (1 / (1 + rate_ppm * 1e-6) - 1)


# --- positive controls ---------------------------------------------------------------------------------
@pytest.mark.parametrize("D,cfo", [(2457.37, 137.0), (-3738.81, -61.5), (0.42, 0.0)])
def test_integer_fractional_delay_and_cfo_recovered(D, cfo):
    """Tolerance: delay +-0.03 samples (59 ns at 512 kS/s), CFO +-0.5 Hz, every window confident."""
    s, r = pair(dur=0.9, delay_samples=D, cfo=cfo, phase0=1.1)
    rows = coarse(s, r)
    assert rows and all(w["confident"] for w in rows)
    for w in rows:
        assert w["disc_lag"] == round(D) or abs(w["disc_lag"] - D) <= 1
        assert w["delay"] == pytest.approx(D, abs=0.03)
        assert w["disc_cfo_hz"] == pytest.approx(cfo, abs=0.5)
        assert w["disc_status"] in ("confident", "weak")          # discriminator not contradicting


def test_rate_offset_and_initial_phase_recovered_by_tracking():
    """+1.5 ppm relative rate over 2 s (3 samples of drift).  Tolerance: slope +-0.05 ppm, phase +-0.1 rad,
    fine-track residual RMS < 0.03 samples."""
    D0, ppm, cfo, ph = 1234.6, -1.5, 42.0, -2.0           # surveillance clock 1.5 ppm fast -> D grows
    s, r = pair(dur=2.0, delay_samples=D0, rate_ppm=ppm, cfo=cfo, phase0=ph)
    rows = coarse(s, r, win=0.25)
    ok = [w for w in rows if w["confident"]]
    a, b, keep, sig = A.robust_line([w["t_s"] for w in ok], [w["delay"] for w in ok])
    assert b / FS * 1e6 == pytest.approx(1.5, abs=0.05)
    cfo0 = float(np.median([w["disc_cfo_hz"] for w in ok]))
    fine = A.track_fine(s, r, FS, cfo0, lambda t: a + b * t, 0.05, (0, len(s)), (0, len(r)))
    res = [f["delay"] - true_delay(D0, ppm, f["t_s"] * FS) for f in fine]
    assert np.sqrt(np.mean(np.square(res))) < 0.03
    t = np.array([f["t_s"] for f in fine])
    ph_un = np.unwrap([f["rho_phase"] for f in fine])
    slope, icpt = np.polyfit(t, ph_un, 1)
    assert cfo0 + slope / (2 * np.pi) == pytest.approx(cfo, abs=0.05)
    # truth: phase of s conj(r) at alignment = phase0 + 2 pi cfo t_s(n), t_s(0) = D0/FS
    want = ph + 2 * np.pi * cfo * D0 / FS
    assert np.angle(np.exp(1j * (icpt - want))) == pytest.approx(0, abs=0.1)


def test_acquisition_above_fm_threshold_and_fails_safe_below_it():
    """10 dB SNR per receiver: 200 ms windows confident, delay within +-0.05 samples.  0 dB (below the FM
    discriminator threshold): acquisition must FAIL SAFE - no window may be reported confident."""
    s, r = pair(dur=0.9, delay_samples=777.25, cfo=20.0, snr=10.0)
    rows = coarse(s, r)
    assert all(w["confident"] for w in rows)
    assert all(abs(w["delay"] - 777.25) < 0.05 for w in rows)
    s, r = pair(dur=0.9, delay_samples=777.25, cfo=20.0, snr=0.0)
    assert not any(w["confident"] for w in coarse(s, r))


def test_weak_separable_echo_does_not_displace_direct_path_and_is_the_second_peak():
    """Echo at -8 dB, 50 us later (25.6 lags, outside the main-lobe exclusion): main lag = direct path,
    the echo is the reported second peak (ratio ~0.4)."""
    s, r = pair(dur=0.9, delay_samples=500.0, paths=((0.0, 1.0), (50e-6, 0.4)))
    rows = coarse(s, r)
    assert all(w["confident"] for w in rows)
    assert all(abs(w["delay"] - 500.0) < 0.05 for w in rows)
    assert all(abs(w["cx_second_lag"] - (500 - 50e-6 * FS)) <= 1 for w in rows)
    assert all(0.3 < w["cx_second_ratio"] < 0.5 for w in rows)


def test_strong_separable_echo_is_flagged_and_strongest_peak_is_not_assumed_direct():
    """Echo 2 dB STRONGER than the direct path, 50 us later: the strongest peak is the echo, and the
    result is never reported confident (status ambiguous or weak: second/main = 1/1.26 ~ 0.8, the threshold
    region); the weaker direct path remains visible as the second peak."""
    s, r = pair(dur=0.9, delay_samples=500.0, paths=((0.0, 1.0), (50e-6, 1.26)))
    rows = coarse(s, r)
    assert all(abs(w["cx_lag"] - (500 - 50e-6 * FS)) <= 1 for w in rows)
    assert all(w["cx_status"] in ("ambiguous", "weak") and not w["confident"] for w in rows)
    assert all(abs(w["cx_second_lag"] - 500) <= 3 for w in rows)


def test_strong_close_echo_merges_with_main_lobe_and_fails_safe():
    """Echo +2 dB at 20 us (10 lags, inside the main-lobe exclusion): peaks merge, the lag is biased,
    and the window must NOT be reported confident (resolution limit, documented)."""
    s, r = pair(dur=0.9, delay_samples=500.0, paths=((0.0, 1.0), (20e-6, 1.26)))
    assert not any(w["confident"] for w in coarse(s, r))


def test_discontinuities_detected_with_size_sign_and_location():
    """37 samples lost by surveillance at 0.55 s, 11 lost by reference at 1.12 s (2 s capture).
    Tolerance: both found by 50 ms tracking, size +-0.1 samples, located within one window."""
    s, r = pair(dur=2.0, delay_samples=300.0, drops_s=[(int(0.55 * FS), 37)], drops_r=[(int(1.12 * FS), 11)])
    fine = A.track_fine(s, r, FS, 0.0, lambda t: 300.0, 0.05, (0, len(s)), (0, len(r)), half=128)
    ok = [f for f in fine if f["status"] == "confident"]
    steps = A.detect_steps([f["t_s"] for f in ok], [f["delay"] for f in ok])
    assert len(steps) == 2
    s1, s2 = steps
    assert s1["size"] == pytest.approx(37, abs=0.1) and s1["lost_by"] == "surveillance"
    assert s1["t_before"] <= 0.55 + 0.05 and s1["t_after"] >= 0.55 - 0.05
    assert s2["size"] == pytest.approx(-11, abs=0.1) and s2["lost_by"] == "reference"
    assert s2["t_before"] <= 1.12 - 300 / FS + 0.05 and s2["t_after"] >= 1.12 - 300 / FS - 0.05


def test_gradual_drift_is_not_reported_as_steps():
    s, r = pair(dur=2.0, delay_samples=300.0, rate_ppm=-2.0)
    fine = A.track_fine(s, r, FS, 0.0, lambda t: 300.0 + 2e-6 * FS * t, 0.05, (0, len(s)), (0, len(r)))
    ok = [f for f in fine if f["status"] == "confident"]
    assert A.detect_steps([f["t_s"] for f in ok], [f["delay"] for f in ok]) == []


def test_end_to_end_from_uint8_with_dc_offset_and_station_offset():
    """Full chain at 1.024 MS/s: station at +200 kHz, DC offset, 8-bit quantisation, 31.4-sample delay
    (raw rate) -> channel extraction (decim 2) -> delay 15.7 channel samples (+-0.05), CFO +-0.5 Hz."""
    raw_fs, n = 1_024_000, 819_200
    pr = S.program(5)
    r = S.receive(pr, n, raw_fs, carrier_hz=200_000, snr_db=25, seed=1)
    s = S.receive(pr, n, raw_fs, start_s=31.4 / raw_fs, carrier_hz=200_000, cfo_hz=88.0, snr_db=25, seed=2)
    ur, us = S.to_u8(r, dc=(1.3, -0.8)), S.to_u8(s, dc=(-0.6, 0.9))
    xr, d = A.extract_stream(ur, 0, n, raw_fs, 200_000)
    xs, _ = A.extract_stream(us, 0, n, raw_fs, 200_000)
    assert d.ch_rate == FS and len(xr) == n // 2
    rows = coarse(xs, xr, win=0.2)
    assert rows and all(w["confident"] for w in rows)
    assert all(w["delay"] == pytest.approx(15.7, abs=0.05) for w in rows)
    assert all(w["disc_cfo_hz"] == pytest.approx(88.0, abs=0.5) for w in rows)


def test_chunked_extraction_equals_single_pass():
    raw_fs = 1_024_000
    u = S.to_u8(S.receive(S.program(9), 300_000, raw_fs, carrier_hz=200_000, snr_db=20))
    whole, _ = A.extract_stream(u, 0, 300_000, raw_fs, 200_000, chunk=1 << 20)
    parts, _ = A.extract_stream(u, 0, 300_000, raw_fs, 200_000, chunk=65_536)
    assert np.max(np.abs(whole - parts)) < 1e-3 * np.max(np.abs(whole))


def test_frac_shift_matches_exact_delayed_signal():
    pr = S.program(3)
    x = S.receive(pr, 8192, FS)
    y_true = S.receive(pr, 8192, FS, start_s=-0.37 / FS)          # x(n - 0.37)
    y = A.frac_shift(x, 0.37)
    sl = slice(256, -256)
    assert np.max(np.abs(y[sl] - y_true[sl])) < 0.02


def test_correction_improves_heldout_coherence_and_phase():
    """Drift + CFO + phase: model fitted on the first half, evaluated on the second half.
    Uncorrected/partial corrections stay incoherent; the full model reaches |rho| > 0.95 and keeps a
    stable phase (coherent gain > 0.95) on data it was not fitted to."""
    D0, ppm, cfo, ph = 2000.3, -3.0, 95.0, 0.7
    s, r = pair(dur=2.0, delay_samples=D0, rate_ppm=ppm, cfo=cfo, phase0=ph, snr=20.0)
    rows = [w for w in coarse(s, r, win=0.25) if w["confident"] and w["t_s"] < 1.0]
    a, b, _, _ = A.robust_line([w["t_s"] for w in rows], [w["delay"] for w in rows])
    cfo0 = float(np.median([w["disc_cfo_hz"] for w in rows]))
    fine = [f for f in A.track_fine(s, r, FS, cfo0, lambda t: a + b * t, 0.05, (0, len(s)), (0, len(r)))
            if f["t_s"] < 1.0]
    sl, ic = np.polyfit([f["t_s"] for f in fine], np.unwrap([f["rho_phase"] for f in fine]), 1)
    cfo1 = cfo0 + sl / (2 * np.pi)
    N = int(0.05 * FS)
    stage = {k: [] for k in ("none", "integer", "integer_cfo", "full")}
    for p in range(int(1.0 * FS), len(s) - N - 4096, N):
        D = a + b * (p + N / 2) / FS
        Li = int(round(a))
        stage["none"].append(A.coherence(s[p:p + N], r[p:p + N]))
        stage["integer"].append(A.coherence(s[p:p + N], r[p + Li:p + Li + N]))
        stage["integer_cfo"].append(A.coherence(A.cfo_rotate(s[p:p + N], p, cfo0, FS), r[p + Li:p + Li + N]))
        sc, ra = A.corrected_block(s, r, p, N, D, cfo1, ic, FS)
        stage["full"].append(A.coherence(sc, ra))
    med = {k: float(np.median(np.abs(v))) for k, v in stage.items()}
    full = np.array(stage["full"])
    assert med["none"] < 0.05 and med["integer"] < 0.2
    assert med["full"] > 0.95 and med["full"] > med["integer_cfo"]
    assert abs(full.mean()) / np.abs(full).mean() > 0.95
    assert np.max(np.abs(np.angle(full))) < 0.3


# --- negative controls ---------------------------------------------------------------------------------
def test_independent_programmes_give_no_confident_alignment():
    s, r = pair(dur=0.9, delay_samples=1000.0, seed=1, seed_s=2)
    assert not any(w["confident"] for w in coarse(s, r))


def test_noise_only_gives_no_confident_alignment():
    rng = np.random.default_rng(4)
    n = int(0.9 * FS)
    s = (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(np.complex64)
    r = (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(np.complex64)
    assert not any(w["confident"] for w in coarse(s, r))


def test_delay_outside_search_range_is_not_reported_confident():
    s, r = pair(dur=0.9, delay_samples=0.030 * FS)              # 30 ms > +-20 ms search
    rows = coarse(s, r)
    assert rows and not any(w["confident"] for w in rows)


def test_pilot_only_signal_is_ambiguous_not_confident():
    """19 kHz pilot alone is periodic (52.6 us): it must never yield a confident unique delay."""
    s, r = pair(dur=0.9, delay_samples=1000.0, prog_kw={"audio": False, "stereo": False, "pilot": True})
    rows = coarse(s, r)
    assert rows and not any(w["confident"] for w in rows)
    assert all(w["disc_status"] in ("ambiguous", "unresolved") for w in rows)


def test_iq_swap_flips_discriminator_sign_and_is_not_confident():
    s, r = pair(dur=0.9, delay_samples=400.0)
    s = (s.imag + 1j * s.real).astype(np.complex64)             # I/Q swapped surveillance
    rows = coarse(s, r)
    assert all(w["disc_sign"] < 0 and not w["confident"] for w in rows)
