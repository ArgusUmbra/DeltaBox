"""Task 006A (EXPERIMENTAL): overflow-safe feature accounting.  Deterministic synthetic maps only."""
import time
import tracemalloc

import numpy as np
import pytest

from deltabox.dsp import discriminate as D
from deltabox.research import feature_accounting as FA

TAUS = np.arange(-48, 49)
FREQS = np.arange(-800, 801) * 0.125          # +-100 Hz, the x100 grid
CFG = dict(D.DEFAULT, fmax=100.0)
Z = 14.259721236628996                        # registered z_x (11.54 dB)
FS, N = 512_000, 1_024_000                    # T = 2 s


def _slots(region="pos"):
    """Isolated peak positions (never adjacent: local maxima), away from edges, slow band and near-zero delay."""
    rows = [i for i, t in enumerate(TAUS) if (8 <= t <= 42 if region == "pos" else -42 <= t <= -8) and t % 2 == 0]
    cols = [j for j, f in enumerate(FREQS) if 8.0 <= abs(f) <= 95.0 and j % 4 == 0]
    return [(i, j) for i in rows for j in cols]


def make_ex(peaks):
    """peaks: list of (i, j, Z_obs, Z_res).  Background Z = 1e-3, b = b_obs = 1."""
    O = np.full((len(TAUS), len(FREQS)), np.sqrt(1e-3), complex)
    R = O.copy()
    for i, j, zo, zr in peaks:
        O[i, j], R[i, j] = np.sqrt(zo), np.sqrt(zr)
    return {"taus": TAUS, "freqs": FREQS, "O": O, "R": R, "Pred": np.zeros_like(O), "b": np.ones(len(TAUS)),
            "b_obs": np.ones(len(TAUS)), "retention_map": np.zeros(O.shape), "N": N, "fs": FS,
            "model_info": {"suppression_db": 30.0}}


def strong_weak(n_strong, n_weak, z_strong=1e3, z_weak_res=0.5, start=0, slots=None):
    """n_strong residual candidates (Z_res >> z), then n_weak observed-only candidates with Z_res below z."""
    s = slots or _slots()
    pk = [(i, j, z_strong * (1 + 1e-3 * k), z_strong * (1 + 1e-3 * k)) for k, (i, j) in enumerate(s[start:start + n_strong])]
    pk += [(i, j, 100.0, z_weak_res * (1 - 1e-4 * k)) for k, (i, j) in
           enumerate(s[start + n_strong:start + n_strong + n_weak])]
    return pk


def run(ex, cap=FA.CAP):
    return FA.classify_accounted(ex, Z, None, cfg=CFG, max_features=cap)


def test_slots_are_enough():
    assert len(_slots()) > 5000


@pytest.mark.parametrize("n", [0, 1, 150, 199])
def test_below_cap_is_complete(n):
    feats, s = run(make_ex(strong_weak(n, 0)))
    a = s["accounting"]
    assert a["n_candidates"] == n == a["n_retained"] == len(feats)
    assert a["n_discarded"] == 0 and not a["truncated"] and a["verdict"] == FA.COMPLETE and FA.evaluable(a)
    assert a["consistent_with_classify"] and a["strongest_discarded"] is None


def test_exactly_200_is_complete_not_overflow():
    feats, s = run(make_ex(strong_weak(150, 50)))
    a = s["accounting"]
    assert len(feats) == 200 and a["n_candidates"] == 200 and not a["truncated"] and a["verdict"] == FA.COMPLETE
    # the registered v0.2 rule (len >= 200) would call this map capped; the accounting shows nothing was dropped


@pytest.mark.parametrize("n_total", [201, 209, 213])
def test_overflow_below_threshold_is_safe(n_total):
    ex = make_ex(strong_weak(120, n_total - 120))
    feats, s = run(ex)
    a = s["accounting"]
    assert a["n_candidates"] == n_total and a["n_retained"] == 200 == len(feats)
    assert a["n_discarded"] == n_total - 200 and a["truncated"]
    assert a["discarded_above_threshold"] == 0 and a["discarded_residual_candidates"] == 0
    assert a["max_discarded_Z_res_db"] < a["z_map_db"] and a["discarded_margin_db"] > 0
    assert a["verdict"] == FA.TRUNCATED_SAFE and FA.evaluable(a)
    # proof check: untruncated classify keeps the same retained features, labels and exceedances
    full, _ = D.classify(ex, Z, None, cfg=CFG, max_features=10 ** 6)
    assert [(f["tau"], f["f_hz"], f["label"]) for f in full[:200]] == [(f["tau"], f["f_hz"], f["label"]) for f in feats]
    zd = 10 * np.log10(Z)
    assert {(f["tau"], f["f_hz"]) for f in full if f["Z_res_db"] >= zd} == \
           {(f["tau"], f["f_hz"]) for f in feats if f["Z_res_db"] >= zd}


def test_discarded_above_threshold_is_unsafe():
    # 205 residual candidates above z: 5 real exceedances are dropped by the cap
    feats, s = run(make_ex(strong_weak(205, 0)))
    a = s["accounting"]
    assert a["truncated"] and a["n_discarded"] == 5 and a["discarded_above_threshold"] == 5
    assert a["max_discarded_Z_res_db"] >= a["z_map_db"] and a["verdict"] == FA.TRUNCATED_UNSAFE
    assert not FA.evaluable(a) and any("at or above z_map" in p for p in a["problems"])
    assert a["strongest_discarded"]["from_residual_map"]


def test_discarded_control_exceedance_would_change_labels():
    """Why an above-threshold discard is unsafe: one dropped negative-delay exceedance flips every DISTINCT label."""
    pos = strong_weak(200, 0, z_strong=1e4)
    ctrl = [(i, j, 50.0, 50.0) for i, j in _slots("neg")[:1]]            # weakest: ranked last, so discarded
    ex = make_ex(pos + ctrl)
    ex["retention_map"] = np.zeros(ex["O"].shape)
    feats, s = run(ex)
    a = s["accounting"]
    assert a["verdict"] == FA.TRUNCATED_UNSAFE and a["discarded_above_threshold_in_control"] == 1
    full, sf = D.classify(ex, Z, None, cfg=CFG, max_features=10 ** 6)
    capped_labels = {f["label"] for f in feats}
    assert "DISTINCT_COMPONENT_CANDIDATE" in capped_labels
    assert sf["control_exceedances"] == 1
    assert "DISTINCT_COMPONENT_CANDIDATE" not in {f["label"] for f in full}


def test_tie_at_cut_is_flagged_and_output_is_deterministic():
    s = _slots()
    pk = [(i, j, 1e3 * (1 + 1e-3 * k), 1e3 * (1 + 1e-3 * k)) for k, (i, j) in enumerate(s[:190])]
    pk += [(i, j, 20.0, 20.0) for i, j in s[190:215]]                     # 25 exactly tied scores across the cut
    ex = make_ex(pk)
    f1, s1 = run(ex)
    f2, s2 = run(make_ex(pk))
    a = s1["accounting"]
    assert a["tie_at_cut"] and a["n_tied_keys"] >= 24 and a["verdict"] == FA.TRUNCATED_UNSAFE
    assert [(f["tau"], f["f_hz"], f["Z_res_db"], f["label"]) for f in f1] == \
           [(f["tau"], f["f_hz"], f["Z_res_db"], f["label"]) for f in f2]
    assert s1["accounting"] == s2["accounting"]


def test_tie_inside_retained_set_is_not_a_cut_tie():
    s = _slots()
    pk = [(i, j, 1e3, 1e3) for i, j in s[:10]]                            # ties, all retained
    pk += [(i, j, 100.0, 0.5 - 1e-4 * k) for k, (i, j) in enumerate(s[10:220])]
    a = run(make_ex(pk))[1]["accounting"]
    assert not a["tie_at_cut"] and a["n_tied_keys"] >= 9 and a["verdict"] == FA.TRUNCATED_SAFE


@pytest.mark.parametrize("bad", ["nan_R", "inf_O", "zero_b", "nan_b_obs"])
def test_nonfinite_or_malformed_inputs_are_invalid(bad):
    ex = make_ex(strong_weak(210, 0))
    i, j = _slots()[300]
    if bad == "nan_R":
        ex["R"][i, j] = np.nan
    elif bad == "inf_O":
        ex["O"][i, j] = np.inf
    elif bad == "zero_b":
        ex["b"] = ex["b"].copy()
        ex["b"][5] = 0.0
    else:
        ex["b_obs"] = ex["b_obs"].copy()
        ex["b_obs"][5] = np.nan
    a = FA.account(ex, Z)
    assert a["verdict"] == FA.INVALID and not FA.evaluable(a) and a["problems"]


def test_shape_mismatch_and_bad_arguments():
    ex = make_ex([])
    ex["b"] = np.ones(3)
    assert FA.account(ex, Z)["verdict"] == FA.INVALID
    with pytest.raises(ValueError):
        FA.account(make_ex([]), float("nan"))
    with pytest.raises(ValueError):
        FA.account(make_ex([]), Z, max_features=-1)


def test_inconsistent_retained_list_is_invalid():
    ex = make_ex(strong_weak(10, 0))
    feats, _ = D.classify(ex, Z, None, cfg=CFG)
    a = FA.account(ex, Z, retained=feats[::-1])
    assert a["consistent_with_classify"] is False and a["verdict"] == FA.INVALID


def test_frozen_output_unchanged():
    """classify_accounted returns exactly the frozen classify output plus one summary key."""
    ex = make_ex(strong_weak(150, 63))
    f0, s0 = D.classify(ex, Z, None, cfg=CFG)
    f1, s1 = run(ex)
    assert f0 == f1
    acc = s1.pop("accounting")
    assert s0 == s1 and acc["n_candidates"] == 213


def test_cap_other_than_200():
    a = run(make_ex(strong_weak(30, 20)), cap=40)[1]["accounting"]
    assert a["cap"] == 40 and a["n_retained"] == 40 and a["n_discarded"] == 10 and a["verdict"] == FA.TRUNCATED_SAFE
    a0 = run(make_ex(strong_weak(3, 0)), cap=0)[1]["accounting"]
    assert a0["n_retained"] == 0 and a0["discarded_above_threshold"] == 3 and a0["verdict"] == FA.TRUNCATED_UNSAFE


def test_large_candidate_count_bounded_time_and_memory():
    ex = make_ex(strong_weak(100, 5000))
    t0 = time.perf_counter()
    tracemalloc.start()
    a = FA.account(ex, Z)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    dt = time.perf_counter() - t0
    assert a["n_candidates"] == 5100 and a["n_discarded"] == 4900 and a["verdict"] == FA.TRUNCATED_SAFE
    map_bytes = ex["O"].size * 8                                  # one float64 map
    assert peak < 20 * map_bytes                                  # a few map-sized temporaries, nothing per discard
    assert dt < 5.0
