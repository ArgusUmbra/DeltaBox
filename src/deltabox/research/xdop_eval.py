"""RESEARCH ONLY (Phase 5 Task 005B): calibration, held-out validation and retrospective comparison of xdop-research-0.1.
Stages (run in this order; each reads the previous stage's frozen outputs, never the retrospective ones):
  python -m deltabox.research.xdop_eval calibrate   -> calibration_x.json   (training half only)
  python -m deltabox.research.xdop_eval heldout     -> heldout.json          (H1-H5, acceptance A1-A8)
  python -m deltabox.research.xdop_eval retro       -> retrospective.json    (EXPLORATORY; requires heldout.json)
  python -m deltabox.research.xdop_eval bench       -> bench.json
Pre-registration: results/processed/phase5_task005b/preregistration.json (written before any of these ran).
RAW is read only; hashes verified in the parent (broadcast_003b.verify_all) before workers read."""
import json
import os
import sys
import time
import tracemalloc

import numpy as np

from ..analysis import broadcast_003b as B3
from ..dsp import align as A
from ..dsp import broadcast as BR
from ..dsp import discriminate as D
from ..dsp import sourcesim as SS
from ..provenance.runs import PROCESSED
from . import xdop as XD

OUT = os.path.join(PROCESSED, "phase5_task005b")
Z_FROZEN = 13.761342175297683          # frozen 2 s z_map (calibration.json); used only for the +-50 comparison
RETRO = ["20261023_000002_dual_capture_60s_1024000", "20261023_000001_dual_capture_60s_1024000",
         "20261018_000007_dual_capture_60s_1024000", "20261018_000009_dual_capture_60s_1024000"]
INJ_DELAYS = (10, 30)
INJ_DOPPLER = (10.0, -30.0, 45.0, -49.0, 50.0, -51.0, 60.0, -75.0, 90.0, -98.0, 99.5, -99.5)
INJ_LEVELS = np.arange(-65.0, -27.4, 2.5)


def _j(o):
    if isinstance(o, dict):
        return {str(k): _j(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_j(v) for v in o]
    if isinstance(o, np.ndarray):
        return _j(o.tolist())
    if isinstance(o, (np.complexfloating, complex)):
        return [float(o.real), float(o.imag)]
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, float) and not np.isfinite(o):
        return None
    return o


def save(name, obj):
    os.makedirs(OUT, exist_ok=True)
    obj = dict(obj, label=XD.LABEL, algorithm=XD.config_record())
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(_j(obj), f, indent=1)
    return os.path.join(OUT, name)


def load(name):
    with open(os.path.join(OUT, name)) as f:
        return json.load(f)


def _peaks(ex, name, region, n=5):
    """Top local maxima of Z in a region (tau, f, Z) - for the artefact (Doppler-position) analysis."""
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    m = D.search_mask(ex, region, XD.CONFIGS[name][0]) & D._local_max(np.abs(ex["R"]) ** 2)
    idx = np.argwhere(m)
    if not len(idx):
        return []
    v = Z[m]
    o = np.argsort(-v)[:n]
    return [(int(ex["taus"][idx[i][0]]), float(ex["freqs"][idx[i][1]]), float(v[i])) for i in o]


# ===================================================================== controls (calibration + H1)
def control_job(args):
    rid, k0, ku = args
    c = B3.build(rid, k0, 2.0)
    cu = B3.build(rid, ku, 2.0)
    ex = XD.explain(dict(c, r_ext=cu["r_ext"]), "x100")
    exs = XD.slice_frozen(ex)
    return {"k0": k0, "k_u": ku, "t_s": k0 * 0.05,
            "x100": {"max_pos": XD.max_stat(ex, "positive"), "max_neg": XD.max_stat(ex, "negative"),
                     "cells_pos": XD.region_cells(ex), "peaks_pos": _peaks(ex, "x100", "positive"),
                     "peaks_neg": _peaks(ex, "x100", "negative")},
            "f50": {"max_pos": XD.max_stat(exs, "positive", "f50"), "max_neg": XD.max_stat(exs, "negative", "f50"),
                    "cells_pos": XD.region_cells(exs, "f50")},
            "suppression_db": ex["model_info"]["suppression_db"]}


def _pairs(half):
    st, _ = B3.starts_for(B3.LONG, 2.0)
    sel = (lambda k: k * 0.05 < B3.SPLIT_S) if half == "train" else (lambda k: k * 0.05 >= B3.SPLIT_S)
    return [(B3.LONG, k, u) for k, u in B3.pairs(st, 2.0, max_n=60, sel=sel)]


def run_calibrate():
    t0 = time.time()
    ver = B3.verify_all([B3.LONG])
    jobs = _pairs("train")
    with B3._pool() as ex:
        out = list(ex.map(control_job, jobs))
    res = {"data": "600 s run training half, unrelated-reference control maps", "recordings": ver, "n_maps": len(out)}
    for name in ("x100", "f50"):
        mp = [o[name]["max_pos"] for o in out]
        m_eff = D.fit_meff(mp)
        z = D.threshold(0.01, m_eff)
        res[name] = {"m_eff": m_eff, "cells_pos": out[0][name]["cells_pos"], "m_eff_over_cells": m_eff / out[0][name]["cells_pos"],
                     "z": z, "z_db": 10 * np.log10(z), "train_exceed_pos": int(sum(v >= z for v in mp)),
                     "train_exceed_neg": int(sum(o[name]["max_neg"] >= z for o in out)),
                     "max_pos_db": (10 * np.log10(mp)).tolist()}
    rel = abs(res["f50"]["z"] - Z_FROZEN) / Z_FROZEN
    res["A1_reproduction"] = {"frozen_z": Z_FROZEN, "reproduced_z": res["f50"]["z"], "relative_difference": rel, "pass": rel <= 1e-6}
    res["z_x"] = res["x100"]["z"]
    res["controls"] = out
    print("calibrated", {n: (res[n]["z_db"], res[n]["m_eff"]) for n in ("x100", "f50")}, res["A1_reproduction"], round(time.time() - t0))
    print(save("calibration_x.json", res))


# ===================================================================== H2 real CPIs (+ mirror, + injected track)
def track_truth(t, t0=300.0, t1=600.0):
    """H2 synthetic track spanning the test half: Doppler +95 -> -95 Hz, delay 10 -> 40 samples, -48 dB."""
    u = (t - t0) / (t1 - t0)
    return int(round(10 + 30 * u)), 95.0 - 190.0 * u, -48.0


def h2_job(args):
    rid, k0, z_x, retro = args
    run = B3._run(rid)
    c = B3.build(rid, k0, 2.0)
    ex = XD.explain(c, "x100") if retro else D.explain(c, B3.FS, XD.XCFG, keep_signals=True)
    exs = XD.slice_frozen(ex)
    q = B3.ref_quality(c)
    q["coherence"] = B3.block_coherence(rid, k0, 40)
    q["valid"] = True
    why = D.assess_quality(ex, q, XD.XCFG)
    amb_x, amb_f = XD.ambiguity(c, "x100"), XD.ambiguity(c, "f50")
    out = {"rid": rid, "k0": k0, "t0_s": c["t0_s"], "unassessable": why, "suppression_db": ex["model_info"]["suppression_db"]}
    for name, e, amb, z in (("x100", ex, amb_x, z_x), ("f50", exs, amb_f, Z_FROZEN)):
        feats, summ = XD.classify(e, z, amb, name, unassessable=why)
        em, ambm = XD.mirrored(e, amb)
        _, sm = XD.classify(em, z, ambm, name, unassessable=why)
        out[name] = {"summary": summ, "mirror_summary": sm,
                     "distinct": [{k: f[k] for k in ("tau", "f_hz", "Z_res_db", "Z_obs_db")} for f in feats
                                  if f["label"] == "DISTINCT_COMPONENT_CANDIDATE"],
                     "exceed": [(f["tau"], f["f_hz"], f["Z_res_db"], f["label"]) for f in feats if f["Z_res_db"] >= 10 * np.log10(z)],
                     "max_pos": XD.max_stat(e, "positive", name), "max_neg": XD.max_stat(e, "negative", name)}
    if not retro:                                   # injected track (truth known), same map, linear operators
        tau, f, a = track_truth(c["t0_s"] + 1.0)
        t = XD.unit_echo(c, ex["_fit"].g_direct, tau, f)
        Ot, Rt = D.apply_component(ex, c, t, B3.FS)
        amp = 10 ** (a / 20)
        trk = {"tau": tau, "f": f, "a_db": a}
        exa = XD.with_component(ex, Ot, Rt, amp)
        fa, _ = XD.classify(exa, z_x, amb_x, "x100")
        h = XD.match(fa, tau, f)
        trk["x100"] = {"label": h["label"] if h else None, "Z_res_db": h["Z_res_db"] if h else None,
                       "dtau": h["tau"] - tau if h else None, "df": h["f_hz"] - f if h else None}
        if abs(f) <= 50.0:
            exsa = XD.slice_frozen(exa)
            fb, _ = XD.classify(exsa, Z_FROZEN, amb_f, "f50")
            hb = XD.match(fb, tau, f)
            trk["f50"] = {"label": hb["label"] if hb else None, "Z_res_db": hb["Z_res_db"] if hb else None}
        else:
            trk["f50"] = {"label": "OUTSIDE_MAP"}
        out["track"] = trk
    return out


# ===================================================================== H3 injection
def h3_job(args):
    rid, k0, z_x = args
    c = B3.build(rid, k0, 2.0)
    ex = D.explain(c, B3.FS, XD.XCFG, keep_signals=True)
    exs = XD.slice_frozen(ex)
    amb_x, amb_f = XD.ambiguity(c, "x100"), XD.ambiguity(c, "f50")
    g = ex["_fit"].g_direct
    T = c["N"] / B3.FS
    _, s0 = XD.classify(ex, z_x, amb_x)
    out = {"k0": k0, "t0_s": c["t0_s"], "suppression_db": ex["model_info"]["suppression_db"],
           "baseline_distinct_x100": s0["DISTINCT_COMPONENT_CANDIDATE"], "echo": []}
    for tau in INJ_DELAYS:
        for f in INJ_DOPPLER:
            Ot, Rt = D.apply_component(ex, c, XD.unit_echo(c, g, tau, f), B3.FS)
            rec = {"tau": tau, "f": f, "edge": abs(f) > XD.FMAX - 2.0 / T, "levels": []}
            for a in INJ_LEVELS:
                amp = 10 ** (a / 20)
                exa = XD.with_component(ex, Ot, Rt, amp)
                fa, sa = XD.classify(exa, z_x, amb_x)
                h = XD.match(fa, tau, f)
                lv = {"a_db": float(a), "x100": None if h is None else
                      {"label": h["label"], "Z_res_db": h["Z_res_db"], "dtau": h["tau"] - tau, "df": h["f_hz"] - f,
                       "det": h["Z_res_db"] >= 10 * np.log10(z_x)},
                      "x100_distinct_elsewhere": sum(x["label"] == "DISTINCT_COMPONENT_CANDIDATE" for x in fa)
                      - (1 if h is not None and h["label"] == "DISTINCT_COMPONENT_CANDIDATE" else 0)}
                if abs(f) <= 50.0:
                    exsa = XD.slice_frozen(exa)
                    fb, _ = XD.classify(exsa, Z_FROZEN, amb_f, "f50")
                    hb = XD.match(fb, tau, f)
                    lv["f50"] = None if hb is None else {"label": hb["label"], "Z_res_db": hb["Z_res_db"],
                                                         "det": hb["Z_res_db"] >= 10 * np.log10(Z_FROZEN)}
                rec["levels"].append(lv)
            out["echo"].append(rec)
    print("h3", k0, round(c["t0_s"], 1), flush=True)
    return out


# ===================================================================== H4 synthetic
def _noise_cpi(seed, n=2 * B3.FS, tm=64, tail=48):
    g = np.random.default_rng(seed)
    w = lambda m: ((g.standard_normal(m) + 1j * g.standard_normal(m)) / np.sqrt(2)).astype(np.complex64)   # noqa: E731
    return {"s": w(n), "r_ext": w(tm + n + tail), "o": tm, "N": n, "n0": 0, "tail": tail}


def h4_job(args):
    kind, seed, z_x = args
    if kind == "noise":
        c, truth = _noise_cpi(seed), None
    elif kind.startswith("mover"):
        f = float(kind.split("_")[1])
        c, truth = SS.scene(seed=seed, n=2 * B3.FS, multipath=B3.MP, targets=((20, 10 ** (-42 / 20), f),), **B3.IMP,
                            prog_kw=dict(n_tones=32))
        truth = (20, f)
    else:
        kw, _ = B3.COND[kind]
        kw = dict(kw)
        kw.setdefault("prog_kw", dict(n_tones=32))
        c, truth = SS.scene(seed=seed, n=2 * B3.FS, **kw)
        truth = None
    ex = XD.explain(c, "x100")
    amb = XD.ambiguity(c, "x100")
    feats, summ = XD.classify(ex, z_x, amb)                       # quality gate ignored (stricter for false alarms)
    out = {"kind": kind, "seed": seed, "max_pos": XD.max_stat(ex, "positive"), "max_neg": XD.max_stat(ex, "negative"),
           "summary": summ, "suppression_db": ex["model_info"]["suppression_db"],
           "distinct": [(f["tau"], f["f_hz"], f["Z_res_db"]) for f in feats if f["label"] == "DISTINCT_COMPONENT_CANDIDATE"]}
    if truth:
        h = XD.match(feats, *truth)
        out["target"] = {"truth": truth, "label": h["label"] if h else None, "Z_res_db": h["Z_res_db"] if h else None}
    return out


# ===================================================================== H5 sync-error sensitivity
def h5_job(args):
    rid, k0, z_x = args
    c = B3.build(rid, k0, 2.0)
    tt = (c["n0"] + np.arange(c["N"])) / B3.FS
    out = {"k0": k0, "cases": []}
    for kind, v in (("none", 0.0), ("cfo_hz", 0.2), ("cfo_hz", 0.5), ("cfo_hz", 1.0), ("cfo_hz", 2.0),
                    ("delay_samples", 0.05), ("delay_samples", 0.1), ("delay_samples", 0.2)):
        cc = dict(c)
        if kind == "cfo_hz":
            cc["s"] = (c["s"] * np.exp(2j * np.pi * v * tt)).astype(np.complex64)
        elif kind == "delay_samples":
            cc["r_ext"] = A.frac_shift(np.asarray(c["r_ext"], np.complex128), v).astype(np.complex64)
        ex = XD.explain(cc, "x100")
        exs = XD.slice_frozen(ex)
        rec = {"kind": kind, "value": v, "suppression_db": ex["model_info"]["suppression_db"]}
        for name, e, z in (("x100", ex, z_x), ("f50", exs, Z_FROZEN)):
            _, s = XD.classify(e, z, XD.ambiguity(cc, name), name)
            rec[name] = {"distinct": s["DISTINCT_COMPONENT_CANDIDATE"], "control_exceedances": s["control_exceedances"],
                         "max_pos_db": 10 * np.log10(XD.max_stat(e, "positive", name)),
                         "max_neg_db": 10 * np.log10(XD.max_stat(e, "negative", name))}
        out["cases"].append(rec)
    return out


# ===================================================================== acceptance
def binom_sf(k, n, p):
    from scipy.stats import binom
    return float(binom.sf(k - 1, n, p))


def fisher_greater(a, b):
    from scipy.stats import fisher_exact
    return float(fisher_exact([[a[0], a[1] - a[0]], [b[0], b[1] - b[0]]], alternative="greater")[1])


def acceptance(cal, h1, h2, h3, h4):
    z = cal["z_x"]
    zdb = 10 * np.log10(z)
    acc = {"A1": cal["A1_reproduction"]}
    ex_pos = sum(o["x100"]["max_pos"] >= z for o in h1)
    ex_neg = sum(o["x100"]["max_neg"] >= z for o in h1)
    acc["A2"] = {"maps": len(h1), "exceed_pos": int(ex_pos), "exceed_neg": int(ex_neg), "pass": ex_pos <= 3,
                 "binomial_p_ge_observed_at_alpha": binom_sf(ex_pos, len(h1), 0.01)}
    noise = [o for o in h4 if o["kind"] == "noise"]
    nf = sum(o["max_pos"] >= z for o in noise)
    acc["A3"] = {"maps": len(noise), "exceed": int(nf), "fraction": nf / max(len(noise), 1), "pass": nf / max(len(noise), 1) <= 0.05}
    stat = [o for o in h4 if o["kind"] in ("C01_direct_only", "C02_static_multipath", "C08_low_modulation",
                                           "C10b_moderate_residual_sync", "C12_unrelated_reference")]
    nd = sum(o["summary"]["DISTINCT_COMPONENT_CANDIDATE"] > 0 for o in stat)
    acc["A4"] = {"maps": len(stat), "maps_with_distinct": int(nd), "pass": nd <= 1}
    ok = [r for r in h2 if not r["unassessable"]]
    mx = sum(r["x100"]["mirror_summary"]["DISTINCT_COMPONENT_CANDIDATE"] > 0 for r in ok)
    mf = sum(r["f50"]["mirror_summary"]["DISTINCT_COMPONENT_CANDIDATE"] > 0 for r in ok)
    p = fisher_greater((mx, len(ok)), (mf, len(ok)))
    acc["A5"] = {"cpis": len(ok), "mirror_distinct_cpis_x100": int(mx), "mirror_distinct_cpis_f50": int(mf),
                 "rate_x100": mx / max(len(ok), 1), "fisher_p_x100_gt_f50": p, "pass": mx / max(len(ok), 1) <= 0.05 and p >= 0.05}
    # A6/A7: detection level per (tau, f): lowest level from which >= 90 % of CPIs detect at every higher level
    lv = INJ_LEVELS
    det = {}
    for r in h3:
        for e in r["echo"]:
            key = (e["tau"], e["f"])
            det.setdefault(key, []).append([bool(l["x100"] and l["x100"]["det"]) for l in e["levels"]])
    mds = {}
    for key, M in det.items():
        frac = np.mean(np.array(M), 0)
        m = None
        for i in range(len(lv)):
            if (frac[i:] >= 0.9).all():
                m = float(lv[i])
                break
        mds[f"{key[0]}|{key[1]:+.1f}"] = {"mds90_db": m, "det_frac_by_level": frac.tolist()}
    loc = {}
    for r in h3:
        for e in r["echo"]:
            key = f"{e['tau']}|{e['f']:+.1f}"
            m = mds[key]["mds90_db"]
            if m is None:
                continue
            l = next(x for x in e["levels"] if abs(x["a_db"] - m) < 1e-6)
            if l["x100"] and l["x100"]["det"]:
                loc.setdefault(key, []).append((abs(l["x100"]["dtau"]), abs(l["x100"]["df"])))
    a6 = {}
    for tau in INJ_DELAYS:
        inner = [mds[f"{tau}|{f:+.1f}"]["mds90_db"] for f in INJ_DOPPLER if abs(f) <= 50.0]
        outer = [mds[f"{tau}|{f:+.1f}"]["mds90_db"] for f in INJ_DOPPLER if 50.0 < abs(f) <= 98.0]
        ref = np.median([x for x in inner if x is not None]) if any(x is not None for x in inner) else None
        worst = max([x for x in outer if x is not None], default=None) if all(x is not None for x in outer) else None
        a6[str(tau)] = {"inner_median_mds_db": ref, "outer_worst_mds_db": worst,
                        "pass": ref is not None and worst is not None and worst - ref <= 1.5}
    locpass = all(max(dt for dt, _ in v) <= 1 and max(df for _, df in v) <= 0.5 for v in loc.values())
    acc["A6"] = {"per_delay": a6, "localisation_ok": locpass,
                 "localisation_max": {k: [max(dt for dt, _ in v), max(df for _, df in v)] for k, v in loc.items()},
                 "pass": all(x["pass"] for x in a6.values()) and locpass}
    bnd = {k: v["mds90_db"] for k, v in mds.items() if k.split("|")[1] in ("-49.0", "+50.0", "-51.0", "+45.0", "-30.0")}
    edge_distinct = 0
    for r in h3:
        for e in r["echo"]:
            if e["edge"]:
                edge_distinct += sum(1 for l in e["levels"] if l["x100"] and l["x100"]["label"] == "DISTINCT_COMPONENT_CANDIDATE")
    b_ok = all(bnd.get(f"{t}|{f}") is not None for t in INJ_DELAYS for f in ("-49.0", "+50.0", "-51.0"))
    spread = {t: (max(bnd[f"{t}|{f}"] for f in ("-49.0", "+50.0", "-51.0")) - min(bnd[f"{t}|{f}"] for f in ("-49.0", "+50.0", "-51.0")))
              if b_ok else None for t in INJ_DELAYS}
    acc["A7"] = {"boundary_mds_db": bnd, "boundary_spread_db": spread, "edge_echo_distinct_labels": edge_distinct,
                 "pass": b_ok and all(v <= 1.5 for v in spread.values()) and edge_distinct == 0}
    # A8 Doppler positions of threshold exceedances (H1 pos+neg peaks >= z; H2 control-region exceedances)
    pos = [f for o in h1 for (t, f, zz) in o["x100"]["peaks_pos"] + o["x100"]["peaks_neg"] if zz >= z]
    pos += [f for r in h2 for (t, f, zr, lab) in r["x100"]["exceed"] if t < -XD.XCFG["near_delay"]]
    hist = {}
    for f in pos:
        hist[int(np.floor(f))] = hist.get(int(np.floor(f)), 0) + 1
    top = max(hist.values()) if hist else 0
    acc["A8"] = {"n_exceedances": len(pos), "max_per_1hz_bin": top, "top_bins": sorted(hist.items(), key=lambda x: -x[1])[:8],
                 "pass": (top <= 0.10 * len(pos)) if len(pos) >= 10 else True,
                 "note": "pass by default when fewer than 10 exceedances exist" if len(pos) < 10 else ""}
    acc["mds"] = mds
    acc["VALIDATED"] = all(acc[k]["pass"] for k in ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8"))
    return acc


def run_heldout():
    t0 = time.time()
    cal = load("calibration_x.json")
    if not cal["A1_reproduction"]["pass"]:
        raise SystemExit("A1 failed: research harness does not reproduce the frozen calibration - stopped")
    z_x = cal["z_x"]
    B3.verify_all([B3.LONG])
    st, _ = B3.starts_for(B3.LONG, 2.0)
    test = [k for k in st if k * 0.05 >= B3.SPLIT_S]
    pick = [test[i] for i in np.linspace(0, len(test) - 1, 16).astype(int)]
    with B3._pool() as ex:
        h1 = list(ex.map(control_job, _pairs("test")))
        print("H1 done", round(time.time() - t0), flush=True)
        h2 = list(ex.map(h2_job, [(B3.LONG, k, z_x, False) for k in test]))
        print("H2 done", round(time.time() - t0), flush=True)
        h3 = list(ex.map(h3_job, [(B3.LONG, k, z_x) for k in pick]))
        print("H3 done", round(time.time() - t0), flush=True)
        kinds = [("noise", s) for s in range(1, 41)] + \
                [(k, s) for k in ("C01_direct_only", "C02_static_multipath", "C08_low_modulation",
                                  "C10b_moderate_residual_sync", "C12_unrelated_reference") for s in range(1, 6)] + \
                [(f"mover_{f:g}", s) for f in (60.0, 75.0, 90.0, -98.0) for s in (1, 2)]
        h4 = list(ex.map(h4_job, [(k, s, z_x) for k, s in kinds]))
        print("H4 done", round(time.time() - t0), flush=True)
        h5 = list(ex.map(h5_job, [(B3.LONG, k, z_x) for k in pick[::3]]))
        print("H5 done", round(time.time() - t0), flush=True)
    acc = acceptance(cal, h1, h2, h3, h4)
    print("acceptance", {k: v["pass"] for k, v in acc.items() if isinstance(v, dict) and "pass" in v}, acc["VALIDATED"])
    print(save("heldout.json", {"z_x": z_x, "acceptance": acc, "H1": h1, "H2": h2, "H3": h3, "H4": h4, "H5": h5,
                                "seconds": round(time.time() - t0)}))


def run_retro():
    t0 = time.time()
    cal = load("calibration_x.json")
    ho = load("heldout.json")
    z_x = cal["z_x"]
    assert abs(ho["z_x"] - z_x) < 1e-12                    # the threshold is the calibrated one; nothing re-tuned
    B3.verify_all(RETRO)
    jobs = []
    for rid in RETRO:
        st, _ = B3.starts_for(rid, 2.0)
        jobs += [(rid, k, z_x, True) for k in st]
    with B3._pool() as ex:
        res = list(ex.map(h2_job, jobs))
    print(save("retrospective.json", {"label_retrospective": XD.LABEL_RETRO, "z_x": z_x, "validated": ho["acceptance"]["VALIDATED"],
                                      "cpis": res, "seconds": round(time.time() - t0)}))


def run_bench():
    B3.verify_all([B3.LONG])
    st, _ = B3.starts_for(B3.LONG, 2.0)
    k0 = st[len(st) // 2]
    c = B3.build(B3.LONG, k0, 2.0)
    out = {}
    for name in ("f50_direct", "x100"):
        tracemalloc.start()
        t = time.perf_counter()
        ex = D.explain(c, B3.FS, B3.CFG) if name == "f50_direct" else XD.explain(c, "x100")
        te = time.perf_counter() - t
        t = time.perf_counter()
        amb = XD.ambiguity(c, "f50" if name == "f50_direct" else "x100")
        ta = time.perf_counter() - t
        t = time.perf_counter()
        XD.classify(ex, 13.8, amb, "f50" if name == "f50_direct" else "x100")
        tc = time.perf_counter() - t
        t = time.perf_counter()
        if name == "x100":
            XD.slice_frozen(ex)
        tsl = time.perf_counter() - t
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        out[name] = {"explain_s": te, "ambiguity_s": ta, "classify_s": tc, "slice_to_frozen_s": tsl,
                     "peak_traced_mb": peak / 1e6, "map_shape": list(np.shape(ex["R"])), "map_mb_complex128": ex["R"].nbytes / 1e6 * 3,
                     "realtime_factor_2s_cpi": (te + ta + tc) / 2.0}
        print(name, out[name], flush=True)
    print(save("bench.json", out))


if __name__ == "__main__":
    {"calibrate": run_calibrate, "heldout": run_heldout, "retro": run_retro, "bench": run_bench}[sys.argv[1]]()
