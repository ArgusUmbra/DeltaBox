"""RESEARCH ONLY (Phase 4 Task 003C-C): predictive synchronisation through short FM-modulation gaps.

Not part of capture, the live monitor or the 003B/003C acceptance pipeline (nothing there imports this module).  A
PREDICTED block is never a measured-valid block; the experimental CPI policy POLICY is INACTIVE (POLICY['active'] is
False and every count it produces is labelled RESEARCH - NOT EVIDENCE).

Three block states:
  MEASURED   the block passes the unchanged 003B per-block check (dsp/cpi.block_ok): a confident timing + phase measurement.
  PREDICTED  the measurement failed for lack of modulation (status unresolved / weak), the gap is short, the clock
             model's predicted uncertainty is within limits, and - retrospectively - the next MEASURED block agrees with
             the pre-gap prediction (innovation test).  Provisional until that confirmation.
  UNLOCKED   anything else: longer gaps, ambiguous / edge peaks, uncertainty above limits, a failed confirmation, a
             discontinuity event.

Clock model (two decoupled linear Gaussian state-space models on the 50 ms block series of the live monitor):
  delay   x_D = [D, D']        D' = dD/dt (relative sample-clock rate x fs, samples/s)
          x_D(t+dt) = F2 x_D + w,  F2 = [[1, dt], [0, 1]],  Q2 = q_D [[dt^3/3, dt^2/2], [dt^2/2, dt]]  (white rate noise)
  phase   x_P = [Phi, w, w']   w = 2 pi CFO (rad/s), w' its drift
          F3 = [[1, dt, dt^2/2], [0, 1, dt], [0, 0, 1]],  Q3 = q_P [[dt^5/20, dt^4/8, dt^3/6], [dt^4/8, dt^3/3, dt^2/2],
                                                                    [dt^3/6, dt^2/2, dt]]       (white CFO-drift noise)
  measurement  z_D = D + v_D (var r_D),  z_P = Phi + v_P (var r_P); the phase innovation is wrapped to (-pi, pi].
  Through a gap only the time update runs: P <- F P F' + Q, so the predicted variance grows ~ q dt^3 (delay) and
  ~ q dt^5 (phase) plus the extrapolated rate / CFO uncertainty (~ sigma_rate^2 dt^2).
Hyper-parameters (q_D, r_D, q_P, r_P) are fitted ONCE by maximum innovation likelihood on the TRAINING half of the
600 s Phase 3 run (stream time < 300 s, the 003B split) and then frozen for every evaluation.
"""
import json
import os

import numpy as np

from ..dsp import causal as C
from ..dsp import cpi as P

FS = 512_000
BLOCK_S = 0.05
NB = 25_600
MIX = 200_000 / FS                       # digital mixer cycles per channel sample (station offset / channel rate)
VERSION = "predsync-research-0.1"
POLICY = {"id": "deltabox.research.predsync/0 (DRAFT, INACTIVE)", "active": False,
          "max_gap_blocks": 2, "min_history_blocks": 20, "predictable_status": ["unresolved", "weak"],
          "confirm_z": 5.0, "confirm_abs_delay_samples": 0.25,
          "max_sigma_delay_samples": None, "max_sigma_phase_rad": None,      # set from the validation (report section 6)
          "max_predicted_fraction": 0.10, "fit_uses": "MEASURED blocks only"}


def wrap(x):
    return np.angle(np.exp(1j * np.asarray(x)))


# ===================================================================== data
def load(run_dir):
    with open(os.path.join(run_dir, "live_sync.json")) as f:
        live = json.load(f)
    with open(os.path.join(run_dir, "live_sync_rows.jsonl")) as f:
        rows = sorted((json.loads(x) for x in f if x.strip()), key=lambda r: int(r["k"]))
    return rows, live["events"]


def series(rows, events):
    """Block arrays and epochs.  A new epoch starts after every declared step (the tracker's phase history restarts
    there) and at every break of the block grid; blocks that may straddle a step (block_first - 1 .. block_detect)
    are marked 'straddle' and are never used as truth or training."""
    k = np.array([int(r["k"]) for r in rows])
    t = np.array([float(r["t_s"]) for r in rows])
    D = np.array([float(r["D_meas"]) for r in rows])
    Phi = np.array([float(r["Phi_meas"]) for r in rows])
    cfo = np.array([float(r["cfo_hat"]) for r in rows])
    ok = np.array([P.block_ok(r) for r in rows])
    status = np.array([r["status"] for r in rows])
    straddle = np.zeros(len(rows), bool)
    epoch = np.zeros(len(rows), int)
    idx = {kk: i for i, kk in enumerate(k)}
    cuts = set()
    for e in events:
        if e.get("type") == "step":
            for kk in range(int(e["block_first"]) - 1, int(e["block_detect"]) + 1):
                if kk in idx:
                    straddle[idx[kk]] = True
            cuts.add(int(e["block_detect"]) + 1)
    ep = 0
    for i in range(len(rows)):
        if i and (k[i] != k[i - 1] + 1 or k[i] in cuts):
            ep += 1
        epoch[i] = ep
    return {"k": k, "t": t, "D": D, "Phi": Phi, "cfo": cfo, "ok": ok, "status": status, "straddle": straddle,
            "epoch": epoch, "use": ok & ~straddle}


def meas_noise(sr):
    """Model-independent measurement-noise estimate from second differences of consecutive MEASURED blocks
    (a smooth trend cancels; white noise of variance s^2 gives var(d2) = 6 s^2)."""
    out = {}
    for name, x in (("D", sr["D"]), ("Phi", sr["Phi"])):
        d2 = []
        u, ep = sr["use"], sr["epoch"]
        for i in range(1, len(x) - 1):
            if u[i - 1] and u[i] and u[i + 1] and ep[i - 1] == ep[i] == ep[i + 1]:
                d = x[i + 1] - 2 * x[i] + x[i - 1]
                d2.append(wrap(d) if name == "Phi" else d)
        d2 = np.asarray(d2)
        mad = 1.4826 * np.median(np.abs(d2 - np.median(d2))) if len(d2) else np.nan
        out[name] = {"sigma": float(np.sqrt(np.var(d2) / 6)) if len(d2) else None,
                     "sigma_robust": float(mad / np.sqrt(6)), "n": int(len(d2))}
    return out


# ===================================================================== Kalman clock model
class ClockKF:
    def __init__(self, q_D, r_D, q_P, r_P):
        self.q_D, self.r_D, self.q_P, self.r_P = q_D, r_D, q_P, r_P
        self.xd = self.Pd = self.xp = self.Pp = self.t = None

    def init(self, t, D, Phi, cfo):
        self.t = t
        self.xd, self.Pd = np.array([D, 0.0]), np.diag([self.r_D, 1e-2])
        self.xp, self.Pp = np.array([Phi, 2 * np.pi * cfo, 0.0]), np.diag([self.r_P, (2 * np.pi * 2.0) ** 2, 1.0])

    def _prop(self, dt):
        F2 = np.array([[1, dt], [0, 1]])
        Q2 = self.q_D * np.array([[dt ** 3 / 3, dt ** 2 / 2], [dt ** 2 / 2, dt]])
        F3 = np.array([[1, dt, dt ** 2 / 2], [0, 1, dt], [0, 0, 1]])
        Q3 = self.q_P * np.array([[dt ** 5 / 20, dt ** 4 / 8, dt ** 3 / 6], [dt ** 4 / 8, dt ** 3 / 3, dt ** 2 / 2],
                                  [dt ** 3 / 6, dt ** 2 / 2, dt]])
        return (F2 @ self.xd, F2 @ self.Pd @ F2.T + Q2, F3 @ self.xp, F3 @ self.Pp @ F3.T + Q3)

    def predict(self, t):
        """Non-mutating prediction at time t: (D, var_D state, Phi, var_Phi state, cfo_hz)."""
        xd, Pd, xp, Pp = self._prop(t - self.t)
        return float(xd[0]), float(Pd[0, 0]), float(xp[0]), float(Pp[0, 0]), float(xp[1] / (2 * np.pi))

    def innovation(self, t, D, Phi):
        xd, Pd, xp, Pp = self._prop(t - self.t)
        return (D - xd[0], Pd[0, 0] + self.r_D, float(wrap(Phi - xp[0])), Pp[0, 0] + self.r_P)

    def update(self, t, D, Phi):
        xd, Pd, xp, Pp = self._prop(t - self.t)
        nd, Sd = D - xd[0], Pd[0, 0] + self.r_D
        Kd = Pd[:, 0] / Sd
        self.xd, self.Pd = xd + Kd * nd, Pd - np.outer(Kd, Pd[0, :])
        npp, Sp = float(wrap(Phi - xp[0])), Pp[0, 0] + self.r_P
        Kp = Pp[:, 0] / Sp
        self.xp, self.Pp = xp + Kp * npp, Pp - np.outer(Kp, Pp[0, :])
        self.t = t
        return nd, Sd, npp, Sp

    def coast(self, t):
        """Time update only (no measurement): the state moves to t, uncertainty grows."""
        self.xd, self.Pd, self.xp, self.Pp = self._prop(t - self.t)
        self.t = t


def loglik(sr, q_D, r_D, q_P, r_P, t_max=None, burn=10):
    """Innovation log-likelihood of the delay and phase filters over MEASURED blocks (per epoch; first `burn`
    measured blocks of each epoch excluded)."""
    ld = lp = 0.0
    n = 0
    kf = None
    ep_prev, seen = None, 0
    for i in range(len(sr["t"])):
        if t_max is not None and sr["t"][i] >= t_max:
            break
        if sr["epoch"][i] != ep_prev:
            kf, seen, ep_prev = None, 0, sr["epoch"][i]
        if not sr["use"][i]:
            continue
        if kf is None:
            kf = ClockKF(q_D, r_D, q_P, r_P)
            kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            seen = 1
            continue
        nd, Sd, npp, Sp = kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
        seen += 1
        if seen > burn:
            ld += -0.5 * (np.log(2 * np.pi * Sd) + nd * nd / Sd)
            lp += -0.5 * (np.log(2 * np.pi * Sp) + npp * npp / Sp)
            n += 1
    return ld, lp, n


def fit_hyper(sr, t_max):
    """Grid maximum-likelihood fit (delay and phase separately: their filters are decoupled)."""
    gq_D, gr_D = np.logspace(-8, 0, 17), np.logspace(-7, -2, 11)
    gq_P, gr_P = np.logspace(-6, 4, 21), np.logspace(-6, -1, 11)
    best_d = max(((loglik(sr, q, r, 1.0, 1e-4, t_max)[0], q, r) for q in gq_D for r in gr_D))
    best_p = max(((loglik(sr, best_d[1], best_d[2], q, r, t_max)[1], q, r) for q in gq_P for r in gr_P))
    return {"q_D": best_d[1], "r_D": best_d[2], "q_P": best_p[1], "r_P": best_p[2],
            "loglik_delay": best_d[0], "loglik_phase": best_p[0], "fit_on": f"stream time < {t_max} s",
            "grid": {"q_D": [gq_D[0], gq_D[-1], len(gq_D)], "r_D": [gr_D[0], gr_D[-1], len(gr_D)],
                     "q_P": [gq_P[0], gq_P[-1], len(gq_P)], "r_P": [gr_P[0], gr_P[-1], len(gr_P)]}}


# ===================================================================== hide-and-predict experiment
def _tracker_new(sr, i):
    return C.Tracker({"D": sr["D"][i], "Phi": sr["Phi"][i], "cfo": sr["cfo"][i], "t": sr["t"][i]}, fs=FS)


def _interp(sr, i0, g, half=20):
    """Offline (non-causal) interpolation as the 003B smooth CPI model does it: line in D, quadratic in unwrapped
    Phi, through MEASURED blocks within +-half blocks of the gap, the hidden blocks EXCLUDED."""
    ep = sr["epoch"][i0]
    lo, hi = max(0, i0 - half), min(len(sr["t"]), i0 + g + half)
    m = np.array([sr["use"][j] and sr["epoch"][j] == ep and not (i0 <= j < i0 + g) for j in range(lo, hi)])
    js = np.arange(lo, hi)[m]
    if len(js) < 8 or js.min() >= i0 or js.max() < i0 + g:
        return None
    t = sr["t"][js]
    ph = P.unwrap_blocks(t, sr["Phi"][js], sr["cfo"][js])
    tr = t.mean()
    cd = np.polyfit(t - tr, sr["D"][js], 1)
    cp = np.polyfit(t - tr, ph, 2)
    tt = sr["t"][i0:i0 + g] - tr
    return np.polyval(cd, tt), np.polyval(cp, tt)


def hide_and_predict(sr, hyp, gaps=(1, 2, 3, 4, 6, 10), t_min=None, t_max=None, H=20, stride=1, inject=None):
    """For every eligible MEASURED block i (>= H measured blocks of history in its epoch; blocks i .. i+g all
    MEASURED, same epoch): hide blocks i .. i+g-1, predict them and the first post-gap block i+g from history
    strictly before i (KF and the existing Tracker), compare with the withheld measurements.  Natural gaps in the
    history are left as they are (missing).  inject(sr_slice) optional: function returning (dD, dPhi) added to the
    post-gap measurement (discontinuity / model-fault test).  Returns per-gap result arrays."""
    res = {g: {k: [] for k in ("t", "eD_kf", "eP_kf", "sD_kf", "sP_kf", "eD_trk", "eP_trk", "eD_int", "eP_int",
                               "post_nD", "post_SD", "post_nP", "post_SP", "post_eD_trk", "post_eP_trk")}
           for g in gaps}
    n = len(sr["t"])
    kf = trk = None
    ep_prev, seen = None, 0
    for i in range(n):
        if sr["epoch"][i] != ep_prev:
            kf = trk = None
            seen, ep_prev = 0, sr["epoch"][i]
        if sr["use"][i] and kf is not None and seen >= H and (t_min is None or sr["t"][i] >= t_min) and \
                (t_max is None or sr["t"][i] < t_max) and i % stride == 0:
            for g in gaps:
                j1 = i + g
                if j1 >= n or not all(sr["use"][i:j1 + 1]) or sr["epoch"][j1] != sr["epoch"][i]:
                    continue
                R = res[g]
                R["t"].append(sr["t"][i])
                for j in range(i, j1):
                    d, vd, ph, vp, _ = kf.predict(sr["t"][j])
                    R["eD_kf"].append(sr["D"][j] - d)
                    R["eP_kf"].append(float(wrap(sr["Phi"][j] - ph)))
                    R["sD_kf"].append(np.sqrt(vd + kf.r_D))
                    R["sP_kf"].append(np.sqrt(vp + kf.r_P))
                    Dt, Pt, _ = trk.predict(int(sr["k"][j]), sr["t"][j])
                    R["eD_trk"].append(sr["D"][j] - Dt)
                    R["eP_trk"].append(float(wrap(sr["Phi"][j] - Pt)))
                it = _interp(sr, i, g)
                if it is not None:
                    R["eD_int"] += list(sr["D"][i:j1] - it[0])
                    R["eP_int"] += list(wrap(sr["Phi"][i:j1] - it[1]))
                dD, dP = inject(sr, i, g) if inject else (0.0, 0.0)
                nd, Sd, npp, Sp = kf.innovation(sr["t"][j1], sr["D"][j1] + dD, sr["Phi"][j1] + dP)
                R["post_nD"].append(nd)
                R["post_SD"].append(Sd)
                R["post_nP"].append(npp)
                R["post_SP"].append(Sp)
                Dt, Pt, _ = trk.predict(int(sr["k"][j1]), sr["t"][j1])
                R["post_eD_trk"].append(sr["D"][j1] + dD - Dt)
                R["post_eP_trk"].append(float(wrap(sr["Phi"][j1] + dP - Pt)))
        if not sr["use"][i]:
            continue
        if kf is None:
            kf = ClockKF(hyp["q_D"], hyp["r_D"], hyp["q_P"], hyp["r_P"])
            kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            trk = _tracker_new(sr, i)
        else:
            kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
        trk.admit(int(sr["k"][i]), sr["t"][i], sr["D"][i], sr["Phi"][i])
        seen += 1
    return {g: {k: np.asarray(v, float) for k, v in R.items()} for g, R in res.items()}


def natural_gaps(sr, hyp, H=20, max_len=10):
    """Naturally failed measurement episodes (consecutive non-MEASURED blocks, not straddling a declared step) with
    >= H measured blocks of history and a MEASURED block right after: KF prediction (history before the episode
    only) vs that block's measurement, and the phase measured inside the gap (timing unverifiable there)."""
    out = []
    n = len(sr["t"])
    kf, ep_prev, seen, i = None, None, 0, 0
    while i < n:
        if sr["epoch"][i] != ep_prev:
            kf, seen, ep_prev = None, 0, sr["epoch"][i]
        if sr["use"][i]:
            if kf is None:
                kf = ClockKF(hyp["q_D"], hyp["r_D"], hyp["q_P"], hyp["r_P"])
                kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            else:
                kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
            seen += 1
            i += 1
            continue
        j = i
        while j < n and not sr["use"][j] and sr["epoch"][j] == sr["epoch"][i]:
            j += 1
        g = j - i
        rec = {"t": float(sr["t"][i]), "len": g, "status": sorted(set(sr["status"][i:j])),
               "straddle": bool(sr["straddle"][i:j].any())}
        if kf is not None and seen >= H and j < n and sr["use"][j] and sr["epoch"][j] == sr["epoch"][i] and \
                not rec["straddle"] and g <= max_len:
            gp = []
            for q in range(i, j):
                d, vd, ph, vp, _ = kf.predict(sr["t"][q])
                gp.append((float(wrap(sr["Phi"][q] - ph)), np.sqrt(vp + kf.r_P), sr["status"][q]))
            nd, Sd, npp, Sp = kf.innovation(sr["t"][j], sr["D"][j], sr["Phi"][j])
            d, vd, ph, vp, _ = kf.predict(sr["t"][j])
            rec.update(eligible=True, post_eD=nd, post_sD=np.sqrt(Sd), post_eP=npp, post_sP=np.sqrt(Sp),
                       sD_state=np.sqrt(vd), sP_state=np.sqrt(vp), gap_phase=gp)
        else:
            rec["eligible"] = False
        out.append(rec)
        i = j
    return out


# ===================================================================== experimental (INACTIVE) block policy
def policy_states(sr, hyp, policy=POLICY, events=()):
    """Causal block states MEASURED / PREDICTED / UNLOCKED under the draft policy, with the retrospective
    confirmation at the next MEASURED block.  Returns a list of states and per-block predicted sigmas.
    RESEARCH ONLY: never used by the 003B gate."""
    n = len(sr["t"])
    state = np.array(["UNLOCKED"] * n, dtype=object)
    sig = np.full((n, 2), np.nan)
    kf, ep_prev, seen, i = None, None, 0, 0
    lim_d, lim_p = policy["max_sigma_delay_samples"], policy["max_sigma_phase_rad"]
    while i < n:
        if sr["epoch"][i] != ep_prev:
            kf, seen, ep_prev = None, 0, sr["epoch"][i]
        if sr["use"][i]:
            if kf is None:
                kf = ClockKF(hyp["q_D"], hyp["r_D"], hyp["q_P"], hyp["r_P"])
                kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            else:
                kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
            state[i] = "MEASURED"
            seen += 1
            i += 1
            continue
        j = i
        while j < n and not sr["use"][j] and sr["epoch"][j] == sr["epoch"][i]:
            j += 1
        g = j - i
        ok = (kf is not None and seen >= policy["min_history_blocks"] and g <= policy["max_gap_blocks"]
              and all(s in policy["predictable_status"] for s in sr["status"][i:j])
              and not sr["straddle"][i:j].any() and j < n and sr["use"][j] and sr["epoch"][j] == sr["epoch"][i])
        if ok:
            for q in range(i, j):
                _, vd, _, vp, _ = kf.predict(sr["t"][q])
                sig[q] = np.sqrt(vd), np.sqrt(vp)
            if lim_d is not None and np.nanmax(sig[i:j, 0]) > lim_d:
                ok = False
            if lim_p is not None and np.nanmax(sig[i:j, 1]) > lim_p:
                ok = False
        if ok:
            nd, Sd, npp, Sp = kf.innovation(sr["t"][j], sr["D"][j], sr["Phi"][j])
            zc = policy["confirm_z"]
            ok = abs(nd) <= max(zc * np.sqrt(Sd), 0.0) and abs(nd) < policy["confirm_abs_delay_samples"] and \
                abs(npp) <= zc * np.sqrt(Sp)
        state[i:j] = "PREDICTED" if ok else "UNLOCKED"
        if not ok:
            kf, seen = None, 0                     # UNLOCKED: the model restarts from the next measurement
        else:
            kf.coast(sr["t"][j - 1])
        i = j
    return state, sig


def policy_starts(sr, state, events, nblk=40, guard=20, max_pred_frac=0.10):
    """CPI starts on the 003B grid (hop = nblk) whose span (CPI + guards) is MEASURED or PREDICTED, with at most
    max_pred_frac PREDICTED blocks, and no discontinuity event within 0.1 s (same event rule as dsp/cpi.check_span).
    RESEARCH ONLY - these are not 003B CPIs."""
    k = sr["k"]
    idx = {int(kk): i for i, kk in enumerate(k)}
    out = []
    kk = int(k[0]) + guard
    while kk + nblk + guard - 1 <= int(k[-1]):
        span = [idx.get(x) for x in range(kk - guard, kk + nblk + guard)]
        good = all(s is not None for s in span) and all(state[s] in ("MEASURED", "PREDICTED") for s in span)
        if good:
            npred = sum(state[s] == "PREDICTED" for s in span)
            good = npred <= max_pred_frac * len(span) and state[span[0]] == "MEASURED" and state[span[-1]] == "MEASURED"
        if good:
            t0, t1 = sr["t"][span[0]] - BLOCK_S / 2, sr["t"][span[-1]] + BLOCK_S / 2
            for e in events:
                if e.get("type") not in P.DISCONTINUITY_EVENTS:
                    continue
                a = e.get("t_first", e.get("t_from", e.get("t")))
                b = e.get("t_detect", e.get("t_to", a))
                if a is not None and a - 0.1 <= t1 and b + 0.1 >= t0:
                    good = False
                    break
        if good:
            out.append((kk, int(sum(state[s] == "PREDICTED" for s in span))))
        kk += nblk
    return out


# ===================================================================== CPI built with hidden blocks excluded
def models_masked(rk, k0, nblk, fs, exclude, guard=20):
    """dsp/cpi.models 'smooth' with the blocks in `exclude` left out of the delay / phase fits (hidden or PREDICTED
    blocks carry no trusted measurement).  Same model form and CFO-agreement check as the 003B smooth mode."""
    kg = [k for k in range(k0 - guard, k0 + nblk + guard) if k not in exclude]
    t = np.array([rk[k]["t_s"] for k in kg])
    d = np.array([rk[k]["D_meas"] for k in kg])
    ph = P.unwrap_blocks(t, np.array([rk[k]["Phi_meas"] for k in kg]), np.array([rk[k]["cfo_hat"] for k in kg]))
    tr = float(t.mean())
    cd = np.polyfit(t - tr, d, 1)
    cp = np.polyfit(t - tr, ph, 2)
    info = {"mode": "smooth-masked", "t_ref": tr, "delay_poly": cd.tolist(), "phase_poly": cp.tolist(),
            "delay_resid_rms": float(np.std(d - np.polyval(cd, t - tr))),
            "phase_resid_rms": float(np.std(ph - np.polyval(cp, t - tr))), "excluded": sorted(exclude),
            "cfo_hz_mid": float(cp[-2] / (2 * np.pi))}
    if abs(info["cfo_hz_mid"] - float(np.median([rk[k]["cfo_hat"] for k in kg]))) > P.CFO_AGREE_HZ:
        raise ValueError("smooth phase model CFO disagrees with the tracker: CPI refused")
    mods = [(lambda tt, cd=cd, tr=tr: float(np.polyval(cd, tt - tr)), lambda nn, cp=cp, tr=tr: np.polyval(cp, nn / fs - tr))
            for _ in range(nblk)]
    return mods, info


def build_masked(src_s, src_r, rows, k0, nblk, fs, N, exclude, tmax=64, tail=48, guard=20, ntap=64, sub=8):
    """dsp/cpi.build ('smooth', sub 8) with models_masked; NO validity gate here - the caller states which blocks are
    excluded and why.  RESEARCH ONLY."""
    rk = rows if isinstance(rows, dict) else P.index_rows(rows)
    mods, info = models_masked(rk, k0, nblk, fs, set(exclude), guard)
    p0 = int(rk[k0]["p"])
    n = nblk * N
    s_raw = src_s.get(p0, p0 + n).astype(np.complex128)
    s = np.empty(n, np.complex64)
    r_ext = np.empty(tmax + n + tail, np.complex64)
    q = N // sub
    for i, (Df, phf) in enumerate(mods):
        a = i * N
        idx = np.arange(p0 + a, p0 + a + N, dtype=np.float64)
        s[a:a + N] = s_raw[a:a + N] * np.exp(-1j * phf(idx))
        for j in range(sub):
            b = a + j * q
            D = Df((p0 + b + q / 2) / fs)
            m0 = p0 + b - (tmax if i == 0 and j == 0 else 0)
            m1 = p0 + b + q + (tail if i == nblk - 1 and j == sub - 1 else 0)
            r_ext[m0 - p0 + tmax:m1 - p0 + tmax] = P.shift_read(src_r, m0, m1, D, ntap)
    return {"s": s, "r_ext": r_ext, "o": tmax, "tail": tail, "n0": p0, "N": n, "k0": k0, "nblk": nblk,
            "sync": info, "mode": "smooth-masked", "research_only": True}


# ===================================================================== provenance (draft)
def provenance_block(sr, state, span_idx, sig, policy=POLICY):
    """Draft synchronisation-quality provenance of one interval (self-describing; field mapping to an external
    schema such as AURAL is NOT defined in this repository and must be agreed separately)."""
    st = [state[i] for i in span_idx]
    pr = [i for i in span_idx if state[i] == "PREDICTED"]
    return {"sync_provenance_version": "draft-0", "policy": policy["id"], "policy_active": policy["active"],
            "evidence_class": "RESEARCH_PREDICTED_SYNC - not accepted evidence" if pr else "MEASURED_SYNC",
            "blocks": len(st), "measured": st.count("MEASURED"), "predicted": len(pr), "unlocked": st.count("UNLOCKED"),
            "predicted_blocks": [int(sr["k"][i]) for i in pr],
            "max_sigma_delay_samples": float(np.nanmax(sig[pr, 0])) if pr else 0.0,
            "max_sigma_phase_rad": float(np.nanmax(sig[pr, 1])) if pr else 0.0,
            "clock_model": "ClockKF " + VERSION}
