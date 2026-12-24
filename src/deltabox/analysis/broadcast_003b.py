"""Phase 4 Task 003B: broadcast self-ambiguity, broadcast-explanation model, source discrimination, REM baseline.

Subcommands (python -m deltabox.analysis.broadcast_003b <cmd>), in this order:
  mechanisms  MEASURED + SYNTHETIC: which mechanisms make the Task 003A features (stage-by-stage model, floors,
              relative-residual spectrum, mains lines, parent bands) and synthetic one-mechanism-at-a-time scenes.
  calibrate   MEASURED: whole-map thresholds from unrelated-reference control maps of the TRAINING half of the 600 s
              run (stream time < 300 s), per CPI length.  Writes calibration.json (used by everything below).
  synthetic   SYNTHETIC: declared control conditions (positive and negative), labels, detection / false-positive rates.
  real        MEASURED: every verified Phase 3 recording, every valid CPI: labels, controls, false-alarm statistics,
              CPI-length sensitivity, low-modulation behaviour, stability, REM records and baseline.
  inject      SYNTHETIC INJECTION INTO MEASURED: known components added to TEST-half CPIs of the 600 s run (files
              untouched): retention, localisation, detection sensitivity, classification stability.
  bench       runtime / memory / FFT budget per CPI length.
Raw IQ is only read.  Hashes of every recording are verified in the parent process before any worker reads it.
Outputs: results/processed/phase4_task003b/<cmd>/ (compact JSON + NPZ); every JSON carries data_kind and provenance.
"""
import json
import os
import sys
import time
import tracemalloc
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from ..dsp import broadcast as B
from ..dsp import caf as X
from ..dsp import cpi as P
from ..dsp import discriminate as D
from ..dsp import rem as M
from ..dsp import sourcesim as SS
from ..provenance.runs import PROCESSED, RAW, code_fingerprint

OUT = os.path.join(PROCESSED, "phase4_task003b")
FS = 512_000
NB = 25_600
GUARD = 20
TAIL = 48
SPLIT_S = 300.0                      # training (< 300 s) / test (>= 300 s) split of the 600 s run
LONG = "20261018_000010_dual_capture_600s_1024000"
RUNS = ["20261018_000005_dual_capture_5s_1024000", "20261018_000006_dual_capture_15s_1024000",
        "20261018_000007_dual_capture_60s_1024000", "20261018_000008_dual_capture_15s_1024000",
        "20261018_000009_dual_capture_60s_1024000", LONG]
CFG = dict(D.DEFAULT)
CONFIG = {"versions": [B.VERSION, D.VERSION, X.VERSION, P.VERSION], "fs": FS, "block": NB, "guard_blocks": GUARD,
          "sync_mode": "smooth", "discriminate": CFG, "split_s": SPLIT_S, "rem_schema": M.SCHEMA}
WORKERS = 4


def _j(o):
    if isinstance(o, np.complexfloating) or isinstance(o, complex):
        return [float(o.real), float(o.imag)]
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o))


def save(sub, name, obj):
    d = os.path.join(OUT, sub)
    os.makedirs(d, exist_ok=True)
    obj = dict(obj, code_fingerprint=code_fingerprint(), config=CONFIG, config_hash=X.config_hash(CONFIG))
    with open(os.path.join(d, name), "w") as f:
        json.dump(obj, f, indent=1, default=_j)
    return os.path.join(d, name)


def load(sub, name):
    with open(os.path.join(OUT, sub, name)) as f:
        return json.load(f)


def _pool():
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[k] = "3"
    return ProcessPoolExecutor(WORKERS)


# ===================================================================== recordings (workers read; parent verifies)
_RUNS = {}


def _run(rid):
    from .radar_input import open_run
    if rid not in _RUNS:
        _RUNS[rid] = open_run(os.path.join(RAW, rid), verify_iq=False)     # hashes verified by the parent first
    return _RUNS[rid]


def verify_all(rids):
    from .radar_input import open_run
    out = {}
    for rid in rids:
        run = open_run(os.path.join(RAW, rid), verify_iq=True)
        out[rid] = {"verified": run["verified"], "settings": run["settings"], "blocks": len(run["rows"])}
        print("verified", rid, run["verified"], flush=True)
    return out


def starts_for(rid, T):
    run = _run(rid)
    return P.valid_starts(run["rows"], int(round(T / 0.05)), NB, run["events"], FS, guard=GUARD)


def build(rid, k0, T):
    run = _run(rid)
    return P.build(run["src"]["surv"], run["src"]["ref"], run["rows"], k0, int(round(T / 0.05)), FS, NB,
                   mode="smooth", events=run["events"], guard=GUARD, tail=TAIL)


def ref_quality(c, n=FS):
    """Reference coverage of the CPI: 99 % bandwidth and zero-Doppler ACF -3 dB width (first <= 1 s)."""
    from .radar_003a import bw_stats
    x = np.asarray(c["r_ext"][c["o"]:c["o"] + min(c["N"], n)]).astype(np.complex128)
    b = bw_stats(x - x.mean())
    return {"b99_hz": b["b99_hz"], "acf_width": b["acf_3db_width_samples"], "acf_max_sidelobe_db": b["acf_max_sidelobe_db"]}


def block_coherence(rid, k0, nblk):
    rows = {int(r["k"]): r for r in _run(rid)["rows"]}
    return float(np.median([rows[k]["pred_abs"] for k in range(k0, k0 + nblk)]))


def lite(ex):
    """Arrays and scalars of explain() needed later (complex64 / float32; no signals)."""
    return {k: (v.astype(np.complex64) if np.iscomplexobj(v) else v.astype(np.float32)) if isinstance(v, np.ndarray)
            else v for k, v in ex.items() if not k.startswith("_")}


# ===================================================================== mechanisms
def stage_maps(c, cfg=CFG):
    """Stage-by-stage maps on the common normalisation: O (003A), static, +mains, +parent; and diagnostics."""
    s, r_ext, o, N, n0 = c["s"], c["r_ext"], c["o"], c["N"], int(c.get("n0", 0))
    taus = np.arange(cfg["taus"][0], cfg["taus"][1] + 1)
    Es, Er = B.window_energy(s), B.window_energy(r_ext[o:o + N])
    out = {}
    e_obs, inf = X.cancel(s, r_ext, o, taps=tuple(range(cfg["obs_taps"][0], cfg["obs_taps"][1] + 1)))
    st = tuple(range(cfg["static_taps"][0], cfg["static_taps"][1] + 1))
    f_st = B.BroadcastModel(r_ext, o, N, FS, n0=n0, static_taps=st).fit(s)
    q = B.relative_residual(f_st.e, r_ext, o, s)
    fm, minfo = B.mains_frequency(q, n0, FS)
    f_mn = B.BroadcastModel(r_ext, o, N, FS, n0=n0, static_taps=st, mains_hz=fm, mains_h=cfg["mains_h"]).fit(s) if fm else f_st
    Y = {"obs": B.caf_batches(e_obs, r_ext, o, taus), "static": B.caf_batches(f_st.e, r_ext, o, taus),
         "mains": B.caf_batches(f_mn.e, r_ext, o, taus)}
    Yp, _, ret = B.parent_clean(Y["mains"], r_ext, o, N, taus, cfg["parents"], cfg["parent_band_hz"], fs=FS)
    rows = np.isin(taus, cfg["parents"])
    Yp[rows] = Y["mains"][rows]
    Y["parent"] = Yp
    Yf, _, _ = B.parent_clean(Y["mains"], r_ext, o, N, taus, cfg["parents"], None, fs=FS)
    Yf[rows] = Y["mains"][rows]
    Y["parent_fullband"] = Yf
    for k, y in Y.items():
        chi, freqs = B.batches_to_map(y, Es, Er, FS)
        out[k] = np.abs(chi) ** 2
    # relative residual spectrum (q after static + mains), I (gain) / Q (phase) band powers
    q2 = B.relative_residual(f_mn.e, r_ext, o, s)
    from scipy import signal
    spec = {}
    for nm, x in (("gain", q.real), ("phase", q.imag), ("gain_after_mains", q2.real), ("phase_after_mains", q2.imag)):
        f, p = signal.welch(x - x.mean(), FS, nperseg=1 << 13)
        spec[nm] = {f"{a:g}-{b:g}": float(10 * np.log10(np.sum(p[(f >= a) & (f < b)]) * (f[1] - f[0]) + 1e-30))
                    for a, b in ((0, 3), (3, 55), (55, 1000), (1e3, 1e4), (1e4, 1e5), (1e5, 2.56e5))}
    # parent content by Doppler band (zero-delay row of the mains-model residual)
    i0 = list(taus).index(0)
    c0 = Y["mains"][i0] / np.real(B.lag_products(r_ext, o, N, [0], 0)[0])
    nu = np.fft.fftfreq(len(c0), 256 / FS)
    S = np.abs(np.fft.fft((c0 - c0.mean()) * np.hanning(len(c0)))) ** 2
    pshare = {f"{a:g}-{b:g}": float(10 * np.log10(S[(np.abs(nu) >= a) & (np.abs(nu) < b)].sum() / S.sum()))
              for a, b in ((0, 3), (3, 55), (55, 200), (200, 1001))}
    cf = B.colour_factor(e_obs, np.asarray(r_ext[o:o + N]), FS)
    # fine low-frequency spectrum of q (static residual) for the mains-line figure: boxcar-decimate to 4 kHz
    qd = q[:len(q) // 128 * 128].reshape(-1, 128).mean(1)
    fq, pg = signal.welch(qd.real - qd.real.mean(), FS / 128, nperseg=min(len(qd), 8000))
    _, pp = signal.welch(qd.imag - qd.imag.mean(), FS / 128, nperseg=min(len(qd), 8000))
    return {"maps": out, "q_psd": {"f": fq, "gain": pg, "phase": pp}, "freqs": freqs, "taus": taus, "retention_db": ret, "mains_hz": fm, "mains_info": minfo,
            "suppression_db": {"obs": inf["suppression_db"], "static": f_st.info["suppression_db"],
                               "mains": f_mn.info["suppression_db"]},
            "mains_lines_db": f_mn.mains_lines() if fm else {}, "q_band_power_db": spec, "parent_band_share_db": pshare,
            "colour_factor_db": float(10 * np.log10(cf)), "Es": Es, "Er": Er, "N": N}


def stage_counts(sm, T, thr_global_db=13.0, z_db=12.0):
    """Feature counts per stage: 003A-style (13 dB over the global floor) and per-delay (Z >= z_db), by region."""
    taus, freqs = sm["taus"], sm["freqs"]
    slow = B.effective_band(CFG["slow_hz"], T)
    neg = taus <= -3
    pos = taus >= 3
    fast = np.abs(freqs) > slow
    res = {}
    for k, Pm in sm["maps"].items():
        fl = np.median(Pm[:, np.abs(freqs) >= 5]) / np.log(2)
        lm = D._local_max(Pm)
        g = lm & (Pm >= fl * 10 ** (thr_global_db / 10))
        b = B.delay_background(Pm, freqs)
        z = lm & (Pm / b[:, None] >= 10 ** (z_db / 10))
        res[k] = {"global13_neg": int(g[neg][:, fast].sum()), "global13_pos": int(g[pos][:, fast].sum()),
                  "global13_all": int(g.sum()), "z12_neg": int(z[neg][:, fast].sum()), "z12_pos": int(z[pos][:, fast].sum()),
                  "floor_db": float(10 * np.log10(fl)),
                  "bg_db": {str(t): float(10 * np.log10(b[list(taus).index(t)])) for t in (0, 1, 2, 3, 4, 8, 16, 32, 48, -4, -16)}}
    return res


def mech_real_job(args):
    rid, k0, k_u, keep_maps = args
    c = build(rid, k0, 2.0)
    sm = stage_maps(c)
    cnt = stage_counts(sm, 2.0)
    cu = build(rid, k_u, 2.0)
    e_obs, _ = X.cancel(c["s"], c["r_ext"], c["o"], taps=tuple(range(CFG["obs_taps"][0], CFG["obs_taps"][1] + 1)))
    mu = X.caf(e_obs, cu["r_ext"], cu["o"], np.arange(-48, 49), FS)
    flu, _ = X.noise_floor(mu["power"], mu["freqs"])
    mo = X.caf(e_obs, c["r_ext"], c["o"], np.arange(-48, 49), FS)
    flo, _ = X.noise_floor(mo["power"], mo["freqs"])
    q = ref_quality(c)
    keep = {k: v.astype(np.float32) for k, v in sm["maps"].items()} if keep_maps else None
    return {"k0": k0, "t0_s": c["t0_s"], "counts": cnt, "suppression_db": sm["suppression_db"], "mains_hz": sm["mains_hz"],
            "mains_lines_db": sm["mains_lines_db"], "q_band_power_db": sm["q_band_power_db"],
            "parent_band_share_db": sm["parent_band_share_db"], "colour_factor_db": sm["colour_factor_db"],
            "floor_white_theory_db": float(mo["floor_theory_db"]), "floor_obs_global_db": float(10 * np.log10(flo)),
            "floor_unrelated_ref_db": float(10 * np.log10(flu)), "quality": q,
            "retention_db": sm["retention_db"].astype(np.float32), "maps": keep, "freqs": sm["freqs"].astype(np.float32),
            "q_psd": {k: v.astype(np.float32) for k, v in sm["q_psd"].items()}}


SYN_MECH = {
    "S1_fm_noise_only": dict(multipath=()),
    "S2_static_multipath": dict(multipath=((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178), (35.0, 0.01))),
    "S3_mains_ripple": dict(multipath=(), mains=SS.MAINS_MEASURED),
    "S4_slow_phase_wander": dict(multipath=(), wander=dict(level_db_hz=-30.0, f_ref_hz=0.25)),
    "S5_slow_timing_wander": dict(multipath=(), timing=dict(amp_samples=0.03, f_hz=0.7)),
    "S6_low_modulation": dict(multipath=(), prog_kw=dict(n_tones=32, dev_rms_hz=800.0, pilot_dev_hz=200.0, stereo=False)),
    "S7_all_measured_like": dict(multipath=((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178), (35.0, 0.01)),
                                 mains=SS.MAINS_MEASURED, wander=dict(level_db_hz=-30.0, f_ref_hz=0.25),
                                 timing=dict(amp_samples=0.03, f_hz=0.7)),
}


def mech_syn_job(args):
    name, seed = args
    kw = dict(SYN_MECH[name])
    kw.setdefault("prog_kw", dict(n_tones=32))
    c, truth = SS.scene(seed=seed, n=2 * FS, **kw)
    sm = stage_maps(c)
    cnt = stage_counts(sm, 2.0)
    # processing artefact: rectangular window instead of Hann on the 003A observed map
    e_obs, _ = X.cancel(c["s"], c["r_ext"], c["o"], taps=tuple(range(-8, 17)))
    mr = X.caf(e_obs, c["r_ext"], c["o"], np.arange(-48, 49), FS, win="rect")
    mh = X.caf(e_obs, c["r_ext"], c["o"], np.arange(-48, 49), FS, win="hann")
    wc = {}
    for nm, m in (("rect", mr), ("hann", mh)):
        fl, _ = X.noise_floor(m["power"], m["freqs"])
        wc[nm] = len(X.peaks_over(m["power"], m["taus"], m["freqs"], fl, 13.0, max_n=5000))
    return {"scene": name, "seed": seed, "counts": cnt, "suppression_db": sm["suppression_db"], "mains_hz": sm["mains_hz"],
            "parent_band_share_db": sm["parent_band_share_db"], "q_band_power_db": sm["q_band_power_db"],
            "colour_factor_db": sm["colour_factor_db"], "window_features_13db": wc, "quality": ref_quality(c)}


def run_mechanisms():
    t0 = time.time()
    ver = verify_all([LONG])
    st, _ = starts_for(LONG, 2.0)
    pick = [st[i] for i in np.linspace(0, len(st) - 1, 24).astype(int)]
    jobs = [(LONG, k, st[(st.index(k) + 10) % len(st)], i == 0) for i, k in enumerate(pick)]
    with _pool() as ex:
        real = list(ex.map(mech_real_job, jobs))
        syn = list(ex.map(mech_syn_job, [(n, s) for n in SYN_MECH for s in (1, 2, 3)]))
    print("mechanisms computed", round(time.time() - t0), flush=True)
    keep = real[0]["maps"] if real[0]["maps"] else None
    # reference self-ambiguity of the example CPI (figure)
    c = build(LONG, pick[0], 2.0)
    amb = D.self_ambiguity(c, FS, dtau=48, fmax=100.0)
    os.makedirs(os.path.join(OUT, "mechanisms"), exist_ok=True)
    np.savez_compressed(os.path.join(OUT, "mechanisms", "example_maps.npz"), taus=np.arange(-48, 49),
                        freqs=real[0]["freqs"], amb_taus=amb["taus"], amb_freqs=amb["freqs"], amb=amb["P"].astype(np.float32),
                        **({f"map_{k}": v for k, v in keep.items()} if keep else {}))
    qp = [r["q_psd"] for r in real]
    np.savez_compressed(os.path.join(OUT, "mechanisms", "q_spectrum.npz"), f=qp[0]["f"],
                        gain_median=np.median([x["gain"] for x in qp], 0), phase_median=np.median([x["phase"] for x in qp], 0))
    for r in real:
        r.pop("maps", None)
        r.pop("freqs", None)
        r.pop("q_psd", None)
    print(save("mechanisms", "mechanisms.json", {
        "data_kind": {"real": "measured", "synthetic": "synthetic"}, "recordings": ver, "example_k0": pick[0],
        "real": real, "synthetic": syn}), round(time.time() - t0))


# ===================================================================== calibration (training half, controls)
def control_job(args):
    rid, k0, k_u, T = args
    c = build(rid, k0, T)
    cu = build(rid, k_u, T)
    cc = dict(c, r_ext=cu["r_ext"])                        # surveillance of CPI k0, reference of an unrelated CPI
    ex = D.explain(cc, FS, CFG)
    return {"k0": k0, "k_u": k_u, "T": T, "max_pos": D.max_stat(ex, "positive"), "max_neg": D.max_stat(ex, "negative"),
            "cells_pos": D.region_cells(ex), "suppression_db": ex["model_info"]["suppression_db"],
            "z_cells": _z_sample(ex)}


def _z_sample(ex, n=4000, seed=0):
    """Random sample of positive-region residual cells' Z (per-bin statistics)."""
    taus, freqs = ex["taus"], ex["freqs"]
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    sel = Z[np.ix_(taus > CFG["near_delay"], np.abs(freqs) > B.effective_band(CFG["slow_hz"], ex["N"] / FS))].ravel()
    rng = np.random.default_rng(seed)
    return rng.choice(sel, min(n, sel.size), replace=False).astype(np.float32).tolist()


def pairs(st, T, gap_s=10.0, max_n=None, sel=None):
    """(k0, k_unrelated) with the unrelated CPI >= gap_s away (deterministic)."""
    st = list(st)
    if sel is not None:
        st = [k for k in st if sel(k)]
    if max_n and len(st) > max_n:
        st = [st[i] for i in np.linspace(0, len(st) - 1, max_n).astype(int)]
    out = []
    for i, k in enumerate(st):
        far = [u for u in st if abs(u - k) * 0.05 >= gap_s]
        if far:
            out.append((k, far[(i * 7) % len(far)]))
    return out


def run_calibrate():
    t0 = time.time()
    ver = verify_all([LONG])
    res = {"data_kind": "measured", "label": "MEASURED controls: surveillance of one CPI against the reference of an "
                                                "unrelated CPI (>= 10 s apart), training half (< 300 s)", "recordings": ver}
    jobs = []
    for T, nmax in ((1.0, 60), (2.0, 60), (4.0, 40)):
        st, _ = starts_for(LONG, T)
        for k, u in pairs(st, T, max_n=nmax, sel=lambda k: k * 0.05 < SPLIT_S):
            jobs.append((LONG, k, u, T))
    with _pool() as ex:
        out = list(ex.map(control_job, jobs))
    for T in (1.0, 2.0, 4.0):
        lst = [o for o in out if o["T"] == T]
        mp = [o["max_pos"] for o in lst]
        m_eff = D.fit_meff(mp)
        z = D.threshold(CFG["alpha_map"], m_eff)
        zc = np.concatenate([o["z_cells"] for o in lst])
        res[str(T)] = {"n_maps": len(lst), "cells_pos": lst[0]["cells_pos"], "m_eff": m_eff,
                       "m_eff_over_cells": m_eff / lst[0]["cells_pos"], "z_map": z, "z_map_db": 10 * np.log10(z),
                       "alpha_map": CFG["alpha_map"], "max_pos_db": (10 * np.log10(mp)).tolist(),
                       "max_neg_db": (10 * np.log10([o["max_neg"] for o in lst])).tolist(),
                       "train_exceed_pos": int(sum(v >= z for v in mp)),
                       "train_exceed_neg": int(sum(o["max_neg"] >= z for o in lst)),
                       "per_bin": {"n": int(zc.size), "mean_Z": float(zc.mean()),
                                   "p_exceed_4.6": float(np.mean(zc >= 4.6)), "p_exceed_6.9": float(np.mean(zc >= 6.9)),
                                   "quantiles": {q: float(np.quantile(zc, q)) for q in (0.5, 0.9, 0.99, 0.999)}},
                       "control_suppression_db_median": float(np.median([o["suppression_db"] for o in lst])),
                       "pairs": [[o["k0"], o["k_u"]] for o in lst]}
        print("calibrated T", T, res[str(T)]["z_map_db"], m_eff, flush=True)
    print(save("calibrate", "calibration.json", res), round(time.time() - t0))


def zmap(T):
    return load("calibrate", "calibration.json")[str(float(T))]["z_map"]


# ===================================================================== synthetic controls
MP = ((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178), (35.0, 0.01))
IMP = dict(mains=SS.MAINS_MEASURED, wander=dict(level_db_hz=-30.0, f_ref_hz=0.25), timing=dict(amp_samples=0.02, f_hz=0.6))
COND = {
    # name: (scene kwargs, expected: {"caf": [(tau, f)], "spec": [f_hz], "negative": bool})
    "C01_direct_only": (dict(multipath=()), {}),
    "C02_static_multipath": (dict(multipath=MP, **IMP), {}),
    "C03_time_varying_multipath": (dict(multipath=MP, targets=((10, 10 ** (-30 / 20), 0.0, SS.ramp_env(0.0, 2.0, 0.2, 1.0)),
                                                               (18, 10 ** (-33 / 20), 0.35)), **IMP),
                                   {"unresolved_ok": [(10, 0.0), (18, 0.35)]}),
    "C04_weak_carriers": (dict(multipath=MP, carriers=((31_250.0, -55.0, "surv"), (-64_125.0, -55.0, "both", -50.0)), **IMP),
                          {"spec": [31_250.0, -64_125.0]}),
    "C05_independent_modulated": (dict(multipath=MP, modulated=(dict(f_hz=55_000.0, power_db=-44.0, dev_hz=2500.0,
                                                                     where="surv", on=(1.0, 2.0), seed=4),), **IMP),
                                  {"spec_band": [55_000.0]}),
    "C06_doppler_echoes": (dict(multipath=MP, targets=((12, 10 ** (-42 / 20), 8.0), (25, 10 ** (-45 / 20), -15.0),
                                                        (40, 10 ** (-45 / 20), 30.0)), **IMP),
                           {"caf": [(12, 8.0), (25, -15.0), (40, 30.0)]}),
    "C07_broadcast_like": (dict(multipath=MP + ((30.0, 10 ** (-25 / 20)),),
                                cochannel=(dict(power_db=-22.0, prog_seed=505, where="both", ref_db=-25.0),), **IMP),
                           {"explained_ok": [(30, 0.0)]}),
    "C08_low_modulation": (dict(multipath=MP, prog_kw=dict(n_tones=32, dev_rms_hz=800.0, pilot_dev_hz=200.0, stereo=False),
                                **IMP), {}),
    "C09_noise_dc_spur": (dict(multipath=MP, spur=(47_000.0, -45.0), surv_noise_db=-20.0, ref_noise_db=-24.0, **IMP), {}),
    "C10_drift_residual_sync": (dict(multipath=MP, mains=SS.MAINS_MEASURED, wander=dict(level_db_hz=-20.0, f_ref_hz=0.25),
                                     timing=dict(amp_samples=0.08, f_hz=0.9), cfo_resid_hz=0.15), {}),
    "C10b_moderate_residual_sync": (dict(multipath=MP, mains=SS.MAINS_MEASURED, wander=dict(level_db_hz=-25.0, f_ref_hz=0.25),
                                         timing=dict(amp_samples=0.05, f_hz=0.8), cfo_resid_hz=0.01), {}),
    "C12_unrelated_reference": (dict(multipath=MP, ref_prog_seed=999, **IMP), {}),
}


def match(feats, tau, f, T):
    tol = max(0.5, 1.0 / T)
    h = [x for x in feats if abs(x["tau"] - tau) <= 1 and abs(x["f_hz"] - f) <= tol]
    return h[0] if h else None


def syn_job(args):
    name, seed, z = args
    kw, exp = COND[name]
    kw = dict(kw)
    kw.setdefault("prog_kw", dict(n_tones=32))
    c, truth = SS.scene(seed=seed, n=2 * FS, **kw)
    ex = D.explain(c, FS, CFG)
    q = ref_quality(c)
    why = D.assess_quality(ex, {"valid": True, "acf_width": q["acf_width"], "b99_hz": q["b99_hz"]})
    amb = D.self_ambiguity(c, FS, dtau=48)
    feats, summ = D.classify(ex, z, amb, unassessable=why)
    feats_q, summ_q = D.classify(ex, z, amb)                       # same map with the quality gate ignored
    sp = D.spectral(c, FS, mains_hz=ex["mains_hz"], unassessable=why)
    if why:
        _es, _er, _, _rr = D.spectral_residuals(c, FS, mains_hz=ex["mains_hz"])
        sp_q = D.spectral_stats(_es, _er, FS, r_ref=_rr)
    else:
        sp_q = sp
    out = {"cond": name, "seed": seed, "quality": q, "unassessable": why, "summary": summ, "summary_ignoring_quality": summ_q,
           "spectral_ignoring_quality": [{k: v for k, v in f.items()} for f in sp_q["features"]],
           "suppression_db": ex["model_info"]["suppression_db"], "mains_hz": ex["mains_hz"],
           "distinct": [f for f in feats_q if f["label"] == "DISTINCT_COMPONENT_CANDIDATE"],
           "spectral": [{k: v for k, v in f.items()} for f in sp["features"]], "truth": truth}
    out["caf_truth"] = [{"tau": t, "f": f, "match": match(feats_q, t, f, 2.0)} for t, f in exp.get("caf", [])]
    out["caf_unresolved_ok"] = [{"tau": t, "f": f, "match": match(feats_q, t, f, 2.0)} for t, f in exp.get("unresolved_ok", [])]
    out["caf_explained_ok"] = [{"tau": t, "f": f, "match": match(feats_q, t, f, 2.0)} for t, f in exp.get("explained_ok", [])]
    out["spec_truth"] = [{"f": f, "match": next((x for x in sp["features"] if abs(x["f_hz"] - f) <= 250), None)}
                         for f in exp.get("spec", [])]
    out["spec_band_truth"] = [{"f": f, "match": next((x for x in sp["features"] if abs(x["f_hz"] - f) <= 5e3), None),
                               "band_stat_db_max": float(10 * np.log10(sp["band_stat"][np.abs(sp["f"] - f) <= 5e3].max()))}
                              for f in exp.get("spec_band", [])]
    return out


def run_synthetic(seeds=(1, 2, 3, 4, 5)):
    t0 = time.time()
    z = zmap(2.0)
    jobs = [(n, s, z) for n in COND for s in seeds]
    with _pool() as ex:
        res = list(ex.map(syn_job, jobs))
    print("synthetic scenes", round(time.time() - t0), flush=True)
    sl = run_sample_loss(z)
    print(save("synthetic", "synthetic.json", {"data_kind": "synthetic",
                                               "label": "SYNTHETIC - simulated scenes, not measured RF", "z_map": z,
                                               "scenes": res, "sample_loss_e2e": sl}), round(time.time() - t0))


def run_sample_loss(z):
    """C11: raw-level u8 scene with surveillance and reference sample loss through the Phase 3 live synchroniser;
    CPIs touching a loss are rejected by the validity gate (UNASSESSABLE intervals); the others are classified."""
    from .radar_003a import e2e_scene, live_rows, RAW_RATE, OFF
    from .radar_input import RecordingSource
    u8s, u8r, truth = e2e_scene("drops")
    rows, ev, summ = live_rows(u8s, u8r)
    src = {"surv": RecordingSource(u8s, RAW_RATE, OFF), "ref": RecordingSource(u8r, RAW_RATE, OFF)}
    nb = 40
    rk = P.index_rows(rows)
    out = {"truth": truth, "blocks": len(rows), "steps": [e for e in ev if e["type"] == "step"], "intervals": []}
    k = min(rk) + GUARD
    while k + nb + GUARD - 1 <= max(rk):
        why = P.check_span(rk, k, nb, NB, ev, FS, GUARD)
        rec = {"k0": k, "t0_s": rk[k]["p"] / FS if k in rk else None}
        if why:
            rec.update(label="UNASSESSABLE", reason=why)
        else:
            c = P.build(src["surv"], src["ref"], rows, k, nb, FS, NB, mode="smooth", events=ev, guard=GUARD, tail=TAIL)
            ex = D.explain(c, FS, CFG)
            feats, sm = D.classify(ex, z, D.self_ambiguity(c, FS, dtau=48))
            rec.update(label="assessed", summary=sm, echo=match(feats, 4, -6.0, 2.0))
        out["intervals"].append(rec)
        k += nb
    return out


# ===================================================================== real recordings
def real_job(args):
    rid, k0, k_u, T, keep = args
    run = _run(rid)
    c = build(rid, k0, T)
    ex = D.explain(c, FS, CFG)
    q = ref_quality(c)
    q["coherence"] = block_coherence(rid, k0, int(round(T / 0.05)))
    q["valid"] = True
    amb = D.self_ambiguity(c, FS, dtau=48)
    sp = D.spectral(c, FS, mains_hz=ex["mains_hz"], unassessable=D.assess_quality(ex, q, CFG))
    from .radar_input import provenance
    prov = provenance(run, c)
    ctrl = None
    if k_u is not None:
        cu = build(rid, k_u, T)
        exu = D.explain(dict(c, r_ext=cu["r_ext"]), FS, CFG)
        ctrl = {"k_u": k_u, "max_pos": D.max_stat(exu, "positive"), "max_neg": D.max_stat(exu, "negative"),
                "suppression_db": exu["model_info"]["suppression_db"]}
    out = {"rid": rid, "k0": k0, "T": T, "prov": prov, "quality": q, "ex": lite(ex), "amb": {"taus": amb["taus"],
           "freqs": amb["freqs"].astype(np.float32), "P": amb["P"].astype(np.float32)},
           "spectral": {k: v for k, v in sp.items() if k in ("features", "K_eff", "thr_line_db", "thr_coh",
                                                              "surv_model_suppression_db", "residual_power_db",
                                                              "ref_nonfm_power_db")},
           "control": ctrl}
    if keep:
        out["spectral_arrays"] = {k: sp[k].astype(np.float32) for k in ("f", "Ps", "Pr", "coh", "excess_s", "band_stat")}
    cache = os.environ.get("DELTABOX_003B_CACHE")
    if cache:                                       # optional: full per-CPI maps for re-classification (not results)
        import pickle
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, f"{rid}_{k0}_{T}.pkl"), "wb") as fh:
            pickle.dump(out, fh, protocol=4)
    return out


def classify_real(r, z, cfg=CFG):
    ex = r["ex"]
    why = D.assess_quality(ex, r["quality"], cfg)
    feats, summ = D.classify(ex, z, r["amb"], unassessable=why)
    summ["_max_neg"] = D.max_stat(ex, "negative")
    summ["_max_pos"] = D.max_stat(ex, "positive")
    return feats, summ


def run_real():
    t0 = time.time()
    ver = verify_all(RUNS)
    cal = load("calibrate", "calibration.json")
    jobs = []
    for rid in RUNS:
        st, rej = starts_for(rid, 2.0)
        pr = dict(pairs(st, 2.0, gap_s=4.0))
        for i, k in enumerate(st):
            jobs.append((rid, k, pr.get(k), 2.0, rid == LONG and i in (0, len(st) // 2)))
    st1, _ = starts_for(LONG, 1.0)
    st4, _ = starts_for(LONG, 4.0)
    for T, st in ((1.0, st1), (4.0, st4)):
        sel = [st[i] for i in np.linspace(0, len(st) - 1, min(60, len(st))).astype(int)]
        pr = dict(pairs(st, T))
        jobs += [(LONG, k, pr.get(k), T, False) for k in sel]
    print("real jobs", len(jobs), flush=True)
    with _pool() as ex:
        res = list(ex.map(real_job, jobs, chunksize=2))
    print("real computed", round(time.time() - t0), flush=True)
    per, examples = [], {}
    fp_cache = {}
    recs = []
    for r in res:
        T = r["T"]
        z = cal[str(T)]["z_map"]
        feats, summ = classify_real(r, z)
        sp = r["spectral"]
        settings = ver[r["rid"]]["settings"]
        fp_key = r["rid"]
        if fp_key not in fp_cache:
            fp_cache[fp_key] = M.fingerprint(settings, X.config_hash(CONFIG), antenna_setup=None, position=None)
        fp, fh = fp_cache[fp_key]
        rec = M.record(r["ex"], dict(summ, _features=feats), {"features": sp["features"]},
                       dict(r["quality"]), r["prov"], fh)
        rec["interval"]["T_s"] = T
        recs.append(rec)
        per.append({"rid": r["rid"], "k0": r["k0"], "T": T, "t0_s": r["prov"]["stream_time_s"][0], "quality": r["quality"],
                    "summary": {k: v for k, v in summ.items() if not k.startswith("_")},
                    "max_pos_db": float(10 * np.log10(summ["_max_pos"])), "max_neg_db": float(10 * np.log10(summ["_max_neg"])),
                    "features": [{k: v for k, v in f.items()} for f in feats if f["label"] != "BROADCAST_EXPLAINED"][:40],
                    "n_explained": summ["BROADCAST_EXPLAINED"],
                    "explained_obs_features": _explained_stats(feats),
                    "spectral": sp, "control": r["control"], "model": {
                        "suppression_db": r["ex"]["model_info"]["suppression_db"], "obs_suppression_db": r["ex"]["obs_suppression_db"],
                        "family_power_db_rel_s": r["ex"]["model_info"]["family_power_db_rel_s"],
                        "mains_hz": r["ex"]["mains_hz"], "mains_lines_db": r["ex"]["mains_lines_db"]},
                    "background_db": {str(t): float(10 * np.log10(r["ex"]["b"][list(r["ex"]["taus"]).index(t)]))
                                      for t in (0, 2, 4, 8, 16, 32, 48, -4, -16, -48)},
                    "retention_db": {str(t): float(r["ex"]["retention_db"][list(r["ex"]["taus"]).index(t)])
                                     for t in (2, 3, 4, 6, 8, 12, 20, 30, 48)},
                    "rem": rec})
        if "spectral_arrays" in r:
            examples[f"{r['rid'][:15]}_{r['k0']}"] = r
    os.makedirs(os.path.join(OUT, "real"), exist_ok=True)
    np.savez_compressed(os.path.join(OUT, "real", "example_maps.npz"),
                        **{f"{k}__{n}": np.abs(v["ex"][n]) ** 2 for k, v in examples.items() for n in ("O", "R", "Pred")},
                        **{f"{k}__b": v["ex"]["b"] for k, v in examples.items()},
                        **{f"{k}__spec_{n}": a for k, v in examples.items() for n, a in v.get("spectral_arrays", {}).items()},
                        taus=np.arange(CFG["taus"][0], CFG["taus"][1] + 1), freqs=next(iter(examples.values()))["ex"]["freqs"])
    # time series of background (600 s, 2 s) for the variation figure
    ts = [(r["prov"]["stream_time_s"][0], r["ex"]["b"]) for r in res if r["rid"] == LONG and r["T"] == 2.0]
    ts.sort(key=lambda x: x[0])
    np.savez_compressed(os.path.join(OUT, "real", "background_timeseries.npz"), t=np.array([a for a, _ in ts]),
                        b=np.stack([b for _, b in ts]).astype(np.float32), taus=np.arange(CFG["taus"][0], CFG["taus"][1] + 1))
    out = {"data_kind": "measured", "label": "MEASURED RF - unvalidated signal features; no physical target labels",
           "recordings": ver, "calibration": {T: {k: cal[T][k] for k in ("z_map_db", "m_eff", "n_maps")} for T in ("1.0", "2.0", "4.0")},
           "inventory": {rid: {"valid_2s_cpis": len(starts_for(rid, 2.0)[0]), "rejected": starts_for(rid, 2.0)[1]} for rid in RUNS},
           "per_cpi": per}
    out["stats"] = real_stats(per)
    out["mirror_null"] = mirror_null(res, cal)
    out["rem_baseline"] = rem_baseline(recs)
    print(save("real", "real.json", out), round(time.time() - t0))


def mirror_null(res, cal):
    """Null for the distinct-candidate RATE: every map classified again after the point reflection
    (tau, f) -> (-tau, -f) (the reference self-ambiguity is symmetric under it), so the non-physical mirror region
    becomes the search region with identical rules and threshold.  Distinct candidates of the mirrored maps can only
    be model-incompleteness false alarms."""
    out = {}
    for r in res:
        ex, T = r["ex"], r["T"]
        z = cal[str(T)]["z_map"]
        why = D.assess_quality(ex, r["quality"], CFG)
        _, s1 = D.classify(ex, z, r["amb"], unassessable=why)
        exm = dict(ex)
        for k in ("O", "R", "Pred", "retention_map"):
            exm[k] = np.asarray(ex[k])[::-1, ::-1]
        for k in ("b", "b_obs", "retention_db"):
            exm[k] = np.asarray(ex[k])[::-1]
        ambm = dict(r["amb"], P=np.asarray(r["amb"]["P"])[::-1, ::-1])
        _, s2 = D.classify(exm, z, ambm, unassessable=why)
        key = f"{r['rid'][:15]}|T{T}"
        o = out.setdefault(key, {"cpis": 0, "distinct": 0, "mirror_distinct": 0, "cpis_with_distinct": 0,
                                 "cpis_with_mirror_distinct": 0})
        o["cpis"] += 1
        o["distinct"] += s1["DISTINCT_COMPONENT_CANDIDATE"]
        o["mirror_distinct"] += s2["DISTINCT_COMPONENT_CANDIDATE"]
        o["cpis_with_distinct"] += int(s1["DISTINCT_COMPONENT_CANDIDATE"] > 0)
        o["cpis_with_mirror_distinct"] += int(s2["DISTINCT_COMPONENT_CANDIDATE"] > 0)
    return out


def _explained_stats(feats):
    ex = [f for f in feats if f["label"] == "BROADCAST_EXPLAINED"]
    side = sum(f["evidence"][0].startswith("self-ambiguity") for f in ex)
    return {"n": len(ex), "by_model": len(ex) - side, "as_sidelobe": side}


def real_stats(per):
    """False-alarm and label statistics by run, CPI length, half (train/test) and modulation."""
    out = {}
    for T in (1.0, 2.0, 4.0):
        for half in ("train", "test", "all"):
            lst = [p for p in per if p["T"] == T and p["rid"] == LONG and
                   (half == "all" or (half == "train") == (p["t0_s"] < SPLIT_S))]
            if not lst:
                continue
            n = len(lst)
            dist = [p["summary"]["DISTINCT_COMPONENT_CANDIDATE"] for p in lst]
            ctrl = [p["control"] for p in lst if p["control"]]
            z = load("calibrate", "calibration.json")[str(T)]["z_map"]
            out[f"{LONG[:15]}|T{T}|{half}"] = {
                "cpis": n, "minutes_covered": n * T / 60, "assessable": sum(not p["summary"]["unassessable_reasons"] for p in lst),
                "distinct_total": int(sum(dist)), "cpis_with_distinct": int(sum(d > 0 for d in dist)),
                "distinct_per_cpi": float(np.mean(dist)), "distinct_per_minute_of_valid_data": float(sum(dist) / (n * T / 60)),
                "unresolved_per_cpi": float(np.mean([p["summary"]["BROADCAST_COMPATIBLE_UNRESOLVED"] for p in lst])),
                "explained_per_cpi": float(np.mean([p["n_explained"] for p in lst])),
                "neg_control_exceed_cpis": int(sum(p["summary"]["control_exceedances"] > 0 for p in lst)),
                "max_pos_exceed": int(sum(p["max_pos_db"] >= 10 * np.log10(z) for p in lst)),
                "max_neg_exceed": int(sum(p["max_neg_db"] >= 10 * np.log10(z) for p in lst)),
                "unrelated_ref_maps": len(ctrl), "unrelated_ref_exceed_pos": int(sum(c["max_pos"] >= z for c in ctrl)),
                "unrelated_ref_exceed_neg": int(sum(c["max_neg"] >= z for c in ctrl)),
                "spectral_features_per_cpi": float(np.mean([len(p["spectral"]["features"]) for p in lst])),
                "spectral_label_counts": _count([f["label"] for p in lst for f in p["spectral"]["features"]])}
    # spectral features: persistence of each 1 kHz frequency bin across the 600 s run's 2 s CPIs
    lst = [p for p in per if p["rid"] == LONG and p["T"] == 2.0]
    if lst:
        hist = {}
        for p in lst:
            for k in {int(round(f["f_hz"] / 1e3)) for f in p["spectral"]["features"]}:
                hist[k] = hist.get(k, 0) + 1
        out["spectral_persistence_600s"] = {
            "cpis": len(lst), "khz_bins_present_in_ge_50pct": sorted(k for k, v in hist.items() if v >= 0.5 * len(lst)),
            "khz_bins_present_in_ge_20pct": sorted(k for k, v in hist.items() if v >= 0.2 * len(lst)),
            "top": sorted(hist.items(), key=lambda kv: -kv[1])[:20],
            "label_counts": _count([f["label"] for p in lst for f in p["spectral"]["features"]]),
            "kind_counts": _count([f["kind"] for p in lst for f in p["spectral"]["features"]])}
    for rid in RUNS:
        lst = [p for p in per if p["rid"] == rid and p["T"] == 2.0]
        if lst:
            out[f"{rid[:15]}|T2.0|run"] = {"cpis": len(lst),
                                           "distinct_total": int(sum(p["summary"]["DISTINCT_COMPONENT_CANDIDATE"] for p in lst)),
                                           "unresolved_per_cpi": float(np.mean([p["summary"]["BROADCAST_COMPATIBLE_UNRESOLVED"] for p in lst])),
                                           "unassessable_cpis": sum(bool(p["summary"]["unassessable_reasons"]) for p in lst),
                                           "neg_control_exceed_cpis": int(sum(p["summary"]["control_exceedances"] > 0 for p in lst)),
                                           "spectral_features_per_cpi": float(np.mean([len(p["spectral"]["features"]) for p in lst]))}
    return out


def _count(xs):
    d = {}
    for x in xs:
        d[x] = d.get(x, 0) + 1
    return d


def rem_baseline(recs):
    """Baseline from the 600 s run's training half (2 s records); deviations of its test half and of other runs."""
    long2 = [r for r in recs if r["interval"]["run_id"] == LONG and r["interval"]["T_s"] == 2.0]
    train = [r for r in long2 if r["interval"]["stream_time_s"][0] < SPLIT_S]
    test = [r for r in long2 if r["interval"]["stream_time_s"][0] >= SPLIT_S]
    bl = M.Baseline(train[0]["fingerprint"])
    for r in train:
        bl.add(r)
    ok, why = bl.ready()
    out = {"ready": ok, "why_not": why, "n_train": len(train)}
    if not ok:
        return out
    fr = bl.freeze()
    out["baseline"] = fr

    def dev(lst):
        zs = [M.deviation(r, fr) for r in lst]
        zs = [z for z in zs if z and "invalid" not in z]
        res = {}
        for m in M.BASELINE_METRICS:
            v = np.array([z[m] for z in zs if m in z])
            if len(v):
                res[m] = {"n": int(len(v)), "median_z": float(np.median(v)), "frac_abs_z_gt_4": float(np.mean(np.abs(v) > 4)),
                          "max_abs_z": float(np.max(np.abs(v)))}
        return res
    out["deviation_train"] = dev(train)
    out["deviation_test"] = dev(test)
    others = {}
    for rid in RUNS:
        if rid == LONG:
            continue
        lst = [r for r in recs if r["interval"]["run_id"] == rid and r["interval"]["T_s"] == 2.0]
        if lst:
            others[rid] = {"fingerprint_matches": lst[0]["fingerprint"] == fr["fingerprint"], "n": len(lst),
                           "deviation": dev(lst) if lst[0]["fingerprint"] == fr["fingerprint"] else "fingerprint changed: recalibrate"}
    out["other_runs"] = others
    out["example_record"] = test[len(test) // 2] if test else None
    return out


# ===================================================================== injection into real recordings
INJ_LEVELS = np.arange(-75.0, -19.0, 2.5)


def _unit_echo(c, ex_fit_g, tau, f):
    tt = (c["n0"] + np.arange(c["N"])) / FS
    return (ex_fit_g * c["r_ext"][c["o"] - tau:c["o"] - tau + c["N"]] * np.exp(2j * np.pi * f * tt)).astype(np.complex64)


ECHOES = [(0, 1.0), (0, 8.0), (4, 12.0), (10, -7.0), (20, 15.0), (35, -25.0), (12, 2.0)]


def inj_job(args):
    rid, k0, z = args
    c = build(rid, k0, 2.0)
    ex = D.explain(c, FS, CFG, keep_signals=True)
    amb = D.self_ambiguity(c, FS, dtau=48)
    q = ref_quality(c)
    g = ex["_fit"].g_direct
    N = c["N"]
    tt = (c["n0"] + np.arange(N)) / FS
    rms = float(np.sqrt(np.mean(np.abs(np.asarray(c["r_ext"][c["o"]:c["o"] + N])) ** 2)))
    out = {"k0": k0, "t0_s": c["t0_s"], "quality": q, "suppression_db": ex["model_info"]["suppression_db"], "echo": [],
           "ramp": None, "copy": None, "spectral": []}
    feats0, summ0 = D.classify(ex, z, amb)
    out["baseline_distinct"] = summ0["DISTINCT_COMPONENT_CANDIDATE"]
    taus, freqs = ex["taus"], ex["freqs"]
    for tau, f in ECHOES:
        t = _unit_echo(c, g, tau, f)
        Ot, Rt = D.apply_component(ex, c, t, FS)
        raw, _ = B.batches_to_map(B.caf_batches(t, c["r_ext"], c["o"], taus), ex["Es"], ex["Er"], FS)
        i = list(taus).index(tau)
        j = int(np.argmin(np.abs(freqs - f)))
        win = (slice(max(0, i - 3), i + 4), slice(max(0, j - 12), j + 13))
        pr, po, pw = (np.abs(M_[win]) ** 2 for M_ in (Rt, Ot, raw))
        li, lj = np.unravel_index(np.argmax(pr), pr.shape)
        rec = {"tau": tau, "f": f, "retention_obs_db": float(10 * np.log10(po.max() / pw.max())),
               "retention_model_db": float(10 * np.log10(pr.max() / pw.max())),
               "peak_at": [int(taus[win[0]][li]), float(freqs[win[1]][lj])], "levels": []}
        rec["mds_sig_db"] = rec["mds_distinct_db"] = None
        for a in INJ_LEVELS:
            amp = 10 ** (a / 20)
            exa = dict(ex, O=ex["O"] + amp * Ot, R=ex["R"] + amp * Rt, Pred=ex["Pred"] + amp * (Ot - Rt))
            Pr_ = np.abs(exa["R"]) ** 2
            exa["b"] = B.delay_background(Pr_, freqs)
            exa["b_obs"] = B.delay_background(np.abs(exa["O"]) ** 2, freqs)
            fa, sa = D.classify(exa, z, amb)
            h = match(fa, tau, f, 2.0)
            rec["levels"].append({"a_db": float(a), "label": h["label"] if h else None,
                                  "Z_res_db": h["Z_res_db"] if h else None, "evidence": h["evidence"][:2] if h else None,
                                  "distinct_elsewhere": sum(x["label"] == "DISTINCT_COMPONENT_CANDIDATE" for x in fa) -
                                  (1 if h and h["label"] == "DISTINCT_COMPONENT_CANDIDATE" else 0)})
        labs = [l["label"] for l in rec["levels"]]
        for k in range(len(labs)):
            if rec["mds_sig_db"] is None and all(l is not None for l in labs[k:]):
                rec["mds_sig_db"] = float(INJ_LEVELS[k])
            if rec["mds_distinct_db"] is None and all(l == "DISTINCT_COMPONENT_CANDIDATE" for l in labs[k:]):
                rec["mds_distinct_db"] = float(INJ_LEVELS[k])
        rec["label_at_high"] = labs[-1]
        out["echo"].append(rec)
    # delayed broadcast copy (static) at tau 30, -30 dB: explained, but must stay MEASURED in the zero-Doppler profile
    t = _unit_echo(c, g, 30, 0.0) * 10 ** (-30 / 20)
    cc = dict(c, s=(c["s"] + t).astype(np.complex64))
    exc = D.explain(cc, FS, CFG)
    fc, _ = D.classify(exc, z, amb)
    h = match(fc, 30, 0.0, 2.0)
    out["copy"] = {"tau": 30, "a_db": -30.0, "label": h["label"] if h else None,
                   "profile_change_db": float(10 * np.log10(exc["zero_doppler_profile"][list(taus).index(30)] /
                                                            ex["zero_doppler_profile"][list(taus).index(30)])),
                   "suppression_change_db": exc["model_info"]["suppression_db"] - ex["model_info"]["suppression_db"]}
    # amplitude-changing path: tau 10, linear ramp 0 -> -30 dB over the CPI
    env = np.linspace(0.0, 1.0, N)
    t = (_unit_echo(c, g, 10, 0.0) * env * 10 ** (-30 / 20)).astype(np.complex64)
    Ot, Rt = D.apply_component(ex, c, t, FS)
    exa = dict(ex, O=ex["O"] + Ot, R=ex["R"] + Rt, Pred=ex["Pred"] + Ot - Rt)
    exa["b"] = B.delay_background(np.abs(exa["R"]) ** 2, freqs)
    exa["b_obs"] = B.delay_background(np.abs(exa["O"]) ** 2, freqs)
    fa, _ = D.classify(exa, z, amb)
    near = [x for x in fa if abs(x["tau"] - 10) <= 1 and abs(x["f_hz"]) <= 3.0]
    out["ramp"] = {"tau": 10, "a_db_end": -30.0, "labels": [x["label"] for x in near][:4],
                   "Z_res_db": [x["Z_res_db"] for x in near][:4],
                   "distinct_anywhere": sum(x["label"] == "DISTINCT_COMPONENT_CANDIDATE" for x in fa)}
    # spectral branch: surveillance-only carrier and gated NBFM (linear through the spectral model)
    e_s, e_r, sfit, r_al = D.spectral_residuals(c, FS, mains_hz=ex["mains_hz"])
    base_sp = D.spectral_stats(e_s, e_r, FS, r_ref=r_al)
    base_x = np.maximum(10 * np.log10(np.maximum(base_sp["excess_s"], 1e-30)), 10 * np.log10(base_sp["band_stat"]))
    out["spectral_baseline_features"] = len(base_sp["features"])
    comps = {"carrier_+31.25k": (np.abs(g) * rms * np.exp(2j * np.pi * 31_250.0 * tt), 31_250.0),
             "nbfm_burst_+50k": (np.abs(g) * rms * SS.nbfm(N, FS, 50_000.0, 2500.0, 3000.0, seed=3, start_s=c["n0"] / FS)
                                 * ((tt - tt[0] >= 0.5) & (tt - tt[0] < 1.5)), 50_000.0)}
    for nm, (t, f0) in comps.items():
        et = sfit.apply(t.astype(np.complex64)).astype(np.complex128)
        lv = []
        for a in np.arange(-80.0, -34.0, 2.5):
            sp = D.spectral_stats(e_s + 10 ** (a / 20) * et, e_r, FS, r_ref=r_al)
            tol = 250.0 if "carrier" in nm else 5_000.0
            # an injected component counts only where it raises the statistic >= 1 dB over the uninjected CPI
            h = [x for x in sp["features"] if abs(x["f_hz"] - f0) <= tol and
                 x["excess_db"] >= base_x[int(np.argmin(np.abs(base_sp["f"] - x["f_hz"])))] + 1.0]
            lv.append({"a_db": float(a), "label": h[0]["label"] if h else None, "n": len(h),
                       "others": len(sp["features"]) - len(h)})
        labs = [l["label"] for l in lv]
        mds = next((lv[k]["a_db"] for k in range(len(lv)) if all(x is not None for x in labs[k:])), None)
        out["spectral"].append({"component": nm, "levels": lv, "mds_db": mds})
    # a carrier reaching BOTH antennas (reference changes: full recompute, one level)
    for a in (-55.0, -45.0):
        amp = 10 ** (a / 20)
        x = np.exp(2j * np.pi * 31_250.0 * ((c["n0"] + np.arange(-c["o"], len(c["r_ext"]) - c["o"])) / FS))
        cc = dict(c, s=(c["s"] + amp * np.abs(g) * rms * x[c["o"]:c["o"] + N]).astype(np.complex64),
                  r_ext=(c["r_ext"] + amp * rms * x * np.exp(1j * 1.1)).astype(np.complex64))
        sp = D.spectral(cc, FS, mains_hz=ex["mains_hz"])
        h = [y for y in sp["features"] if abs(y["f_hz"] - 31_250.0) <= 250]
        out["spectral"].append({"component": f"carrier_both_{a:g}dB", "label": h[0]["label"] if h else None,
                                "coherence": h[0]["coherence"] if h else None})
    return out


def run_inject(n_cpis=16):
    t0 = time.time()
    verify_all([LONG])
    z = zmap(2.0)
    st, _ = starts_for(LONG, 2.0)
    test = [k for k in st if k * 0.05 >= SPLIT_S]
    train = [k for k in st if k * 0.05 < SPLIT_S]
    pick_test = [test[i] for i in np.linspace(0, len(test) - 1, n_cpis).astype(int)]
    pick_train = [train[i] for i in np.linspace(0, len(train) - 1, 6).astype(int)]
    with _pool() as ex:
        res = list(ex.map(inj_job, [(LONG, k, z) for k in pick_test + pick_train]))
    out = {"data_kind": "synthetic_injection_into_measured",
           "label": "SYNTHETIC components added to MEASURED 600 s-run CPIs in memory (files unchanged); test half "
                    "(>= 300 s) is the held-out evaluation, 6 training-half CPIs are reported separately",
           "z_map": z, "levels_db": INJ_LEVELS, "test": res[:n_cpis], "train": res[n_cpis:]}
    print(save("inject", "inject.json", out), round(time.time() - t0))


# ===================================================================== benchmarks
def run_bench():
    verify_all([LONG])
    out = {"data_kind": "measured", "per_T": {}}
    for T in (0.5, 1.0, 2.0, 4.0):
        st, _ = starts_for(LONG, T)
        k0 = st[len(st) // 2]
        rec = {}
        tracemalloc.start()
        t = time.perf_counter()
        c = build(LONG, k0, T)
        rec["build_s"] = time.perf_counter() - t
        t = time.perf_counter()
        ex = D.explain(c, FS, CFG)
        rec["explain_s"] = time.perf_counter() - t
        t = time.perf_counter()
        amb = D.self_ambiguity(c, FS, dtau=48)
        rec["ambiguity_s"] = time.perf_counter() - t
        t = time.perf_counter()
        D.classify(ex, 30.0, amb)
        rec["classify_s"] = time.perf_counter() - t
        t = time.perf_counter()
        D.spectral(c, FS, mains_hz=ex["mains_hz"])
        rec["spectral_s"] = time.perf_counter() - t
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        N = c["N"]
        K = ex["model_cfg"]["K"]
        nt = len(ex["taus"])
        rec.update(T=T, N=N, peak_traced_mb=peak / 1e6, total_s=sum(v for k, v in rec.items() if k.endswith("_s")),
                   realtime_factor=sum(v for k, v in rec.items() if k.endswith("_s")) / T,
                   raw_bytes_read=int(2 * 2 * 2 * (N + 2 * 64 + TAIL)), regressors=K,
                   gram_complex_macs=float(K * K * N * 2 + K * N * 2), caf_rows=nt,
                   lag_product_rows=nt * len(CFG["parents"]), batches=N // 256,
                   ffts={"per_map": f"{nt} x FFT({X.sfft.next_fast_len(4 * (N // 256))})", "maps": 3 + len(CFG["parents"])},
                   iq_read_bandwidth_mb_s=2 * 2 * 1.024)
        out["per_T"][str(T)] = rec
        print("bench", T, {k: (round(v, 2) if isinstance(v, float) else v) for k, v in rec.items() if not isinstance(v, dict)},
              flush=True)
    print(save("bench", "bench.json", out))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"mechanisms": run_mechanisms, "calibrate": run_calibrate, "synthetic": run_synthetic, "real": run_real,
          "inject": run_inject, "bench": run_bench}.get(cmd)
    if fn is None:
        raise SystemExit(__doc__)
    fn()
