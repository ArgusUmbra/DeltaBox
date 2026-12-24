"""RESEARCH ONLY (Phase 5 Task 005B-2): EXPLORATORY failure analysis of xdop-research-0.1 (A6, A7, A8, CFO).

Version `xdop-fa-0.2x`.  Nothing here is confirmatory and nothing changes the 005B NO-GO: it re-reads the frozen 005B
outputs and runs new isolated experiments on the already-seen 600 s run (both halves) and on synthetic perturbations.
No frozen module is modified; the frozen detector code is called with the 005B configurations (research/xdop.py).
Outputs go only to results/processed/phase5_task005b2/.

Stages (python -m deltabox.research.xdop_fa <stage>):
  e1   every 003B-gate 2 s CPI of the 600 s run: residual-map profiles (A8), labelled exceedances of both modes,
       direct-path slow-gain wander (sync residual), and a fine-level injection sweep (A6/A7)  -> e1.json, e1.npz
  e1c  unrelated-reference control maps (same slow-band statistics, nothing reference-correlated) -> e1c.json
  e5   frequency-offset / phase-wander dose response at T = 1, 2, 4 s, plus a slow-regressor model variant -> e5.json
  e8   exploratory slow-phase correction of the surveillance (is the near-0 Hz excess sync wander?)   -> e8.json
"""
import json
import os
import sys
import time

import numpy as np
from scipy import fft as sfft

from ..analysis import broadcast_003b as B3
from ..dsp import broadcast as BR
from ..dsp import discriminate as D
from ..provenance.runs import PROCESSED
from . import xdop as XD
from . import xdop_eval as XE

VERSION = "xdop-fa-0.2x"
LABEL = "EXPLORATORY - 005B-2 failure analysis (xdop-fa-0.2x); not confirmatory; the 005B NO-GO is unchanged"
OUT = os.path.join(PROCESSED, "phase5_task005b2")
Z_F = XE.Z_FROZEN
ECHOES = ([(t, f) for t in (10, 30) for f in (-30.0, 45.0, -49.0, 49.0, 50.0, -51.0, 75.0, -98.0)]
          + [(10, -49.0625), (10, 75.0625), (10, 4.0), (10, -6.0)])         # half-bin placement; just outside slow band
LEVELS = np.arange(-74.0, -49.9, 0.5)
NB_TOL_F = 0.5                                                              # xdop.match tolerances
CFO_HZ = (0.0, 0.002, 0.005, 0.01, 0.02, 0.03, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.5)
CFO_T = {1.0: (0.0, 0.01, 0.025, 0.05, 0.1, 0.2), 4.0: (0.0, 0.01, 0.025, 0.05, 0.1, 0.2)}
WANDER = [(a, fw) for a in (0.01, 0.03, 0.1) for fw in (0.25, 1.0, 2.5)]   # rad, Hz


def z_x():
    return XE.load("calibration_x.json")["z_x"]


def save(name, obj):
    os.makedirs(OUT, exist_ok=True)
    obj = dict(obj, label=LABEL, version=VERSION, algorithm=XD.config_record())
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(XE._j(obj), f, indent=1)
    return os.path.join(OUT, name)


# ===================================================================== exact residual-map operator (cached)
def r_operator(ex, c):
    """t -> R_t: the residual-map part of discriminate.apply_component (same operators, same order), with the
    reference lag products of the leakage groups computed once per CPI instead of once per component."""
    cfg, taus = ex["cfg"], ex["taus"]
    L = cfg["L"]
    r_ext, o, N = c["r_ext"], c["o"], c["N"]
    kw = dict(L=L, win=cfg["win"], fmax=cfg["fmax"], pad=cfg["pad"], n0=ex["n0"])
    A = {tuple(g["rows"]): {k: BR.lag_products(r_ext, o, N, taus, k, L) for k in g["rows"]} for g in ex["leakage_groups"]}

    def op(t):
        Y2 = BR.caf_batches(ex["_fit"].apply(t), r_ext, o, taus, L)
        for g in ex["leakage_groups"]:
            Yc, _, _ = BR.parent_clean(Y2, r_ext, o, N, taus, g["rows"], g["band_hz"], L, B3.FS,
                                       f_center=g["f_center_hz"], A=A[tuple(g["rows"])])
            own = np.isin(taus, g["rows"])
            Yc[own] = Y2[own]
            Y2 = Yc
        return BR.batches_to_map(Y2, ex["Es"], ex["Er"], B3.FS, **kw)[0]
    return op


def zmax_levels(R0, Rt, freqs, taus, tau, f, levels, fmax=None, bg_excl=5.0):
    """Largest residual Z within the match window (|dtau| <= 1, |df| <= 0.5 Hz) of an echo added at each level (dB re
    direct path), with the per-delay background recomputed from the injected map exactly as with_component() does.
    fmax restricts the map to |f| <= fmax first (the frozen +-50 Hz slice).  Returns dB, shape (levels,)."""
    fr = np.asarray(freqs)
    sel = np.ones(len(fr), bool) if fmax is None else np.abs(fr) <= fmax
    fr = fr[sel]
    i = list(taus).index(tau)
    rows = slice(i - 1, i + 2)
    R0r, Rtr = np.asarray(R0)[rows][:, sel], np.asarray(Rt)[rows][:, sel]
    amp = 10 ** (np.asarray(levels) / 20)
    P = np.abs(R0r[None] + amp[:, None, None] * Rtr[None]) ** 2                    # [lev, 3, F]
    b = np.median(P[:, :, np.abs(fr) >= bg_excl], 2) / np.log(2)
    win = np.abs(fr - f) <= NB_TOL_F
    return 10 * np.log10((P[:, :, win] / b[:, :, None]).max((1, 2)))


# ===================================================================== direct-path slow-gain wander (sync residual)
def direct_gain(c, blk=2048):
    """Per-block (4 ms) complex direct-path gain g_b = sum s conj(r_al) / sum |r_al|^2 and its slow content.
    Returns the residual frequency offset (phase slope of the <= 3 Hz gain), phase RMS after removing that slope, the
    slow-wander power relative to the mean gain (0 < |nu| <= 0.25 / 3 Hz) and the suppression ceiling a constant-gain
    direct-path fit has against that wander: -10 log10(1 - |mean g|^2 / mean |g|^2)."""
    s, r0, N = np.asarray(c["s"]), np.asarray(c["r_ext"][c["o"]:c["o"] + c["N"]]), c["N"]
    n = N // blk
    x = (s[:n * blk].astype(np.complex128) * np.conj(r0[:n * blk])).reshape(n, blk).sum(1)
    e = (np.abs(r0[:n * blk].astype(np.complex128)) ** 2).reshape(n, blk).sum(1)
    g = x / e
    t = (np.arange(n) + 0.5) * blk / B3.FS
    ph_raw = np.unwrap(np.angle(g))                       # direct path dominates every 4 ms block
    a, b0 = np.polyfit(t, ph_raw, 1)                      # residual frequency offset (linear phase)
    G = sfft.fft(g)
    nu = sfft.fftfreq(n, blk / B3.FS)                     # resolution 1/T (0.49 Hz at 2 s)
    p0 = np.abs(G[0]) ** 2
    w = {bw: float(10 * np.log10(max(np.sum(np.abs(G[(np.abs(nu) > 0) & (np.abs(nu) <= bw)]) ** 2), 1e-300) / p0))
         for bw in (1.0, 3.0)}
    g3 = sfft.ifft(np.where(np.abs(nu) <= 3.0, G, 0))
    det = ph_raw - (a * t + b0)
    D3 = sfft.fft(det)
    det3 = np.real(sfft.ifft(np.where(np.abs(nu) <= 3.0, D3, 0)))
    ceil = 1 - np.abs(g3.mean()) ** 2 / np.mean(np.abs(g3) ** 2)
    return {"cfo_res_hz": float(a / (2 * np.pi)), "phase_rms_rad": float(np.std(det)),
            "phase_rms_slow_rad": float(np.std(det3)), "wander_1_db": w[1.0], "wander_3_db": w[3.0],
            "ceiling_db": float(-10 * np.log10(max(ceil, 1e-300))), "t": t, "phase": ph_raw, "g3": g3}


# ===================================================================== per-map statistics (A8)
SLOW_ZONES = (("slow", 0.0, 3.0), ("edge3_6", 3.0, 6.0), ("mid", 6.0, 50.0), ("outer", 50.0, 100.0))


def feats_record(feats, z, lim=None):
    out = []
    for f in feats:
        if f["Z_res_db"] < 10 * np.log10(z):
            continue
        if lim is not None and abs(f["f_hz"]) > lim:
            continue
        out.append((f["tau"], f["f_hz"], round(f["Z_res_db"], 3), round(f["Z_obs_db"], 3),
                    round(f["explained_fraction"], 4), f["label"], f["evidence"][0][:60] if f["evidence"] else ""))
    return out


def zone_of(f):
    a = abs(f)
    return next(name for name, lo, hi in SLOW_ZONES if a <= hi and (a > lo or lo == 0.0))


def region_of(tau, near=3):
    return "neg" if tau < -near else ("pos" if tau > near else "near")


def zone_counts(exc):
    """Exceedance counts by delay region (neg / near / pos) and Doppler zone (SLOW_ZONES)."""
    out = {f"{r}_{z}": 0 for r in ("neg", "near", "pos") for z, _, _ in SLOW_ZONES}
    for e in exc:
        out[f"{region_of(e[0])}_{zone_of(e[1])}"] += 1
    return out


def map_profiles(ex, edge=3):
    """Mean Z (residual R and observed O maps) per Doppler column over the negative (tau < -3) and positive (tau > 3)
    rows, edge rows excluded, and the per-row maximum Z in the slow band and in 3 < |f| <= 6 Hz."""
    taus, fr = np.asarray(ex["taus"]), np.asarray(ex["freqs"])
    Zr = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    Zo = np.abs(ex["O"]) ** 2 / ex["b_obs"][:, None]
    inner = np.abs(taus) <= np.abs(taus).max() - edge
    neg, pos = inner & (taus < -3), inner & (taus > 3)
    sl, e36 = np.abs(fr) <= 3.0, (np.abs(fr) > 3.0) & (np.abs(fr) <= 6.0)
    return {"R_neg": Zr[neg].mean(0), "R_pos": Zr[pos].mean(0), "O_neg": Zo[neg].mean(0), "O_pos": Zo[pos].mean(0),
            "rowmax_slow": Zr[:, sl].max(1), "rowmax_e36": Zr[:, e36].max(1)}


def quality(rid, c, ex):
    q = B3.ref_quality(c)
    q["coherence"] = B3.block_coherence(rid, c["k0"], int(round(c["N"] / B3.FS / 0.05)))
    q["valid"] = True
    return D.assess_quality(ex, q, XD.XCFG)


# ===================================================================== E1
def e1_job(args):
    rid, k0, zx = args
    t0 = time.time()
    c = B3.build(rid, k0, 2.0)
    ex = D.explain(c, B3.FS, XD.XCFG, keep_signals=True)
    exs = XD.slice_frozen(ex)
    why = quality(rid, c, ex)
    amb_x, amb_f = XD.ambiguity(c, "x100"), XD.ambiguity(c, "f50")
    fx, sx = XD.classify(ex, zx, amb_x, "x100", unassessable=why)
    ff, sf = XD.classify(exs, Z_F, amb_f, "f50", unassessable=why)
    dg = direct_gain(c)
    rec = {"rid": rid, "k0": k0, "t0_s": c["t0_s"], "half": "train" if k0 * 0.05 < B3.SPLIT_S else "test",
           "unassessable": why, "suppression_db": ex["model_info"]["suppression_db"],
           "obs_suppression_db": ex["obs_suppression_db"], "mains_hz": ex["mains_hz"],
           "x100": {"summary": sx, "exceed": feats_record(fx, zx)}, "f50": {"summary": sf, "exceed": feats_record(ff, Z_F)},
           "sync": {k: v for k, v in dg.items() if k not in ("t", "phase", "g3")}}
    prof = map_profiles(ex)
    op = r_operator(ex, c)
    g = ex["_fit"].g_direct
    inj_x, inj_f = [], []
    for tau, f in ECHOES:
        Rt = op(XD.unit_echo(c, g, tau, f))
        inj_x.append(zmax_levels(ex["R"], Rt, ex["freqs"], ex["taus"], tau, f, LEVELS))
        inj_f.append(zmax_levels(ex["R"], Rt, ex["freqs"], ex["taus"], tau, f, LEVELS, fmax=50.0)
                     if abs(f) <= 50.0 else np.full(len(LEVELS), np.nan))
    rec["seconds"] = round(time.time() - t0, 1)
    print("e1", k0, rec["seconds"], flush=True)
    arr = dict(prof, inj_x=np.array(inj_x, np.float32), inj_f=np.array(inj_f, np.float32))
    return rec, {k: np.asarray(v, np.float32) for k, v in arr.items()}


def run_e1(limit=None):
    t0 = time.time()
    ver = B3.verify_all([B3.LONG])
    zx = z_x()
    st, _ = B3.starts_for(B3.LONG, 2.0)
    st = list(st)[:limit] if limit else list(st)
    with B3._pool() as pool:
        res = list(pool.map(e1_job, [(B3.LONG, k, zx) for k in st]))
    recs = [r for r, _ in res]
    arrs = {k: np.stack([a[k] for _, a in res]) for k in res[0][1]}
    ex0 = D.explain(B3.build(B3.LONG, st[0], 2.0), B3.FS, XD.XCFG)
    np.savez_compressed(os.path.join(OUT, "e1.npz"), k0=np.array(st), freqs=ex0["freqs"], taus=ex0["taus"],
                        levels=LEVELS, echoes=np.array(ECHOES), **arrs)
    print(save("e1.json", {"z_x": zx, "z_f": Z_F, "echoes": ECHOES, "levels": LEVELS, "verified": ver, "cpis": recs,
                           "seconds": round(time.time() - t0)}))


# ===================================================================== E1c control maps
def e1c_job(args):
    rid, k0, ku, zx = args
    c, cu = B3.build(rid, k0, 2.0), B3.build(rid, ku, 2.0)
    cc = dict(c, r_ext=cu["r_ext"])
    ex = XD.explain(cc, "x100")
    exs = XD.slice_frozen(ex)
    fx, sx = XD.classify(ex, zx, XD.ambiguity(cc, "x100"), "x100")
    ff, sf = XD.classify(exs, Z_F, XD.ambiguity(cc, "f50"), "f50")
    prof = map_profiles(ex)
    return {"k0": k0, "k_u": ku, "suppression_db": ex["model_info"]["suppression_db"],
            "x100": {"summary": sx, "exceed": feats_record(fx, zx)}, "f50": {"summary": sf, "exceed": feats_record(ff, Z_F)},
            "profile_R_neg": prof["R_neg"], "profile_R_pos": prof["R_pos"]}


def run_e1c():
    t0 = time.time()
    B3.verify_all([B3.LONG])
    zx = z_x()
    st, _ = B3.starts_for(B3.LONG, 2.0)
    jobs = [(B3.LONG, k, u, zx) for k, u in B3.pairs(st, 2.0, max_n=40)]
    with B3._pool() as pool:
        res = list(pool.map(e1c_job, jobs))
    print(save("e1c.json", {"z_x": zx, "pairs": res, "seconds": round(time.time() - t0)}))


# ===================================================================== E5 frequency offset / phase wander
def _perturb(c, kind, v):
    tt = (c["n0"] + np.arange(c["N"])) / B3.FS
    if kind == "cfo_hz":
        ph = 2 * np.pi * v * tt
    elif kind == "wander":
        a, fw = v
        ph = a * np.sin(2 * np.pi * fw * tt)
    else:
        return c
    return dict(c, s=(c["s"] * np.exp(1j * ph)).astype(np.complex64))


def _slow_model_suppression(c, slow_hz, taps=tuple(range(-3, 4))):
    """Suppression of the frozen static + mains model extended with DPSS slow-gain regressors (|nu| <= slow_hz) at the
    given taps (broadcast.BroadcastModel slow_hz option; NOT used by the frozen detector).  Exploratory only."""
    ex = D.explain(c, B3.FS, dict(XD.XCFG, parents=[]), mains_hz="auto")       # only for the measured mains frequency
    m = BR.BroadcastModel(c["r_ext"], c["o"], c["N"], B3.FS, n0=c["n0"], static_taps=tuple(range(-48, 49)),
                          mains_hz=ex["mains_hz"], mains_h=24, slow_hz=slow_hz, slow_taps=taps)
    return m.fit(c["s"]).info["suppression_db"], len(m.spec)


def e5_job(args):
    rid, k0, T, kind, v, zx, variant = args
    c = _perturb(B3.build(rid, k0, T), kind, v)
    if variant:
        sup, K = _slow_model_suppression(c, variant)
        return {"k0": k0, "T": T, "kind": kind, "value": v, "slow_model_hz": variant, "suppression_db": sup, "K": K}
    ex = XD.explain(c, "x100")
    why = quality(rid, c, ex)
    fx, sx = XD.classify(ex, zx, XD.ambiguity(c, "x100"), "x100")              # gate ignored here, reported separately
    exc = feats_record(fx, zx)
    zone = zone_counts(exc)
    dg = direct_gain(c)
    return {"k0": k0, "T": T, "kind": kind, "value": v, "suppression_db": ex["model_info"]["suppression_db"],
            "obs_suppression_db": ex["obs_suppression_db"], "unassessable": why, "summary": sx, "zones": zone,
            "max_pos_db": 10 * np.log10(XD.max_stat(ex, "positive")), "max_neg_db": 10 * np.log10(XD.max_stat(ex, "negative")),
            "sync": {k: val for k, val in dg.items() if k not in ("t", "phase", "g3")}}


def run_e5():
    t0 = time.time()
    B3.verify_all([B3.LONG])
    zx = z_x()
    jobs = []
    st2, _ = B3.starts_for(B3.LONG, 2.0)
    test2 = [k for k in st2 if k * 0.05 >= B3.SPLIT_S]
    sel2 = [test2[i] for i in np.linspace(0, len(test2) - 1, 8).astype(int)]
    jobs += [(B3.LONG, k, 2.0, "cfo_hz", v, zx, None) for k in sel2 for v in CFO_HZ]
    jobs += [(B3.LONG, k, 2.0, "wander", w, zx, None) for k in sel2[:6] for w in WANDER]
    jobs += [(B3.LONG, k, 2.0, "cfo_hz", v, zx, sh) for k in sel2[:4] for v in (0.0, 0.05, 0.2, 0.5) for sh in (1.0, 3.0)]
    for T, vals in CFO_T.items():
        stT, _ = B3.starts_for(B3.LONG, T)
        tT = [k for k in stT if k * 0.05 >= B3.SPLIT_S]
        selT = [tT[i] for i in np.linspace(0, len(tT) - 1, 6).astype(int)]
        jobs += [(B3.LONG, k, T, "cfo_hz", v, zx, None) for k in selT for v in vals]
    with B3._pool() as pool:
        res = list(pool.map(e5_job, jobs))
    print(save("e5.json", {"z_x": zx, "cases": res, "seconds": round(time.time() - t0),
                           "note": "z_x is calibrated for T = 2 s only; counts at T = 1, 4 s are uncalibrated"}))


# ===================================================================== E8 exploratory slow-phase correction
def _derotate(c, bw):
    """Remove the measured direct-path phase trajectory (linear part + detrended phase low-passed to |nu| <= bw)
    from the whole surveillance channel.  bw = 0: linear phase (residual frequency offset) only."""
    dg = direct_gain(c)
    t, ph = dg["t"], dg["phase"]
    a, b0 = np.polyfit(t, ph, 1)
    det = ph - (a * t + b0)
    nu = sfft.fftfreq(len(t), t[1] - t[0])
    slow = np.real(sfft.ifft(np.where(np.abs(nu) <= bw, sfft.fft(det), 0))) if bw > 0 else 0.0 * t
    tt = (np.arange(c["N"]) + 0.5) / B3.FS
    phi = a * (tt - t.mean()) + np.interp(tt, t, slow)
    return dict(c, s=(c["s"] * np.exp(-1j * phi)).astype(np.complex64))


def e8_job(args):
    rid, k0, zx = args
    c0 = B3.build(rid, k0, 2.0)
    out = {"k0": k0, "cases": []}
    for name, c in (("none", c0), ("derot_linear", _derotate(c0, 0.0)), ("derot_3", _derotate(c0, 3.0))):
        ex = XD.explain(c, "x100")
        fx, sx = XD.classify(ex, zx, XD.ambiguity(c, "x100"), "x100")
        exc = feats_record(fx, zx)
        prof = map_profiles(ex)
        out["cases"].append({"name": name, "suppression_db": ex["model_info"]["suppression_db"], "summary": sx,
                             "exceed": exc, "sync": {k: v for k, v in direct_gain(c).items() if k not in ("t", "phase", "g3")},
                             "rowmax_slow": prof["rowmax_slow"], "R_neg_slow": prof["R_neg"][np.abs(ex["freqs"]) <= 8]})
    return out


def run_e8():
    t0 = time.time()
    B3.verify_all([B3.LONG])
    zx = z_x()
    st, _ = B3.starts_for(B3.LONG, 2.0)
    test = [k for k in st if k * 0.05 >= B3.SPLIT_S]
    sel = [test[i] for i in np.linspace(0, len(test) - 1, 30).astype(int)]
    with B3._pool() as pool:
        res = list(pool.map(e8_job, [(B3.LONG, k, zx) for k in sel]))
    print(save("e8.json", {"z_x": zx, "cpis": res, "seconds": round(time.time() - t0)}))


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    stage = sys.argv[1]
    {"e1": lambda: run_e1(int(sys.argv[2]) if len(sys.argv) > 2 else None), "e1c": run_e1c, "e5": run_e5,
     "e8": run_e8}[stage]()
