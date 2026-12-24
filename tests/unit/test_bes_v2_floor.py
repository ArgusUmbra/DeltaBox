"""Targeted tests for BES v2 robust in-band p15 noise-floor estimator and Python verifier parity."""
import json
import os
import sys

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import verify_android_m4_session as V  # noqa: E402


def _synth_iq(n_samples, rate, noise_sigma, carriers, seed):
    rng = np.random.default_rng(seed)
    t = np.arange(n_samples, dtype=np.float64) / rate
    z = rng.normal(0, noise_sigma, n_samples) + 1j * rng.normal(0, noise_sigma, n_samples)
    for k, (off_hz, amp) in enumerate(carriers):
        ph = 2.0 * np.pi * off_hz * t + 75.0 * np.sin(2.0 * np.pi * 1000.0 * t + k * 0.7)
        z = z + amp * np.exp(1j * ph)
    raw = np.empty(2 * n_samples, dtype=np.uint8)
    raw[0::2] = np.clip(np.round(127.5 + 127.5 * z.real), 0, 255).astype(np.uint8)
    raw[1::2] = np.clip(np.round(127.5 + 127.5 * z.imag), 0, 255).astype(np.uint8)
    return raw


def test_gamma_q15_factor_matches_chi2_within_tolerance():
    from scipy import stats

    for segs in (1, 2, 5, 10, 50, 100):
        exact = float(stats.chi2.ppf(0.15, 2 * segs) / (2 * segs))
        got = V.gamma_q15_factor(segs)
        err_db = abs(10 * np.log10(got / exact))
        limit = 0.005 if segs >= 10 or segs == 1 else 0.025
        assert err_db < limit, f"segs={segs}: exact={exact}, got={got}, err_db={err_db}"


def test_robust_floor_synthetic_crowded_quiet_strong_and_adjacent_cases():
    rate, blk = 1_024_000, 10_240
    # 1. Pure noise -> center over robust floor unbiased near 0 dB
    raw_q = _synth_iq(blk, rate, 0.02, [], seed=1)
    _, _, rcof_q = V.block_robust_floor_from_iq(raw_q, rate)
    assert abs(rcof_q) < 1.0

    # 2. Crowded capture (4 strong adjacent stations + moderate ~5.5 dB center signal)
    crowded = [(-400_000, 0.18), (-200_000, 0.18), (200_000, 0.18), (400_000, 0.18), (0, 0.022)]
    raw_c = _synth_iq(blk, rate, 0.02, crowded, seed=2)
    c_c, rfl_c, rcof_c = V.block_robust_floor_from_iq(raw_c, rate)
    assert rcof_c >= 3.0, f"crowded moderate signal should read >= 3 dB above robust floor, got {rcof_c}"

    # 3. Quiet center with strong adjacent leakage only -> stays well below 3 dB
    raw_a = _synth_iq(blk, rate, 0.02, [(-200_000, 0.18), (200_000, 0.18)], seed=3)
    _, _, rcof_a = V.block_robust_floor_from_iq(raw_a, rate)
    assert rcof_a < 1.5

    # 4. Strong station on center -> >= 10 dB
    raw_s = _synth_iq(blk, rate, 0.02, [(0, 0.15)], seed=4)
    _, _, rcof_s = V.block_robust_floor_from_iq(raw_s, rate)
    assert rcof_s >= 10.0


def test_build_baseline_v2_fixes_crowded_channels_and_preserves_v1():
    channels = [88_100_000, 92_300_000, 95_700_000, 101_300_000]
    profiles = {
        88_100_000: (-25.0, -74.0, -75.0, -50.0),
        92_300_000: (-28.0, -64.6, -75.5, -71.9),
        95_700_000: (-46.0, -74.5, -75.5, -75.4),
        101_300_000: (-30.0, -70.2, -75.5, -71.0),
    }
    measures = {"RX-A": [], "RX-B": []}
    ab = {hz: [] for hz in channels}
    slot = 1
    for _ in range(9):
        for hz in channels:
            pw, fl1, fl2, ctr = profiles[hz]
            for role in ("RX-A", "RX-B"):
                measures[role].append({
                    "slot": slot, "hz": hz, "blocks": 9, "power": pw,
                    "floor": fl1, "center": ctr, "cof": ctr - fl1,
                    "robust_floor": fl2, "robust_cof": ctr - fl2,
                })
            ab[hz].append(0.0)
            slot += 1
    per1, _, _ = V.build_baseline(channels, measures, ab)
    per2, _, _ = V.build_baseline_v2(channels, measures, ab)
    c1 = {p["hz"]: p["class"] for p in per1}
    c2 = {p["hz"]: p["class"] for p in per2}
    assert c1[92_300_000] == "QUIET" and c1[101_300_000] == "QUIET"
    assert c2[88_100_000] == "OCCUPIED"
    assert c2[92_300_000] == "UNCERTAIN"
    assert c2[95_700_000] == "QUIET"
    assert c2[101_300_000] == "UNCERTAIN"


# The maintainer's check on private recordings is not included in the public source.
