"""RESEARCH ONLY (Task 003C-C): CPI-level effect of excluding blocks from the 003B smooth sync model.

python -m deltabox.research.predsync_cpi hidden <out_dir>     accepted historical CPIs (600 s run TEST half, 171010):
        blocks hidden with T3-like and maximal (10 %) patterns are left out of the smooth fit; the unchanged 003B
        explain() / classify() on the full-model CPI and the masked-model CPI are compared.
python -m deltabox.research.predsync_cpi policy <out_dir>     draft-policy CPIs of T2 / T3: reference-quality and
        broadcast-model suppression ONLY (no delay-Doppler labels and no spectral / B26 statistics are computed:
        these intervals are not evidence).
Raw IQ is only read (manifest SHA-256 verified by radar_input.open_run).  Outputs go to the given research directory."""
import json
import os
import sys

import numpy as np

from ..analysis import broadcast_003b as B3
from ..dsp import cpi as P
from ..dsp import discriminate as D
from . import predsync as PS
from .predsync_eval import RUNS, _j, verified_load

T = 2.0
NBLK = 40


def hide_pattern(rng, kind, n=NBLK + 2 * B3.GUARD, rate_per_block=1.25 * 0.05, max_frac=0.10):
    """Blocks (offsets within the span) to hide: 'T3' = 1-2 block episodes at the T3 episode rate (75 / min,
    60 % single); 'max' = episodes until the draft policy's 10 % limit.  Never the first / last block."""
    out = set()
    cap = int(max_frac * n)
    i = 1
    while i < n - 2 and len(out) < cap:
        if kind == "max" or rng.random() < rate_per_block:
            L = 1 if rng.random() < 0.6 else 2
            if len(out) + L > cap:
                break
            out.update(range(i, i + L))
            i += L + (int(rng.integers(3, 12)) if kind == "max" else 1)
        else:
            i += 1
    return sorted(out)


def _model_diff(ca, cb):
    """Max |difference| of the delay (samples) and phase (rad, common constant removed) models over the CPI."""
    ia, ib = ca["sync"], cb["sync"]
    t = np.linspace(ca["n0"] / B3.FS, (ca["n0"] + ca["N"]) / B3.FS, 400)
    da = np.polyval(ia["delay_poly"], t - ia["t_ref"])
    db = np.polyval(ib["delay_poly"], t - ib["t_ref"])
    pa = np.polyval(ia["phase_poly"], t - ia["t_ref"])
    pb = np.polyval(ib["phase_poly"], t - ib["t_ref"])
    dp = PS.wrap(pa - pb)
    return float(np.max(np.abs(da - db))), float(np.max(np.abs(dp))), float(np.max(np.abs(dp - np.mean(dp))))


def _summ(ex, z, c):
    amb = D.self_ambiguity(c, B3.FS, dtau=48)                  # as broadcast_003b.real_job
    feats, summ = D.classify(ex, z, amb, unassessable=[])
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    return {"suppression_db": ex["model_info"]["suppression_db"], "max_pos": D.max_stat(ex, "positive"),
            "max_neg": D.max_stat(ex, "negative"), "distinct": summ["DISTINCT_COMPONENT_CANDIDATE"],
            "distinct_cells": sorted((int(f["tau"]), round(float(f["f_hz"]), 1)) for f in feats
                                     if f["label"] == "DISTINCT_COMPONENT_CANDIDATE")}, Z


def job_hidden(args):
    rid, k0, seed = args
    run = B3._run(rid)
    rk = P.index_rows(run["rows"])
    z = B3.load("calibrate", "calibration.json")[str(T)]["z_map"]
    full = B3.build(rid, k0, T)                    # the unchanged 003B CPI (smooth, guard 20)
    ex_f = D.explain(full, B3.FS, B3.CFG)
    s_f, Zf = _summ(ex_f, z, full)
    mask = D.search_mask(ex_f, "positive")
    out = {"run_id": rid, "k0": k0, "t0_s": full["t0_s"], "full": s_f, "variants": []}
    rng = np.random.default_rng(seed)
    for kind in ("T3", "max"):
        hid = [k0 - B3.GUARD + o for o in hide_pattern(rng, kind)]
        c = PS.build_masked(run["src"]["surv"], run["src"]["ref"], rk, k0, NBLK, B3.FS, B3.NB, hid, tail=B3.TAIL)
        ex = D.explain(c, B3.FS, B3.CFG)
        s, Z = _summ(ex, z, c)
        dD, dP, dPc = _model_diff(full, c)
        dz = 10 * np.log10(Z[mask] / Zf[mask])
        out["variants"].append(dict(s, kind=kind, hidden=len(hid), hidden_in_cpi=sum(k0 <= k < k0 + NBLK for k in hid),
                                    model_dD_max=dD, model_dPhi_max=dP, model_dPhi_max_const_removed=dPc,
                                    dsuppression_db=s["suppression_db"] - s_f["suppression_db"],
                                    dZ_db_abs_max=float(np.max(np.abs(dz))), dZ_db_abs_p99=float(np.percentile(np.abs(dz), 99)),
                                    same_distinct=s["distinct_cells"] == s_f["distinct_cells"]))
    print("cpi", rid[:15], k0, [(v["kind"], round(v["dsuppression_db"], 3), round(v["dZ_db_abs_max"], 3)) for v in out["variants"]],
          flush=True)
    return out


def run_hidden(out):
    jobs = []
    for rid, sel in ((RUNS["hist600"], 10), (RUNS["hist171010"], 4)):
        B3.verify_all([rid])
        st, _ = B3.starts_for(rid, T)
        if rid == RUNS["hist600"]:
            rk = P.index_rows(B3._run(rid)["rows"])
            st = [k for k in st if rk[k]["t_s"] >= 300.0]                  # TEST half only (003B calibration used < 300 s)
        pick = [st[i] for i in np.linspace(0, len(st) - 1, min(sel, len(st))).astype(int)]
        jobs += [(rid, k, 1000 + i) for i, k in enumerate(pick)]
    with B3._pool() as ex:
        res = list(ex.map(job_hidden, jobs))
    json.dump({"label": "RESEARCH - accepted 003B CPIs re-modelled with hidden blocks; not evidence", "cpis": res},
              open(os.path.join(out, "predsync_cpi_hidden.json"), "w"), indent=1, default=_j)


def job_policy(args):
    rid, k0, pred = args
    run = B3._run(rid)
    rk = P.index_rows(run["rows"])
    c = PS.build_masked(run["src"]["surv"], run["src"]["ref"], rk, k0, NBLK, B3.FS, B3.NB, pred, tail=B3.TAIL)
    ex = D.explain(c, B3.FS, B3.CFG)
    q = B3.ref_quality(c)
    q["coherence"] = float(np.median([rk[k]["pred_abs"] for k in range(k0, k0 + NBLK)]))
    why = D.assess_quality(ex, q, B3.CFG)
    return {"run_id": rid, "k0": k0, "t0_s": c["n0"] / B3.FS, "predicted_blocks": len(pred),
            "suppression_db": ex["model_info"]["suppression_db"], "reference_quality": q,
            "would_be_unassessable_reasons": why, "sync": {k: c["sync"][k] for k in ("delay_resid_rms", "phase_resid_rms")}}


def run_policy(out):
    pol = json.load(open(os.path.join(out, "predsync_policy.json")))
    hyp = json.load(open(os.path.join(out, "predsync_rows.json")))["hyper"]
    jobs = []
    for name in ("T2", "T3"):
        rid = RUNS[name]
        B3.verify_all([rid])
        rows, ev, sr = verified_load(rid)
        st, _ = PS.policy_states(sr, hyp, pol["policy"])
        for k0, n in pol["runs"][name]["policy_cpi_starts"]:
            pred = [int(sr["k"][i]) for i in range(len(st)) if st[i] == "PREDICTED"
                    and k0 - B3.GUARD <= sr["k"][i] < k0 + NBLK + B3.GUARD]
            jobs.append((rid, k0, pred))
    with B3._pool() as ex:
        res = list(ex.map(job_policy, jobs))
    json.dump({"label": "RESEARCH - draft-policy intervals of T2/T3: quality metrics only; NOT 003B CPIs, NOT evidence; "
                        "no delay-Doppler or B26 statistics computed", "cpis": res},
              open(os.path.join(out, "predsync_cpi_policy.json"), "w"), indent=1, default=_j)


if __name__ == "__main__":
    {"hidden": run_hidden, "policy": run_policy}[sys.argv[1]](sys.argv[2])
