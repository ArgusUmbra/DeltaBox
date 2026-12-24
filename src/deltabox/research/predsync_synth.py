"""RESEARCH ONLY / SIMULATION ONLY (Task 003C-C): end-to-end test of the draft predicted-sync policy on synthetic scenes
with programme pauses (FM audio frozen, 19 kHz pilot kept: the 'unresolved' signature of the T2/T3 blocks), a known
target, a stationary control and a sample drop hidden inside a pause.

python -m deltabox.research.predsync_synth <out_dir>
Ground truth is exact: delay D(n) and carrier phase Phi(n) of the surveillance channel relative to the reference are
known in closed form, so sync errors are measured against TRUTH, not against another estimate."""
import json
import os
import sys

import numpy as np

from ..dsp import align as A
from ..dsp import causal as C
from ..dsp import cpi as P
from ..dsp import discriminate as D
from ..dsp import fmsim as S
from . import predsync as PS
from .predsync_eval import _j

FS = 512_000
SECONDS = 24.0
D0 = 100.0
PPM = 0.10
CFO, CFO_RATE = 3.5, 0.02
TARGET = (14.0, 10 ** (-38 / 20), 6.0)              # tau samples, amplitude re direct path, Doppler Hz
MULTI = ((1.0, 0.10), (2.6, 0.05), (7.0, 0.03))


def pauses(seed, seconds, rate_hz=0.6, lo=0.03, hi=0.07, t0=1.0):
    rng = np.random.default_rng(seed)
    out, t = [], t0
    while True:
        t += rng.exponential(1 / rate_hz)
        if t + hi > seconds - 0.5:
            return out
        d = rng.uniform(lo, hi)
        out.append((t, t + d))
        t += d


def warp(t, ps):
    """Programme time: real time minus the paused time so far (audio frozen inside a pause)."""
    w = np.array(t, np.float64)
    for a, b in ps:
        w -= np.clip(t - a, 0.0, b - a)
    return w


def receive(prog, n, paths, ps, start_s=0.0, rate_ppm=0.0, cfo=0.0, cfo_rate=0.0, noise_db=-30.0, seed=0, drops=(),
            chunk=1 << 16):
    au = {k: v[:-1] for k, v in prog.items()}                   # audio + stereo tones (paused)
    pi = {k: v[-1:] for k, v in prog.items()}                   # 19 kHz pilot (never paused)
    m = n + sum(c for _, c in drops)
    x = np.empty(m, np.complex128)
    for a in range(0, m, chunk):
        k = np.arange(a, min(m, a + chunk))
        t = start_s + k / (FS * (1 + rate_ppm * 1e-6))
        v = np.zeros(len(k), np.complex128)
        for tau, g, fd in paths:
            te = t - tau
            v += g * np.exp(1j * (S.fm_phase(au, warp(te, ps)) + S.fm_phase(pi, te) + 2 * np.pi * fd * t))
        x[a:a + len(k)] = v * np.exp(1j * (2 * np.pi * cfo * t + np.pi * cfo_rate * t ** 2))
    for idx, cnt in drops:
        x = np.concatenate([x[:idx], x[idx + cnt:]])
    x = x[:n]
    rng = np.random.default_rng(seed)
    sig = 10 ** (noise_db / 20) / np.sqrt(2)
    return (x + sig * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)


def truth(n_idx, drop=None):
    """Exact D(n) (s[n] ~ r[n + D]) and carrier phase of s conj(r) at surveillance index n (drop: (index, count)
    removed from the surveillance stream)."""
    n = np.asarray(n_idx, np.float64)
    ng = n + (drop[1] if drop is not None and drop[0] is not None else 0) * (n >= (drop[0] if drop else np.inf))
    ts = D0 / FS + ng / (FS * (1 + PPM * 1e-6))
    return ts * FS - n, 2 * np.pi * CFO * ts + np.pi * CFO_RATE * ts ** 2


def scene(variant, seed=11):
    n = int(SECONDS * FS)
    prog = S.program(seed, n_tones=32)
    ps = pauses(seed, SECONDS + 0.1)
    paths = [(0.0, 1.0, 0.0)] + [(tau / FS, g, 0.0) for tau, g in MULTI]
    if variant in ("target", "target_drop"):
        paths.append((TARGET[0] / FS, TARGET[1], TARGET[2]))
    drop = None
    if variant == "target_drop":                       # 94 raw = 47 channel samples lost inside a pause
        a, b = ps[len(ps) // 2]
        drop = (int((a + b) / 2 * FS), 47)
    s = receive(prog, n, paths, ps, start_s=D0 / FS, rate_ppm=PPM, cfo=CFO, cfo_rate=CFO_RATE, seed=seed * 7 + 1,
                drops=[drop] if drop else ())
    r = receive(prog, n, [(0.0, 1.0, 0.0)], ps, seed=seed * 7 + 2)
    return s, r, ps, drop


def cpi_eval(c, rows_k, k0, drop, z):
    info = c["sync"]
    blocks = [k for k in range(k0, k0 + 40)]
    tt = np.array([rows_k[k]["t_s"] for k in blocks])
    Dm = np.polyval(info["delay_poly"], tt - info["t_ref"])
    Pm = np.polyval(info["phase_poly"], tt - info["t_ref"])
    Dt, Pt = truth(tt * FS, drop)
    dp = PS.wrap(Pm - Pt)
    dp = PS.wrap(dp - np.angle(np.mean(np.exp(1j * dp))))           # common constant phase is unobservable
    ex = D.explain(c, FS)
    amb = D.self_ambiguity(c, FS, dtau=48)
    feats, summ = D.classify(ex, z, amb, unassessable=[])
    taus, freqs = list(ex["taus"]), ex["freqs"]
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    i = taus.index(int(round(TARGET[0])))
    j = int(np.argmin(np.abs(freqs - TARGET[2])))
    tgt = [f for f in feats if abs(f["tau"] - TARGET[0]) <= 1 and abs(f["f_hz"] - TARGET[2]) <= 1.0]
    other = [f for f in feats if f["label"] == "DISTINCT_COMPONENT_CANDIDATE" and f not in tgt]
    return {"delay_err_max": float(np.max(np.abs(Dm - Dt))), "phase_err_max": float(np.max(np.abs(dp))),
            "phase_err_rms": float(np.sqrt(np.mean(dp ** 2))), "suppression_db": ex["model_info"]["suppression_db"],
            "target_Z_db": float(10 * np.log10(Z[i, j])), "target_label": tgt[0]["label"] if tgt else None,
            "other_distinct": len(other), "distinct_total": summ["DISTINCT_COMPONENT_CANDIDATE"]}


def run(out, hyp, pol, z):
    res = {"label": "SIMULATION ONLY - synthetic scenes; truth known in closed form; not a physical observation",
           "params": {"seconds": SECONDS, "D0": D0, "ppm": PPM, "cfo_hz": CFO, "cfo_rate_hz_s": CFO_RATE,
                      "target": TARGET, "multipath": MULTI, "pause_rate_hz": 0.6, "pause_s": [0.03, 0.07]},
           "variants": {}}
    for variant in ("control", "target", "target_drop"):
        s, r, ps, drop = scene(variant)
        ds, dr = A.discriminator(s, FS), A.discriminator(r, FS)
        rows, ev, _ = C.replay(s, r, ds, dr, A.highpass(ds, FS), A.highpass(dr, FS), FS, 0.05, (64, len(s)),
                               (64, len(r)), retry_acquisition=True)
        sr = PS.series(rows, ev)
        st, sig = PS.policy_states(sr, hyp, pol)
        gate, rej = P.valid_starts(rows, 40, PS.NB, ev, FS, guard=20)
        pst = PS.policy_starts(sr, st, ev, max_pred_frac=pol["max_predicted_fraction"])
        rk = P.index_rows(rows)
        src_s, src_r = P.ArraySource(s), P.ArraySource(r)
        evals = []
        for k0, npred in pst:
            pred = [int(sr["k"][i]) for i in range(len(st)) if st[i] == "PREDICTED" and k0 - 20 <= sr["k"][i] < k0 + 60]
            c = PS.build_masked(src_s, src_r, rk, k0, 40, FS, PS.NB, pred)
            e = cpi_eval(c, rk, k0, drop, z)
            e.update(k0=k0, predicted_blocks=npred, in_003b_gate=k0 in gate)
            evals.append(e)
            print(variant, k0, npred, {k: (round(v, 4) if isinstance(v, float) else v) for k, v in e.items()}, flush=True)
        t_drop = drop[0] / FS if drop else None
        nat = PS.natural_gaps(sr, hyp)
        gaps = [{"t": x["t"], "len": x["len"], "status": x["status"], "eligible": x["eligible"],
                 "post_z_D": x["post_eD"] / x["post_sD"] if x["eligible"] else None,
                 "post_z_P": x["post_eP"] / x["post_sP"] if x["eligible"] else None,
                 "state": sorted(set(st[i] for i in range(len(st)) if x["t"] - 1e-6 <= sr["t"][i] < x["t"] + 0.05 * x["len"] - 1e-6))}
                for x in nat]
        res["variants"][variant] = {
            "pauses": len(ps), "blocks": len(rows), "measured": int(np.sum(st == "MEASURED")),
            "predicted": int(np.sum(st == "PREDICTED")), "unlocked": int(np.sum(st == "UNLOCKED")),
            "status_counts": {k: int(v) for k, v in zip(*np.unique(sr["status"], return_counts=True))},
            "steps": [{k: e.get(k) for k in ("t_first", "t_detect", "size", "via", "classification")} for e in ev
                      if e["type"] == "step"],
            "drop_t_s": t_drop, "gate_cpis_003b": len(gate), "policy_cpis": len(pst), "gaps": gaps,
            "policy_cpis_spanning_drop": sum(1 for k0, _ in pst if t_drop is not None and
                                             rk[k0 - 20]["t_s"] - 0.025 <= t_drop <= rk[k0 + 59]["t_s"] + 0.025),
            "cpis": evals}
    json.dump(res, open(os.path.join(out, "predsync_synth.json"), "w"), indent=1, default=_j)
    return res


if __name__ == "__main__":
    out = sys.argv[1]
    pol = json.load(open(os.path.join(out, "predsync_policy.json")))["policy"]
    hyp = json.load(open(os.path.join(out, "predsync_rows.json")))["hyper"]
    with open(os.path.join(os.path.dirname(os.path.dirname(out)), "phase4_task003b", "calibrate", "calibration.json")) as f:
        z = json.load(f)["2.0"]["z_map"]
    run(out, hyp, pol, z)
