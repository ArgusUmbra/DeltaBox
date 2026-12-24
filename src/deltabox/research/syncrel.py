"""RESEARCH ONLY (Phase 5 Task 005A): experimental synchronisation-reliability prototypes with uncertainty propagation.

Nothing in capture, the live monitor or the 003B/003C acceptance pipeline imports this module (enforced by a unit test).
Inputs are the live-monitor rows (dsp/causal.CausalSync output) and, for the adaptive measurement window, the recorded
IQ through the same channelisation.  The frozen per-block rule (dsp/cpi.block_ok), the 003B CPI gate and every
threshold are untouched.  No block that is not measured by the unchanged 50 ms measurement is ever labelled MEASURED.

Prototypes
  1. AdaptiveClockKF   predsync.ClockKF (same frozen hyper-parameters) with multiplicative covariance matching: the
                       process-noise scale moves by (mean NIS of the last W = 40 measured blocks)^(1/W) per block,
                       clipped to [1, 1000] (fixed point E[NIS] = 1).  Fixes the phase over-confidence of the fixed
                       model on noisy / low-modulation runs (003C-C: 85-90 % 2-sigma coverage).  W, the floor and the
                       cap were fixed before any evaluation.
  2. rts_smooth        Rauch-Tung-Striebel smoother over each epoch (between declared steps): two-sided interpolation
                       of delay and phase through unmeasured blocks WITH a posterior variance for every block.  The
                       smoother uses MEASURED blocks only.
  3. evidence          in-gap evidence that the unchanged measurement still extracts from a failed block: (a) coarse
                       delay - the predicted delay lies inside the measured correlation main lobe (|innov| <= max(hw,1));
                       (b) carrier phase - the measured phase agrees with the prediction within 3 sigma.  Neither makes
                       the block MEASURED; they only exclude gross misalignment inside the gap.
  4. wide_measure      adaptive measurement window: the failed block is re-measured with the unchanged primitives
                       (align.xcorr, align.peak_analysis, align.frac_delay) on windows of 3, 5, 7 blocks centred on it.
                       The first window whose peak is 'confident' gives a WIDE measurement of the window-centre delay,
                       with an empirical sigma per window size (calibrated in the report) - labelled MEASURED_WIDE,
                       never MEASURED.
  5. classify_blocks   failure taxonomy separating low-information intervals from genuine discontinuities.
  6. policy_v1         research block policy (INACTIVE) combining 1-5, with per-block sigma, and its CPI rule.
"""
import numpy as np

from ..dsp import align as A
from ..dsp import cpi as P
from . import predsync as PS

VERSION = "syncrel-research-0.1"
BLOCK_S = 0.05
NB = 25_600
FS = 512_000

POLICY_V1 = {"id": "deltabox.research.syncrel/1 (DRAFT, INACTIVE)", "active": False,
             "bridge_max_gap_blocks": 4, "bridge_status": ["unresolved", "weak"], "min_history_blocks": 20,
             "confirm_z": 5.0, "confirm_abs_delay_samples": 0.25,
             "max_sigma_delay_samples": 0.03, "max_sigma_phase_rad": 0.05,
             "require_in_gap_evidence": True, "wide_windows": [3, 5, 7], "wide_max_gap_blocks": 10,
             "max_nonmeasured_fraction": 0.10, "first_last_measured": True,
             "fit_uses": "MEASURED blocks only (smooth CPI model)",
             "labels": {"MEASURED": "unchanged 50 ms measurement passing dsp/cpi.block_ok",
                        "BRIDGED": "RESEARCH_PREDICTED_SYNC (smoothed through a confirmed low-information gap)",
                        "WIDE": "RESEARCH_WIDE_WINDOW_SYNC (re-measured on a longer window; coarser time support)",
                        "UNLOCKED": "no usable sync"}}


# ===================================================================== 1. adaptive covariance-matching filter
class AdaptiveClockKF(PS.ClockKF):
    """Multiplicative covariance matching: after every measured block the process-noise scale s is multiplied by
    m^(1/W), m = mean normalised innovation squared over the last W blocks (computed with the CURRENT filter), so the
    fixed point is E[NIS] = 1; s is clipped to [SMIN, SMAX].  (A direct s = m rule oscillates: inflating q drives the
    NIS back to 1, which deflates s again.)"""
    W, SMIN, SMAX = 40, 1.0, 1000.0

    def __init__(self, q_D, r_D, q_P, r_P):
        super().__init__(q_D, r_D, q_P, r_P)
        self.q_D0, self.q_P0 = q_D, q_P
        self.zD, self.zP = [], []
        self.sD = self.sP = 1.0

    def scale(self):
        return self.sD, self.sP

    def update(self, t, D, Phi):
        nd, Sd, npp, Sp = super().update(t, D, Phi)
        self.zD = (self.zD + [nd * nd / Sd])[-self.W:]
        self.zP = (self.zP + [npp * npp / Sp])[-self.W:]
        if len(self.zD) >= 5:
            self.sD = float(np.clip(self.sD * np.mean(self.zD) ** (1 / self.W), self.SMIN, self.SMAX))
            self.sP = float(np.clip(self.sP * np.mean(self.zP) ** (1 / self.W), self.SMIN, self.SMAX))
        self.q_D, self.q_P = self.q_D0 * self.sD, self.q_P0 * self.sP
        return nd, Sd, npp, Sp


def make_kf(hyp, adaptive):
    return (AdaptiveClockKF if adaptive else PS.ClockKF)(hyp["q_D"], hyp["r_D"], hyp["q_P"], hyp["r_P"])


# ===================================================================== 2. RTS smoother with variances
def _FQ(kf, dt):
    F2 = np.array([[1, dt], [0, 1]])
    Q2 = kf.q_D * np.array([[dt ** 3 / 3, dt ** 2 / 2], [dt ** 2 / 2, dt]])
    F3 = np.array([[1, dt, dt ** 2 / 2], [0, 1, dt], [0, 0, 1]])
    Q3 = kf.q_P * np.array([[dt ** 5 / 20, dt ** 4 / 8, dt ** 3 / 6], [dt ** 4 / 8, dt ** 3 / 3, dt ** 2 / 2],
                            [dt ** 3 / 6, dt ** 2 / 2, dt]])
    return F2, Q2, F3, Q3


def rts_smooth(sr, hyp, adaptive=True, use=None, unwrap_ref=None):
    """Two-sided estimate of D and Phi with posterior std for EVERY block of each epoch (between the first and last
    measured block of the epoch).  use: boolean mask of blocks whose measurement may be used (default sr['use']).
    Returns arrays D_s, sD_s, P_s (unwrapped), sP_s (NaN outside coverage)."""
    n = len(sr["t"])
    use = sr["use"] if use is None else use
    Ds, sDs, Ps, sPs = (np.full(n, np.nan) for _ in range(4))
    for ep in np.unique(sr["epoch"]):
        idx = np.flatnonzero((sr["epoch"] == ep))
        mi = idx[use[idx]]
        if len(mi) < 3:
            continue
        idx = idx[(idx >= mi[0]) & (idx <= mi[-1])]
        kf = make_kf(hyp, adaptive)
        i0 = idx[0]
        kf.init(sr["t"][i0], sr["D"][i0], sr["Phi"][i0], sr["cfo"][i0])
        fx, fP, px, pP, Fs = [], [], [], [], []          # filtered and predicted (prior) states per block
        first = True
        for i in idx:
            if first:
                first = False
                xd, Pd, xp, Pp = kf.xd.copy(), kf.Pd.copy(), kf.xp.copy(), kf.Pp.copy()
                pri = (xd, Pd, xp, Pp)
                F = (np.eye(2), np.eye(3))
            else:
                dt = sr["t"][i] - kf.t
                F2, Q2, F3, Q3 = _FQ(kf, dt)
                pri = (F2 @ kf.xd, F2 @ kf.Pd @ F2.T + Q2, F3 @ kf.xp, F3 @ kf.Pp @ F3.T + Q3)
                F = (F2, F3)
                if use[i]:
                    kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
                else:
                    kf.coast(sr["t"][i])
            px.append((pri[0], pri[2]))
            pP.append((pri[1], pri[3]))
            Fs.append(F)
            fx.append((kf.xd.copy(), kf.xp.copy()))
            fP.append((kf.Pd.copy(), kf.Pp.copy()))
        m = len(idx)
        sx = [None] * m
        sP = [None] * m
        sx[-1], sP[-1] = fx[-1], fP[-1]
        for j in range(m - 2, -1, -1):
            out_x, out_P = [], []
            for c in (0, 1):
                F = Fs[j + 1][c]
                Ppri = pP[j + 1][c]
                G = fP[j][c] @ F.T @ np.linalg.pinv(Ppri)
                out_x.append(fx[j][c] + G @ (sx[j + 1][c] - px[j + 1][c]))
                out_P.append(fP[j][c] + G @ (sP[j + 1][c] - Ppri) @ G.T)
            sx[j], sP[j] = tuple(out_x), tuple(out_P)
        for j, i in enumerate(idx):
            Ds[i], sDs[i] = sx[j][0][0], np.sqrt(max(sP[j][0][0, 0], 0.0))
            Ps[i], sPs[i] = sx[j][1][0], np.sqrt(max(sP[j][1][0, 0], 0.0))
    return Ds, sDs, Ps, sPs


# ===================================================================== 3. in-gap evidence
def evidence(rows, feats_hw=None, pred_phase=None, pred_sigma=None):
    """Per block: coarse-delay consistency and carrier-phase consistency of the unchanged measurement.
    feats_hw: recomputed main-lobe half-width per row (syncdiag.block_features 'hw'); default 8 lags (the confident
    limit) when absent.  pred_phase / pred_sigma: prediction of Phi and its std per row (e.g. causal KF)."""
    n = len(rows)
    coarse = np.zeros(n, bool)
    phase = np.zeros(n, bool)
    for i, r in enumerate(rows):
        hw = float(feats_hw[i]) if feats_hw is not None else 8.0
        coarse[i] = abs(float(r["innov"])) <= max(hw, 1.0)
        if pred_phase is not None and np.isfinite(pred_phase[i]):
            phase[i] = abs(float(PS.wrap(float(r["Phi_meas"]) - pred_phase[i]))) <= 3 * pred_sigma[i]
    return coarse, phase


def causal_phase_prediction(sr, hyp, adaptive=True):
    """Causal one-step prediction of Phi and its std at every block (history strictly before the block)."""
    n = len(sr["t"])
    ph, sg = np.full(n, np.nan), np.full(n, np.nan)
    kf, ep_prev = None, None
    for i in range(n):
        if sr["epoch"][i] != ep_prev:
            kf, ep_prev = None, sr["epoch"][i]
        if kf is not None:
            _, _, p, vp, _ = kf.predict(sr["t"][i])
            ph[i], sg[i] = p, np.sqrt(vp + kf.r_P)
        if sr["use"][i]:
            if kf is None:
                kf = make_kf(hyp, adaptive)
                kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            else:
                kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
    return ph, sg


# ===================================================================== 4. adaptive measurement window
def wide_measure(src_s, src_r, p, D_prior, cfo, phi0_at_p, windows=(3, 5, 7), half=64, N=NB):
    """Re-measure the delay at block start p (surveillance index) on windows of w blocks CENTRED on the block, with
    the unchanged align primitives.  phi0_at_p is unused for |xcorr| (kept for the record).  Returns a list of
    {w, status, p2f_db, hw, D (window-centre delay) or None}.  Pure measurement: no prediction enters the result
    except the integer search centre round(D_prior) (+-half lags searched)."""
    out = []
    for w in windows:
        a0 = p - (w // 2) * N
        L = w * N
        Li = int(round(D_prior))
        try:
            s = src_s.get(a0, a0 + L)
            r = src_r.get(a0 + Li - half, a0 + Li + L + half)
        except (IndexError, ValueError):
            out.append({"w": w, "status": "out_of_range"})
            continue
        a = A.cfo_rotate(s, a0, cfo, FS)
        pa = A.peak_analysis(np.abs(A.xcorr(a, r, half)))
        rec = {"w": w, "status": pa["status"], "p2f_db": pa["p2f_db"], "hw": pa["mainlobe_hw"],
               "second": pa["second_ratio"], "lag": pa["lag"]}
        if pa["status"] == "confident":
            Lm = Li + pa["lag"]
            tau, rho = A.frac_delay(a, r[half + pa["lag"]:half + pa["lag"] + L], FS)
            rec.update(D=float(Lm + tau), rho_abs=abs(rho))
        out.append(rec)
    return out


# ===================================================================== 5. failure taxonomy
CLASSES = ("MEASURED", "MEASURED_REACQUIRED", "LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED", "DISCONTINUITY",
           "INNOVATION_OUTLIER", "AMBIGUOUS_PEAK", "UNEXPLAINED")


def classify_blocks(rows, events, sr, hyp, feats_hw=None):
    """One class per block (CLASSES) with the evidence used.  'Confirmed' means the first measured block after the
    episode agrees with the causal pre-episode prediction (|nu_D| <= 5 sigma and < 0.25 samples, |nu_P| <= 5 sigma):
    no misalignment >= 0.25 samples (the smallest physical sample loss is 0.5 channel samples) occurred inside it."""
    n = len(rows)
    cls = np.array(["UNEXPLAINED"] * n, dtype=object)
    ph, sg = causal_phase_prediction(sr, hyp, adaptive=True)
    coarse, phase = evidence(rows, feats_hw, ph, sg)
    state = np.array([r["state"] for r in rows])
    st = sr["status"]
    for i in range(n):
        if sr["ok"][i]:
            cls[i] = "MEASURED"
        elif sr["straddle"][i] or state[i] == "step_declared":
            cls[i] = "DISCONTINUITY"
        elif state[i] == "reacquired":
            cls[i] = "MEASURED_REACQUIRED"
        elif state[i] == "pending" and st[i] == "confident":
            cls[i] = "INNOVATION_OUTLIER"
        elif st[i] in ("ambiguous", "edge"):
            cls[i] = "AMBIGUOUS_PEAK"
    # episodes of low-information failures: confirm with the causal KF at the next measured block
    kf, ep_prev, i = None, None, 0
    while i < n:
        if sr["epoch"][i] != ep_prev:
            kf, ep_prev = None, sr["epoch"][i]
        if sr["use"][i]:
            if kf is None:
                kf = make_kf(hyp, True)
                kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            else:
                kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
            i += 1
            continue
        j = i
        while j < n and not sr["use"][j] and sr["epoch"][j] == sr["epoch"][i]:
            j += 1
        low = [q for q in range(i, j) if cls[q] == "UNEXPLAINED" and st[q] in ("unresolved", "weak")]
        conf = False
        if kf is not None and j < n and sr["use"][j] and sr["epoch"][j] == sr["epoch"][i]:
            nd, Sd, npp, Sp = kf.innovation(sr["t"][j], sr["D"][j], sr["Phi"][j])
            conf = abs(nd) <= 5 * np.sqrt(Sd) and abs(nd) < 0.25 and abs(npp) <= 5 * np.sqrt(Sp)
        for q in low:
            cls[q] = "LOW_INFO_CONFIRMED" if conf else "LOW_INFO_UNCONFIRMED"
        i = j
    return cls, coarse, phase


# ===================================================================== 6. research policy v1 (INACTIVE)
def policy_v1(sr, rows, events, hyp, feats_hw=None, wide=None, policy=POLICY_V1, cls=None):
    """Block states MEASURED / BRIDGED / WIDE / UNLOCKED with per-block sigma (delay samples, phase rad).
    BRIDGED: episode of low-information failures (unresolved/weak only, no discontinuity, <= bridge_max_gap_blocks),
    >= min_history measured blocks before it in the epoch, post-episode confirmation passed, in-gap evidence
    (coarse delay and phase) on every block if required, smoothed sigma within the caps.
    WIDE: otherwise-unlocked low-information block whose adaptive-window re-measurement is confident, agrees with the
    smoothed delay within 3 sigma_total and lies in a confirmed episode <= wide_max_gap_blocks.
    wide: {row index: wide_measure result list} (optional)."""
    n = len(sr["t"])
    if cls is None:
        cls, coarse, phase = classify_blocks(rows, events, sr, hyp, feats_hw)
    else:
        ph, sg = causal_phase_prediction(sr, hyp, True)
        coarse, phase = evidence(rows, feats_hw, ph, sg)
    Ds, sDs, Ps, sPs = rts_smooth(sr, hyp, adaptive=True)
    state = np.array(["UNLOCKED"] * n, dtype=object)
    sig = np.full((n, 2), np.nan)
    state[sr["ok"]] = "MEASURED"
    # history count per block (measured blocks so far in the epoch)
    hist = np.zeros(n, int)
    c, ep_prev = 0, None
    for i in range(n):
        if sr["epoch"][i] != ep_prev:
            c, ep_prev = 0, sr["epoch"][i]
        hist[i] = c
        c += int(sr["use"][i])
    i = 0
    while i < n:
        if sr["ok"][i]:
            i += 1
            continue
        j = i
        while j < n and not sr["ok"][j] and sr["epoch"][j] == sr["epoch"][i]:
            j += 1
        g = j - i
        ep_cls = set(cls[i:j])
        lowinfo = ep_cls <= {"LOW_INFO_CONFIRMED"}
        ev_ok = (coarse[i:j].all() and phase[i:j].all()) if policy["require_in_gap_evidence"] else True
        caps = (np.nanmax(sDs[i:j]) <= policy["max_sigma_delay_samples"] and
                np.nanmax(sPs[i:j]) <= policy["max_sigma_phase_rad"]) if np.isfinite(sDs[i:j]).all() else False
        if lowinfo and g <= policy["bridge_max_gap_blocks"] and hist[i] >= policy["min_history_blocks"] and ev_ok and caps:
            state[i:j] = "BRIDGED"
            sig[i:j, 0], sig[i:j, 1] = sDs[i:j], sPs[i:j]
        elif lowinfo and g <= policy["wide_max_gap_blocks"] and wide is not None and hist[i] >= policy["min_history_blocks"]:
            okw = True
            for q in range(i, j):
                w = [x for x in wide.get(q, []) if x.get("status") == "confident"]
                if not w or not np.isfinite(sDs[q]):
                    okw = False
                    break
                wq = w[0]
                s_tot = np.sqrt(sDs[q] ** 2 + WIDE_SIGMA.get(wq["w"], 0.05) ** 2)
                if abs(wq["D"] - Ds[q]) > 3 * s_tot:
                    okw = False
                    break
                sig[q, 0] = WIDE_SIGMA.get(wq["w"], 0.05)
                sig[q, 1] = sPs[q]
            if okw and np.nanmax(sig[i:j, 1]) <= policy["max_sigma_phase_rad"]:
                state[i:j] = "WIDE"
            else:
                sig[i:j] = np.nan
        i = j
    return state, sig, cls


WIDE_SIGMA = {3: 0.02, 5: 0.02, 7: 0.02}         # placeholder; replaced by the empirical calibration (set_wide_sigma)


def set_wide_sigma(d):
    WIDE_SIGMA.clear()
    WIDE_SIGMA.update({int(k): float(v) for k, v in d.items()})


def policy_v1_starts(sr, state, events, nblk=40, guard=20, max_frac=0.10):
    """CPI starts on the 003B grid whose span is MEASURED/BRIDGED/WIDE with <= max_frac non-measured blocks, first
    and last MEASURED, and no discontinuity event within 0.1 s (dsp/cpi.check_span rule).  RESEARCH COUNTS ONLY."""
    st2 = np.where(np.isin(state, ["BRIDGED", "WIDE"]), "PREDICTED", state)
    return PS.policy_starts(sr, st2, events, nblk=nblk, guard=guard, max_pred_frac=max_frac)


def coherence_loss_db(sig_phase):
    """Expected coherent-gain loss of a CPI from per-block phase uncertainty (Gaussian phase error, E|e^{j e}| =
    exp(-s^2/2)), averaged over the span's blocks (measured blocks contribute the measurement noise only)."""
    s = np.asarray(sig_phase, float)
    s = s[np.isfinite(s)]
    return float(-20 * np.log10(np.mean(np.exp(-s ** 2 / 2)))) if len(s) else 0.0
