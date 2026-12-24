"""Causal synchronisation replay (Phase 3 Task 002C) - an offline benchmark that behaves like a live system.

Strict causality: the correction applied to block k (delay D, total carrier phase Phi of s conj(r), local
CFO = dPhi/dt / 2pi) is predicted ONLY from measurements of blocks <= k-1-latency_blocks.  The prediction
is applied to block k and scored (coherence, residual phase); only AFTER that is block k measured and
the measurement admitted to the history.  Nothing measured on block k ever corrects block k (the
'oracle' figure is reported separately and labelled in-sample).

Discontinuities: a measured delay that departs from the prediction by more than step_thr for step_persist
consecutive confident blocks is declared a step (size and phase jump from the last flagged block); the delay history is shifted
by that size and the phase history restarted.  If measurements fail reacq_after times in a row, the
tracker re-acquires over +-search_s (past/current block only).  Missing samples are never synthesised:
blocks inside a pending/failed episode are flagged, not repaired.

Uses only numpy and dsp/align.py.  Portable.
"""
import time

import numpy as np

from . import align as A


def acquire(s, r, ds, dr, dsh, drh, fs, p, N, M, block):
    """Initial acquisition on s[p:p+N] (+-M lags): returns D, CFO, Phi at the window centre, or None."""
    cd = A.coarse_window(dsh, drh, ds, dr, p, N, M)
    cx, _ = A.complex_window(s, r, p, N, M, cd["cfo_hz"], fs, block)
    if cx["status"] != "confident" or abs(cd["lag"] - cx["lag"]) > 2 or cd["sign"] <= 0:
        return None
    fw = A.fine_window(s, r, p, N, cx["lag"], cd["cfo_hz"], fs, block)
    tc = (p + N / 2) / fs
    return {"t": tc, "D": cx["lag"] + fw["tau"], "cfo": cd["cfo_hz"],
            "Phi": float(np.angle(fw["rho_coherent"])) + 2 * np.pi * cd["cfo_hz"] * tc,
            "p2f_db": cx["p2f_db"], "second_ratio": cx["second_ratio"]}


class Tracker:
    """Two-timescale predictor with latency-correct discontinuity handling.

    Delay: slope (relative clock rate, slowly varying) fitted over slope_s (>= 4 points spanning >= slope_s/4,
    bounded to +-max_ppm); intercept from the recent hist_s.  Carrier phase: linear fit over hist_s (CFO drifts),
    >= 3 points, else the last CFO is held.  Admitted phases are unwrapped against the previous admitted phase
    of the same epoch (not against a prediction), so a poor prediction cannot inject 2*pi slips.
    A step detected at block k_detect is used for predictions of blocks k >= k_detect + 1 + latency only: before
    that the tracker behaves as a live system that has not yet learned of it.  Measurements of the block before
    the first flagged block, and of the first flagged block, may straddle the discontinuity and are excluded."""

    KEEP = 600                                    # history entries read by _views (D[-600:], P[-600:])
    trim = True                                   # drop entries older than the newest KEEP (never read again)

    def __init__(self, acq, hist_s=0.5, latency_blocks=0, step_thr=0.25, step_persist=2, slope_s=2.0,
                 max_ppm=5.0, fs=512_000):
        self.acq, self.hist_s, self.lat = acq, hist_s, latency_blocks
        self.step_thr, self.persist = step_thr, step_persist
        self.slope_s, self.max_slope = slope_s, max_ppm * 1e-6 * fs
        self.D, self.P, self.steps = [], [], []   # D: (k,t,d); P: (k,t,phi,epoch); steps: (k_detect,size,k_first)
        self.n_admitted = 0                       # monotonic (D and P are trimmed; see admit)
        self.epoch = 0
        self.dD = 0.0
        self.dP = 2 * np.pi * acq["cfo"]
        self._lastP = None                        # last admitted (t, phi) in the current epoch

    def _views(self, k_avail, steps, epoch, k_before=None):
        Dp = []
        for kk, t, d in self.D[-self.KEEP:]:
            if kk > k_avail or (k_before is not None and kk >= k_before):
                continue
            shift, skip = 0.0, False
            for kd, size, kf in steps:
                if kf - 1 <= kk <= kf:
                    skip = True
                elif kk < kf - 1:
                    shift += size
            if not skip:
                Dp.append((kk, t, d + shift))
        Pp = [(kk, t, ph) for kk, t, ph, ep in self.P[-self.KEEP:] if kk <= k_avail and ep == epoch
              and (k_before is None or kk < k_before)]
        return Dp, Pp

    def _fit(self, Dp, Pp, t, update):
        dD, dP = self.dD, self.dP
        long_ = [x for x in Dp if x[1] >= t - self.slope_s]
        if len(long_) >= 4 and long_[-1][1] - long_[0][1] >= self.slope_s / 4:
            b = np.polyfit([x[1] for x in long_], [x[2] for x in long_], 1)[0]
            if abs(b) <= self.max_slope:
                dD = b
        recent = [x for x in Dp if x[1] >= t - self.hist_s]
        if recent:
            D = float(np.mean([x[2] - dD * x[1] for x in recent])) + dD * t
        elif Dp:
            D = Dp[-1][2] + dD * (t - Dp[-1][1])
        else:
            D = self.acq["D"] + dD * (t - self.acq["t"])
        rp = [x for x in Pp if x[1] >= t - self.hist_s]
        if len(rp) >= 3:
            b, a = np.polyfit([x[1] for x in rp], [x[2] for x in rp], 1)
            dP = b
            Phi = a + b * t
        elif Pp:
            Phi = Pp[-1][2] + dP * (t - Pp[-1][1])
        else:
            Phi = self.acq["Phi"] + dP * (t - self.acq["t"])
        if update:
            self.dD, self.dP = dD, dP
        return float(D), float(Phi), float(dP)

    def predict(self, k, t):
        k_avail = k - 1 - self.lat
        steps = [st for st in self.steps if st[0] <= k_avail]
        Dp, Pp = self._views(k_avail, steps, len(steps))
        return self._fit(Dp, Pp, t, update=True)

    def predict_clean(self, k, t, first_block):
        """Post-hoc reference for measuring a step first flagged at first_block: all measurements older than the
        block before it (every earlier step applied).  Not used to correct any block; state unchanged."""
        Dp, Pp = self._views(k, self.steps, self.epoch, k_before=first_block - 1)
        return self._fit(Dp, Pp, t, update=False)

    def admit(self, k, t, D, Phi):
        if self._lastP is not None:
            ref = self._lastP[1] + self.dP * (t - self._lastP[0])
            Phi = ref + float(np.angle(np.exp(1j * (Phi - ref))))
        self.D.append((k, t, D))
        self.P.append((k, t, Phi, self.epoch))
        self._lastP = (t, Phi)
        self.n_admitted += 1
        if self.trim and len(self.D) > 2 * self.KEEP:  # bounded memory: only the newest 600 are ever read
            del self.D[:-self.KEEP]
            del self.P[:-self.KEEP]

    def step(self, size, first_block, k_detect):
        self.steps.append((k_detect, size, first_block))
        self.epoch += 1
        self._lastP = None          # carrier phase relation is not preserved across lost samples


def _measure(s, r, fs, p, N, D_hat, cfo, ph0, half, a=None):
    if a is None:
        a = A.cfo_rotate(s[p:p + N], p, cfo, fs, ph0)
    Li = int(round(D_hat))
    pa = A.peak_analysis(np.abs(A.xcorr(a, r[p + Li - half:p + Li + N + half], half)))
    L = Li + pa["lag"]
    tau, rho = A.frac_delay(a, r[p + L:p + L + N], fs)
    return pa, L + tau, rho


def classify_step(size, phase_jump, raw_per_ch=2, mix_cycles_per_ch=0.0, cfo_hz=0.0, fs=512_000.0,
                  quant_tol=0.2, phase_tol=0.6):
    """Physical signatures of lost samples: (1) the step is a whole number of RAW samples (raw_per_ch x size
    integral, +-quant_tol); (2) the carrier phase of s conj(r), modelled against surveillance index time,
    jumps by  2 pi mix_cycles_per_ch size  (the lost samples shift that stream's digital mixer;
    mix_cycles_per_ch = station offset / channel rate, 0 with no mixer)  plus, for a SURVEILLANCE loss
    (size > 0, its index time now lags physical time by size/fs),  2 pi cfo size / fs.
    Consistency does not PROVE loss; inconsistency points to another cause (multipath change, estimator)."""
    q = abs(raw_per_ch * size - round(raw_per_ch * size))
    exp_jump = 2 * np.pi * mix_cycles_per_ch * size + (2 * np.pi * cfo_hz * size / fs if size > 0 else 0.0)
    perr = float(np.angle(np.exp(1j * (phase_jump - exp_jump))))
    ok = q <= quant_tol and abs(perr) <= phase_tol
    return {"raw_samples": raw_per_ch * size, "quant_err_raw": float(q), "phase_jump_rad": float(phase_jump),
            "expected_phase_jump_rad": float(np.angle(np.exp(1j * exp_jump))), "phase_err_rad": perr,
            "classification": "consistent_with_sample_loss" if ok else "inconsistent_alternative_explanation"}


class CausalSync:
    """Block-by-block causal synchroniser shared by the offline replay and the live monitor.
    s / r may be numpy arrays or any object supporting absolute-index slicing (live sliding buffers).

    Arrays s, r (channel streams) are indexed from each stream's own first sample; s_avail / r_avail say how many
    samples exist so far.  A block is processed only when BOTH streams hold every sample it could need (including a
    +-search re-acquisition), so outputs never depend on arrival order or timing - only on the samples themselves.
    Acquisition (two-stage +-search on acq_s) is retried on the next window if it fails.  skip_to() abandons blocks
    (e.g. monitoring backlog): they are recorded as an invalid interval and re-acquisition is forced."""

    ACQ_PREROLL_S = 0.1            # discriminator pre-roll before an acquisition window (filter settling)

    def __init__(self, fs, block_s, s_start, r_start, acq_s=0.5, search_s=0.02, hist_s=0.5, latency_blocks=0,
                 half=64, step_thr=0.25, step_persist=2, reacq_after=2, raw_per_ch=2, mix_cycles_per_ch=0.0,
                 diagnostics=True, row_sink=None, keep_rows=True):
        """diagnostics: also score the 'none' and 'constant' benchmark baselines per block (offline validation;
        not needed for synchronisation).  row_sink(row) receives every block row; keep_rows=False does not
        retain them (bounded memory for live use)."""
        self.fs, self.block_s = fs, block_s
        self.N, self.M, self.Na = int(block_s * fs), int(search_s * fs), int(acq_s * fs)
        self.s_start, self.r_start = s_start, r_start
        self.hist_s, self.lat, self.half = hist_s, latency_blocks, half
        self.step_thr, self.persist, self.reacq_after = step_thr, step_persist, reacq_after
        self.raw_per_ch, self.mix = raw_per_ch, mix_cycles_per_ch
        self.pa = max(s_start, r_start + self.M)        # next acquisition window start
        self.acq, self.trk = None, None
        self.rows, self.events = [], []
        self.pending, self.fails = [], 0
        self.p, self.k = None, 0
        self.locked = False
        self.diagnostics, self.row_sink, self.keep_rows = diagnostics, row_sink, keep_rows
        self.n_rows = 0
        self._need_key, self._need_val = None, None

    def need(self):
        """(s samples, r samples, disc samples) required before the next step can run.  Memoised on the
        tracker state (prediction is deterministic), so frequent readiness polling costs nothing."""
        if self.acq is None:
            return self.pa + self.Na, self.pa + self.Na + self.M, self.pa + self.Na + self.M
        t = self.trk
        key = (self.k, self.p, t.n_admitted, len(t.steps))
        if key != self._need_key:
            D = t.predict(self.k, (self.p + self.N / 2) / self.fs)[0]
            self._need_key, self._need_val = key, (self.p + self.N, self.p + int(np.floor(D)) + self.N + self.M + 256, 0)
        return self._need_val

    def disc_window(self):
        """Absolute index range [lo, hi) of discriminator samples the next acquisition attempt needs."""
        lo = max(0, self.pa - self.M - int(self.ACQ_PREROLL_S * self.fs))
        return lo, self.pa + self.Na + self.M

    def step(self, s, r, s_avail, r_avail, disc=None):
        """Run the next acquisition attempt or block if its data are available.  disc(lo, hi) must return
        (ds, dr, dsh, drh) valid for indices < n (only needed for acquisition).  Returns True if it advanced."""
        ns, nr, nd = self.need()
        if s_avail < ns or r_avail < nr:
            return False
        if self.acq is None:
            ds, dr, dsh, drh = disc(*self.disc_window())
            acq = acquire(s, r, ds, dr, dsh, drh, self.fs, self.pa, self.Na, self.M, int(0.05 * self.fs))
            t = (self.pa + self.Na / 2) / self.fs
            if acq is None:
                self.events.append({"type": "acquisition_failed", "t": t})
                self.pa += self.Na
                return True
            self.acq = acq
            self.trk = Tracker(acq, self.hist_s, self.lat, self.step_thr, self.persist, fs=self.fs)
            self.p = self.pa + self.Na
            self.locked = True
            self.events.append({"type": "lock", "t": t, "via": "acquisition", "D": acq["D"], "cfo": acq["cfo"]})
            return True
        self._block(s, r)
        return True

    def skip_to(self, p_new, reason):
        """Abandon blocks up to p_new (kept on the block grid); the interval is invalid; re-acquire next."""
        if self.acq is None:
            self.pa = max(self.pa, p_new)
            return 0
        nskip = max(0, (p_new - self.p) // self.N)
        if not nskip:
            return 0
        t0 = self.p / self.fs
        self.p += nskip * self.N
        self.k += nskip
        self.pending = []
        self.fails = self.reacq_after - 1           # next block: one failure away -> re-acquisition path
        self.events.append({"type": "invalid_interval", "reason": reason, "t_from": t0, "t_to": self.p / self.fs,
                            "blocks": int(nskip)})
        if self.locked:
            self.locked = False
            self.events.append({"type": "unlock", "t": t0, "via": reason})
        return int(nskip)

    def _block(self, s, r):
        fs, N, M, k, p, trk = self.fs, self.N, self.M, self.k, self.p, self.trk
        tc = (p + N / 2) / fs
        t_proc = time.perf_counter()
        D_hat, Phi_hat, dPhi = trk.predict(k, tc)
        cf = dPhi / (2 * np.pi)
        ph0 = Phi_hat - dPhi * tc
        # 1) score the prediction on the held-out block
        sc, ra = A.corrected_block(s, r, p, N, D_hat, cf, ph0, fs)
        rho_pred = A.coherence(sc, ra)
        row = {"k": k, "p": p, "t_s": tc, "D_hat": D_hat, "cfo_hat": cf, "pred_abs": abs(rho_pred),
               "pred_phase_err": float(np.angle(rho_pred))}
        # baselines (offline validation only): benchmark overhead, excluded from proc_ms
        if self.diagnostics:
            t_b = time.perf_counter()
            row["none_abs"] = abs(A.coherence(s[p:p + N], r[p:p + N]))
            acq = self.acq
            La = int(np.floor(acq["D"]))
            if p + La - 64 >= self.r_start and p + La + N + 64 <= p + int(np.floor(D_hat)) + N + M + 256:
                sa, ra0 = A.corrected_block(s, r, p, N, acq["D"], acq["cfo"],
                                            acq["Phi"] - 2 * np.pi * acq["cfo"] * acq["t"], fs)
                rho_const = A.coherence(sa, ra0)
                row.update(const_abs=abs(rho_const), const_phase_err=float(np.angle(rho_const)))
            t_proc += time.perf_counter() - t_b
        # 2) only now measure block k (its own data) and update the tracker; the surveillance block rotated
        #    for scoring is exactly the one the measurement needs (same CFO, phase and indices) - reused
        pa, D_meas, rho_m = _measure(s, r, fs, p, N, D_hat, cf, ph0, self.half, a=sc)
        row.update(status=pa["status"], p2f_db=pa["p2f_db"], D_meas=D_meas, innov=D_meas - D_hat,
                   oracle_abs=abs(rho_m), phase_resid=float(np.angle(rho_m)), Phi_meas=Phi_hat + float(np.angle(rho_m)))
        state = "tracking"
        step_thr = self.step_thr
        if pa["status"] == "confident":
            self.fails = 0
            if abs(row["innov"]) > step_thr:
                self.pending.append(row)
                state = "pending"
                if len(self.pending) >= self.persist:
                    pend = self.pending
                    inn = np.array([x["innov"] for x in pend])
                    if np.ptp(inn) < step_thr:
                        # the first flagged block (or the one before it) may straddle the discontinuity: size and
                        # phase jump are measured on the LAST flagged block against a prediction from older data
                        last_ = pend[-1]
                        Dc, Pc, dPc = trk.predict_clean(last_["k"], last_["t_s"], pend[0]["k"])
                        size = float(last_["D_meas"] - Dc)
                        jump = float(np.angle(np.exp(1j * (last_["Phi_meas"] - Pc))))
                        self.events.append({"type": "step", "t_first": pend[0]["t_s"], "t_detect": tc,
                                            "block_first": pend[0]["k"], "block_detect": k, "size": size,
                                            "lost_by": "surveillance" if size > 0 else "reference", "via": "innovation",
                                            **classify_step(size, jump, self.raw_per_ch, self.mix, dPc / (2 * np.pi), fs)})
                        trk.step(size, pend[0]["k"], k)
                        for x in pend[1:]:                    # pend[0] may straddle the discontinuity
                            trk.admit(x["k"], x["t_s"], x["D_meas"], x["Phi_meas"])
                        self.pending = []
                        state = "step_declared"
                    else:
                        self.pending = pend[1:]
            else:
                if self.pending:
                    self.events.append({"type": "transient", "t_first": self.pending[0]["t_s"], "t_detect": tc,
                                        "blocks": len(self.pending),
                                        "max_innov": float(max(abs(x["innov"]) for x in self.pending))})
                    self.pending = []
                trk.admit(k, tc, D_meas, row["Phi_meas"])
        else:
            self.fails += 1
            state = "measurement_failed"
            if self.fails >= self.reacq_after:
                a = A.cfo_rotate(s[p:p + N], p, cf, fs, ph0)       # phase measured relative to the prediction
                Lc = int(round(D_hat))
                if p + Lc - M >= self.r_start:
                    pr = A.peak_analysis(np.abs(A.xcorr(a, r[p + Lc - M:p + Lc + N + M], M)))
                    if pr["status"] == "confident":
                        Ln = Lc + pr["lag"]
                        tau, rho = A.frac_delay(a, r[p + Ln:p + Ln + N], fs)
                        Dc, Pc, dPc = trk.predict_clean(k, tc, k - self.fails + 1)
                        size = Ln + tau - Dc
                        jump = float(np.angle(np.exp(1j * (Phi_hat + float(np.angle(rho)) - Pc))))
                        if abs(size) > step_thr:
                            self.events.append({"type": "step", "t_first": tc - (self.fails - 1) * self.block_s,
                                                "t_detect": tc, "block_first": k - self.fails + 1, "block_detect": k,
                                                "size": float(size), "lost_by": "surveillance" if size > 0 else "reference",
                                                "via": "reacquisition",
                                                **classify_step(size, jump, self.raw_per_ch, self.mix, dPc / (2 * np.pi), fs)})
                            trk.step(size, k - self.fails + 1, k)
                            self.pending = []
                        trk.admit(k, tc, Ln + tau, Phi_hat + float(np.angle(rho)))
                        self.fails = 0
                        state = "reacquired"
        # explicit lock state: unlocked while measurements fail or a discontinuity is pending
        locked_now = state in ("tracking", "step_declared", "reacquired")
        if locked_now != self.locked:
            self.events.append({"type": "lock" if locked_now else "unlock", "t": tc, "via": state})
            self.locked = locked_now
        row["state"] = state
        row["valid"] = state == "tracking"
        row["proc_ms"] = (time.perf_counter() - t_proc) * 1e3
        if self.keep_rows:
            self.rows.append(row)
        if self.row_sink is not None:
            self.row_sink(row)
        self.n_rows += 1
        self.p += N
        self.k += 1


def interpolate_noncausal(rows, s, r, fs, N):
    """Offline (NON-causal) reference: block k corrected from measured neighbours k-1 and k+1."""
    for i in range(1, len(rows) - 1):
        a_, c_, b_ = rows[i - 1], rows[i], rows[i + 1]
        if not all(x["status"] == "confident" and x["state"] == "tracking" for x in (a_, c_, b_)):
            continue
        if b_["k"] - a_["k"] != 2:
            continue
        w = (c_["t_s"] - a_["t_s"]) / (b_["t_s"] - a_["t_s"])
        D = (1 - w) * a_["D_meas"] + w * b_["D_meas"]
        Pa, Pb = a_["Phi_meas"], b_["Phi_meas"]
        dP = (Pb - Pa) / (b_["t_s"] - a_["t_s"])
        Phi = (1 - w) * Pa + w * Pb
        sc, ra = A.corrected_block(s, r, c_["p"], N, D, dP / (2 * np.pi), Phi - dP * c_["t_s"], fs)
        rho = A.coherence(sc, ra)
        c_["interp_abs"], c_["interp_phase_err"] = abs(rho), float(np.angle(rho))


def replay(s, r, ds, dr, dsh, drh, fs, block_s, s_range, r_range, acq_s=0.5, search_s=0.02, hist_s=0.5,
           latency_blocks=0, half=64, step_thr=0.25, step_persist=2, reacq_after=2, t_end=None,
           raw_per_ch=2, mix_cycles_per_ch=0.0, retry_acquisition=False):
    """Offline replay through CausalSync over complete arrays.  Returns (rows, events, acq); lock/unlock events
    are omitted here (they are part of CausalSync.events).  By default a failed acquisition ends the replay
    (single attempt, as before); retry_acquisition=True retries on later windows like the live monitor."""
    cs = CausalSync(fs, block_s, s_range[0], r_range[0], acq_s, search_s, hist_s, latency_blocks, half, step_thr,
                    step_persist, reacq_after, raw_per_ch, mix_cycles_per_ch)
    s_end = s_range[1] if t_end is None else min(s_range[1], int(t_end * fs))
    disc = lambda lo, hi: (ds, dr, dsh, drh)                               # noqa: E731
    while cs.step(s, r, s_end, r_range[1], disc):
        if cs.acq is None and not retry_acquisition and cs.events:
            break
    interpolate_noncausal(cs.rows, s, r, fs, cs.N)
    return cs.rows, [e for e in cs.events if e["type"] not in ("lock", "unlock")], cs.acq


def score(events, truth, block_s, tol_blocks=4):
    """Match declared steps to known losses.  truth: [{"t": surveillance time of the loss, "size": +k (surveillance
    lost k channel samples) or -k (reference)}].  A detection matches if the sign agrees and its first flagged
    block starts within [t - block_s, t + tol_blocks*block_s].  Latency = end of the detecting block - t."""
    det = [e for e in events if e["type"] == "step"]
    used, matches = set(), []
    for tr in truth:
        cands = [(abs(e["t_first"] - tr["t"]), i) for i, e in enumerate(det) if i not in used
                 and np.sign(e["size"]) == np.sign(tr["size"])
                 and tr["t"] - 1.5 * block_s <= e["t_first"] <= tr["t"] + tol_blocks * block_s]
        if cands:
            i = min(cands)[1]
            used.add(i)
            e = det[i]
            matches.append({"truth_t": tr["t"], "truth_size": tr["size"], "size": e["size"], "via": e["via"],
                            "classification": e.get("classification"),
                            "size_err": e["size"] - tr["size"], "latency_s": e["t_detect"] + block_s / 2 - tr["t"]})
    tp, fp, fn = len(matches), len(det) - len(used), len(truth) - len(matches)
    return {"tp": tp, "fp": fp, "fn": fn, "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None, "matches": matches,
            "false_positives": [e for i, e in enumerate(det) if i not in used],
            "transients": [e for e in events if e["type"] == "transient"]}


def summarise(rows, events, block_s, hist_s, latency_blocks, warmin_s=1.0):
    """Steady-state metrics (rows after acquisition + warmin_s); coherent gain over all scored blocks."""
    if not rows:
        return {"blocks": 0}
    t0 = rows[0]["t_s"] + warmin_s
    R_all = [x for x in rows if x["t_s"] >= t0]
    steps = [e for e in events if e["type"] == "step"]
    excl = [(e["t_first"] - 1.5 * block_s, e["t_detect"] + 1.5 * block_s) for e in steps]
    R_trk = [x for x in R_all if x["state"] == "tracking" and not any(a <= x["t_s"] <= b for a, b in excl)]

    def stats(key, ph=None, R=None):
        R = R_all if R is None else R
        v = np.array([x[key] for x in R if key in x])
        if not len(v):
            return None
        out = {"median": float(np.median(v)), "p10": float(np.percentile(v, 10)), "min": float(v.min()), "n": int(len(v))}
        if ph:
            pe = np.array([x[ph] for x in R if key in x])
            z = v * np.exp(1j * pe)
            out.update(coherent_gain=float(abs(z.mean()) / v.mean()), phase_rms_rad=float(np.sqrt(np.mean(pe ** 2))),
                       phase_abs_p95_rad=float(np.percentile(np.abs(pe), 95)),
                       frac_phase_gt_pi2=float(np.mean(np.abs(pe) > np.pi / 2)))
        return out
    R = R_all
    inn = np.array([x["innov"] for x in R_trk if x["status"] == "confident"])
    return {"block_s": block_s, "hist_s": hist_s, "latency_blocks": latency_blocks,
            "prediction_horizon_s": block_s * (1 + latency_blocks), "blocks": len(R),
            "causal": stats("pred_abs", "pred_phase_err"), "constant": stats("const_abs", "const_phase_err"),
            "causal_tracking_only": stats("pred_abs", "pred_phase_err", R_trk),
            "blocks_in_discontinuity_episodes": len(R_all) - len([x for x in R_all if not any(a <= x["t_s"] <= b for a, b in excl)]),
            "none": stats("none_abs"), "offline_interp_noncausal": stats("interp_abs", "interp_phase_err"),
            "oracle_insample": stats("oracle_abs"),
            "innovation_rms": float(np.sqrt(np.mean(inn ** 2))) if len(inn) else None,
            "confident_fraction": float(np.mean([x["status"] == "confident" for x in R])),
            "states": {s_: sum(x["state"] == s_ for x in R) for s_ in
                       ("tracking", "pending", "step_declared", "measurement_failed", "reacquired")},
            "events": events,
            "proc_ms": {"median": float(np.median([x["proc_ms"] for x in rows])),
                        "p99": float(np.percentile([x["proc_ms"] for x in rows], 99)),
                        "realtime_fraction_median": float(np.median([x["proc_ms"] for x in rows]) / (block_s * 1e3))}}
