"""RESEARCH module (Task 003C-C) - synthetic block series only.  The research code must stay isolated and inactive."""
import ast
import os
import warnings

import numpy as np
import pytest

from deltabox.research import predsync as PS

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "src", "deltabox")
HYP = {"q_D": 1e-6, "r_D": 1e-4, "q_P": 1e-2, "r_P": 1e-5}


def rows_series(n=400, rate=0.05, cfo=3.0, cfo_rate=0.01, sd=0.01, sp=0.003, fail=(), status="unresolved", seed=0,
                step_at=None, step=0.0):
    """Live-monitor-like rows: D(t) linear, carrier phase quadratic, white measurement noise."""
    g = np.random.default_rng(seed)
    rows = []
    for k in range(n):
        t = 0.5 + 0.05 * k
        D = 2000.0 + rate * t + (step if step_at is not None and k >= step_at else 0.0)
        ph = 2 * np.pi * (cfo * t + 0.5 * cfo_rate * t * t)
        ok = k not in fail
        rows.append({"k": k, "p": 1000 + 25_600 * k, "t_s": t, "D_meas": D + sd * g.standard_normal(),
                     "Phi_meas": ph + sp * g.standard_normal(), "cfo_hat": cfo + cfo_rate * t, "valid": ok,
                     "status": "confident" if ok else status, "state": "tracking" if ok else "measurement_failed"})
    return rows


def test_research_is_isolated_and_inactive():
    assert PS.POLICY["active"] is False
    for dirpath, _, files in os.walk(ROOT):
        if os.path.basename(dirpath) == "research":
            continue
        for fn in files:
            if fn.endswith(".py"):
                with warnings.catch_warnings():                     # some docstrings hold backslashes
                    warnings.simplefilter("ignore")
                    tree = ast.parse(open(os.path.join(dirpath, fn), encoding="utf-8").read())
                mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
                       {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
                assert not any("research" in m for m in mods), f"{fn} imports the research package"


def test_kf_predicts_drift_through_gap_and_uncertainty_grows():
    sr = PS.series(rows_series(), [])
    R = PS.hide_and_predict(sr, HYP, gaps=(1, 4, 10))
    for g in (1, 4, 10):
        assert np.sqrt(np.mean(R[g]["eD_kf"] ** 2)) < 0.02          # ~ measurement noise 0.01
        assert np.sqrt(np.mean(R[g]["eP_kf"] ** 2)) < 0.05
    s1, s10 = np.median(R[1]["sP_kf"]), np.median(R[10]["sP_kf"])
    assert s10 > s1                                                  # predicted uncertainty grows with the gap
    z = R[4]["eD_kf"] / R[4]["sD_kf"]
    assert 0.85 < np.mean(np.abs(z) <= 2) <= 1.0                     # roughly calibrated


def test_hidden_measurements_never_used():
    """Changing the withheld measurements must not change their predictions (no test-interval leakage)."""
    rows = rows_series()
    sr = PS.series(rows, [])
    R1 = PS.hide_and_predict(sr, HYP, gaps=(2,), t_min=10.0, t_max=10.2)
    sr2 = PS.series(rows, [])
    i = int(np.argmin(np.abs(sr2["t"] - R1[2]["t"][0])))
    sr2["D"][i:i + 2] += 5.0
    sr2["Phi"][i:i + 2] += 1.0
    R2 = PS.hide_and_predict(sr2, HYP, gaps=(2,), t_min=10.0, t_max=10.2)
    pred1 = sr["D"][i:i + 2] - R1[2]["eD_kf"][:2]
    pred2 = sr2["D"][i:i + 2] - R2[2]["eD_kf"][:2]
    assert np.allclose(pred1, pred2)


def test_step_hidden_in_gap_is_not_confirmed():
    """A lost-sample step (47 channel samples) or a 0.5-sample step inside a 2-block gap fails the confirmation:
    the gap blocks become UNLOCKED, never PREDICTED."""
    for step in (47.0, 0.5):
        rows = rows_series(fail=(200, 201), step_at=200, step=step)
        sr = PS.series(rows, [])
        st, _ = PS.policy_states(sr, HYP)
        assert st[200] == "UNLOCKED" and st[201] == "UNLOCKED"
    rows = rows_series(fail=(200, 201))
    st, _ = PS.policy_states(PS.series(rows, []), HYP)
    assert st[200] == "PREDICTED" and st[201] == "PREDICTED"


def test_policy_limits_gap_length_status_and_fraction():
    st, _ = PS.policy_states(PS.series(rows_series(fail=(100, 101, 102)), []), HYP)
    assert set(st[100:103]) == {"UNLOCKED"}                          # 3 blocks > max_gap_blocks
    st, _ = PS.policy_states(PS.series(rows_series(fail=(100,), status="ambiguous"), []), HYP)
    assert st[100] == "UNLOCKED"                                     # an ambiguous peak is not a modulation gap
    st, _ = PS.policy_states(PS.series(rows_series(fail=(5,)), []), HYP)
    assert st[5] == "UNLOCKED"                                       # not enough history
    fails = tuple(range(30, 400, 6))                                 # 1 failed block in 6 (> 10 % of a span)
    sr = PS.series(rows_series(fail=fails), [])
    st, _ = PS.policy_states(sr, HYP)
    assert PS.policy_starts(sr, st, []) == []


def test_policy_starts_respect_discontinuity_events():
    rows = rows_series(fail=(130,))
    sr = PS.series(rows, [])
    st, _ = PS.policy_states(sr, HYP)
    starts = PS.policy_starts(sr, st, [])
    assert any(n == 1 for _, n in starts)
    ev = [{"type": "transient", "t_first": float(sr["t"][130]), "t_detect": float(sr["t"][131])}]
    assert all(not (k - 20 <= 130 < k + 60) for k, _ in PS.policy_starts(sr, st, ev))


def test_provenance_marks_predicted_intervals():
    sr = PS.series(rows_series(fail=(130,)), [])
    st, sig = PS.policy_states(sr, HYP)
    pb = PS.provenance_block(sr, st, list(range(100, 180)), sig)
    assert pb["predicted"] == 1 and pb["policy_active"] is False
    assert pb["evidence_class"].startswith("RESEARCH_PREDICTED_SYNC")


@pytest.mark.parametrize("cfo", [3.0, 34.0])
def test_phase_prediction_handles_large_cfo(cfo):
    """Per-block phase advances of 2 pi CFO dt exceed pi at CFO > 10 Hz: the CFO state carries it."""
    sr = PS.series(rows_series(cfo=cfo), [])
    R = PS.hide_and_predict(sr, HYP, gaps=(2,))
    assert np.sqrt(np.mean(R[2]["eP_kf"] ** 2)) < 0.05
