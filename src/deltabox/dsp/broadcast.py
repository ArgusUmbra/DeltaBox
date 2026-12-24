"""Broadcast-explanation model for passive-radar CPIs (Phase 4 Task 003B).  Offline, bounded, numpy only.

What part of the surveillance signal is explained by the MEASURED reference waveform?  The model is a small, fixed
set of physically motivated regressor families built from the aligned reference r_al (dsp/caf.py conventions), fitted
by least squares to one CPI.  Nothing in it knows about synthetic ground truth, and every family is restricted so that it
cannot represent an arbitrary Doppler-shifted component:

  static   r_al[n - k],                     k in `static_taps`
           direct path, static multipath and the direct path's own correlation sidelobes: constant over the CPI, so a
           component is explained only within the zero-Doppler resolution cell (|f| < ~1/T) of the listed delays.
  mains    r_al[n - k] exp(+-j 2 pi h f_mains (n0 + n) / fs),  h = 1..mains_h,  k in `mains_taps`
           power-line ripple that modulates the receivers (measured on hardware: lines at h x 60 Hz, 120 Hz strongest,
           mostly relative PHASE modulation of the surveillance against the reference).  f_mains is measured per CPI
           (mains_frequency) and is the only nonlinear parameter; the family explains only components within one
           Doppler cell of +-h f_mains at the listed delays.
  slow     v_j[n] r_al[n - k], v_j the DPSS sequences of time-bandwidth slow_hz * T (j >= 1; j = 0 is ~static)
           slowly varying gain of the listed paths (|f| <= slow_hz).  NOT part of the default model: at the zero-delay
           cell it is indistinguishable from a slowly moving reflector (Task 003A), so it is only used to quantify that
           ambiguity, never to explain it away.

The fit is linear in s for a fixed reference (Gram matrix from r only), so injected components obey
residual(s + a t) = residual(s) + a residual(t) exactly; ModelFit.apply(t) gives the second term.
Memory is O(chunk x K) for K regressors; the Gram matrix is accumulated over chunks.
"""
import numpy as np
from scipy.signal.windows import dpss

VERSION = "broadcast-1.0"
MAINS_NOMINAL = (50.0, 60.0)


def _column(r_ext, o, k, n0, a, b, fs, mod_hz=0.0, env=None):
    x = np.asarray(r_ext[o - k + a:o - k + b]).astype(np.complex128)
    if mod_hz:
        x = x * np.exp(2j * np.pi * mod_hz * (n0 + np.arange(a, b)) / fs)
    if env is not None:
        x = x * env[a:b]
    return x


class BroadcastModel:
    """Fixed regressor set for one CPI (reference only).  `spec` lists (family, k, h, sign, j) per column."""

    def __init__(self, r_ext, o, N, fs, n0=0, static_taps=tuple(range(-16, 65)), mains_hz=None, mains_h=0,
                 mains_taps=(0,), slow_hz=0.0, slow_taps=(0,), load=1e-6, chunk=1 << 15):
        self.r_ext, self.o, self.N, self.fs, self.n0 = r_ext, o, N, fs, n0
        self.load, self.chunk = load, chunk
        spec = [("static", int(k), 0, 0, 0) for k in static_taps]
        if mains_h and mains_hz:
            spec += [("mains", int(k), h, sg, 0) for h in range(1, mains_h + 1) for sg in (1, -1) for k in mains_taps]
        self.V = None
        if slow_hz > 0:
            nw = slow_hz * N / fs
            nv = max(1, int(np.floor(2 * nw)))
            self.V = dpss(N, nw, nv) * np.sqrt(N) if nv > 1 else None
            if self.V is not None:
                spec += [("slow", int(k), 0, 0, j) for j in range(1, nv) for k in slow_taps]
        ks = [c[1] for c in spec]
        if max(ks) > o or o - min(ks) + N > len(r_ext):
            raise ValueError("aligned reference does not cover the model taps")
        self.spec, self.mains_hz = spec, mains_hz
        self.cfg = {"version": VERSION, "static_taps": [min(static_taps), max(static_taps)] if static_taps else None,
                    "mains_hz": mains_hz, "mains_h": mains_h if mains_hz else 0, "mains_taps": list(mains_taps),
                    "slow_hz": slow_hz, "slow_taps": list(slow_taps) if slow_hz else [], "load": load, "K": len(spec)}
        K = len(spec)
        G = np.zeros((K, K), np.complex128)
        for a in range(0, N, chunk):
            M = self._M(a, min(N, a + chunk))
            G += M.conj().T @ M
        self.G_raw = G
        self.Gl = G + load * float(np.real(np.trace(G))) / K * np.eye(K)
        self.cond = float(np.linalg.cond(self.Gl))

    def _M(self, a, b):
        """Regressor matrix rows [a, b) (columns in self.spec order), built without per-column copies: static
        columns are a reversed sliding window over one reference slice, mains columns use a phasor recurrence."""
        o, r_ext = self.o, self.r_ext
        if not hasattr(self, "_plan"):
            ks = [c[1] for c in self.spec]
            self._kmin, self._kmax = min(ks), max(ks)
            self._plan = True
        kmin, kmax = self._kmin, self._kmax
        seg = np.asarray(r_ext[o - kmax + a:o - kmin + b]).astype(np.complex128)
        win = np.lib.stride_tricks.sliding_window_view(seg, kmax - kmin + 1)       # win[i, j] = r_al[a+i-kmax+j]
        out = np.empty((b - a, len(self.spec)), np.complex128)
        cache = {}
        for ci, (fam, k, h, sg, j) in enumerate(self.spec):
            col = win[:, kmax - k]                                              # r_al[n - k]
            if fam == "static":
                out[:, ci] = col
            elif fam == "mains":
                key = (h, sg)
                if key not in cache:
                    if (1, sg) not in cache:
                        cache[(1, sg)] = np.exp(sg * 2j * np.pi * self.mains_hz * (self.n0 + np.arange(a, b)) / self.fs)
                    if key not in cache:
                        cache[key] = cache[(h - 1, sg)] * cache[(1, sg)]
                out[:, ci] = col * cache[key]
            else:
                out[:, ci] = col * self.V[j][a:b]
        return out

    def fit(self, s):
        """Least-squares weights for surveillance s (length N) -> ModelFit."""
        s = np.asarray(s)
        if len(s) != self.N:
            raise ValueError("signal length differs from the model's CPI")
        h = np.zeros(len(self.spec), np.complex128)
        for a in range(0, self.N, self.chunk):
            b = min(self.N, a + self.chunk)
            h += self._M(a, b).conj().T @ s[a:b].astype(np.complex128)
        return ModelFit(self, np.linalg.solve(self.Gl, h), s)


class ModelFit:
    """Fitted model: residual, per-family explained power and the parameters as measurements."""

    def __init__(self, model, w, s):
        self.model, self.w = model, w
        m = model
        fams = sorted({c[0] for c in m.spec})
        self.e = np.empty(m.N, np.complex64)
        part = {f: 0.0 for f in fams}
        es = 0.0
        sr = rr = 0.0
        ra = np.asarray(m.r_ext[m.o:m.o + m.N])
        for a in range(0, m.N, m.chunk):
            b = min(m.N, a + m.chunk)
            M = m._M(a, b)
            x = s[a:b].astype(np.complex128)
            self.e[a:b] = x - M @ w
            es += float(np.sum(np.abs(x) ** 2))
            rc = ra[a:b].astype(np.complex128)
            sr += np.vdot(rc, x)
            rr += float(np.sum(np.abs(rc) ** 2))
            for f in fams:
                sel = [i for i, c in enumerate(m.spec) if c[0] == f]
                part[f] += float(np.sum(np.abs(M[:, sel] @ w[sel]) ** 2))
        ee = float(np.sum(np.abs(self.e.astype(np.complex128)) ** 2))
        self.Es, self.Ee = es, ee
        self.g_direct = complex(sr / max(rr, 1e-300))         # direct-path gain (projection on r_al): identifiable
        self.info = {"suppression_db": float(10 * np.log10(es / max(ee, 1e-300))), "cond": m.cond, "K": len(m.spec),
                     "explained_fraction": 1.0 - ee / es,
                     "family_power_db_rel_s": {f: float(10 * np.log10(max(p, 1e-300) / es)) for f, p in part.items()}}

    def apply(self, t):
        """Residual of an added component t under the SAME weights' operator: t - P t (P = projection on the model
        span with this CPI's Gram matrix).  Linear: residual(s + t) = residual(s) + apply(t)."""
        m = self.model
        t = np.asarray(t)
        h = np.zeros(len(m.spec), np.complex128)
        for a in range(0, m.N, m.chunk):
            b = min(m.N, a + m.chunk)
            h += m._M(a, b).conj().T @ t[a:b].astype(np.complex128)
        wt = np.linalg.solve(m.Gl, h)
        out = np.empty(m.N, np.complex64)
        for a in range(0, m.N, m.chunk):
            b = min(m.N, a + m.chunk)
            out[a:b] = t[a:b].astype(np.complex128) - m._M(a, b) @ wt
        return out

    def mains_lines(self):
        """Fitted mains-line amplitudes (dB relative to the direct-path gain) per harmonic and sign, summed over the
        mains taps.  (Individual static tap weights are NOT identifiable for a band-limited reference; the mains lines
        at the listed taps are, because their regressors are Doppler-shifted away from every static column.)"""
        m = self.model
        out = {}
        for i, c in enumerate(m.spec):
            if c[0] == "mains":
                key = f"{c[3] * c[2]:+d}"
                out[key] = out.get(key, 0.0) + float(np.abs(self.w[i] / self.g_direct) ** 2)
        return {k: float(10 * np.log10(max(v, 1e-30))) for k, v in out.items()}


def relative_residual(e, r_ext, o, s):
    """q[n] = e[n] / (g r_al[n]): the residual relative to the direct path (constant-envelope reference), so
    multiplicative impairments of the direct path appear as q's spectrum (real part ~ gain, imaginary ~ phase)."""
    N = len(s)
    ra = np.asarray(r_ext[o:o + N]).astype(np.complex128)
    g = np.vdot(ra, np.asarray(s).astype(np.complex128)) / np.vdot(ra, ra)
    return np.asarray(e).astype(np.complex128) / (g * np.where(np.abs(ra) > 0, ra, 1.0))


def mains_frequency(q, n0, fs, nominal=MAINS_NOMINAL, harmonic=2, span_hz=0.4, step_hz=0.002, dec=64):
    """Power-line frequency from the strongest even harmonic of the relative residual q (zoom DFT after decimation).
    Returns (f_mains or None, info).  None when neither nominal grid shows a line 10 dB over the neighbourhood."""
    q = np.asarray(q)
    m = len(q) // dec * dec
    qd = q[:m].reshape(-1, dec).mean(1)                    # boxcar decimation: 8 kHz for 512 kS/s, ample for <= 1 kHz
    td = (n0 + dec * np.arange(len(qd)) + (dec - 1) / 2) / fs
    w = np.hanning(len(qd))
    best = {}
    for f0 in nominal:
        fc = harmonic * f0
        grid = np.arange(fc - span_hz, fc + span_hz + step_hz / 2, step_hz)
        v = np.abs(np.exp(-2j * np.pi * np.outer(grid, td)) @ (w * qd)) ** 2
        g = max(1.5, 4.0 / (td[-1] - td[0]))              # beyond the Hann main lobe (+-2/T) with margin
        side = np.concatenate([np.arange(fc - g - 12.0, fc - g, 0.25), np.arange(fc + g, fc + g + 12.0, 0.25)])
        vs = np.abs(np.exp(-2j * np.pi * np.outer(side, td)) @ (w * qd)) ** 2
        best[f0] = (float(grid[np.argmax(v)] / harmonic), float(10 * np.log10(v.max() / np.median(vs))))
    f0 = max(best, key=lambda k: best[k][1])
    f, snr = best[f0]
    info = {"nominal_hz": f0, "line_to_neighbourhood_db": snr, "candidates": best}
    return (f if snr >= 10.0 else None), info


def colour_factor(x, y, fs, nperseg=4096):
    """Variance inflation of a cross-correlation sum of two INDEPENDENT coloured signals relative to white ones:
    n_bins * sum(Sx Sy) / (sum Sx sum Sy).  The white-noise CAF floor 1/N_eff must be multiplied by this for
    band-limited channels (it is 1 for white signals)."""
    from scipy import signal
    _, sx = signal.welch(x, fs, nperseg=nperseg, return_onesided=False, detrend=False)
    _, sy = signal.welch(y, fs, nperseg=nperseg, return_onesided=False, detrend=False)
    return float(len(sx) * np.sum(sx * sy) / (np.sum(sx) * np.sum(sy)))


def delay_background(power, freqs, f_excl=5.0):
    """Time-local adaptive background per delay: median / ln 2 of |chi|^2 over |f| >= f_excl in each delay row (the
    mean of an exponential variable).  Shape (n_tau,)."""
    m = np.abs(freqs) >= f_excl
    return np.median(power[:, m], 1) / np.log(2)


# ------------------------------------------------------------------ batch-domain CAF (same conventions as dsp/caf.py)
def caf_batches(x, r_ext, o, taus, L=256):
    """Integrate-and-dump products Y[tau, b] = sum_{n in batch b} x[n] conj(r_al[n - tau]) (caf.caf's first stage)."""
    x = np.asarray(x)
    N = len(x)
    if N % L:
        raise ValueError(f"CPI length {N} is not a whole number of {L}-sample batches")
    nb = N // L
    taus = np.asarray(taus, int)
    rc = np.conj(np.asarray(r_ext[o - taus.max():o - taus.min() + N]).astype(np.complex128))
    x = x.astype(np.complex128)
    Y = np.empty((len(taus), nb), np.complex128)
    for i, t in enumerate(taus):
        a = taus.max() - t
        Y[i] = (x * rc[a:a + N]).reshape(nb, L).sum(1)
    return Y


def lag_products(r_ext, o, N, taus, k, L=256):
    """A_k[tau, b] = sum_{n in b} r_al[n - k] conj(r_al[n - tau]): the batch-level self-ambiguity of the reference
    anchored at delay k (A_k[k, b] = batch energy).  A component c(n) r_al[n - k] with c constant over a batch
    contributes c_b A_k[tau, b] to every delay row of the CAF batches."""
    return caf_batches(np.asarray(r_ext[o - k:o - k + N]), r_ext, o, taus, L)


def batches_to_map(Y, Es, Er, fs, L=256, win="hann", fmax=50.0, pad=4, n0=0):
    """Second stage of caf.caf: window over batches, zero-padded FFT, phase referred to absolute time, normalised by
    sqrt(Es Er) (Es, Er window-weighted energies as in caf.caf).  Returns (chi [tau, f], freqs)."""
    from scipy import fft as sfft
    from .caf import window
    nb = Y.shape[1]
    w = window(win, nb)
    nfft = sfft.next_fast_len(pad * nb)
    F = sfft.fftshift(sfft.fft(Y * w, nfft, axis=1), axes=1)
    freqs = sfft.fftshift(sfft.fftfreq(nfft, L / fs))
    F *= np.exp(-2j * np.pi * freqs * (n0 + (L - 1) / 2) / fs)
    sel = np.abs(freqs) <= fmax
    return F[:, sel] / np.sqrt(max(Es * Er, 1e-300)), freqs[sel]


def window_energy(x, L=256, win="hann"):
    from .caf import window
    x = np.asarray(x)
    return float(np.sum(window(win, len(x) // L) * (np.abs(x.astype(np.complex128)) ** 2).reshape(-1, L).sum(1)))


def effective_band(band_hz, T):
    """Cleaning / slow band never narrower than the Hann Doppler main lobe 2/T (a narrower band is not resolvable)."""
    return max(float(band_hz), 2.0 / T)


def _slepian_projector(nb, band_hz, fs, L):
    """Orthonormal DPSS basis (nb x J), J = floor(2 NW) + 1, of sequences band-limited to |nu| <= band_hz at the
    batch rate fs / L (band_hz is first widened to the Doppler main lobe, effective_band)."""
    T = nb * L / fs
    nw = effective_band(band_hz, T) * T
    J = int(np.floor(2 * nw)) + 1
    return dpss(nb, nw, J).T


def _parent_operator(G, V, rot, load=1e-6):
    """Least-squares estimator of band-limited parent gains c_b = rot_b * V_b beta from parent-row batch data
    y_b = G_b c_b over the WHOLE CPI (one normal-equation solve, K*J unknowns).  Returns a function y -> c [b, K]."""
    nb, K, _ = G.shape
    J = V.shape[1]
    W = V * rot                                                     # [b, J] (modulated basis)
    GhG = np.einsum("bik,bil->bkl", G.conj(), G)                    # [b, K, K]
    H = np.einsum("bkl,bj,bm->kjlm", GhG, W.conj(), W).reshape(K * J, K * J)
    H += load * np.real(np.trace(H)) / (K * J) * np.eye(K * J)
    Hinv = np.linalg.inv(H)

    def apply(y):                                                   # y [b, K]
        rhs = np.einsum("bik,bi,bj->kj", G.conj(), y, W.conj()).reshape(K * J)
        beta = (Hinv @ rhs).reshape(K, J)
        return W @ beta.T                                           # [b, K]
    return apply


def parent_clean(Y, r_ext, o, N, taus, parents=(-1, 0, 1), band_hz=3.0, L=256, fs=512_000, f_center=0.0, A=None):
    """Leakage model of a 'parent' component group (default: zero delay, residual synchronisation wander).  The
    content of the parent delays (gain, phase and timing wander of the direct path that the per-CPI sync model leaves)
    is modelled as band-limited complex gains c_k(t), |nu - f_center| <= band_hz (Slepian basis), fitted by least
    squares to the parent-row batches over the whole CPI (y_b = G_b c_b, G_b = batch Gram matrix of the shifted
    reference).  Its spread over every other delay through the MEASURED reference lag products is then predicted:
    pred[tau, b] = sum_k c_k,b A_k[tau, b].
    (A per-batch solve c_b = G_b^-1 y_b is ill-posed - adjacent-lag regressors of a band-limited FM reference are
    nearly collinear over a 0.5 ms batch - and CREATED symmetric artefacts in Task 003B: (+-3, +-35.6 Hz) at 26 dB in a
    pure-FM synthetic scene.  The whole-CPI fit averages the noise instead of amplifying it.)
    band_hz = None: full batch-rate content with the per-batch solve (diagnostic only).
    A: precomputed lag products {k: A_k}.  Returns (Y - pred, pred, retention_db[tau]) - the predicted loss of a
    zero-Doppler component at each delay through its own leakage into the parent estimate (self_retention, reference
    only).  Parent rows are the input of the model, not explained by it: callers keep the uncleaned rows there."""
    taus = list(taus)
    idx = [taus.index(k) for k in parents]
    A = A or {k: lag_products(r_ext, o, N, taus, k, L) for k in parents}
    nb = Y.shape[1]
    G = np.empty((nb, len(parents), len(parents)), np.complex128)
    for a, _ in enumerate(parents):
        for b, kb in enumerate(parents):
            G[:, a, b] = A[kb][idx[a]]
    if band_hz:
        V = _slepian_projector(nb, band_hz, fs, L)
        rot = np.exp(2j * np.pi * f_center * (np.arange(nb) + 0.5) * L / fs)[:, None]
        est = _parent_operator(G, V, rot)
    else:
        est = lambda y: np.linalg.solve(G, y[..., None])[..., 0]
    c = est(Y[idx].T)
    pred = np.zeros_like(Y)
    for j, k in enumerate(parents):
        pred += c[:, j][None, :] * A[k]
    return Y - pred, pred, self_retention(A, idx, parents, est)


def self_retention(A, idx, parents, est, win="hann"):
    """Predicted retention (dB) of a zero-Doppler component r_al[n - tau] under parent cleaning, per delay row, from
    the reference only: its parent-row batches are conj(A_k[tau, b]); the same estimator gives its parent gains and
    the predicted share at its own row, so the zero-Doppler residual is sum_b w_b (E_b - pred_b) against
    sum_b w_b E_b.  Components at |f| beyond the cleaning band lose much less (measured by injection).  0 dB = untouched."""
    from .caf import window
    first = next(iter(A.values()))
    nb = first.shape[1]
    w = window(win, nb)
    e = np.real(A[parents[0]][idx[0]])
    ref = np.sum(w * e)
    out = np.empty(first.shape[0])
    for t in range(first.shape[0]):
        yp = np.stack([np.conj(A[k][t]) for k in parents], 1)
        cb = est(yp)
        pred = np.sum(cb * np.stack([A[k][t] for k in parents], 1), 1)
        out[t] = 10 * np.log10(max(abs(np.sum(w * (e - pred))) ** 2, 1e-30) / ref ** 2)
    return out
