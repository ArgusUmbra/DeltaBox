"""RF settling measurement from a continuous IQ stream ("spectral fingerprint" method).

Question answered: after rtlsdr_set_center_freq(A -> B), when do delivered
samples stop looking like A, and when do they become indistinguishable from
steady-state B?

Method
------
1. Time model.  Each USB callback k delivers a buffer ending at sample n_k and
   arrives at host time t_k = P(n_k) + L_k, where P is the production time and
   L_k >= L_min the delivery latency.  min_k(t_k - n_k/fs) over a local window
   estimates T0 + L_min, so the estimated production time of any sample is
   late by L_min (unknown, >= 0).  Settle times measured from the command are
   therefore *conservative* (over-estimates) by L_min.  Sample loss inside the
   local window appears as "drift" and is reported per retune.
2. Features.  Frames of ~0.5 ms; each frame's log power spectrum (Welch, Hann,
   DC bin and outer 10 % of each edge removed).
3. References.  Mean log-PSD of the last `ref_fraction` (at most ref_max_s)
   of the previous dwell (= A, before the command) and of the current dwell
   (= B, before the next command).  For dwells longer than search_s+ref_max_s,
   B is taken from [return+search_s, return+search_s+ref_max_s] and settling is
   only searched up to return+search_s: the claim verified is "settled within
   search_s of the API return".  Thresholds come from the spread of reference frames about their
   own mean (split-half, so a frame is never compared with a mean it is in).
4. Classification is RELATIVE: score = dist(frame, A) - dist(frame, B);
   frame ~ B if score > 0 AND dist(frame, B) <= abs_factor * thr_B (loose
   sanity bound that rejects transients resembling neither).  (v1 used absolute thresholds from the reference
   spread; on real broadcasts that falsely rejected valid frames because FM
   programme modulation is non-stationary over tens of ms - see
   reports/baseline_results.md.  Absolute distances are still reported.)
   t_old_last  = last frame closer to A
   t_valid     = end of the last run of >= `min_bad_run` consecutive non-B
                 frames before the B reference region
   glitch      = frames far from both references (> abs_factor x both thresholds)
5. Indeterminate unless both reference sets separate: >= 98 % of B-reference
   frames score > 0 and >= 98 % of A-reference frames score < 0 (e.g. two
   noise-only windows, or 10 kHz steps the 8 kHz bins cannot resolve).
6. Frequency alignment (independent check): 2 ms frames, ~1 kHz bins; the
   circular shift maximising correlation with the B reference.  t_freq =
   end of the last run of >= 2 frames with |shift| > freq_tol_hz.
"""
import numpy as np


def u8_to_complex(raw):
    a = raw.astype(np.float32) - 127.4
    return (a[0::2] + 1j * a[1::2]).astype(np.complex64)


class TimeModel:
    def __init__(self, cb_bytes, cb_time, rate, window_s=0.25):
        self.n_end = cb_bytes / 2.0
        self.t = cb_time
        self.rate = rate
        self.off = cb_time - self.n_end / rate
        self.w = window_s

    def local(self, t):
        m = (self.t > t - self.w) & (self.t < t + self.w)
        if m.sum() < 4:
            return None
        before = m & (self.t <= t)
        after = m & (self.t > t)
        t0 = float(self.off[m].min())
        drift = (float(self.off[after].min() - self.off[before].min())
                 if before.any() and after.any() else float("nan"))
        jitter = float(np.median(self.off[m]) - t0)
        return t0, drift, jitter

    def sample_at(self, t, t0):
        return (t - t0) * self.rate

    def time_of(self, n, t0):
        return t0 + n / self.rate


def frame_logpsd(x, start, nframes, frame_len, nfft):
    seg = x[start:start + nframes * frame_len]
    nframes = len(seg) // frame_len
    if nframes <= 0:
        return np.zeros((0, nfft)), np.zeros(0)
    seg = seg[:nframes * frame_len].reshape(nframes, frame_len // nfft, nfft)
    win = np.hanning(nfft).astype(np.float32)
    spec = np.fft.fftshift(np.fft.fft(seg * win, axis=2), axes=2)
    p = (np.abs(spec) ** 2).mean(axis=1)
    keep = np.ones(nfft, bool)
    keep[nfft // 2] = False                       # DC bin
    edge = int(nfft * 0.1)
    keep[:edge] = False
    keep[nfft - edge:] = False
    power = p.sum(axis=1)
    return 10 * np.log10(p[:, keep] + 1e-6), power


def _dist(L, ref):
    return np.sqrt(np.mean((L - ref) ** 2, axis=1))


def _last_run_end(bad, min_run):
    last, run = None, 0
    for k in range(len(bad)):
        run = run + 1 if bad[k] else 0
        if run >= min_run:
            last = k
    return last


def freq_alignment(x, n0, n1, nb0, nb1, rate, frame_s=2e-3, max_shift_hz=60_000):
    """Per-frame spectral shift (Hz) of x[n0:n1] relative to the mean spectrum of x[nb0:nb1]."""
    nfft = 1 << int(round(np.log2(rate * frame_s / 2)))      # ~1 kHz bins, 2 sub-blocks per frame
    flen = 2 * nfft
    win = np.hanning(nfft)

    def lp(seg):
        s = seg[:len(seg) // nfft * nfft].reshape(-1, nfft) * win
        return np.log10((np.abs(np.fft.fftshift(np.fft.fft(s, axis=1), axes=1)) ** 2).mean(0) + 1e-6)

    ref = lp(x[nb0:nb1])
    kmax = int(max_shift_hz / (rate / nfft))
    e = int(nfft * 0.15)
    r = ref[e:-e] - ref[e:-e].mean()
    shifts, corrs, ends = [], [], []
    for s in range(n0, n1 - flen, flen):
        p = lp(x[s:s + flen])
        best, bk = -2, 0
        for k in range(-kmax, kmax + 1):
            q = np.roll(p, k)[e:-e]
            q = q - q.mean()
            c = float(np.dot(q, r) / (np.linalg.norm(q) * np.linalg.norm(r) + 1e-12))
            if c > best:
                best, bk = c, k
        shifts.append(-bk * rate / nfft); corrs.append(best); ends.append(s + flen)
    return np.array(shifts), np.array(corrs), np.array(ends), rate / nfft


def analyze_retunes(raw_u8, cb_bytes, cb_time, rate, rows, frame_s=0.5e-3, nfft=None,
                    ref_fraction=0.4, min_ref_frames=16, min_bad_run=2, pre_s=0.005, pct=99.0,
                    abs_factor=2.0, ref_max_s=0.100, search_s=0.150):
    """One result dict per retune in rows (rows must be in time order, from one device)."""
    x = u8_to_complex(raw_u8)
    tm = TimeModel(cb_bytes.astype(float), cb_time, rate)
    frame_len = int(round(rate * frame_s))
    nfft = nfft or (256 if frame_len >= 1024 else 128)
    frame_len = frame_len // nfft * nfft
    fdur = frame_len / rate
    out = []
    for i in range(1, len(rows) - 1):
        prev, r, nxt = rows[i - 1], rows[i], rows[i + 1]
        res = {"seq": r["seq"], "test": r["test"], "from_hz": r["from_hz"], "to_hz": r["to_hz"],
               "step_hz": r["step_hz"], "api_ms": r["api_ms"], "pll_not_locked": r["pll_not_locked"],
               "frame_ms": fdur * 1e3}
        loc = tm.local(r["t_start"])
        if loc is None:
            res["status"] = "no_timeline"; out.append(res); continue
        t0, drift, jitter = loc
        res["drift_ms"], res["latency_spread_ms"] = drift * 1e3, jitter * 1e3
        dwell_a = r["t_start"] - prev["t_end"]
        dwell_b = nxt["t_start"] - r["t_end"]
        # references are kept local in time: long dwells (hybrid windows last >1 s) would otherwise
        # compare frames with spectra recorded a second later, after programme/fading changes
        ra0 = r["t_start"] - min(ref_fraction * dwell_a, ref_max_s)
        if dwell_b > search_s + ref_max_s:
            rb0, rb1 = r["t_end"] + search_s, r["t_end"] + search_s + ref_max_s
        else:
            rb0, rb1 = nxt["t_start"] - ref_fraction * dwell_b, nxt["t_start"]
        n_a0 = int(tm.sample_at(ra0, t0)); n_a1 = int(tm.sample_at(r["t_start"], t0))
        n_b0 = int(tm.sample_at(rb0, t0)); n_b1 = int(tm.sample_at(rb1, t0))
        n_s0 = int(tm.sample_at(r["t_start"] - pre_s, t0))
        if n_a0 < 0 or n_b1 > len(x):
            res["status"] = "outside_capture"; out.append(res); continue
        LA, _ = frame_logpsd(x, n_a0, (n_a1 - n_a0) // frame_len, frame_len, nfft)
        LB, PB = frame_logpsd(x, n_b0, (n_b1 - n_b0) // frame_len, frame_len, nfft)
        if len(LA) < min_ref_frames or len(LB) < min_ref_frames:
            res["status"] = "dwell_too_short"; out.append(res); continue
        res["a_rms"] = float(np.sqrt(np.mean(np.abs(x[n_a0:n_a1]) ** 2) / 2))   # per I/Q component, same scale as byte RMS
        res["b_rms"] = float(np.sqrt(np.mean(np.abs(x[n_b0:n_b1]) ** 2) / 2))
        mA, mB = LA[0::2].mean(0), LB[0::2].mean(0)
        thrA = np.percentile(_dist(LA[1::2], mA), pct)
        thrB = np.percentile(_dist(LB[1::2], mB), pct)
        sep = float(np.sqrt(np.mean((mA - mB) ** 2)))
        res.update(thr_a_db=float(thrA), thr_b_db=float(thrB), ref_sep_db=sep)
        # separability gate: each reference set must sit clearly on its own side
        b_side = float(np.mean(_dist(LB, mA) - _dist(LB, mB) > 0))
        a_side = float(np.mean(_dist(LA, mA) - _dist(LA, mB) < 0))
        res.update(ref_b_correct=b_side, ref_a_correct=a_side)
        if b_side < 0.98 or a_side < 0.98:
            res["status"] = "indeterminate"; out.append(res); continue
        L, P = frame_logpsd(x, n_s0, (n_b0 - n_s0) // frame_len, frame_len, nfft)
        if not len(L):
            res["status"] = "dwell_too_short"; out.append(res); continue
        dA, dB = _dist(L, mA), _dist(L, mB)
        isB = (dA - dB > 0) & (dB <= abs_factor * thrB)
        glitch = (dA > abs_factor * thrA) & (dB > abs_factor * thrB)
        tf = np.array([tm.time_of(n_s0 + (k + 1) * frame_len, t0) for k in range(len(L))])  # frame end times
        # frames classed as B well before the command mean the method cannot be trusted here
        early_b = isB[tf < r["t_start"] - fdur]
        if len(early_b) and early_b.mean() > 0.1:
            res["status"] = "indeterminate_early_b"; out.append(res); continue
        k_bad = _last_run_end(~isB, min_bad_run)
        t_valid = tf[0] - fdur if k_bad is None else tf[k_bad]
        a_idx = np.nonzero(~isB & (tf <= t_valid))[0]
        t_old_last = tf[a_idx[np.nonzero(~glitch[a_idx])[0][-1]]] if len(a_idx) and (~glitch[a_idx]).any() else None
        g_idx = np.nonzero(glitch)[0]
        # independent frequency-alignment check from the command start: 10 ms running mean of
        # per-frame shifts, tolerance from the shift scatter inside the B reference region
        sh, co, ends, binhz = freq_alignment(x, int(tm.sample_at(r["t_start"], t0)), n_b0, n_b0, n_b1, rate)
        # out-of-sample scatter: second half of the B reference against the first half's spectrum
        n_bm = (n_b0 + n_b1) // 2
        sh_ref, _, _, _ = freq_alignment(x, n_bm, n_b1, n_b0, n_bm, rate)
        nav = 5
        sig = float(np.std(sh_ref)) if len(sh_ref) > 3 else float("nan")
        ftol = max(2_000.0, 3 * sig / np.sqrt(nav)) if np.isfinite(sig) else float("nan")
        t_freq = None
        if len(sh) >= nav and np.isfinite(ftol):
            avg = np.convolve(sh, np.ones(nav) / nav, mode="valid")      # avg[i] covers frames i..i+nav-1
            k_f = _last_run_end(np.abs(avg) > ftol, 1)
            t_freq = tm.time_of(ends[k_f + nav - 1], t0) if k_f is not None else r["t_start"]
        res.update(freq_tol_hz=ftol, freq_ref_sigma_hz=sig)
        pref = PB.mean()
        res.update(status="ok",
                   valid_from_start_ms=(t_valid - r["t_start"]) * 1e3,
                   valid_from_end_ms=(t_valid - r["t_end"]) * 1e3,
                   old_last_from_start_ms=(t_old_last - r["t_start"]) * 1e3 if t_old_last is not None else None,
                   gap_ms=(t_valid - t_old_last) * 1e3 if t_old_last is not None else None,
                   glitch_frames=int(len(g_idx)),
                   glitch_span_ms=float((tf[g_idx[-1]] - tf[g_idx[0]] + fdur) * 1e3) if len(g_idx) else 0.0,
                   freq_aligned_from_start_ms=(t_freq - r["t_start"]) * 1e3 if t_freq is not None else None,
                   freq_aligned_from_end_ms=(t_freq - r["t_end"]) * 1e3 if t_freq is not None else None,
                   freq_resid_hz_median=float(np.median(sh[-10:])) if len(sh) >= 10 else None,
                   min_power_db=float(10 * np.log10(P.min() / pref + 1e-12)),
                   dwell_b_ms=dwell_b * 1e3)
        out.append(res)
    return out
