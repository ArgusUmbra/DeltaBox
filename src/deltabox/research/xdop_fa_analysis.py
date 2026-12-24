"""RESEARCH ONLY (Phase 5 Task 005B-2): statistics and figures of the EXPLORATORY failure analysis (xdop-fa-0.2x).

Reads the frozen 005B outputs (results/processed/phase5_task005b/*.json, never rewritten) and the 005B-2 experiment
outputs (results/processed/phase5_task005b2/e1*, e5, e8), writes analysis.json and fig_005b2_*.png next to them.
  python -m deltabox.research.xdop_fa_analysis
Every number here is exploratory: it explains the 005B failures and sizes a future protocol; it is not a validation.

Key device - the crossing level.  For one injected echo in one CPI the residual statistic Zmax(a) rises with the echo
level a; the crossing level is the lowest level from which Zmax >= threshold at every higher level (interpolated on the
0.5 dB grid).  Detection probability at level a is then P(crossing <= a): the psychometric curve is the empirical CDF
of crossing levels, its 90 % point is the (continuous) MDS90, and its uncertainty comes from resampling CPIs."""
import json
import os

import numpy as np
from scipy import stats

from ..provenance.runs import PROCESSED

D5B = os.path.join(PROCESSED, "phase5_task005b")
D2 = os.path.join(PROCESSED, "phase5_task005b2")
RNG = np.random.default_rng(20261024)
INNER = (-30.0, 45.0, -49.0, 49.0, 50.0)
OUTER = (-51.0, 75.0, -98.0)
BOUND = (-49.0, 49.0, 50.0, -51.0)


def _load(d, name):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


def cp(k, n, conf=0.95):
    """Clopper-Pearson interval."""
    a = (1 - conf) / 2
    lo = 0.0 if k == 0 else stats.beta.ppf(a, k, n - k + 1)
    hi = 1.0 if k == n else stats.beta.ppf(1 - a, k + 1, n - k)
    return float(lo), float(hi)


def logistic_fit(levels, det):
    """MLE of P(det | a) = 1 / (1 + exp(-(a - l50) / s)) on binary outcomes.  Returns l50, s, l90."""
    from scipy.optimize import minimize
    a, y = np.asarray(levels, float), np.asarray(det, float)

    def nll(p):
        z = (a - p[0]) / np.exp(p[1])
        return np.sum(np.logaddexp(0, -z) * y + np.logaddexp(0, z) * (1 - y))
    r = minimize(nll, [np.median(a), 0.0], method="Nelder-Mead")
    l50, s = r.x[0], float(np.exp(r.x[1]))
    return float(l50), s, float(l50 + s * np.log(9))


# ===================================================================== A6 / A7 on the ORIGINAL 005B data
def mds90_rule(frac, lv):
    for i in range(len(lv)):
        if (frac[i:] >= 0.9).all():
            return float(lv[i])
    return None


def original_rule(mds):
    """005B A6 (per delay, outer worst - inner median <= 1.5 dB) and A7 (spread of -49/50/-51 <= 1.5 dB)."""
    a6 = all(max(mds[(t, f)] for f in (-51.0, 60.0, -75.0, 90.0, -98.0)) - np.median([mds[(t, f)] for f in
             (10.0, -30.0, 45.0, -49.0, 50.0)]) <= 1.5 for t in (10, 30))
    a7 = all(max(mds[(t, f)] for f in (-49.0, 50.0, -51.0)) - min(mds[(t, f)] for f in (-49.0, 50.0, -51.0)) <= 1.5
             for t in (10, 30))
    return a6, a7


def a6_original():
    ho = _load(D5B, "heldout.json")
    h3 = ho["H3"]
    lv = np.array([l["a_db"] for l in h3[0]["echo"][0]["levels"]])
    pts = {}
    for r in h3:
        for e in r["echo"]:
            k = (e["tau"], e["f"])
            pts.setdefault(k, {"x": [], "f": []})
            pts[k]["x"].append([bool(l["x100"] and l["x100"]["det"]) for l in e["levels"]])
            pts[k]["f"].append([bool(l.get("f50") and l["f50"]["det"]) for l in e["levels"]] if abs(e["f"]) <= 50 else None)
    n = len(h3)
    table = {}
    for k, v in sorted(pts.items()):
        M = np.array(v["x"])
        table[f"{k[0]}|{k[1]:+.1f}"] = {"n": n, "mds90": mds90_rule(M.mean(0), lv),
                                         "det": M.sum(0).tolist(), "ci95": [cp(int(x), n) for x in M.sum(0)]}
    pooled = {}
    for t in (10, 30):
        for band, fs in (("inner", (10.0, -30.0, 45.0, -49.0, 50.0)), ("outer", (-51.0, 60.0, -75.0, 90.0, -98.0))):
            M = np.concatenate([np.array(pts[(t, f)]["x"]) for f in fs])
            pooled[f"{t}|{band}"] = {"n": int(M.shape[0]), "det": M.sum(0).tolist(),
                                     "ci95": [cp(int(x), M.shape[0]) for x in M.sum(0)]}
    # two-proportion comparisons inner vs outer at the three transition levels (Fisher, pooled per delay)
    comp = {}
    for t in (10, 30):
        for i in range(3):
            ki, ni = pooled[f"{t}|inner"]["det"][i], pooled[f"{t}|inner"]["n"]
            ko, no = pooled[f"{t}|outer"]["det"][i], pooled[f"{t}|outer"]["n"]
            comp[f"{t}|{lv[i]:+.1f}"] = {"inner": [ki, ni], "outer": [ko, no],
                                         "fisher_p_two_sided": float(stats.fisher_exact([[ki, ni - ki], [ko, no - ko]])[1])}
    # paired research vs frozen detector on the same inner injections (McNemar exact)
    b = c = 0
    dz = []
    for r in h3:
        for e in r["echo"]:
            if abs(e["f"]) > 50:
                continue
            for l in e["levels"]:
                x = bool(l["x100"] and l["x100"]["det"])
                f = bool(l.get("f50") and l["f50"]["det"])
                b += x and not f
                c += f and not x
                if l["x100"] and l.get("f50"):
                    dz.append(l["x100"]["Z_res_db"] - l["f50"]["Z_res_db"])
    mcn = float(stats.binomtest(min(b, c), b + c, 0.5).pvalue) if b + c else 1.0
    # pooled logistic (all non-edge points, both delays) and the null distribution of the ORIGINAL decision rule
    A, Y = [], []
    for k, v in pts.items():
        if abs(k[1]) > 99.0:
            continue
        for row in v["x"]:
            A += list(lv)
            Y += row
    l50, s, l90 = logistic_fit(A, Y)
    p = 1 / (1 + np.exp(-(lv - l50) / s))
    keys = [k for k in pts if abs(k[1]) <= 99.0]
    nsim, fail6, fail7 = 4000, 0, 0
    for _ in range(nsim):
        mds = {k: mds90_rule(RNG.binomial(n, p) / n, lv) for k in keys}
        a6, a7 = original_rule(mds)
        fail6 += not a6
        fail7 += not a7
    return {"levels": lv.tolist(), "n_cpis": n, "points": table, "pooled": pooled, "inner_vs_outer": comp,
            "paired_x100_vs_f50": {"x100_only": int(b), "f50_only": int(c), "mcnemar_p": mcn,
                                   "dZ_res_db_median": float(np.median(dz)), "dZ_res_db_iqr": np.percentile(dz, [25, 75]).tolist(),
                                   "n_pairs": len(dz)},
            "pooled_logistic": {"l50_db": l50, "slope_db": s, "l90_db": l90},
            "null_rule_simulation": {"nsim": nsim, "assumption": "every point has the pooled curve; 16 independent CPIs",
                                     "p_fail_A6": fail6 / nsim, "p_fail_A7": fail7 / nsim}}


# ===================================================================== E1 crossing levels
def crossing(zdb, lv, thr_db):
    """Crossing level per row of zdb [..., L] (NaN when the echo is not stably detected by the top level;
    -inf when detected at every level)."""
    ok = zdb >= thr_db
    L = len(lv)
    nf = ~ok
    has = nf.any(-1)
    last = np.where(has, L - 1 - np.argmax(nf[..., ::-1], -1), -1)
    out = np.full(zdb.shape[:-1], -np.inf)
    idx = np.where(has & (last < L - 1))
    li = last[idx]
    z0 = zdb[idx + (li,)]
    z1 = zdb[idx + (li + 1,)]
    frac = np.clip((thr_db - z0) / np.maximum(z1 - z0, 1e-9), 0, 1)
    out[idx] = lv[li] + frac * (lv[1] - lv[0])
    out[np.where(has & (last == L - 1))] = np.nan
    return out


def q90(x):
    x = np.asarray(x, float)
    x = np.where(np.isnan(x), np.inf, x)
    return float(np.quantile(x, 0.9, method="linear")) if np.isfinite(np.quantile(x, 0.9)) else float("inf")


def boot_q90(C, cols, B=2000):
    """L90 of the pooled crossing levels of echo columns `cols` and its CPI-bootstrap 95 % interval."""
    est = q90(C[:, cols].ravel())
    n = C.shape[0]
    bs = [q90(C[RNG.integers(0, n, n)][:, cols].ravel()) for _ in range(B)]
    return est, np.percentile(bs, [2.5, 97.5]).tolist(), bs


def e1_analysis(e1, arr):
    lv = arr["levels"]
    echoes = [(int(x[0]), float(x[1])) for x in arr["echoes"]]
    zx_db, zf_db = 10 * np.log10(e1["z_x"]), 10 * np.log10(e1["z_f"])
    ok = np.array([not r["unassessable"] for r in e1["cpis"]])
    Cx = crossing(arr["inj_x"][ok], lv, zx_db)               # research map, research threshold
    Cxf = crossing(arr["inj_x"][ok], lv, zf_db)              # research map, frozen threshold (threshold effect)
    Cf = crossing(arr["inj_f"][ok], lv, zf_db)               # frozen map, frozen threshold
    n = Cx.shape[0]
    col = {e: i for i, e in enumerate(echoes)}
    per = {}
    for e in echoes:
        i = col[e]
        est, ci, _ = boot_q90(Cx, [i], B=1000)
        rec = {"x100": {"l90": est, "ci95": ci, "l50": float(np.nanmedian(Cx[:, i])),
                        "never": int(np.isnan(Cx[:, i]).sum())},
               "x100_at_frozen_z": {"l90": q90(Cxf[:, i])}}
        if abs(e[1]) <= 50:
            est_f, ci_f, _ = boot_q90(Cf, [i], B=1000)
            rec["f50"] = {"l90": est_f, "ci95": ci_f, "l50": float(np.nanmedian(Cf[:, i]))}
            d = Cx[:, i] - Cf[:, i]
            rec["paired_crossing_diff_x_minus_f_db"] = {"median": float(np.nanmedian(d)), "mean": float(np.nanmean(d)),
                                                        "p95_abs": float(np.nanpercentile(np.abs(d), 95))}
        per[f"{e[0]}|{e[1]:+g}"] = rec
    # band comparisons (A6) and boundary contrasts (A7), CPI bootstrap
    bands = {}
    for t in (10, 30):
        ii = [col[(t, f)] for f in INNER]
        oo = [col[(t, f)] for f in OUTER]
        ei, ci_i, bi = boot_q90(Cx, ii)
        eo, ci_o, bo = boot_q90(Cx, oo)
        # paired bootstrap of the difference (same CPI resample for both bands)
        bd = []
        for _ in range(2000):
            s = RNG.integers(0, n, n)
            bd.append(q90(Cx[s][:, oo].ravel()) - q90(Cx[s][:, ii].ravel()))
        bands[str(t)] = {"inner_l90": ei, "inner_ci": ci_i, "outer_l90": eo, "outer_ci": ci_o,
                         "outer_minus_inner": eo - ei, "diff_ci95": np.percentile(bd, [2.5, 97.5]).tolist(),
                         "diff_ci90": np.percentile(bd, [5, 95]).tolist()}
    contrasts = {}
    for name, a, b in (("-49 vs -51 (tau 10)", (10, -49.0), (10, -51.0)), ("-49 vs -51 (tau 30)", (30, -49.0), (30, -51.0)),
                       ("-49 vs +49 (tau 10)", (10, -49.0), (10, 49.0)), ("-49 vs +50 (tau 10)", (10, -49.0), (10, 50.0)),
                       ("-49 vs -30 (tau 10)", (10, -49.0), (10, -30.0)),
                       ("-49.0625 vs -49 (half bin)", (10, -49.0625), (10, -49.0)),
                       ("75.0625 vs 75 (half bin)", (10, 75.0625), (10, 75.0))):
        ia, ib = col[a], col[b]
        d = Cx[:, ia] - Cx[:, ib]
        bd = []
        for _ in range(2000):
            s = RNG.integers(0, n, n)
            bd.append(q90(Cx[s, ia]) - q90(Cx[s, ib]))
        contrasts[name] = {"l90_diff": q90(Cx[:, ia]) - q90(Cx[:, ib]), "ci95": np.percentile(bd, [2.5, 97.5]).tolist(),
                           "paired_median_db": float(np.nanmedian(d)),
                           "wilcoxon_p": float(stats.wilcoxon(d[np.isfinite(d)]).pvalue)}
    # variance decomposition of finite crossing levels: CPI effect vs residual (two-way, no interaction)
    nonedge = [col[e] for e in echoes if abs(e[1]) <= 98.0]
    X = Cx[:, nonedge]
    X = np.where(np.isfinite(X), X, np.nan)
    mu_e = np.nanmean(X, 0)
    u = np.nanmean(X - mu_e, 1)
    resid = X - mu_e - u[:, None]
    var_u, var_e = float(np.nanvar(u)), float(np.nanvar(resid))
    # the ORIGINAL decision rule applied to resamples of 16 CPIs at the original 2.5 dB levels (empirical null)
    grid = np.arange(-65.0, -49.9, 2.5)
    gi = [int(np.argmin(np.abs(lv - g))) for g in grid]
    det = arr["inj_x"][ok][:, :, gi] >= zx_db                  # [cpi, echo, 7]; above -50 dB treated as detected
    sims, f6, f7 = 4000, 0, 0
    a6_in = (-30.0, 45.0, -49.0, 50.0)
    for _ in range(sims):
        s = RNG.choice(n, 16, replace=False)
        fr = det[s].mean(0)
        mds = {e: next((float(grid[i]) for i in range(len(grid)) if (fr[col[e]][i:] >= 0.9).all()), -50.0 + 2.5)
               for e in echoes}
        a6 = all(max(mds[(t, f)] for f in OUTER) - np.median([mds[(t, f)] for f in a6_in]) <= 1.5 for t in (10, 30))
        a7 = all(max(mds[(t, f)] for f in (-49.0, 50.0, -51.0)) - min(mds[(t, f)] for f in (-49.0, 50.0, -51.0)) <= 1.5
                 for t in (10, 30))
        f6 += not a6
        f7 += not a7
    # sensitivity curves for the figure
    curves = {f"{e[0]}|{e[1]:+g}": {"x100": [float(np.mean(np.nan_to_num(Cx[:, col[e]], nan=np.inf) <= a)) for a in lv],
                                    "f50": [float(np.mean(np.nan_to_num(Cf[:, col[e]], nan=np.inf) <= a)) for a in lv]
                                    if abs(e[1]) <= 50 else None} for e in echoes}
    return {"n_cpis": int(n), "n_unassessable_excluded": int((~ok).sum()), "per_echo": per, "bands": bands,
            "contrasts": contrasts, "variance_db2": {"cpi": var_u, "residual": var_e,
                                                    "icc": var_u / (var_u + var_e)},
            "threshold_effect_db": {"z_x_minus_z_f_db": zx_db - zf_db},
            "original_rule_on_resampled_e1": {"nsim": sims, "p_fail_A6": f6 / sims, "p_fail_A7": f7 / sims,
                                              "levels": grid.tolist()},
            "curves": curves, "levels": lv.tolist()}


# ===================================================================== A8
ZONES = ("slow", "edge3_6", "mid", "outer")
NROWS = {"neg": 42, "pos": 42}                     # tau -45..-4 and 4..45 (edge rows excluded)


def _zone(f):
    a = abs(f)
    return "slow" if a <= 3 else "edge3_6" if a <= 6 else "mid" if a <= 50 else "outer"


def _region(t):
    return "neg" if t < -3 else "pos" if t > 3 else "near"


def a8_analysis(e1, e1c, arr, ho):
    fr = arr["freqs"]
    cells = {z: int(np.sum([_zone(f) == z for f in fr])) for z in ZONES}
    out = {"cells_per_row": cells}

    def tally(recs, mode):
        T = {}
        for r in recs:
            for e in r[mode]["exceed"]:
                key = (_region(e[0]), _zone(e[1]))
                T.setdefault(key, []).append(e)
        return T
    for mode in ("x100", "f50"):
        Tm = tally(e1["cpis"], mode)
        Tc = tally(e1c["pairs"], mode) if e1c else {}
        n_m, n_c = len(e1["cpis"]), len(e1c["pairs"]) if e1c else 0
        rows = {}
        for reg in ("neg", "near", "pos"):
            for z in ZONES:
                em, ec = Tm.get((reg, z), []), Tc.get((reg, z), [])
                labs = {}
                for e in em:
                    labs[e[5]] = labs.get(e[5], 0) + 1
                ncell = cells[z] * (NROWS.get(reg, 7))
                rows[f"{reg}_{z}"] = {"matched": len(em), "matched_per_cpi": len(em) / n_m,
                                      "matched_per_1e4_cells": 1e4 * len(em) / (n_m * ncell),
                                      "control": len(ec), "control_per_cpi": ec and len(ec) / n_c or 0.0,
                                      "labels": labs,
                                      "distinct": labs.get("DISTINCT_COMPONENT_CANDIDATE", 0),
                                      "obs_map_exceed_also": int(sum(1 for e in em if e[3] >= e[2]))}
        out[mode] = rows
    # exact Doppler values, delays and the floor-vs-centred binning of the 005B A8 statistic
    neg_slow = [e for r in e1["cpis"] for e in r["x100"]["exceed"] if e[0] < -3 and abs(e[1]) <= 3]
    fx = np.array([e[1] for e in neg_slow])
    out["neg_slow_x100"] = {"n": len(neg_slow), "at_exactly_0": int(np.sum(fx == 0)),
                            "abs_le_0.5": int(np.sum(np.abs(fx) <= 0.5)),
                            "floor_bins": {str(k): int(v) for k, v in zip(*np.unique(np.floor(fx).astype(int), return_counts=True))},
                            "centred_bins": {str(k): int(v) for k, v in zip(*np.unique(np.round(fx).astype(int), return_counts=True))},
                            "tau": {str(k): int(v) for k, v in zip(*np.unique([e[0] for e in neg_slow], return_counts=True))},
                            "z_res_db_median": float(np.median([e[2] for e in neg_slow])) if neg_slow else None,
                            "explained_fraction_median": float(np.median([e[4] for e in neg_slow])) if neg_slow else None}
    # per-CPI association with cancellation and sync residual
    cnt = np.array([sum(1 for e in r["x100"]["exceed"] if e[0] < -3 and abs(e[1]) <= 6) for r in e1["cpis"]])
    cov = {k: np.array([r["sync"][k] if k in r["sync"] else r[k] for r in e1["cpis"]]) for k in
           ("suppression_db", "wander_3_db", "phase_rms_slow_rad", "cfo_res_hz", "ceiling_db")}
    cov["abs_cfo_res_hz"] = np.abs(cov.pop("cfo_res_hz"))
    out["per_cpi_association_neg_le6Hz"] = {k: {"spearman": float(stats.spearmanr(v, cnt)[0]),
                                                "p": float(stats.spearmanr(v, cnt)[1])} for k, v in cov.items()}
    out["cpis_with_neg_le6Hz_exceed"] = {"matched": int((cnt > 0).sum()), "n": int(len(cnt))}
    if e1c:
        cc = np.array([sum(1 for e in r["x100"]["exceed"] if e[0] < -3 and abs(e[1]) <= 6) for r in e1c["pairs"]])
        out["cpis_with_neg_le6Hz_exceed"].update(control=int((cc > 0).sum()), n_control=int(len(cc)),
                                                 fisher_p=float(stats.fisher_exact([[int((cnt > 0).sum()), int((cnt == 0).sum())],
                                                                                    [int((cc > 0).sum()), int((cc == 0).sum())]])[1]),
                                                 mannwhitney_p=float(stats.mannwhitneyu(cnt, cc).pvalue))
    # mean Z profile near 0 Hz (residual and observed; matched and control)
    sl = np.abs(fr) <= 10
    prof = {"freqs": fr[sl].tolist()}
    for k in ("R_neg", "R_pos", "O_neg", "O_pos"):
        prof[k] = arr[k][:, sl].mean(0).tolist()
        prof[k + "_ref_5_50"] = float(arr[k][:, (np.abs(fr) >= 5) & (np.abs(fr) <= 50)].mean())
    if e1c:
        prof["control_R_neg"] = np.mean([np.asarray(r["profile_R_neg"])[sl] for r in e1c["pairs"]], 0).tolist()
        prof["control_R_neg_ref_5_50"] = float(np.mean([np.asarray(r["profile_R_neg"])[(np.abs(fr) >= 5) & (np.abs(fr) <= 50)]
                                                         for r in e1c["pairs"]]))
    out["profiles"] = prof
    # significance of a single 1 Hz bin holding >= 4 of 16 (005B search-mask reading) under uniform placement
    m, nb = 16, 2 * 96
    sim = RNG.multinomial(m, np.ones(nb) / nb, size=20000).max(1)
    out["max_bin_null_16_in_192"] = {"p_max_ge_4": float(np.mean(sim >= 4))}
    # 005B H2 DISTINCT features near the slow band (tau 4..6, 3 < |f| <= 6)
    near = []
    for mode in ("x100", "f50"):
        for r in e1["cpis"]:
            near += [(mode, r["k0"], e[0], e[1], e[2]) for e in r[mode]["exceed"]
                     if e[5] == "DISTINCT_COMPONENT_CANDIDATE" and 3 < e[0] <= 6 and abs(e[1]) <= 6]
    out["distinct_in_tau4_6_f3_6"] = near
    dpos = {}
    cal = _load(D5B, "calibration_x.json")
    zone_cells = 3 * int(np.sum((np.abs(fr) > 3) & (np.abs(fr) <= 6)))              # tau 4..6 x 3 < |f| <= 6 Hz
    for mode in ("x100", "f50"):
        tot = sum(1 for r in e1["cpis"] for e in r[mode]["exceed"] if e[5] == "DISTINCT_COMPONENT_CANDIDATE")
        zone = sum(1 for x in near if x[0] == mode)
        frac_cells = zone_cells / cal[mode]["cells_pos"]                             # share of the positive search cells
        dpos[mode] = {"distinct_total": tot, "in_zone": zone, "zone_cell_fraction": float(frac_cells),
                      "binom_p_ge": float(stats.binomtest(zone, max(tot, 1), frac_cells, alternative="greater").pvalue) if tot else None}
    out["distinct_zone_enrichment"] = dpos
    return out


# ===================================================================== E5 / E8
def sinc2(x):
    return np.sinc(x) ** 2


def e5_analysis(e5):
    if not e5:
        return None
    cases = e5["cases"]
    out = {"cfo": {}, "wander": {}, "slow_model": {}}
    base = {}
    for c in cases:
        if c["kind"] == "cfo_hz" and c["value"] == 0.0 and "slow_model_hz" not in c:
            base[(c["T"], c["k0"])] = c["suppression_db"]
    for c in cases:
        if "slow_model_hz" in c:
            out["slow_model"].setdefault(f"{c['slow_model_hz']}|{c['value']}", []).append(c["suppression_db"])
            continue
        key = f"{c['T']}|{c['value'] if c['kind'] == 'cfo_hz' else tuple(c['value'])}"
        grp = out["cfo"] if c["kind"] == "cfo_hz" else out["wander"]
        S0 = base.get((c["T"], c["k0"]))
        if c["kind"] == "cfo_hz":
            pred = -10 * np.log10(10 ** (-S0 / 10) + 1 - sinc2(c["value"] * c["T"])) if S0 is not None else None
        else:
            a, fw = c["value"]
            from scipy.special import j0
            pred = -10 * np.log10(10 ** (-S0 / 10) + 1 - j0(a) ** 2) if S0 is not None else None
        grp.setdefault(key, []).append({"k0": c["k0"], "sup": c["suppression_db"], "pred": pred,
                                        "gate_fail": bool(c["unassessable"]), "distinct": c["summary"]["DISTINCT_COMPONENT_CANDIDATE"],
                                        "ctrl": c["summary"]["control_exceedances"], "zones": c["zones"],
                                        "measured_cfo": c["sync"]["cfo_res_hz"], "max_neg_db": c["max_neg_db"]})
    summ = {}
    for grpname in ("cfo", "wander"):
        for key, v in out[grpname].items():
            summ[f"{grpname}|{key}"] = {"n": len(v), "sup_median": float(np.median([x["sup"] for x in v])),
                                        "pred_median": float(np.median([x["pred"] for x in v if x["pred"] is not None])),
                                        "gate_fail": sum(x["gate_fail"] for x in v),
                                        "distinct": sum(x["distinct"] for x in v),
                                        "distinct_while_gate_pass": sum(x["distinct"] for x in v if not x["gate_fail"]),
                                        "ctrl_exceed": sum(x["ctrl"] for x in v),
                                        "neg_slow": sum(x["zones"]["neg_slow"] for x in v),
                                        "pos_slow": sum(x["zones"]["pos_slow"] for x in v),
                                        "neg_edge3_6": sum(x["zones"]["neg_edge3_6"] for x in v),
                                        "max_neg_db_median": float(np.median([x["max_neg_db"] for x in v]))}
    out["summary"] = summ
    out["slow_model"] = {k: float(np.median(v)) for k, v in out["slow_model"].items()}
    # offset at which the 15 dB gate trips (theory, from the median baseline suppression at 2 s)
    S0 = np.median([v for (T, _), v in base.items() if T == 2.0])
    d = np.linspace(0, 0.2, 20001)
    sp = -10 * np.log10(10 ** (-S0 / 10) + 1 - sinc2(d * 2.0))
    out["theory"] = {"S0_median_db": float(S0), "gate_trip_hz_T2": float(d[np.argmax(sp < 15.0)]),
                     "loss_1db_hz_T2": float(d[np.argmax(sp < S0 - 1.0)]), "loss_3db_hz_T2": float(d[np.argmax(sp < S0 - 3.0)])}
    return out


def e8_analysis(e8):
    if not e8:
        return None
    out = {}
    names = [c["name"] for c in e8["cpis"][0]["cases"]]

    def m(c, reg, zone):
        return sum(1 for e in c["exceed"] if _region(e[0]) == reg and _zone(e[1]) == zone)
    for nm in names:
        rows = [next(c for c in r["cases"] if c["name"] == nm) for r in e8["cpis"]]
        out[nm] = {"sup_median": float(np.median([c["suppression_db"] for c in rows])),
                   "neg_slow": int(sum(m(c, "neg", "slow") for c in rows)), "pos_slow": int(sum(m(c, "pos", "slow") for c in rows)),
                   "neg_edge3_6": int(sum(m(c, "neg", "edge3_6") for c in rows)),
                   "near_slow": int(sum(m(c, "near", "slow") for c in rows)),
                   "distinct": int(sum(c["summary"]["DISTINCT_COMPONENT_CANDIDATE"] for c in rows)),
                   "ctrl": int(sum(c["summary"]["control_exceedances"] for c in rows)),
                   "residual_cfo_abs_median": float(np.median([abs(c["sync"]["cfo_res_hz"]) for c in rows])),
                   "phase_rms_slow_median": float(np.median([c["sync"]["phase_rms_slow_rad"] for c in rows]))}
    for nm in names[1:]:
        a = [m(next(c for c in r["cases"] if c["name"] == "none"), "neg", "slow") for r in e8["cpis"]]
        b = [m(next(c for c in r["cases"] if c["name"] == nm), "neg", "slow") for r in e8["cpis"]]
        d = np.array(b) - np.array(a)
        out[nm]["paired_neg_slow_wilcoxon_p"] = float(stats.wilcoxon(d).pvalue) if np.any(d) else 1.0
    return out


def sync_real(e1, retro):
    """Residual frequency offset / slow phase wander of the direct path in real CPIs after the frozen smooth sync."""
    v = np.array([[r["sync"]["cfo_res_hz"], r["sync"]["phase_rms_slow_rad"], r["sync"]["ceiling_db"], r["suppression_db"]]
                  for r in e1["cpis"]])
    return {"n": len(v), "abs_cfo_res_hz": {"median": float(np.median(np.abs(v[:, 0]))), "p95": float(np.percentile(np.abs(v[:, 0]), 95)),
                                            "max": float(np.abs(v[:, 0]).max())},
            "phase_rms_slow_rad": {"median": float(np.median(v[:, 1])), "p95": float(np.percentile(v[:, 1], 95)),
                                   "max": float(v[:, 1].max())},
            "ceiling_db": {"median": float(np.median(v[:, 2])), "p5": float(np.percentile(v[:, 2], 5))},
            "suppression_db": {"median": float(np.median(v[:, 3])), "p5": float(np.percentile(v[:, 3], 5)), "min": float(v[:, 3].min())},
            "spearman_ceiling_vs_suppression": float(stats.spearmanr(v[:, 2], v[:, 3])[0]),
            "cpis_ceiling_below_20db": int((v[:, 2] < 20).sum()), "cpis_gate_fail": int((v[:, 3] < 15).sum())}


# ===================================================================== precision / power for protocol v0.2
def design_power(e1an_C, cols_in, cols_out, ns=(30, 50, 80, 120, 160, 240), margin=1.0, B=600):
    """For n CPIs per point (drawn with replacement from the exploratory E1 population as a stand-in for the future
    population) the sampling SD of L90(outer) - L90(inner), the 90 % CI half-width and the TOST equivalence power at
    +-margin dB when the true difference is the E1 estimate (and when it is 0, by centring)."""
    C = e1an_C
    N = C.shape[0]
    full = q90(C[:, cols_out].ravel()) - q90(C[:, cols_in].ravel())
    res = {}
    for n in ns:
        d = []
        for _ in range(B):
            s = RNG.integers(0, N, n)
            d.append(q90(C[s][:, cols_out].ravel()) - q90(C[s][:, cols_in].ravel()))
        d = np.array(d)
        sd = float(np.std(d))
        hw = 1.645 * sd
        res[str(n)] = {"sd_db": sd, "ci90_halfwidth_db": hw,
                       "tost_power_true_diff_e1": float(np.mean(np.abs(d) + hw < margin)),
                       "tost_power_true_diff_0": float(np.mean(np.abs(d - full) + hw < margin))}
    return {"e1_diff_db": full, "margin_db": margin, "by_n": res}


# ===================================================================== figures
def figures(a6o, e1an, a8, e5an, out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    INK, MUTED, GRID = "#1f2328", "#57606a", "#d0d7de"
    C1, C2, C3, C4 = "#2a78d6", "#eb6834", "#1baf7a", "#6250d6"
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED,
                         "ytick.color": MUTED, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
                         "axes.spines.top": False, "axes.spines.right": False})
    paths = []
    # 1 original 005B detection fractions with CIs
    fig, axs = plt.subplots(1, 2, figsize=(9, 3.4), sharey=True)
    lv = np.array(a6o["levels"])
    for ax, t in zip(axs, (10, 30)):
        for band, c in (("inner", C1), ("outer", C2)):
            p = a6o["pooled"][f"{t}|{band}"]
            fr = np.array(p["det"]) / p["n"]
            ci = np.array(p["ci95"])
            ax.errorbar(lv[:6] + (0.25 if band == "outer" else -0.25), fr[:6], yerr=[fr[:6] - ci[:6, 0], ci[:6, 1] - fr[:6]],
                        fmt="o-", color=c, ms=4, lw=1.5, capsize=2, label=f"{band} ({p['n']} trials/level)")
        ax.axhline(0.9, color=MUTED, lw=0.8, ls="--")
        ax.set_title(f"005B H3 as run, tau = {t}", color=INK)
        ax.set_xlabel("echo level (dB re direct path)")
    axs[0].set_ylabel("detection fraction (95 % CP)")
    axs[0].legend(frameon=False, loc="lower right")
    fig.tight_layout()
    paths.append(os.path.join(out_dir, "fig_005b2_1_original_a6.png"))
    fig.savefig(paths[-1], dpi=150)
    plt.close(fig)
    if e1an:
        # 2 fine sensitivity curves
        fig, axs = plt.subplots(1, 2, figsize=(9, 3.6), sharey=True)
        lv = np.array(e1an["levels"])
        for ax, t in zip(axs, (10, 30)):
            for f, c in ((-30.0, MUTED), (-49.0, C1), (50.0, C3), (-51.0, C2), (75.0, C4), (-98.0, "#e34948")):
                k = f"{t}|{f:+g}"
                ax.plot(lv, e1an["curves"][k]["x100"], color=c, lw=1.6, label=f"{f:+g} Hz")
            k = f"{t}|-49"
            ax.plot(lv, e1an["curves"][k]["f50"], color=C1, lw=1.2, ls="--", label="-49 Hz, frozen +-50")
            ax.axhline(0.9, color=MUTED, lw=0.8, ls=":")
            ax.set_xlim(-72, -52)
            ax.set_title(f"E1 (exploratory), tau = {t}, {e1an['n_cpis']} CPIs", color=INK)
            ax.set_xlabel("echo level (dB re direct path)")
        axs[0].set_ylabel("P(detected)")
        axs[1].legend(frameon=False, loc="lower right", fontsize=8)
        fig.tight_layout()
        paths.append(os.path.join(out_dir, "fig_005b2_2_sensitivity_curves.png"))
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)
        # 3 L90 by Doppler with CIs
        fig, ax = plt.subplots(figsize=(9, 3.4))
        for t, mk, dx in ((10, "o", -0.6), (30, "s", 0.6)):
            ks = [k for k in e1an["per_echo"] if k.startswith(f"{t}|")]
            fs = np.array([float(k.split("|")[1]) for k in ks])
            o = np.argsort(fs)
            for name, c, off in (("x100", C1, 0.0), ("f50", C2, 0.0)):
                xs, ys, lo, hi = [], [], [], []
                for i in o:
                    r = e1an["per_echo"][ks[i]].get(name)
                    if r is None or not np.isfinite(r["l90"]):
                        continue
                    xs.append(fs[i] + dx + (1.2 if name == "f50" else 0))
                    ys.append(r["l90"])
                    lo.append(r["l90"] - r["ci95"][0])
                    hi.append(r["ci95"][1] - r["l90"])
                ax.errorbar(xs, ys, yerr=[lo, hi], fmt=mk, color=c, ms=4, capsize=2, lw=1,
                            label=f"{'research +-100' if name == 'x100' else 'frozen +-50'}, tau {t}")
        ax.axvspan(-51.5, -48.5, color=GRID, alpha=0.5, lw=0)
        ax.axvspan(48.5, 51.5, color=GRID, alpha=0.5, lw=0)
        ax.set_xlabel("injected Doppler (Hz)")
        ax.set_ylabel("L90 (dB re direct), 95 % CPI bootstrap")
        ax.legend(frameon=False, fontsize=8, ncol=2)
        fig.tight_layout()
        paths.append(os.path.join(out_dir, "fig_005b2_3_l90_by_doppler.png"))
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)
    if a8:
        # 4 near-zero profile
        pr = a8["profiles"]
        fig, ax = plt.subplots(figsize=(9, 3.4))
        f = np.array(pr["freqs"])
        ax.plot(f, 10 * np.log10(np.array(pr["O_neg"]) / pr["O_neg_ref_5_50"]), color=MUTED, lw=1.2, label="observed map O, tau < -3")
        ax.plot(f, 10 * np.log10(np.array(pr["R_neg"]) / pr["R_neg_ref_5_50"]), color=C1, lw=1.6, label="residual map R, tau < -3")
        ax.plot(f, 10 * np.log10(np.array(pr["R_pos"]) / pr["R_pos_ref_5_50"]), color=C3, lw=1.2, label="residual map R, tau > 3")
        if "control_R_neg" in pr:
            ax.plot(f, 10 * np.log10(np.array(pr["control_R_neg"]) / pr["control_R_neg_ref_5_50"]), color=C2, lw=1.2,
                    ls="--", label="unrelated-reference control R, tau < -3")
        ax.axvspan(-3, 3, color=GRID, alpha=0.5, lw=0)
        ax.set_xlabel("Doppler (Hz)")
        ax.set_ylabel("mean Z re 5-50 Hz mean (dB)")
        ax.legend(frameon=False, fontsize=8)
        fig.tight_layout()
        paths.append(os.path.join(out_dir, "fig_005b2_4_near_zero_profile.png"))
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)
    if e5an:
        fig, ax = plt.subplots(figsize=(6.5, 3.6))
        x = np.linspace(0, 0.8, 400)
        S0 = e5an["theory"]["S0_median_db"]
        ax.plot(x, -10 * np.log10(10 ** (-S0 / 10) + 1 - sinc2(x)), color=MUTED, lw=1.2, label="constant-gain theory")
        for T, c in ((1.0, C3), (2.0, C1), (4.0, C2)):
            pts = [(float(k.split("|")[2]) * T, s["sup_median"]) for k, s in e5an["summary"].items()
                   if k.startswith(f"cfo|{T}|")]
            pts.sort()
            if pts:
                ax.plot(*zip(*pts), "o", color=c, ms=4, label=f"measured, T = {T:g} s")
        ax.axhline(15, color="#e34948", lw=0.8, ls="--", label="quality gate 15 dB")
        ax.set_xlabel("residual offset x CPI length (delta f T)")
        ax.set_ylabel("broadcast-model suppression (dB)")
        ax.set_xlim(0, 0.8)
        ax.legend(frameon=False, fontsize=8)
        fig.tight_layout()
        paths.append(os.path.join(out_dir, "fig_005b2_5_cfo_suppression.png"))
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)
    return paths


def main():
    import hashlib
    res = {"label": "EXPLORATORY - 005B-2 failure analysis; not confirmatory; the 005B NO-GO is unchanged"}
    res["a6_original"] = a6_original()
    ho = _load(D5B, "heldout.json")
    e1, e1c, e5, e8 = (_load(D2, n) for n in ("e1.json", "e1c.json", "e5.json", "e8.json"))
    arr = dict(np.load(os.path.join(D2, "e1.npz"))) if os.path.exists(os.path.join(D2, "e1.npz")) else None
    e1an = None
    if e1 and arr is not None:
        e1an = e1_analysis(e1, arr)
        res["e1"] = e1an
        ok = np.array([not r["unassessable"] for r in e1["cpis"]])
        C = crossing(arr["inj_x"][ok], arr["levels"], 10 * np.log10(e1["z_x"]))
        col = {tuple(x): i for i, x in enumerate(arr["echoes"])}
        res["design_power"] = {str(t): design_power(C, [col[(t, f)] for f in INNER], [col[(t, f)] for f in OUTER])
                               for t in (10, 30)}
        res["a8"] = a8_analysis(e1, e1c, arr, ho)
        res["sync_real"] = sync_real(e1, None)
    res["e5"] = e5_analysis(e5)
    res["e8"] = e8_analysis(e8)
    for k in ("e1", "e1c", "e5", "e8"):
        p = os.path.join(D2, k + ".json")
        if os.path.exists(p):
            res.setdefault("inputs_sha256", {})[k] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    res["figures"] = figures(res["a6_original"], e1an, res.get("a8"), res["e5"], D2)
    with open(os.path.join(D2, "analysis.json"), "w") as f:
        json.dump(res, f, indent=1, default=lambda o: o.tolist() if isinstance(o, np.ndarray) else float(o))
    print(os.path.join(D2, "analysis.json"))


if __name__ == "__main__":
    main()
