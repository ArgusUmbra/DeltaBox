"""RESEARCH ONLY (Phase 5 Task 005A): validation of the syncrel prototypes.  RAW is read only (manifest-verified);
frozen hyper-parameters (003C-C, 600 s training half) and frozen 003B rules are used unchanged.

  V1 calibration     hide-and-predict on every recording: fixed KF, adaptive KF, RTS smoother (hidden blocks excluded);
                     RMS error and 2/3-sigma coverage against the withheld measurement, gaps 1, 2, 4, 10 blocks
  V2 taxonomy        failure classes per recording; coherence sensitivity to delay error (valid vs low-information)
  V3 wide window     sigma calibration on measured blocks, behaviour on failed blocks, unrelated-reference negative control
  V4 synthetic       known delay / drift / CFO truth: long pauses, fades, sample drops, corrupted measurements, stationary
                     control; policy_v1 states vs truth (false-confidence rate) and unchanged-003B classification of
                     every research CPI
  V5 coverage        003B gate vs draft predsync/0 vs syncrel/1 research counts per recording; false-positive check of
                     the extra syncrel/1 CPIs of the 600 s TEST half with the unchanged 003B explain/classify
"""
import json
import os
import time
from multiprocessing import Pool

import numpy as np

from ..analysis import broadcast_003b as B3
from ..dsp import align as A
from ..dsp import causal as C
from ..dsp import cpi as P
from ..dsp import discriminate as D
from . import predsync as PS
from . import predsync_synth as SY
from . import syncdiag as SD
from . import syncrel as SR
from .sync005a_eval import LABEL, _j

PREDSYNC_DIR = os.path.join("phase4_task003c", "predsync_research_20261022_000002")
GAPS = (1, 2, 4, 10)


def _processed():
    from ..provenance.runs import PROCESSED
    return PROCESSED


def hyper():
    return json.load(open(os.path.join(_processed(), PREDSYNC_DIR, "predsync_rows.json")))["hyper"]


def policy0():
    return json.load(open(os.path.join(_processed(), PREDSYNC_DIR, "predsync_policy.json")))["policy"]


def z_map():
    return json.load(open(os.path.join(_processed(), "phase4_task003b", "calibrate", "calibration.json")))["2.0"]["z_map"]


class _Idx:
    """Absolute-index slicing adapter over a RecordingSource / ArraySource (for align.corrected_block)."""

    def __init__(self, src):
        self.src = src

    def __getitem__(self, sl):
        return self.src.get(sl.start, sl.stop)


def _features_hw(bench_dir, label, rows):
    p = os.path.join(bench_dir, "features", f"{label}.csv")
    if not os.path.exists(p):
        return None
    import csv
    hw = {}
    for r in csv.DictReader(open(p)):
        hw[int(r["k"])] = float(r["hw"])
    return np.array([hw.get(int(r["k"]), 8.0) for r in rows])


def _slice(sr, lo, hi):
    return {k: (v[lo:hi] if isinstance(v, np.ndarray) else v) for k, v in sr.items()}


# ===================================================================== V1
def hide_eval(sr, hyp, gaps=GAPS, max_trials=250, t_min=None, t_max=None, H=20, win=60):
    n = len(sr["t"])
    elig = []
    seen, ep_prev = 0, None
    for i in range(n):
        if sr["epoch"][i] != ep_prev:
            seen, ep_prev = 0, sr["epoch"][i]
        if sr["use"][i] and seen >= H and (t_min is None or sr["t"][i] >= t_min) and (t_max is None or sr["t"][i] < t_max):
            elig.append(i)
        seen += int(sr["use"][i])
    res = {g: {k: [] for k in ("eD_f", "sD_f", "eP_f", "sP_f", "eD_a", "sD_a", "eP_a", "sP_a", "eD_s", "sD_s", "eP_s", "sP_s")}
           for g in gaps}
    for g in gaps:
        cand = [i for i in elig if i + g < n and sr["use"][i:i + g + 1].all() and sr["epoch"][i + g] == sr["epoch"][i]]
        if not cand:
            continue
        pick = [cand[q] for q in np.unique(np.linspace(0, len(cand) - 1, min(max_trials, len(cand))).astype(int))]
        R = res[g]
        for i in pick:
            ep = sr["epoch"][i]
            # causal filters: history strictly before i within the epoch
            lo = i
            while lo > 0 and sr["epoch"][lo - 1] == ep:
                lo -= 1
            for tag, adaptive in (("f", False), ("a", True)):
                kf = None
                for q in range(lo, i):
                    if not sr["use"][q]:
                        continue
                    if kf is None:
                        kf = SR.make_kf(hyp, adaptive)
                        kf.init(sr["t"][q], sr["D"][q], sr["Phi"][q], sr["cfo"][q])
                    else:
                        kf.update(sr["t"][q], sr["D"][q], sr["Phi"][q])
                for q in range(i, i + g):
                    d, vd, ph, vp, _ = kf.predict(sr["t"][q])
                    R["eD_" + tag].append(sr["D"][q] - d)
                    R["sD_" + tag].append(np.sqrt(vd + kf.r_D))
                    R["eP_" + tag].append(float(PS.wrap(sr["Phi"][q] - ph)))
                    R["sP_" + tag].append(np.sqrt(vp + kf.r_P))
            # two-sided smoother on a local window, hidden blocks excluded
            a, b = max(lo, i - win), min(n, i + g + win)
            while b > a and sr["epoch"][b - 1] != ep:
                b -= 1
            sub = _slice(sr, a, b)
            use = sub["use"].copy()
            use[i - a:i - a + g] = False
            Ds, sDs, Ps_, sPs = SR.rts_smooth(sub, hyp, adaptive=True, use=use)
            for q in range(i, i + g):
                R["eD_s"].append(sr["D"][q] - Ds[q - a])
                R["sD_s"].append(np.sqrt(sDs[q - a] ** 2 + hyp["r_D"]))
                R["eP_s"].append(float(PS.wrap(sr["Phi"][q] - Ps_[q - a])))
                R["sP_s"].append(np.sqrt(sPs[q - a] ** 2 + hyp["r_P"]))
    out = {}
    for g, R in res.items():
        o = {}
        for tag in ("f", "a", "s"):
            eD, sD, eP, sP = (np.asarray(R[k + tag], float) for k in ("eD_", "sD_", "eP_", "sP_"))
            if not len(eD):
                continue
            o[tag] = {"n": int(len(eD)), "rms_D": float(np.sqrt(np.mean(eD ** 2))), "rms_P": float(np.sqrt(np.mean(eP ** 2))),
                      "cov2_D": float(np.mean(np.abs(eD) <= 2 * sD)), "cov2_P": float(np.mean(np.abs(eP) <= 2 * sP)),
                      "cov3_P": float(np.mean(np.abs(eP) <= 3 * sP)), "med_sP": float(np.median(sP)),
                      "med_sD": float(np.median(sD)), "max_absP": float(np.max(np.abs(eP)))}
        out[str(g)] = o
    return out


# ===================================================================== V2 + V3 helpers
def coherence_curve(run, rows, i, offsets=(0.0, 0.5, 1.0, 2.0, 4.0)):
    r = rows[i]
    p, D0, cf = int(r["p"]), float(r["D_meas"]), float(r["cfo_hat"])
    ph0 = float(r["Phi_meas"]) - 2 * np.pi * cf * float(r["t_s"])
    s, rr = _Idx(run["src"]["surv"]), _Idx(run["src"]["ref"])
    out = []
    for o in offsets:
        try:
            sc, ra = A.corrected_block(s, rr, p, NB_, D0 + o, cf, ph0, SD.FS)
            out.append(abs(A.coherence(sc, ra)))
        except (IndexError, ValueError):
            out.append(np.nan)
    return out


NB_ = SD.NB


def per_run_job(args):
    label, bench_dir, hyp, pol0 = args
    t0 = time.time()
    run = SD.load_run(label)
    rows, ev = run["rows"], run["events"]
    sr = PS.series(rows, ev)
    hw = _features_hw(bench_dir, label, rows)
    out = {"label": label, "run_id": run["run_id"], "kind": run["kind"]}
    # V1 calibration
    if label == "h600":
        out["V1"] = {"test_half": hide_eval(sr, hyp, t_min=300.0), "train_half": hide_eval(sr, hyp, t_max=300.0)}
    else:
        out["V1"] = hide_eval(sr, hyp)
    # V2 taxonomy
    cls, coarse, phase = SR.classify_blocks(rows, ev, sr, hyp, hw)
    st = sr["status"]
    out["V2"] = {"classes": {c: int(np.sum(cls == c)) for c in SR.CLASSES},
                 "nonmeasured_by_class_and_status": {c: {s: int(np.sum((cls == c) & (st == s))) for s in sorted(set(st[cls == c]))}
                                                     for c in SR.CLASSES if c != "MEASURED" and np.any(cls == c)},
                 "lowinfo_in_gap_evidence": {"coarse_ok": int(np.sum(coarse & np.isin(cls, ["LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED"]))),
                                             "phase_ok": int(np.sum(phase & np.isin(cls, ["LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED"]))),
                                             "n": int(np.sum(np.isin(cls, ["LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED"])))}}
    # coherence sensitivity to delay error: measured vs low-information blocks (sample)
    rng = np.random.default_rng(5)
    curves = {}
    for c in ("MEASURED", "LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED"):
        ii = np.flatnonzero(cls == c)
        if len(ii):
            ii = rng.choice(ii, min(40, len(ii)), replace=False)
            cv = np.array([coherence_curve(run, rows, int(i)) for i in ii])
            curves[c] = {"offsets_samples": [0.0, 0.5, 1.0, 2.0, 4.0], "median_abs_rho": np.nanmedian(cv, 0).tolist(),
                         "n": int(len(ii))}
    out["V2"]["coherence_vs_delay_error"] = curves
    # V3 wide window: calibration on measured blocks (window delay vs mean of the w blocks' 50 ms measurements)
    calib = {w: [] for w in (3, 5, 7)}
    mi = [i for i in range(4, len(rows) - 4) if sr["ok"][i - 3:i + 4].all() and (sr["epoch"][i - 3:i + 4] == sr["epoch"][i]).all()]
    for i in rng.choice(mi, min(60, len(mi)), replace=False) if mi else []:
        r = rows[i]
        wm = SR.wide_measure(run["src"]["surv"], run["src"]["ref"], int(r["p"]), float(r["D_hat"]), float(r["cfo_hat"]), 0.0)
        for x in wm:
            if x.get("status") == "confident":
                w = x["w"]
                ref = np.mean([float(rows[q]["D_meas"]) for q in range(i - w // 2, i + w // 2 + 1)])
                calib[w].append(x["D"] - ref)
    out["V3_calib"] = {str(w): {"n": len(v), "rms": float(np.sqrt(np.mean(np.square(v)))) if v else None,
                                "confident_frac": None} for w, v in calib.items()}
    # V3 on failed low-information blocks and the unrelated-reference negative control
    Ds, sDs, Ps_, sPs = SR.rts_smooth(sr, hyp, adaptive=True)
    fail = [i for i in range(len(rows)) if cls[i] in ("LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED") and np.isfinite(Ds[i])]
    wide, fails = {}, []
    for i in fail:
        r = rows[i]
        wm = SR.wide_measure(run["src"]["surv"], run["src"]["ref"], int(r["p"]), float(Ds[i]), float(r["cfo_hat"]), 0.0)
        wide[i] = wm
        fc = [x for x in wm if x.get("status") == "confident"]
        fails.append({"class": cls[i], "status_by_w": [x.get("status") for x in wm],
                      "first_conf_w": fc[0]["w"] if fc else None,
                      "z_vs_smoother": float((fc[0]["D"] - Ds[i]) / np.sqrt(sDs[i] ** 2 + 0.02 ** 2)) if fc else None})
    neg = []
    off = int(10.0 * SD.FS)                                  # reference taken 10 s away: physically unrelated
    for i in (rng.choice(len(rows), min(80, len(rows)), replace=False) if len(rows) else []):
        r = rows[int(i)]
        p = int(r["p"])
        if p + off + 8 * NB_ >= run["src"]["ref"].n - 64:
            off2 = -off
        else:
            off2 = off
        wm = SR.wide_measure(run["src"]["surv"], run["src"]["ref"], p, float(r["D_hat"]) + off2, float(r["cfo_hat"]), 0.0)
        neg.append([x.get("status") for x in wm])
    out["V3_failed"] = fails
    out["V3_negative_control"] = {"n": len(neg), "confident_any_window": int(sum(any(s == "confident" for s in x) for x in neg)),
                                  "status_counts": {s: int(sum(x.count(s) for x in neg)) for s in {s for x in neg for s in x}}}
    out["_wide"] = {int(k): v for k, v in wide.items()}
    out["_hw"] = None if hw is None else hw.tolist()
    out["seconds"] = round(time.time() - t0, 1)
    print("run", label, out["seconds"], out["V2"]["classes"], flush=True)
    return out


# ===================================================================== V5 coverage (needs wide sigma from V3)
def coverage_job(args):
    label, hyp, pol0, hw, wide, wide_sigma = args
    SR.set_wide_sigma(wide_sigma)
    run = SD.load_run(label)
    rows, ev = run["rows"], run["events"]
    sr = PS.series(rows, ev)
    gate, rej = SD.cpi_starts(rows, ev)
    st0, _ = PS.policy_states(sr, hyp, pol0)
    p0 = PS.policy_starts(sr, st0, ev, max_pred_frac=pol0["max_predicted_fraction"])
    hwa = None if hw is None else np.asarray(hw)
    st1, sig1, cls = SR.policy_v1(sr, rows, ev, hyp, hwa, wide=None)
    p1 = SR.policy_v1_starts(sr, st1, ev)
    st2, sig2, _ = SR.policy_v1(sr, rows, ev, hyp, hwa, wide={int(k): v for k, v in wide.items()}, cls=cls)
    p2 = SR.policy_v1_starts(sr, st2, ev)
    # spans rejected only by a discontinuity event (sample-loss steps) on the 003B grid
    disc_only = rej.get("discontinuity", 0)
    k_to_i = {int(k): i for i, k in enumerate(sr["k"])}
    loss = []
    for k0, _ in p2:
        span = [k_to_i[k] for k in range(k0 - 20, k0 + 60)]
        loss.append(SR.coherence_loss_db(np.where(np.isin(st2[span], ["BRIDGED", "WIDE"]), sig2[span, 1],
                                                  hyp["r_P"] ** 0.5)))
    t = sr["t"]
    half = {}
    if label == "h600":
        half = {"test_half": {"gate": sum(1 for k in gate if t[k_to_i[k]] >= 300), "v1": sum(1 for k, _ in p1 if t[k_to_i[k]] >= 300),
                              "v1_wide": sum(1 for k, _ in p2 if t[k_to_i[k]] >= 300)}}
    return {"label": label, "blocks": len(rows), "gate_003b": len(gate), "gate_rejections": rej, "predsync0": len(p0),
            "v1_bridged": len(p1), "v1_bridged_wide": len(p2),
            "states_v1": {s: int(np.sum(st2 == s)) for s in ("MEASURED", "BRIDGED", "WIDE", "UNLOCKED")},
            "max_sigma_v1": [float(np.nanmax(sig2[:, 0])) if np.isfinite(sig2[:, 0]).any() else None,
                             float(np.nanmax(sig2[:, 1])) if np.isfinite(sig2[:, 1]).any() else None],
            "coherence_loss_db_max": float(max(loss)) if loss else None, "spans_rejected_by_discontinuity_only": disc_only,
            "v1_starts": [(int(k), int(n)) for k, n in p2], "gate_starts": [int(k) for k in gate], **half,
            "_states": st2.tolist(), "_sig": sig2.tolist()}


def fp_job(args):
    """Unchanged 003B explain/classify on one CPI (sync model fitted on MEASURED blocks only for research CPIs)."""
    rid, k0, excl, kind = args
    run = B3._run(rid)
    rk = P.index_rows(run["rows"])
    z = B3.load("calibrate", "calibration.json")["2.0"]["z_map"]
    if kind == "gate":
        c = B3.build(rid, k0, 2.0)
    else:
        c = PS.build_masked(run["src"]["surv"], run["src"]["ref"], rk, k0, 40, B3.FS, B3.NB, excl, tail=B3.TAIL)
    ex = D.explain(c, B3.FS, B3.CFG)
    amb = D.self_ambiguity(c, B3.FS, dtau=48)
    feats, summ = D.classify(ex, z, amb, unassessable=[])
    q = B3.ref_quality(c)
    q["coherence"] = float(np.median([rk[k]["pred_abs"] for k in range(k0, k0 + 40)]))
    return {"k0": k0, "kind": kind, "excluded": len(excl), "suppression_db": ex["model_info"]["suppression_db"],
            "labels": summ, "max_neg": D.max_stat(ex, "negative"), "max_pos": D.max_stat(ex, "positive"),
            "unassessable_reasons": D.assess_quality(ex, q, B3.CFG)}


# ===================================================================== V4 synthetic
def synth_scene(kind, seed=21, seconds=20.0):
    """Synthetic dual-channel scene with exact truth (predsync_synth model: D0, 0.1 ppm, CFO 3.5 Hz + drift, static
    multipath).  kinds: long_pauses, fades, drops, control (no target, long pauses), target (long pauses + target)."""
    n = int(seconds * SY.FS)
    prog = SY.S.program(seed, n_tones=32)
    lo, hi, rate = (0.04, 0.30, 0.8) if kind != "fades" else (0.03, 0.07, 0.6)
    ps = SY.pauses(seed, seconds + 0.1, rate_hz=rate, lo=lo, hi=hi)
    paths = [(0.0, 1.0, 0.0)] + [(tau / SY.FS, g, 0.0) for tau, g in SY.MULTI]
    if kind in ("target", "drops", "fades", "long_pauses"):
        paths.append((SY.TARGET[0] / SY.FS, SY.TARGET[1], SY.TARGET[2]))
    drops = []
    if kind == "drops":                                  # 47 channel samples (94 raw) lost: inside a pause and outside
        a, b = ps[len(ps) // 3]
        drops = [(int((a + b) / 2 * SY.FS), 47), (int(0.62 * n), 94)]
    s = SY.receive(prog, n, paths, ps, start_s=SY.D0 / SY.FS, rate_ppm=SY.PPM, cfo=SY.CFO, cfo_rate=SY.CFO_RATE,
                   seed=seed * 7 + 1, drops=drops)
    r = SY.receive(prog, n, [(0.0, 1.0, 0.0)], ps, seed=seed * 7 + 2)
    fades = []
    if kind == "fades":                                  # surveillance and reference fades (-20 dB, 100-250 ms)
        rng = np.random.default_rng(seed)
        for q in range(12):
            t0 = rng.uniform(1.5, seconds - 1.0)
            d = rng.uniform(0.10, 0.25)
            ch = s if q % 2 == 0 else r
            a, b = int(t0 * SY.FS), int((t0 + d) * SY.FS)
            ch[a:b] *= 0.1
            noise = (10 ** (-30 / 20) / np.sqrt(2)) * (rng.standard_normal(b - a) + 1j * rng.standard_normal(b - a))
            ch[a:b] += noise.astype(np.complex64)
            fades.append((round(t0, 3), round(d, 3), "surv" if q % 2 == 0 else "ref"))
    return s, r, ps, drops, fades


def truth_multi(n_idx, drops):
    n = np.asarray(n_idx, np.float64)
    ng = n.copy()
    for idx, cnt in drops:
        ng = ng + cnt * (n >= idx)
    ts = SY.D0 / SY.FS + ng / (SY.FS * (1 + SY.PPM * 1e-6))
    return ts * SY.FS - n, 2 * np.pi * SY.CFO * ts + np.pi * SY.CFO_RATE * ts ** 2


def synth_job(args):
    kind, hyp, wide_sigma, z, corrupt = args
    SR.set_wide_sigma(wide_sigma)
    s, r, ps, drops, fades = synth_scene(kind)
    ds, dr = A.discriminator(s, SY.FS), A.discriminator(r, SY.FS)
    rows, ev, _ = C.replay(s, r, ds, dr, A.highpass(ds, SY.FS), A.highpass(dr, SY.FS), SY.FS, 0.05, (64, len(s)),
                           (64, len(r)), retry_acquisition=True)
    injected = []
    if corrupt:                                          # corrupted measurements: plausible-looking but wrong rows
        rng = np.random.default_rng(3)
        cand = [i for i, x in enumerate(rows) if P.block_ok(x)]
        for i in rng.choice(cand, 12, replace=False):
            kind_c = ["delay", "phase"][len(injected) % 2]
            if kind_c == "delay":
                rows[i]["D_meas"] += 0.3
            else:
                rows[i]["Phi_meas"] += 0.5
            injected.append((int(rows[i]["k"]), kind_c))
    sr = PS.series(rows, ev)
    src_s, src_r = P.ArraySource(s), P.ArraySource(r)
    cls, _, _ = SR.classify_blocks(rows, ev, sr, hyp, None)
    Ds, sDs, Ps_, sPs = SR.rts_smooth(sr, hyp, adaptive=True)
    wide = {}
    for i in range(len(rows)):
        if cls[i] in ("LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED") and np.isfinite(Ds[i]):
            wide[i] = SR.wide_measure(src_s, src_r, int(rows[i]["p"]), float(Ds[i]), float(rows[i]["cfo_hat"]), 0.0)
    st, sig, _ = SR.policy_v1(sr, rows, ev, hyp, None, wide=wide, cls=cls)
    # truth per block (block centre); phase offset per epoch removed using MEASURED blocks
    tc = np.array([float(x["p"]) + SY.FS * 0.025 for x in rows])
    Dt, Pt = truth_multi(tc, drops)
    errD = np.full(len(rows), np.nan)
    errP = np.full(len(rows), np.nan)
    for ep in np.unique(sr["epoch"]):
        m = sr["epoch"] == ep
        mm = m & (st == "MEASURED")
        if not mm.any():
            continue
        offD = np.median(sr["D"][mm] - Dt[mm])         # constant estimator bias (static multipath) per epoch
        offP = np.angle(np.mean(np.exp(1j * (sr["Phi"][mm] - Pt[mm]))))
        for i in np.flatnonzero(m):
            if st[i] in ("BRIDGED", "WIDE"):
                est_D = Ds[i] if st[i] == "BRIDGED" else [x for x in wide[i] if x.get("status") == "confident"][0]["D"]
                errD[i] = est_D - Dt[i] - offD
                errP[i] = float(PS.wrap(Ps_[i] - Pt[i] - offP))
            elif st[i] == "MEASURED":
                errD[i] = sr["D"][i] - Dt[i] - offD
                errP[i] = float(PS.wrap(sr["Phi"][i] - Pt[i] - offP))
    res = {"kind": kind, "corrupt": bool(corrupt), "blocks": len(rows), "pauses": len(ps), "drops": drops, "fades": fades,
           "status_counts": {k: int(v) for k, v in zip(*np.unique(sr["status"], return_counts=True))},
           "steps": [{k: e.get(k) for k in ("t_first", "size", "via", "classification")} for e in ev if e["type"] == "step"],
           "classes": {c: int(np.sum(cls == c)) for c in SR.CLASSES},
           "states": {x: int(np.sum(st == x)) for x in ("MEASURED", "BRIDGED", "WIDE", "UNLOCKED")}, "injected": injected}
    for tag in ("BRIDGED", "WIDE", "MEASURED"):
        m = (st == tag) & np.isfinite(errD)
        if m.any():
            sd = sig[m, 0] if tag != "MEASURED" else np.full(m.sum(), np.sqrt(hyp["r_D"]))
            sp = sig[m, 1] if tag != "MEASURED" else np.full(m.sum(), np.sqrt(hyp["r_P"]))
            res[f"err_{tag}"] = {"n": int(m.sum()), "rms_D": float(np.sqrt(np.mean(errD[m] ** 2))),
                                 "rms_P": float(np.sqrt(np.mean(errP[m] ** 2))), "max_absD": float(np.max(np.abs(errD[m]))),
                                 "beyond_3sigma_D": int(np.sum(np.abs(errD[m]) > 3 * np.sqrt(sd ** 2 + hyp["r_D"]))),
                                 "beyond_3sigma_P": int(np.sum(np.abs(errP[m]) > 3 * np.sqrt(sp ** 2 + hyp["r_P"])))}
    # research CPIs and the unchanged 003B classification
    gate, _ = P.valid_starts(rows, 40, PS.NB, ev, SY.FS, guard=20)
    starts = SR.policy_v1_starts(sr, st, ev)
    rk = P.index_rows(rows)
    k_to_i = {int(k): i for i, k in enumerate(sr["k"])}
    drop_t = [d[0] / SY.FS for d in drops]
    cp = []
    for k0, nnon in starts:
        excl = [int(sr["k"][k_to_i[k]]) for k in range(k0 - 20, k0 + 60) if st[k_to_i[k]] != "MEASURED"]
        c = PS.build_masked(src_s, src_r, rk, k0, 40, SY.FS, PS.NB, excl)
        ex = D.explain(c, SY.FS)
        amb = D.self_ambiguity(c, SY.FS, dtau=48)
        feats, summ = D.classify(ex, z, amb, unassessable=[])
        tgt = [f for f in feats if abs(f["tau"] - SY.TARGET[0]) <= 1 and abs(f["f_hz"] - SY.TARGET[2]) <= 1.0]
        other = [f for f in feats if f["label"] == "DISTINCT_COMPONENT_CANDIDATE" and f not in tgt]
        t0, t1 = rk[k0 - 20]["t_s"] - 0.025, rk[k0 + 59]["t_s"] + 0.025
        cp.append({"k0": k0, "nonmeasured": nnon, "in_003b_gate": k0 in gate, "target_label": tgt[0]["label"] if tgt else None,
                   "other_distinct": len(other), "suppression_db": ex["model_info"]["suppression_db"],
                   "spans_drop": any(t0 <= x <= t1 for x in drop_t),
                   "spans_corrupted": any(k0 - 20 <= kk < k0 + 60 for kk, _ in injected)})
    res["cpi"] = {"gate_003b": len(gate), "v1": len(starts), "v1_extra": sum(1 for x in cp if not x["in_003b_gate"]),
                  "other_distinct_total": sum(x["other_distinct"] for x in cp),
                  "target_distinct": sum(1 for x in cp if x["target_label"] == "DISTINCT_COMPONENT_CANDIDATE"),
                  "spanning_drop": sum(1 for x in cp if x["spans_drop"]), "detail": cp}
    print("synth", kind, corrupt, res["states"], res["cpi"]["gate_003b"], res["cpi"]["v1"], flush=True)
    return res


# ===================================================================== main
def main(out):
    os.makedirs(out, exist_ok=True)
    bench_dir = os.path.join(os.path.dirname(out), "bench")
    hyp, pol0, z = hyper(), policy0(), z_map()
    labels = list(SD.RUNS)
    res = {"label": LABEL, "version": SR.VERSION, "hyper": hyp, "policy_v1": SR.POLICY_V1, "predsync0": pol0}
    with Pool(4) as pool:
        per = {r["label"]: r for r in pool.imap_unordered(per_run_job, [(l, bench_dir, hyp, pol0) for l in labels])}
    # wide-window sigma: pooled empirical RMS per window size from V3 calibration (all recordings)
    ws = {}
    for w in ("3", "5", "7"):
        v = [(per[l]["V3_calib"][w]["rms"], per[l]["V3_calib"][w]["n"]) for l in per if per[l]["V3_calib"][w]["rms"] is not None]
        ws[int(w)] = float(np.sqrt(sum(r * r * n for r, n in v) / sum(n for _, n in v))) if v else 0.05
    # the calibration compares the window delay with the 50 ms measurements of the SAME samples (in-sample), so it
    # understates the error: floor at the single-block measurement noise sqrt(r_D) of the frozen model
    ws = {w: max(s, float(np.sqrt(hyp['r_D']))) for w, s in ws.items()}
    res['wide_sigma_raw_in_sample'] = {w: v for w, v in ws.items()}
    res["wide_sigma"] = ws
    with Pool(4) as pool:
        cov = {r["label"]: r for r in pool.map(coverage_job, [(l, hyp, pol0, per[l]["_hw"], per[l]["_wide"], ws) for l in labels])}
    # false-positive check: 600 s TEST half, syncrel/1 extra CPIs vs 003B gate CPIs of the same half
    rid = SD.RUNS["h600"][0]
    B3.verify_all([rid])
    c6 = cov["h600"]
    rk = P.index_rows(B3._run(rid)["rows"])
    st6 = np.array(c6["_states"], dtype=object)
    kidx = {int(r["k"]): i for i, r in enumerate(B3._run(rid)["rows"])}
    jobs = []
    gate_test = [k for k in c6["gate_starts"] if rk[k]["t_s"] >= 300.0]
    extra = [(k, n) for k, n in c6["v1_starts"] if k not in set(c6["gate_starts"]) and rk[k]["t_s"] >= 300.0]
    for k in gate_test:
        jobs.append((rid, k, [], "gate"))
    for k, n in extra:
        excl = [k2 for k2 in range(k - 20, k + 60) if st6[kidx[k2]] != "MEASURED"]
        jobs.append((rid, k, excl, "v1_extra"))
    with B3._pool() as ex:
        fp = list(ex.map(fp_job, jobs))
    with Pool(3) as pool:
        syn = pool.map(synth_job, [(k, hyp, ws, z, False) for k in ("control", "long_pauses", "fades", "drops")] +
                       [("long_pauses", hyp, ws, z, True)])
    for l in per:
        per[l].pop("_wide", None)
        per[l].pop("_hw", None)
    for l in cov:
        cov[l].pop("_states", None)
        cov[l].pop("_sig", None)
    res.update(per_run=per, coverage=cov, false_positive_600s_test=fp, synthetic=syn, z_map=z)
    json.dump(_j(res), open(os.path.join(out, "validate.json"), "w"), indent=1)
    return res
