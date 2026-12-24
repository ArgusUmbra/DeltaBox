"""Phase 5 Task 005B v0.2 Stage 2 analysis - synthetic data only.  The registered constants, the assignment, the
statistical procedures, the sealed-safe gate and the stage guards; one small end-to-end run on simulated sessions."""
import json
import os
import shutil
import subprocess

import numpy as np
import pytest

from deltabox.analysis import broadcast_003b as B3
from deltabox.dsp import discriminate as D
from deltabox.research import xdop as XD
from deltabox.research import xdop_fa as FA
from deltabox.research import xdop_v02_analysis as AN
from deltabox.research import xdop_v02_protocol as P
from deltabox.research import xdop_v02_stats as S


# ===================================================================== registration
def test_protocol_hash_and_assignment_index_10():
    ok, sha = P.verify_protocol()
    assert ok and sha == P.PROTOCOL_SHA256 and P.assignment_index() == 10
    a = P.assignments()
    assert len(a) == 12 and len(set(a)) == 12 and a[10] == ((2, 1), (3, 0))
    assert P.roles() == {"S1": "validation", "S2": "validation", "S3": "validation", "S4": "calibration",
                         "S5": "calibration", "S6": "validation"}
    for i in range(12):                                         # every allowed assignment: one per day pair, 2 + 4
        r = P.roles(format(i, "064x"))
        cal = [s for s, v in r.items() if v == "calibration"]
        assert len(cal) == 2 and P.DAY_OF_SLOT[cal[0]] != P.DAY_OF_SLOT[cal[1]]
        assert {P.DAY_OF_SLOT[s] for s, v in r.items() if v == "validation"} == {1, 2, 3}


def test_altered_protocol_text_is_detected(tmp_path):
    p = tmp_path / "p.md"
    shutil.copy(P.PROTOCOL_PATH, p)
    assert P.verify_protocol(str(p))[0]
    p.write_bytes(p.read_bytes().replace(b"5 of 200", b"6 of 200"))
    assert not P.verify_protocol(str(p))[0]


def test_registered_numbers():
    assert XD.config_record()["config_sha256"] == P.XDOP_CONFIG_SHA256
    assert abs(10 * np.log10(P.Z_X) - 11.541) < 1e-3 and abs(P.Z_F - 13.761342) < 1e-6
    ech = P.echoes()
    assert len(ech) == 3 * (6 + 6 + 8 + 4) + 2 and len(set(ech)) == len(ech)
    lv = P.levels()
    assert lv[0] == -80.0 and lv[-1] == -45.0 and np.all(np.diff(lv) > 0)
    assert np.allclose(np.diff(lv[(lv >= -70) & (lv <= -56)]), 0.25) and len(lv) == 99
    assert P.A9_SWEEP_HZ[0] == 0.0 and P.A9_SWEEP_HZ[-1] == 0.06 and len(P.A9_SWEEP_HZ) == 13
    assert set(P.A4_SCENES) <= set(B3.COND) and P.N_INJ == 4 * P.N_INJ_PER_SESSION
    assert abs(P.LAMBDA_M - 3.004) < 1e-3


def test_stage2_choices_and_seeds_are_fixed():
    assert len(set(P.SEEDS.values())) == len(P.SEEDS) and len(P.STAGE2_CHOICES) == 11
    assert [c.split()[0] for c in P.STAGE2_CHOICES] == [str(i) for i in range(1, 12)]
    assert P.A6_LOC_FRACTION == 0.90 and P.PENDING_DECISIONS == ()
    assert "amendment 1" in P.STAGE2_CHOICES[3] and "15 CPIs" in P.STAGE2_CHOICES[7]


def test_rule_constants_are_the_ones_amendment_1_states(monkeypatch):
    rules = dict(P.AMENDMENT_RULES)
    assert rules == {"A3_RULE": "noninferiority_exact", "A3_MAX_EXCESS": 0.02, "A3_ALPHA": 0.05, "N_NOISE_MAPS": 1000,
                     "A8B_RULE": "bootstrap_t_one_sided", "A8B_UPPER": 1.25, "A8B_TAIL": 0.04, "A8B_MIN_F50_CPIS": 15,
                     "A8B_MIN_F50_TOTAL": 1, "BOOT_B": 4000}
    assert P.N_NOISE_MAPS_REGISTERED == 200
    text = "\n".join(f"{k} = {v!r}" for k, v in P.AMENDMENT_RULES)
    assert P.amendment_rule_problems(text) == []
    assert any("lacks the rule line: A8B_MIN_F50_CPIS" in x
               for x in P.amendment_rule_problems(text.replace("A8B_MIN_F50_CPIS = 15", "")))
    monkeypatch.setattr(P, "A8B_MIN_F50_CPIS", 10)                   # code drifting from the amendment
    assert P.amendment_rule_problems(text) == ["A8B_MIN_F50_CPIS = 10, amendment 1 states 15"]
    assert any(x.startswith("rules: A8B_MIN_F50_CPIS") for x in AN.lockdown(require_approval=False))


# ===================================================================== statistics
def test_crossing_on_a_non_uniform_grid_with_censoring():
    lv = np.array([-80.0, -79.5, -79.25, -79.0, -45.0])
    thr = 10.0
    z = np.array([[0, 0, 8, 12, 20],      # fails at -79.25 (8), passes from -79.0: interpolate between them
                  [11, 11, 11, 11, 11],   # detected at every level -> -80
                  [0, 0, 0, 0, 9],        # never detected at the top -> -44.75
                  [12, 5, 12, 12, 12]])   # a dip: the LAST failure counts
    c = S.crossing(z, lv, thr)
    assert c[0] == pytest.approx(-79.25 + 0.5 * 0.25)
    assert c[1] == P.CENSOR_LOW and c[2] == P.CENSOR_HIGH
    assert c[3] == pytest.approx(-79.5 + (10 - 5) / 7 * 0.25)


def test_mcnemar_cp_poisson_and_max_bin():
    m = S.mcnemar(7, 1)
    assert m["one_sided_greater"] == pytest.approx(9 / 256) and m["two_sided"] == pytest.approx(18 / 256)
    assert S.mcnemar(0, 0)["two_sided"] == 1.0
    lo, hi = S.cp(0, 200)
    assert lo == 0.0 and hi == pytest.approx(1 - 0.025 ** (1 / 200), rel=1e-6)
    assert S.poisson_ratio_upper(0, 1, 0, 1) is None and S.poisson_ratio_upper(3, 1, 0, 1) == float("inf")
    assert S.poisson_ratio_upper(2, 100, 4, 100) > 0.5
    q1 = S.max_bin_quantile(10, np.ones(20))
    q2 = S.max_bin_quantile(40, np.ones(20))
    assert 2 <= q1 < q2


def test_bootstrap_is_stratified_and_seeded():
    x = np.r_[np.zeros(30), np.ones(30)]
    g = [np.arange(30), np.arange(30, 60)]
    est, d1 = S.boot(lambda ix: x[ix].mean(), g, B=200)
    _, d2 = S.boot(lambda ix: x[ix].mean(), g, B=200)
    assert est == 0.5 and np.all(d1 == 0.5) and np.array_equal(d1, d2)
    assert S.within(S.pct(d1, 0.9), 0.6) and not S.within(np.array([-2.0, 0.1]), 1.0)


# ===================================================================== sealed-safe gate and map helpers
def _src(sessions=None, n=131_072):
    return AN.SynthSource(sessions or {"a": (11, 2)}, n=n)


def test_gate_suppression_equals_the_frozen_explain_value():
    src = _src()
    c = src.build("a", 0)
    ex = D.explain(c, B3.FS, XD.XCFG)
    assert AN.gate_suppression(c) == ex["model_info"]["suppression_db"]
    q = B3.ref_quality(c)
    q["valid"] = True
    assert AN.gate_reasons(c, ex["model_info"]["suppression_db"]) == D.assess_quality(ex, q, XD.XCFG)
    assert AN.gate_reasons(c, 10.0) and "suppression" in AN.gate_reasons(c, 10.0)[-1]


def test_peak_statistic_equals_the_005b2_injection_statistic():
    src = _src()
    c = src.build("a", 1)
    ex = D.explain(c, B3.FS, XD.XCFG, keep_signals=True)
    Rt = FA.r_operator(ex, c)(XD.unit_echo(c, ex["_fit"].g_direct, 10, 75.0))
    lv = np.array([-60.0, -40.0, -20.0])
    z, dtau, df = AN.zpeak_levels(ex["R"], Rt, ex["freqs"], ex["taus"], 10, 75.0, lv)
    assert np.allclose(z, FA.zmax_levels(ex["R"], Rt, ex["freqs"], ex["taus"], 10, 75.0, lv))
    step = float(np.diff(ex["freqs"])[0])                     # 0.98 Hz bins on this 0.256 s CPI (0.125 Hz at 2 s)
    assert dtau[-1] == 0 and abs(df[-1]) <= step / 2
    zf, _, _ = AN.zpeak_levels(ex["R"], Rt, ex["freqs"], ex["taus"], 10, 75.0, lv, fmax=50.0)
    assert np.all(np.isneginf(zf))


def test_migrating_echo_reduces_to_the_static_echo_without_doppler():
    c = _src().build("a", 0)
    g = 0.3 + 0.1j
    assert np.allclose(AN.migrating_echo(c, g, 12, 0.0), XD.unit_echo(c, g, 12, 0.0), rtol=1e-5, atol=1e-6)
    walk = P.LAMBDA_M * 98.0 / (P.C_LIGHT / B3.FS) * (c["N"] / B3.FS)
    assert 0 < walk < 1                                          # ~0.25 samples over this 0.256 s test CPI


def _tones(N=32768, o=64, tail=48, seed=0):
    rng = np.random.default_rng(seed)
    fk, ak = rng.uniform(-0.2, 0.2, 40), rng.normal(size=40) + 1j * rng.normal(size=40)
    sig = lambda x: (ak[None, :] * np.exp(2j * np.pi * fk[None, :] * np.asarray(x, float)[:, None])).sum(1)  # noqa: E731
    return {"r_ext": sig(np.arange(o + N + tail)).astype(np.complex64), "o": o, "N": N, "n0": 0}, sig


@pytest.mark.parametrize("d", [12.0, 12.3, 7.75, -3.4, 0.5])
def test_band_limited_fractional_delay_matches_known_delays(d):
    c, sig = _tones()
    n = np.arange(c["N"])
    y = AN.fractional_delay(c, lambda b0, b1: d)
    ref = sig(c["o"] + n - d)
    err = np.abs(y - ref) / np.sqrt(np.mean(np.abs(ref) ** 2))
    inner = err[300:-300]
    assert inner.max() < 3e-3 and np.sqrt(np.mean(inner ** 2)) < 1e-3
    if d == int(d):
        assert err.max() < 1e-6                                     # integer delay: exact copy
    lin = (1 - (d % 1)) * c["r_ext"][c["o"] + n - int(np.floor(d))] + (d % 1) * c["r_ext"][c["o"] + n - int(np.floor(d)) - 1]
    if d % 1:
        assert np.sqrt(np.mean((np.abs(lin - ref) / np.sqrt(np.mean(np.abs(ref) ** 2)))[300:-300] ** 2)) > 10 * \
            np.sqrt(np.mean(inner ** 2))                            # the replaced linear interpolation was far worse


def test_migrating_echo_walks_with_the_registered_sign_and_rate():
    c, sig = _tones()
    lam = 2000.0                                                     # exaggerated so the walk spans several samples
    f = 60.0
    x = AN.migrating_echo(c, 1.0, 10.0, f, lam=lam)
    tt = (c["n0"] + np.arange(c["N"])) / B3.FS
    rate = -lam * f / (P.C_LIGHT / B3.FS)
    for b0 in (4096, 16384, 24576):
        b1 = b0 + 4096
        d = 10.0 + rate * ((tt[b0] + tt[b1 - 1]) / 2 - tt.mean())
        n = np.arange(b0 + 300, b1 - 300)
        ref = sig(c["o"] + n - d) * np.exp(2j * np.pi * f * tt[n])
        assert np.max(np.abs(x[n] - ref)) / np.sqrt(np.mean(np.abs(ref) ** 2)) < 3e-3
    assert rate < 0                                                  # positive Doppler: delay decreases with time


def test_zones_and_cells_partition_the_map():
    assert [AN.zone(f) for f in (0, 3.0, 3.125, 6.0, 6.125, 50.0, 50.125, 99.0, 99.125)] == \
        ["slow", "slow", "edge", "edge", "mid", "mid", "outer", "outer", "edge_guard"]
    taus = np.arange(-48, 49)
    fr = np.arange(-100, 100.001, 0.125)
    cl, rows = AN.cells(taus, fr, 100.0)
    assert rows == {"neg": 42, "pos": 42} and cl["pos_slow"] == 42 * 49


def _check_no_reuse(pr):
    surv = [(a, b) for a, b, _, _ in pr]
    ref = [(c, d) for _, _, c, d in pr]
    assert len(set(surv)) == len(surv) and len(set(ref)) == len(ref) and all(a != c for a, _, c, _ in pr)


def test_cross_pairs_use_every_cpi_at_most_once_each_way():
    groups = {"A": list(range(0, 40)), "B": list(range(100, 140)), "C": list(range(200, 240))}
    pr, info = AN.cross_pairs(groups, 30, 1, 2)
    assert len(pr) == 30 and info["feasible"] and info["alloc"] == [10, 10, 10]
    _check_no_reuse(pr)
    assert pr == AN.cross_pairs(groups, 30, 1, 2)[0]                  # deterministic


def test_allocation_shortage_is_redistributed_without_reuse():
    assert AN.allocate([50, 50, 50, 50], 200) == [50, 50, 50, 50]
    assert AN.allocate([30, 80, 80, 60], 200) == [30, 57, 57, 56]
    assert AN.allocate([10, 10, 10], 31) is None
    assert AN.allocate([100, 100], 201) is None and AN.allocate([], 1) is None
    groups = {"S1": list(range(35)), "S2": list(range(100, 200)), "S3": list(range(200, 300)), "S6": list(range(300, 400))}
    pr, info = AN.cross_pairs(groups, 200, 5, 6)
    assert info["feasible"] and len(pr) == 200 and info["capacity"][0] == 35 and info["alloc"][-1] <= 35
    _check_no_reuse(pr)
    pr, info = AN.cross_pairs({"S1": list(range(20)), "S2": list(range(20)), "S3": list(range(20)), "S6": list(range(20))},
                              200, 5, 6)
    assert pr == [] and info["feasible"] is False                   # no crash, and an infeasible comparison is empty


# ===================================================================== yield rule
def _plan(roles=None):
    r = roles or P.roles()
    return {s: {"run_id": f"2026102{5 + i // 2}_{s}", "role": r[s], "replaces": None} for i, s in enumerate(P.SLOTS)}


def test_yield_rule_and_single_replacement():
    plan = _plan()
    good = {s: (120 if v["role"] == "calibration" else 40) for s, v in plan.items()}
    assert AN.evaluate_yield(good, plan)[2] == "OK"
    one = dict(good, S2=29)
    ev, failing, st = AN.evaluate_yield(one, plan)
    assert failing == ["S2"] and st.startswith("RESERVE NEEDED")
    plan7 = dict(plan, S7={"run_id": "20261029_S7", "role": "validation", "replaces": "S2"})
    _, failing, st = AN.evaluate_yield(dict(one, S7=31), plan7)
    assert st == "OK (S7 replaces S2)"
    use = AN.effective_sessions(plan7, st, failing)
    assert "S2" not in use and use["S7"]["role"] == "validation"
    assert AN.evaluate_yield(dict(one, S7=10), plan7)[2] == "NOT RUN (insufficient yield)"
    assert AN.evaluate_yield(dict(good, S2=1, S4=99), plan)[2] == "NOT RUN (insufficient yield)"
    assert AN.evaluate_yield({"S1": 40}, {"S1": plan["S1"]})[2].startswith("INCOMPLETE")


# ===================================================================== criteria on constructed inputs
def _ech1():
    return [("inner", 10, -30.0), ("inner", 10, 30.0), ("outer", 10, -75.0), ("outer", 10, 75.0)] + \
        [("boundary", 10, f) for f in P.BOUNDARY] + [("half_bin", 10, -49.0625), ("half_bin", 10, 75.0625)]


def test_a6_a7_pass_on_equal_sensitivity_and_fail_on_a_step():
    ech = _ech1()
    rng = np.random.default_rng(0)
    base = rng.normal(-62, 1.0, (60, 1))
    C = base + rng.normal(0, 0.3, (60, len(ech)))
    g = [np.arange(30), np.arange(30, 60)]
    r = AN.a6_a7(C, ech, g, (10,))
    assert r["A6"]["i"]["pass"] and r["A6"]["ii"]["pass"] and r["A7"]["i"]["pass"] and r["A7"]["iii"]["pass"]
    C2 = C.copy()
    C2[:, [2, 3]] += 2.0                                        # outer band 2 dB less sensitive
    C2[:, [i for i, e in enumerate(ech) if e[2] in (-51.0, 51.0)]] += 2.0
    r2 = AN.a6_a7(C2, ech, g, (10,))
    assert not r2["A6"]["i"]["pass"] and not r2["A7"]["i"]["pass"]


def _real(rid, exc_x=(), exc_f=(), dx=(), dfz=()):
    return {"rid": rid, "k0": None, "taus": list(range(-48, 49)), "freqs_x": np.arange(-100, 100.001, 0.125).tolist(),
            "exc_x": list(exc_x), "exc_f": list(exc_f), "distinct_x": list(dx), "distinct_f": list(dfz)}


def _rates(count=40):
    cl, _ = AN.cells(np.arange(-48, 49), np.arange(-100, 100.001, 0.125), 100.0)
    return {"x100": {k: {"count": count, "cells": v, "maps": 200, "rate": count / (200 * v)} for k, v in cl.items()}}


def test_a8_uniform_passes_and_a_cluster_fails():
    rng = np.random.default_rng(1)
    real = []
    for i in range(40):
        exc = [(int(rng.integers(4, 45)) * (1 if rng.random() < .5 else -1), float(np.round(rng.uniform(6.5, 98.5) * 8) / 8)
                * (1 if rng.random() < .5 else -1), 12.0, "BROADCAST_EXPLAINED") for _ in range(2)]
        slow = [(-10, 1.0, 12.0, "X")] * 2
        real.append(_real(f"r{i % 4}", exc + slow[:1 + (i // 4) % 2], slow))      # x100 / f50 = 0.75, not proportional
    out = AN.a8(real, _rates(count=200))
    assert out["A8a"]["i_pass"] and out["A8b"]["neg_slow"]["pass"]
    assert out["A8b"]["pos_slow"]["pass"] is False and "NOT EVALUABLE" in out["A8b"]["pos_slow"]["note"]   # 0 / 0
    assert out["A8b"]["pass"] is False
    clustered = [dict(r, exc_x=r["exc_x"] + [(20, 75.0, 12.0, "X")] * 3) for r in real]
    assert not AN.a8(clustered, _rates(count=200))["A8a"]["i_pass"]
    worse = [dict(r, exc_x=r["exc_x"] + [(-10, 1.0, 12.0, "X")] * 2) for r in real]
    assert not AN.a8(worse, _rates())["A8b"]["neg_slow"]["pass"]
    only_x = [dict(r, exc_f=[]) for r in real]
    assert AN.a8(only_x, _rates())["A8b"]["neg_slow"]["note"].startswith("NOT EVALUABLE: f50 count zero")


def test_a8b_readings_and_a8a_ratio_zero_counts():
    full = [(-10, 1.0, 12.0, "X"), (10, 1.0, 12.0, "X"), (-10, 4.0, 12.0, "X"), (10, 4.0, 12.0, "X")]
    real = [_real(f"r{i % 4}", full * (3 if (i // 4) % 2 else 2), full * 4) for i in range(40)]   # x100 / f50 = 0.625
    b = AN.a8(real, _rates())["A8b"]
    for k in ("neg_slow", "pos_slow", "neg_edge", "pos_edge"):
        assert b[k]["ratio"] == pytest.approx(0.625) and b[k]["status"] == "pass" and b[k]["pass"] is True
        sec = b[k]["secondary_not_decisive"]
        assert sec["registered_two_sided_pass"] is False and b[k]["upper_bootstrap_t_96"] <= P.A8B_UPPER
        assert sec["common_threshold_f50_at_z_x"] == b[k]["f50"] and "not evidence" in sec["note"]   # 12 dB >= z_x
    assert b["rule"] == P.A8B_RULE == "bootstrap_t_one_sided" and b["pass"] is True   # registered reading: diagnostic
    none = [_real(f"r{i % 4}") for i in range(8)]
    a = AN.a8(none, _rates())["A8a"]
    assert a["i_pass"] and a["ratio_outer_mid"]["pass"] is False and a["pass"] is False      # 0 / 0 is not a pass


def test_a8_edge_rows_are_excluded_from_counts_like_the_cells():
    assert AN.region(46) == "edge" and AN.region(-46) == "edge" and AN.region(45) == "pos" and AN.region(-3) == "near"
    base = [(-10, 1.0, 12.0, "X"), (10, 1.0, 12.0, "X"), (-10, 4.0, 12.0, "X"), (10, 4.0, 12.0, "X")]
    real = [_real(f"r{i % 4}", base, base) for i in range(8)]
    edge = [dict(r, exc_x=r["exc_x"] + [(47, 1.0, 20.0, "X"), (-46, 20.0, 20.0, "X")] * 5) for r in real]
    a, b = AN.a8(real, _rates()), AN.a8(edge, _rates())
    assert a["A8b"]["neg_slow"]["x100"] == b["A8b"]["neg_slow"]["x100"] and a["A8a"]["total"] == b["A8a"]["total"]
    assert AN.tally([(47, 1.0, 20.0, "X"), (40, 1.0, 20.0, "X")], 100.0) == {"edge_slow": 1, "pos_slow": 1}
    maps = [{"taus": list(range(-48, 49)), "freqs_x": np.arange(-100, 100.001, 0.125).tolist(),
             "exc_x": [(47, 1.0, 20.0, "X"), (40, 1.0, 20.0, "X")]}]
    r = AN.rates(maps, "exc_x", 100.0)
    assert r["pos_slow"]["count"] == 1 and "edge_slow" not in r


def test_capped_maps_make_a8_not_evaluable():
    full = [(-10, 1.0, 12.0, "X"), (10, 1.0, 12.0, "X"), (-10, 4.0, 12.0, "X"), (10, 4.0, 12.0, "X")]
    real = [_real(f"r{i % 4}", full, full) for i in range(8)]
    real[3]["cap_x"] = True
    out = AN.a8(real, _rates())
    assert out["A8a"]["evaluable"] is False and out["A8a"]["pass"] is False
    assert out["A8b"]["evaluable"] is False and out["A8b"]["pass"] is False and out["A8c"]["pass"] is False
    assert out["A8a"]["capped_maps"]["validation_x"] == [("r3", None)]
    ok = AN.a8([dict(r, cap_x=False) for r in real], _rates(), cal_capped=[("c1", 5)])
    assert ok["A8a"]["evaluable"] is False and ok["A8b"]["evaluable"] is True
    assert AN.capped([{}] * 200) and not AN.capped([{}] * 199)


def test_a6_localisation_needs_ninety_percent_of_detections():
    ech = [("inner", 10, 30.0)]
    lv = np.array([-70.0, -60.0, -50.0])
    n = 20
    Zx = np.full((n, 1, 3), 20.0)
    C = np.full((n, 1), -70.0)
    pos = np.zeros((n, 1, 2, 3))
    pos[:2, 0, 1, :] = 0.25                                           # 2 of 20 mislocated: 90 % within -> pass
    r = AN.localisation(Zx, pos, C, ech, lv)
    assert r["10|30.0"]["fraction_within"] == 0.9 and r["pass"] and r["10|30.0"]["tau_guaranteed"]
    pos[:3, 0, 1, :] = 0.25                                           # 3 of 20: 85 % -> fail (a median would pass)
    r = AN.localisation(Zx, pos, C, ech, lv)
    assert r["10|30.0"]["fraction_within"] == 0.85 and not r["pass"] and r["10|30.0"]["median_abs_df_hz"] == 0.0
    Zx[5:, 0, :] = 0.0                                                # denominator = detected CPIs only (5)
    pos[:] = 0
    pos[0, 0, 1, :] = 0.25
    r = AN.localisation(Zx, pos, C, ech, lv)
    assert r["10|30.0"]["n_detected"] == 5 and r["10|30.0"]["fraction_within"] == 0.8 and not r["pass"]
    Zx[:] = 0.0
    assert AN.localisation(Zx, pos, C, ech, lv)["pass"] is False      # no detection fails


def test_a3_reports_every_reading_and_decides_by_the_exact_test(monkeypatch):
    xe = np.zeros(200, bool)
    fe = np.zeros(200, bool)
    xe[:3], fe[3:6] = True, True                                      # 3 / 3 discordant, equal rates
    r = AN.a3(xe, fe, n_expected=200)
    assert r["diff"] == 0.0 and r["readings"]["registered_point_and_mcnemar"] is True
    assert r["readings"]["conditional_bound"] is False and r["diff_upper95_conditional"] > 0.02
    assert r["readings"]["noninferiority_exact"] is False and r["diff_upper95_exact"] > 0.02   # n = 200 too small
    assert r["rule"] == "noninferiority_exact" and r["pass"] is False  # the decisive test fails at n = 200
    xe, fe = np.zeros(1000, bool), np.zeros(1000, bool)
    xe[:15], fe[15:30] = True, True                                   # 15 / 15 discordant in 1000 maps
    r = AN.a3(xe, fe, n_expected=1000)
    assert r["readings"]["noninferiority_exact"] is True and r["diff_upper95_exact"] <= 0.02 and r["pass"] is True
    assert r["noninferiority_exact_p"] <= 0.05 and AN.a3(xe, fe)["n_expected"] == P.N_NOISE_MAPS == 1000
    assert AN.a3(xe, fe, n_expected=200)["readings"]["noninferiority_exact"] is False      # wrong map count
    xe[30:51] = True                                                  # x100 excess 0.021 > margin: fails
    assert AN.a3(xe, fe)["pass"] is False
    monkeypatch.setattr(P, "A3_RULE", None)
    assert AN.a3(np.zeros(1000, bool), np.zeros(1000, bool))["pass"] is False          # unset rule: never a pass
    assert S.paired_diff_upper(1, 1, 200) == pytest.approx(0.0095, abs=1e-4) and S.paired_diff_upper(0, 0, 200) == 0.0


def test_a8c_slow_distinct_fails_and_slack_is_two():
    real = [_real("a", dx=[(10, 4.0)] * 3, dfz=[(10, 4.0)])]
    out = AN.a8(real, _rates())["A8c"]
    assert out["i_pass"] and out["ii_pass"] and out["subzone_3_6_tau4_6"]["x100"] == 0
    real = [_real("a", dx=[(10, 4.0)] * 4, dfz=[(10, 4.0)])]
    assert not AN.a8(real, _rates())["A8c"]["ii_pass"]
    real = [_real("a", dx=[(-8, 2.0)])]
    assert not AN.a8(real, _rates())["A8c"]["i_pass"]


def test_decision_rule():
    crit = {k: {"pass": True} for k in ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8a", "A8b", "A8c")}
    crit["A9"] = {"must_hold_1": True, "must_hold_2": True}
    assert AN.decide(crit, True, "") == "VALIDATED (v0.2)"
    crit["A7"]["pass"] = False
    crit["A9"]["must_hold_2"] = False
    assert AN.decide(crit, True, "") == "NOT VALIDATED (v0.2): failed A7, A9(2)"
    assert AN.decide(crit, False, "NOT RUN (insufficient yield)") == "NOT RUN (insufficient yield)"


# ===================================================================== stage guards
def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                          cwd=cwd, capture_output=True, text=True, check=True)


def test_approval_requires_committed_unchanged_manifest_and_addendum(tmp_path):
    _git(tmp_path, "init", "-q")
    m, a = tmp_path / "m.json", tmp_path / "a.md"
    m.write_text(json.dumps({"manifest_sha256": "abc123"}))
    a.write_text("manifest abc123\n")
    ok, probs = AN.approval_status(str(m), str(a), str(tmp_path))
    assert not ok and all("not tracked" in p for p in probs)
    _git(tmp_path, "add", "m.json", "a.md")
    ok, probs = AN.approval_status(str(m), str(a), str(tmp_path))
    assert not ok and probs and all("not tracked" in p or "differs" in p for p in probs)   # staged, not committed
    _git(tmp_path, "commit", "-q", "-m", "x")
    assert AN.approval_status(str(m), str(a), str(tmp_path)) == (True, [])
    a.write_text("manifest abc123 edited\n")
    assert any("differs" in p for p in AN.approval_status(str(m), str(a), str(tmp_path))[1])
    _git(tmp_path, "checkout", "-q", "--", "a.md")
    a2 = tmp_path / "b.md"
    a2.write_text("no hash\n")
    _git(tmp_path, "add", "b.md")
    _git(tmp_path, "commit", "-q", "-m", "y")
    assert any("does not cite" in p for p in AN.approval_status(str(m), str(a2), str(tmp_path))[1])


def test_lockdown_checks_decisions_rules_and_bindings(monkeypatch):
    lk = AN.lockdown()
    assert not any(p.startswith(("frozen:", "rules:", "pending decision")) for p in lk)
    assert not any("amendment 1 text differs" in p for p in lk)      # the bound hash matches the text on disk
    monkeypatch.setattr(P, "PENDING_DECISIONS", ("X: open",))
    monkeypatch.setattr(P, "A3_RULE", None)
    lk = AN.lockdown(require_approval=False)
    assert "pending decision: X: open" in lk and "A3_RULE not set" in lk
    monkeypatch.setattr(P, "AMENDMENT_SHA256", "0" * 64)
    assert "amendment 1 text differs from the bound version" in AN.lockdown(require_approval=False)
    monkeypatch.setattr(P, "AMENDMENT_SHA256", None)
    assert any("AMENDMENT_SHA256 unset" in p for p in AN.lockdown(require_approval=False))


def test_unseal_marker_is_written_first_and_blocks_a_second_attempt(tmp_path):
    class Exploding(AN.SynthSource):
        def verify(self, rids):
            raise RuntimeError("crash while reading validation data")
    src = Exploding({"a": (1, 2)})
    plan = {"S1": {"run_id": "a", "role": "validation"}}
    out = str(tmp_path)
    with pytest.raises(RuntimeError, match="crash"):
        AN.stage_validate(src, plan, {"per_session": {}}, {"prerequisites_pass": True}, unseal=True, out=out,
                          require_manifest=False)
    marker = json.loads((tmp_path / AN.UNSEAL_MARKER).read_text())
    assert marker["stage"] == "validate" and marker["sessions"] == plan
    with pytest.raises(RuntimeError, match="already recorded"):
        AN.stage_validate(AN.SynthSource({"a": (1, 2)}), plan, {"per_session": {}}, {"prerequisites_pass": True},
                          unseal=True, out=out, require_manifest=False)
    with pytest.raises(RuntimeError, match="already recorded"):
        AN.write_unseal_marker(out, {"x": 1})


def test_validation_stays_sealed_until_the_prerequisites_pass(tmp_path, monkeypatch):
    src = _src()
    plan = {"S1": {"run_id": "a", "role": "validation"}}
    with pytest.raises(RuntimeError, match="sealed"):
        AN.stage_validate(src, plan, {}, {"prerequisites_pass": True}, unseal=False, out=str(tmp_path))
    with pytest.raises(RuntimeError, match="C1-C3"):
        AN.stage_validate(src, plan, {}, {"prerequisites_pass": False}, unseal=True, out=str(tmp_path))
    with pytest.raises(RuntimeError, match="registered parameters"):
        AN.stage_validate(AN.RawSource(), plan, {}, {"prerequisites_pass": True}, unseal=True, out=str(tmp_path),
                          require_manifest=False, lv=[-60.0, -50.0])
    # the lockdown precondition is created explicitly: the repository's own lockdown() is empty since Amendment 1
    # was registered (8783a01), so the locked branch must not depend on the live registration state
    monkeypatch.setattr(AN, "lockdown", lambda *a, **k: ["test: simulated pending lockdown problem"])
    with pytest.raises(RuntimeError, match="locked"):
        AN.stage_validate(AN.RawSource(), plan, {}, {"prerequisites_pass": True}, unseal=True, out=str(tmp_path))
    with pytest.raises(RuntimeError, match="locked"):
        AN.stage_calibrate(AN.RawSource(), {"S4": {"run_id": "a", "role": "calibration"},
                                            "S5": {"run_id": "b", "role": "calibration"}}, {}, out=str(tmp_path))
    monkeypatch.undo()
    assert not (tmp_path / AN.UNSEAL_MARKER).exists()                # refused before any marker or data access
    with pytest.raises(RuntimeError, match="exactly the two calibration"):
        AN.stage_calibrate(src, {"S1": {"run_id": "a", "role": "validation"}, "S4": {"run_id": "b", "role": "calibration"}},
                           {}, out=str(tmp_path))
    with pytest.raises(RuntimeError, match="registered parameters"):
        AN.stage_calibrate(AN.RawSource(), {"S4": {"run_id": "a", "role": "calibration"},
                                            "S5": {"run_id": "b", "role": "calibration"}}, {}, out=str(tmp_path), n_maps=4)
    (tmp_path / "confirmatory.json").write_text("{}")
    with pytest.raises(RuntimeError, match="once"):
        AN.stage_validate(src, plan, {}, {"prerequisites_pass": True}, unseal=True, out=str(tmp_path))


def test_manifest_covers_the_implementation_the_frozen_detector_and_the_capture_path():
    files = AN.module_files()
    for f in ("src/deltabox/research/xdop_v02_analysis.py", "src/deltabox/research/xdop_v02_stats.py",
              "src/deltabox/research/xdop_v02_protocol.py", "src/deltabox/research/xdop_v02_capture.py",
              "src/deltabox/research/xdop.py", "src/deltabox/research/xdop_fa.py", "src/deltabox/dsp/discriminate.py",
              "src/deltabox/dsp/broadcast.py", "src/deltabox/dsp/cpi.py", "src/deltabox/analysis/broadcast_003b.py",
              "src/deltabox/cli_dual.py", "src/deltabox/devices/rtlsdr.py", "src/deltabox/devices/registry.py",
              "src/deltabox/capture/dualfile.py", "src/deltabox/streaming/stream.py", "src/deltabox/streaming/recorder.py",
              "src/deltabox/benchmarks/trigger.py", "src/deltabox/analysis/deaf.py", "src/deltabox/dsp/align.py"):
        assert f in files, f
    assert set(P.FROZEN_PINS) - set(P.FROZEN_PINS) == set()
    missing = [f for f in P.FROZEN_PINS if f.endswith(".py") and f not in files]
    assert missing == [], missing                                     # every pinned module is also in the manifest
    rec = AN.build_manifest()
    assert rec["protocol_sha256"] == P.PROTOCOL_SHA256 and rec["files"] == AN.build_manifest()["files"]
    assert rec["driver_binary"] == {P.DRIVER_PATH: P.DRIVER_SHA256} and rec["frozen_pins"] == P.FROZEN_PINS
    assert set(rec["capture_data"]) == set(AN.CAPTURE_DATA) and rec["pending_decisions"] == list(P.PENDING_DECISIONS)


def test_manifest_verification_detects_changes(tmp_path, monkeypatch):
    rec = AN.build_manifest()
    p = tmp_path / "m.json"
    p.write_text(json.dumps(rec))
    assert AN.verify_manifest(str(p)) == (True, [])
    bad = dict(rec, files=dict(rec["files"], **{"src/deltabox/dsp/discriminate.py": "0" * 64}))
    bad["manifest_sha256"] = AN.CAP.canon_sha({k: v for k, v in bad.items() if k != "manifest_sha256"})
    p.write_text(json.dumps(bad))
    ok, probs = AN.verify_manifest(str(p))
    assert not ok and probs == ["changed: src/deltabox/dsp/discriminate.py"]
    for key, val in (("driver_binary", {P.DRIVER_PATH: "1" * 64}), ("rules", {"A3_RULE": "noninferiority"}),
                     ("pending_decisions", ["X: reopened"])):
        bad = dict(rec, **{key: val})
        bad["manifest_sha256"] = AN.CAP.canon_sha({k: v for k, v in bad.items() if k != "manifest_sha256"})
        p.write_text(json.dumps(bad))
        assert AN.verify_manifest(str(p)) == (False, [f"{key} differs"])
    assert AN.verify_manifest(str(tmp_path / "missing.json"))[0] is False


# ===================================================================== end to end (small, simulated)
def test_end_to_end_on_simulated_sessions(tmp_path):
    cal = {"S4": "c1", "S5": "c2"}
    val = {"S1": "v1", "S2": "v2", "S3": "v3", "S6": "v4"}
    src = AN.SynthSource({**{r: (100 + i, 3) for i, r in enumerate(cal.values())},
                          **{r: (200 + i, 2) for i, r in enumerate(val.values())}}, n=131_072)
    plan = {s: {"run_id": r, "role": "calibration", "replaces": None} for s, r in cal.items()}
    plan.update({s: {"run_id": r, "role": "validation", "replaces": None} for s, r in val.items()})
    out = str(tmp_path)
    yr, _ = AN.stage_yield(src, plan, workers=0, out=out)
    assert all(v["n_valid"] in (2, 3) for v in yr["sessions"].values())
    yr["status"] = "OK"                                       # the test sessions are far below the real yield minimum
    cal_rec, _ = AN.stage_calibrate(src, {s: plan[s] for s in cal}, yr, workers=0, out=out, n_maps=4, n_noise=2, n_c2=2,
                                    require_manifest=False)
    assert cal_rec["C2"]["pass"] and cal_rec["C2"]["rel_max"] <= 1e-9 and len(cal_rec["control_maps"]) == 4
    assert all(m["s"][0] != m["r"][0] for m in cal_rec["control_maps"])
    assert set(cal_rec["reference_rates"]["x100"]) >= {"neg_slow", "pos_outer"}
    with pytest.raises(RuntimeError, match="once"):
        AN.stage_calibrate(src, {s: plan[s] for s in cal}, yr, workers=0, out=out, n_maps=4, n_noise=2, n_c2=2,
                           require_manifest=False)
    cal_rec["prerequisites_pass"], cal_rec["outcome"] = True, "PREREQUISITES PASS"   # C1 cannot transfer to 0.26 s maps
    ech = _ech1()
    lv = np.array([-80.0, -70.0, -60.0, -55.0, -50.0, -45.0])
    rec, path = AN.stage_validate(src, {s: plan[s] for s in val}, yr, cal_rec, unseal=True, workers=0, out=out, ech=ech,
                                  lv=lv, n_inj_per=1, a2_total=4, a4_seeds=0, n_sweep=1, sweep=(0.0, 0.03), migrate=True,
                                  require_manifest=False, n_noise_check=2, min_low=1)
    crit = rec["criteria"]
    assert rec["registered_defaults"] is False and os.path.exists(path)
    assert crit["A1"]["pass"] and crit["A2"]["maps"] == 4 and crit["A2"]["pairing"]["alloc"] == [1, 1, 1, 1]
    assert crit["A5"]["cpis"] >= 1 and crit["A3"]["pass"] is False and crit["A3"]["rule"] == "noninferiority_exact"
    assert os.path.exists(rec["unseal_marker"]) and rec["feature_cap"]["validation_maps"] == []
    assert set(crit) == {"A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8a", "A8b", "A8c", "A9"}
    assert "migration_reported" in crit["A9"] and crit["A9"]["sweep"]["cases"] == 2
    assert crit["A9"]["sweep"]["max_abs_x_minus_f_db"] == 0.0
    assert rec["outcome"].startswith(("VALIDATED", "NOT VALIDATED")) and rec["result_005b"] == P.RESULT_005B
    assert rec["gate_consistency"]["yield_vs_map_gate_mismatches"] == []
    with pytest.raises(RuntimeError, match="once"):
        AN.stage_validate(src, {s: plan[s] for s in val}, yr, cal_rec, unseal=True, workers=0, out=out)
    os.remove(path)                                                   # even without confirmatory.json, the marker blocks
    with pytest.raises(RuntimeError, match="already recorded"):
        AN.stage_validate(src, {s: plan[s] for s in val}, yr, cal_rec, unseal=True, workers=0, out=out)


def test_exact_noninferiority_test_properties():
    assert S.ni_exact_p(15, 15, 1000) <= 0.05 and S.ni_exact_p(30, 10, 1000) > 0.05
    assert S.ni_exact_p(0, 0, 1000) <= 0.05                           # no discordance, no difference
    assert S.ni_exact_p(3, 3, 200) > 0.05                              # equal detectors fail at the registered n = 200
    # a larger true margin is easier to reject; p is monotone in the margin
    ps = [S.ni_exact_p(20, 12, 1000, m) for m in (0.0, 0.01, 0.02, 0.03)]
    assert ps == sorted(ps, reverse=True)
    ub = S.ni_upper_bound(15, 15, 1000)
    assert 0 < ub < 0.02 and S.ni_exact_p(15, 15, 1000, ub + 1e-3) <= 0.05 < S.ni_exact_p(15, 15, 1000, ub - 2e-3)
    assert S.ni_upper_bound(10, 30, 1000) < 0 and S.ni_exact_p(5, 5, 1000, -0.5) == 1.0


def test_exact_test_controls_size_at_the_margin_where_the_conditional_bound_does_not():
    rng = np.random.default_rng(P.SEEDS["boot"])
    n, reps = 1000, 400                                               # strongly paired: x exceeds whenever f does
    draws = rng.multinomial(n, [0.02, 0.0, 0.98], size=reps)          # p10 = 0.02 = margin, p01 = 0
    exact = np.mean([S.ni_exact_p(int(b), int(c), n) <= 0.05 for b, c, _ in draws])
    cond = np.mean([S.paired_diff_upper(int(b), int(c), n) <= 0.02 for b, c, _ in draws])
    assert exact <= 0.05 + 3 * np.sqrt(0.05 * 0.95 / reps) and cond > 0.3


def test_a8b_low_count_gate_fails_closed():
    G = [np.arange(s * 50, (s + 1) * 50) for s in range(4)]
    z = np.zeros(200)
    assert S.a8b_gate(z, z, 10) == "not_evaluable_low_information"              # both zero is not a pass
    f = np.zeros(200)
    f[:9] = 1
    assert S.a8b_gate(f, f, 10) == "not_evaluable_low_information"              # below the minimum
    assert S.a8b_gate(f, f, None) == "not_evaluable_low_information"            # minimum not approved
    f[9] = 1
    assert S.a8b_gate(f, f, 10) is None
    assert S.a8b_gate(z, f, 10) == "not_evaluable_undefined_ratio"              # x100 zero: log ratio undefined
    burst = np.zeros(200)
    burst[3] = 12
    assert S.a8b_gate(burst, burst, 10) is None and S.a8b_gate(burst, burst, 10, 5) == "not_evaluable_low_information"
    st, U, inf = S.a8b_cell_decision(burst, burst, G, 10)                       # one CPI: zero standard error
    assert st == "not_evaluable_undefined_ratio" and inf["f50_cpis"] == 1
    rng = np.random.default_rng(4)
    kf = rng.poisson(1.0, 200)
    kx = rng.binomial(kf, 0.7)
    st, U, inf = S.a8b_cell_decision(kx, kf, G, 10, B=500)
    assert st == "pass" and U <= P.A8B_UPPER and inf["case"] == "evaluated"
    st, U, _ = S.a8b_cell_decision(kf + rng.poisson(1.5 * kf), kf, G, 10, B=500)
    assert st == "fail_statistical" and U > P.A8B_UPPER
    st, U, _ = S.a8b_cell_decision(kf * 2, kf, G, 10, B=500)                   # proportional counts: zero spread
    assert st == "not_evaluable_undefined_ratio"
    assert set(S.A8B_STATUS) == {"pass", "fail_statistical", "not_evaluable_low_information",
                                 "not_evaluable_undefined_ratio"}


def test_a8b_rule_in_force_uses_the_c15_gate():
    assert (P.A8B_RULE, P.A8B_MIN_F50_CPIS, P.A8B_MIN_F50_TOTAL, P.A8B_TAIL) == ("bootstrap_t_one_sided", 15, 1, 0.04)
    full = [(-10, 1.0, 12.0, "X"), (10, 1.0, 12.0, "X"), (-10, 4.0, 12.0, "X"), (10, 4.0, 12.0, "X")]
    real = [_real(f"r{i % 4}", [e for e in full if e[0] < 0] * (i % 3 + 1), full * (i % 2 + 3)) for i in range(40)]
    b = AN.a8(real, _rates())["A8b"]
    for k in ("neg_slow", "neg_edge"):
        assert b[k]["status"] == "pass" and b[k]["pass"] is True
    for k in ("pos_slow", "pos_edge"):                                          # x100 zero: undefined, fails closed
        assert b[k]["pass"] is False and b[k]["status"] == "not_evaluable_undefined_ratio"
    assert b["pass"] is False
    none = [_real(f"r{i % 4}") for i in range(8)]
    nb = AN.a8(none, _rates())["A8b"]
    assert all(nb[k]["pass"] is False for k in ("neg_slow", "pos_slow", "neg_edge", "pos_edge")) and not nb["pass"]
    slow = (-10, 1.0, 12.0, "X")

    def cells(n_info, n=40):                     # n_info CPIs carry neg-slow counts (2 or 3 x100 against 3 f50)
        return [_real(f"r{i % 4}", [slow] * (2 + (i // 4) % 2) if i < n_info else [], [slow] * 3 if i < n_info else [])
                for i in range(n)]
    lo = AN.a8(cells(14), _rates())["A8b"]["neg_slow"]
    assert lo["status"] == "not_evaluable_low_information" and lo["pass"] is False and "NOT EVALUABLE" in lo["note"]
    assert lo["f50"] == 42 and lo["information"]["f50_cpis"] == 14             # 42 counts, but only 14 CPIs
    ok = AN.a8(cells(15), _rates())["A8b"]["neg_slow"]
    assert ok["status"] == "pass" and ok["pass"] is True                        # 15 informative CPIs: compared
    same = [_real(f"r{i % 4}", [slow] * 3, [slow] * 3) for i in range(40)]      # identical paired counts: SE = 0
    z = AN.a8(same, _rates())["A8b"]
    assert z["neg_slow"]["status"] == "not_evaluable_undefined_ratio" and z["neg_slow"]["pass"] is False
    assert z["pass"] is False                                                   # a NOT EVALUABLE cell blocks A8b
