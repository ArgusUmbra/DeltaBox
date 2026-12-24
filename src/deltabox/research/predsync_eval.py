"""RESEARCH ONLY (Task 003C-C): offline validation of the predictive-synchronisation clock model (research/predsync).

python -m deltabox.research.predsync_eval rows   [out_dir]   hyper-parameters, hide-and-predict, natural gaps,
                                                              injected discontinuities / model faults, draft-policy counts
Reads only live_sync.json / live_sync_rows.jsonl of verified recordings (manifest SHA-256 checked first).  Writes a NEW
directory results/processed/phase4_task003c/predsync_research_<stamp>/.  Every output is labelled RESEARCH."""
import datetime as dt
import json
import os
import sys

import numpy as np

from ..capture import dualfile as DF
from ..dsp import cpi as P
from ..provenance.runs import PROCESSED, RAW
from . import predsync as PS

LONG = "20261018_000010_dual_capture_600s_1024000"
RUNS = {"hist600": LONG, "hist171010": "20261018_000007_dual_capture_60s_1024000",
        "hist214926": "20261018_000009_dual_capture_60s_1024000", "hist170700": "20261018_000006_dual_capture_15s_1024000",
        "hist214711": "20261018_000008_dual_capture_15s_1024000",
        "T2": "20261021_000002_dual_capture_60s_1024000", "T3": "20261022_000001_dual_capture_60s_1024000"}
SPLIT = 300.0
GAPS = (1, 2, 3, 4, 6, 10)
LABEL = "RESEARCH - offline validation of a draft clock model; not accepted evidence; no CPI here is a 003B CPI"


def _j(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o))


def verified_load(rid):
    d = os.path.join(RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json")))
    for fn in ("live_sync.json", "live_sync_rows.jsonl"):
        if DF.sha256_file(os.path.join(d, fn)) != man["files"][fn]["sha256"]:
            raise ValueError(f"{rid}/{fn}: SHA-256 differs from the manifest")
    rows, ev = PS.load(d)
    return rows, ev, PS.series(rows, ev)


def _q(x, p):
    return float(np.percentile(np.abs(x), p)) if len(x) else None


def stats(R, rD, rP):
    """Accuracy summary of one gap length.  Errors are against the withheld MEASUREMENT (which has its own noise);
    *_true_rms subtracts the measurement-noise variance (r) to estimate the error against the true value."""
    out = {"positions": int(len(R["t"])), "hidden_blocks": int(len(R["eD_kf"]))}
    if not len(R["eD_kf"]):
        return out
    for est in ("kf", "trk", "int"):
        eD, eP = R[f"eD_{est}"], R[f"eP_{est}"]
        if not len(eD):
            continue
        out[est] = {"D_rms": float(np.sqrt(np.mean(eD ** 2))), "D_p95": _q(eD, 95), "D_max": _q(eD, 100),
                    "D_true_rms": float(np.sqrt(max(0.0, np.mean(eD ** 2) - rD))),
                    "P_rms": float(np.sqrt(np.mean(eP ** 2))), "P_p95": _q(eP, 95), "P_max": _q(eP, 100),
                    "P_true_rms": float(np.sqrt(max(0.0, np.mean(eP ** 2) - rP))), "n": int(len(eD))}
    zD, zP = R["eD_kf"] / R["sD_kf"], R["eP_kf"] / R["sP_kf"]
    out["kf"]["calibration"] = {"D_cover_2s": float(np.mean(np.abs(zD) <= 2)), "D_cover_3s": float(np.mean(np.abs(zD) <= 3)),
                                "P_cover_2s": float(np.mean(np.abs(zP) <= 2)), "P_cover_3s": float(np.mean(np.abs(zP) <= 3)),
                                "D_nees": float(np.mean(zD ** 2)), "P_nees": float(np.mean(zP ** 2)),
                                "sD_median": float(np.median(R["sD_kf"])), "sP_median": float(np.median(R["sP_kf"])),
                                "sD_state_median": float(np.median(np.sqrt(np.maximum(R["sD_kf"] ** 2 - rD, 0)))),
                                "sP_state_median": float(np.median(np.sqrt(np.maximum(R["sP_kf"] ** 2 - rP, 0))))}
    zd, zp = R["post_nD"] / np.sqrt(R["post_SD"]), R["post_nP"] / np.sqrt(R["post_SP"])
    out["post_gap"] = {"D_rms": float(np.sqrt(np.mean(R["post_nD"] ** 2))), "P_rms": float(np.sqrt(np.mean(R["post_nP"] ** 2))),
                       "z_D_max": float(np.max(np.abs(zd))), "z_P_max": float(np.max(np.abs(zp))),
                       "false_alarm_z5": float(np.mean((np.abs(zd) > 5) | (np.abs(zp) > 5))),
                       "false_alarm_z4": float(np.mean((np.abs(zd) > 4) | (np.abs(zp) > 4))),
                       "false_alarm_policy": float(np.mean(~confirm(R["post_nD"], R["post_SD"], R["post_nP"], R["post_SP"])))}
    return out


def confirm(nD, SD, nP, SP, pol=PS.POLICY):
    z = pol["confirm_z"]
    return (np.abs(nD) <= z * np.sqrt(SD)) & (np.abs(nD) < pol["confirm_abs_delay_samples"]) & (np.abs(nP) <= z * np.sqrt(SP))


def injection(sets, hyp, stride=3):
    """Discontinuities / model faults hidden in 1- and 2-block gaps: fraction caught by the post-gap confirmation."""
    cases = [("delay_step", s) for s in (0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 47.0, 94.0)] + \
            [("phase_jump", p) for p in (0.01, 0.02, 0.05, 0.1, 0.3, 1.0, 3.0)] + \
            [("cfo_fault", f) for f in (0.05, 0.1, 0.3, 1.0, 3.0)] + [("rate_fault_ppm", r) for r in (0.1, 0.3, 1.0, 3.0)]
    out = []
    for kind, v in cases:
        def inj(sr, i, g, kind=kind, v=v):
            t_on = sr["t"][i] - PS.BLOCK_S / 2                          # fault begins at the start of the gap
            tp = sr["t"][i + g] - t_on
            if kind == "delay_step":                                    # lost samples: physical phase signature too
                return v, 2 * np.pi * PS.MIX * v + 2 * np.pi * sr["cfo"][i] * v / PS.FS
            if kind == "phase_jump":
                return 0.0, v
            if kind == "cfo_fault":
                return 0.0, 2 * np.pi * v * tp
            return v * 1e-6 * PS.FS * tp, 0.0                           # rate fault: delay ramps
        for g in (1, 2):
            det = n = 0
            for sr, tmin, tmax in sets:
                R = PS.hide_and_predict(sr, hyp, gaps=(g,), t_min=tmin, t_max=tmax, stride=stride, inject=inj)[g]
                c = confirm(R["post_nD"], R["post_SD"], R["post_nP"], R["post_SP"])
                det += int((~c).sum())
                n += len(c)
            out.append({"kind": kind, "size": v, "gap_blocks": g, "trials": n, "detected": det,
                        "detected_fraction": det / n if n else None})
            print("inject", kind, v, g, det, n, flush=True)
    return out


def natural_summary(nat, e1):
    el = [x for x in nat if x["eligible"]]
    out = {"episodes": len(nat), "eligible": len(el), "straddling_declared_step": sum(x["straddle"] for x in nat),
           "by_length": {}}
    for L in sorted(set(x["len"] for x in el)):
        xs = [x for x in el if x["len"] == L]
        eD = np.array([x["post_eD"] for x in xs])
        eP = np.array([x["post_eP"] for x in xs])
        zD = eD / np.array([x["post_sD"] for x in xs])
        zP = eP / np.array([x["post_sP"] for x in xs])
        gp = np.array([p[0] for x in xs for p in x["gap_phase"]])
        gs = np.array([p[1] for x in xs for p in x["gap_phase"]])
        ref = (e1.get(L) or {}).get("post_gap") or {}
        out["by_length"][str(L)] = {
            "n": len(xs), "post_D_rms": float(np.sqrt(np.mean(eD ** 2))), "post_D_max": float(np.max(np.abs(eD))),
            "post_P_rms": float(np.sqrt(np.mean(eP ** 2))), "post_P_max": float(np.max(np.abs(eP))),
            "post_cover_3s_D": float(np.mean(np.abs(zD) <= 3)), "post_cover_3s_P": float(np.mean(np.abs(zP) <= 3)),
            "confirm_pass": float(np.mean(confirm(eD, np.array([x["post_sD"] for x in xs]) ** 2, eP,
                                                  np.array([x["post_sP"] for x in xs]) ** 2))),
            "artificial_post_D_rms": ref.get("D_rms"), "artificial_post_P_rms": ref.get("P_rms"),
            "in_gap_phase_rms": float(np.sqrt(np.mean(gp ** 2))) if len(gp) else None,
            "in_gap_phase_cover_3s": float(np.mean(np.abs(gp / gs) <= 3)) if len(gp) else None,
            "status": sorted(set(s for x in xs for s in x["status"]))}
    return out


def run_rows(out_root=None):
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out = out_root or os.path.join(PROCESSED, "phase4_task003c", f"predsync_research_{stamp}")
    os.makedirs(out, exist_ok=False)
    data = {name: verified_load(rid) for name, rid in RUNS.items()}
    sr_long = data["hist600"][2]
    hyp = PS.fit_hyper(sr_long, SPLIT)
    print("hyper", hyp, flush=True)
    res = {"label": LABEL, "version": PS.VERSION, "runs": RUNS, "split_s": SPLIT, "hyper": hyp,
           "meas_noise": {}, "accuracy": {}, "natural": {}, "policy": {}}
    for name, (rows, ev, sr) in data.items():
        res["meas_noise"][name] = PS.meas_noise(sr)
        segs = [("train", None, SPLIT), ("test", SPLIT, None)] if name == "hist600" else [("all", None, None)]
        for seg, a, b in segs:
            R = PS.hide_and_predict(sr, hyp, gaps=GAPS, t_min=a, t_max=b)
            res["accuracy"][f"{name}/{seg}"] = {str(g): stats(R[g], hyp["r_D"], hyp["r_P"]) for g in GAPS}
            print("accuracy", name, seg, flush=True)
        nat = PS.natural_gaps(sr, hyp)
        e1 = {g: res["accuracy"][f"{name}/{'test' if name == 'hist600' else 'all'}"][str(g)] for g in GAPS}
        res["natural"][name] = natural_summary(nat, e1)
        print("natural", name, flush=True)
    test_sets = [(data["hist600"][2], SPLIT, None)] + [(data[n][2], None, None) for n in data if n != "hist600"]
    res["injection"] = injection(test_sets, hyp)
    json.dump(res, open(os.path.join(out, "predsync_rows.json"), "w"), indent=1, default=_j)
    print(out)
    return out, res


def run_policy(out, hyp, lim_d, lim_p):
    """Draft-policy block states and CPI counts (RESEARCH ONLY) next to the unchanged 003B gate count."""
    pol = dict(PS.POLICY, max_sigma_delay_samples=lim_d, max_sigma_phase_rad=lim_p)
    res = {"label": LABEL, "policy": pol, "runs": {}}
    for name, rid in RUNS.items():
        rows, ev, sr = verified_load(rid)
        st, sig = PS.policy_states(sr, hyp, pol)
        gate, rej = P.valid_starts(rows, 40, PS.NB, ev, PS.FS, guard=20)
        ps = PS.policy_starts(sr, st, ev, max_pred_frac=pol["max_predicted_fraction"])
        nat_short = 0
        res["runs"][name] = {"run_id": rid, "blocks": len(st), "measured": int(np.sum(st == "MEASURED")),
                             "predicted": int(np.sum(st == "PREDICTED")), "unlocked": int(np.sum(st == "UNLOCKED")),
                             "gate_cpis_003b": len(gate), "policy_cpis_research": len(ps),
                             "policy_cpis_with_predicted": sum(1 for _, n in ps if n),
                             "policy_cpi_starts": ps, "sigma_predicted_max": [float(np.nanmax(sig[:, 0])) if np.isfinite(sig[:, 0]).any() else None,
                                                                              float(np.nanmax(sig[:, 1])) if np.isfinite(sig[:, 1]).any() else None]}
        print("policy", name, res["runs"][name]["gate_cpis_003b"], res["runs"][name]["policy_cpis_research"], flush=True)
    json.dump(res, open(os.path.join(out, "predsync_policy.json"), "w"), indent=1, default=_j)
    return res


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "rows":
        run_rows(sys.argv[2] if len(sys.argv) > 2 else None)
    elif cmd == "policy":
        out = sys.argv[2]
        r = json.load(open(os.path.join(out, "predsync_rows.json")))
        run_policy(out, r["hyper"], float(sys.argv[3]), float(sys.argv[4]))
