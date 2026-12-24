"""Passive-radar cross-ambiguity function and direct-path / clutter cancellation (Phase 4 Task 003A).
Offline, bounded, portable (numpy only).  Inputs are ALIGNED channel signals for one coherent processing interval
(CPI) - see analysis/radar_input.py for how they are built from the Phase 3 synchronisation rows.

Conventions (all functions, tests and reports):
  s[n]      corrected surveillance, n = 0..N-1 (CPI-relative; n0 = absolute surveillance channel index of s[0])
  r_al[m]   aligned reference: the direct-path component of s is s[n] ~ g r_al[n] (Phase 3: r_al[m] = r[m + D]).
            It is passed as r_ext with offset o:  r_al[m] = r_ext[m + o],  defined for m in [-o, N + tail).
  CAF       chi(tau, f) = sum_n w(n) s[n] conj(r_al[n - tau]) exp(-j 2 pi f (n0 + n) / fs)
  delay     tau in channel samples (1 / fs = 1.953 us at 512 kS/s).  tau > 0: the echo arrives LATER than the
            direct path, i.e. bistatic excess path  dL = R_tx->target + R_target->rx - L_baseline = c tau / fs > 0.
            Physical echoes have tau >= 0; tau < 0 is a control region (only sidelobes, noise or alignment error).
  Doppler   f > 0: the echo's carrier phase ADVANCES relative to the direct path, s contains
            a r_al[n - tau] exp(+j 2 pi f n / fs); that is a DECREASING excess path (closing):
            f = -(1/lambda) d(dL)/dt.  A component a r_al[n - tau0] exp(j 2 pi f0 n / fs) peaks at (tau0, f0).
  Normalisation  chi_n = chi / sqrt(Es Er), Es = sum w |s|^2, Er = sum w |r_al|^2: s = r_al gives |chi_n(0,0)| = 1;
            independent white s and r give E|chi_n|^2 = 1/N_eff, N_eff = (sum w)^2 / sum w^2  (the noise floor).
Implementation: integrate-and-dump per delay ('batches' of L samples), window over batches, zero-padded FFT.
The batch sum attenuates Doppler f by |sinc|-type droop D(f) = |sin(pi f L/fs) / (L sin(pi f/fs))|; maps are
limited to |f| <= fmax and the droop at fmax is reported (L = 256, fmax = 50 Hz: 0.9990).
Nothing here interpolates across missing samples: callers pass only contiguous, validated CPIs.
"""
import hashlib
import json

import numpy as np
from scipy import fft as sfft, signal

VERSION = "caf-1.0"


def window(name, n):
    if name in (None, "rect", "boxcar"):
        return np.ones(n)
    return signal.get_window(name, n, fftbins=False)


def droop(f, L, fs):
    f = np.asarray(f, float)
    x = np.pi * f / fs
    with np.errstate(invalid="ignore", divide="ignore"):
        d = np.abs(np.sin(L * x) / (L * np.sin(x)))
    return np.where(np.abs(x) < 1e-15, 1.0, d)


def caf(s, r_ext, o, taus, fs, L=256, win="hann", fmax=50.0, pad=4, n0=0):
    """Cross-ambiguity map over integer delays `taus` (each needs o >= tau and o - tau + N <= len(r_ext)).
    N must be a whole number of batches (CPIs are built from whole 50 ms blocks); a partial batch is an error,
    never silently dropped.  Returns dict with chi (normalised complex, [tau, f]), power_db, freqs, metadata."""
    s = np.asarray(s)
    N = len(s)
    if N % L:
        raise ValueError(f"CPI length {N} is not a whole number of {L}-sample batches")
    taus = np.asarray(taus, int)
    if taus.max() > o or o - taus.min() + N > len(r_ext):
        raise ValueError("aligned reference does not cover the requested delays")
    nb = N // L
    w = window(win, nb)
    Y = np.empty((len(taus), nb), np.complex128)
    for i, t in enumerate(taus):
        x = s * np.conj(r_ext[o - t:o - t + N])
        Y[i] = x.reshape(nb, L).sum(1, dtype=np.complex128)
    es = float(np.sum(w * (np.abs(s.astype(np.complex128)) ** 2).reshape(nb, L).sum(1)))
    ra = np.asarray(r_ext[o:o + N]).astype(np.complex128)
    er = float(np.sum(w * (np.abs(ra) ** 2).reshape(nb, L).sum(1)))
    nfft = sfft.next_fast_len(pad * nb)
    F = sfft.fftshift(sfft.fft(Y * w, nfft, axis=1), axes=1)
    fb = fs / L
    freqs = sfft.fftshift(sfft.fftfreq(nfft, 1 / fb))
    # FFT phase reference is the centre of batch 0; refer it to absolute sample time (provenance only)
    F *= np.exp(-2j * np.pi * freqs * (n0 + (L - 1) / 2) / fs)
    sel = np.abs(freqs) <= fmax
    chi = F[:, sel] / np.sqrt(max(es * er, 1e-300))
    p = np.abs(chi) ** 2
    n_eff = float(np.sum(w) ** 2 / np.sum(w ** 2)) * L
    return {"chi": chi, "power": p, "power_db": 10 * np.log10(np.maximum(p, 1e-30)), "taus": taus,
            "freqs": freqs[sel], "fs": fs, "L": L, "win": win, "N": N, "n0": int(n0), "n_eff": n_eff,
            "floor_theory_db": float(-10 * np.log10(n_eff)), "doppler_bin_hz": fb / nb,
            "doppler_res_hz": fs / N, "doppler_ambiguity_hz": fb / 2, "droop_at_fmax": float(droop(fmax, L, fs)),
            "Es": es, "Er": er}


def _segments(N, seg):
    if seg is None or seg >= N:
        return [(0, N)]
    if N % seg:
        raise ValueError(f"CPI length {N} is not a whole number of {seg}-sample cancellation segments")
    return [(a, a + seg) for a in range(0, N, seg)]


class Canceller:
    """Least-squares clutter cancellation: e = s - R w with R[:, i] = r_al[n - taps[i]] (zero-Doppler, multi-delay;
    taps = (0,) is the complex gain/phase projection onto the aligned reference).  One weight vector per segment of
    `seg` samples (None: the whole CPI - 'ECA'; short segments - 'ECA-B', which also follows slow changes AND
    suppresses slowly moving echoes: a component at Doppler f is attenuated when f * seg / fs << 1).
    Normal equations accumulated in chunks (bounded memory), solved with diagonal loading load * trace / K (the
    channel filter leaves the reference band-limited, so without loading the system is near-singular: cond ~1e10
    on hardware; 1e-6 gives cond ~5e6 with the same suppression to 0.01 dB).
    The Gram matrices depend on the reference only, so they are formed once; apply(s) is LINEAR in s, which the
    minimum-detectable-signal analysis uses (apply(s_bg + a t) = apply(s_bg) + a apply(t), exactly)."""

    def __init__(self, r_ext, o, N, taps=(0,), seg=None, load=1e-6, chunk=1 << 16):
        self.taps = [int(t) for t in taps]
        if max(self.taps) > o or o - min(self.taps) + N > len(r_ext):
            raise ValueError("aligned reference does not cover the cancellation taps")
        self.r_ext, self.o, self.N, self.seg, self.load, self.chunk = r_ext, o, N, seg, load, chunk
        self.segs = _segments(N, seg)
        K = len(self.taps)
        self.G = []
        self.cond_max = 0.0
        for a, b in self.segs:
            G = np.zeros((K, K), np.complex128)
            for c in range(a, b, chunk):
                R = self._R(c, min(b, c + chunk))
                G += R.conj().T @ R
            Gl = G + load * float(np.real(np.trace(G))) / K * np.eye(K)
            self.cond_max = max(self.cond_max, float(np.linalg.cond(Gl)))
            self.G.append(Gl)

    def _R(self, c, d):
        o = self.o
        return np.stack([self.r_ext[o - t + c:o - t + d] for t in self.taps], 1).astype(np.complex128)

    def apply(self, s):
        s = np.asarray(s)
        if len(s) != self.N:
            raise ValueError("signal length differs from the canceller's CPI")
        e = np.empty(self.N, np.complex64)
        es_in = es_out = 0.0
        w_first = None
        for (a, b), Gl in zip(self.segs, self.G):
            h = np.zeros(len(self.taps), np.complex128)
            for c in range(a, b, self.chunk):
                d = min(b, c + self.chunk)
                h += self._R(c, d).conj().T @ s[c:d].astype(np.complex128)
            wv = np.linalg.solve(Gl, h)
            if w_first is None:
                w_first = [[float(z.real), float(z.imag)] for z in wv]
            for c in range(a, b, self.chunk):
                d = min(b, c + self.chunk)
                x = s[c:d].astype(np.complex128)
                y = x - self._R(c, d) @ wv
                e[c:d] = y
                es_in += float(np.sum(np.abs(x) ** 2))
                es_out += float(np.sum(np.abs(y) ** 2))
        info = {"method": "projection" if self.taps == [0] else "multidelay_ls", "taps": self.taps, "seg": self.seg,
                "load": self.load, "segments": len(self.segs), "cond_max": self.cond_max,
                "suppression_db": float(10 * np.log10(es_in / max(es_out, 1e-300))), "weights_first": w_first}
        return e, info


def cancel(s, r_ext, o, taps=(0,), seg=None, load=1e-6, chunk=1 << 16):
    """One-shot Canceller(...).apply(s).  Returns (e complex64, info)."""
    return Canceller(r_ext, o, len(s), taps, seg, load, chunk).apply(s)


def segment_gains(s, r_ext, o, seg):
    """Direct-path complex gain per segment, g_j = <s, r_al> / <r_al, r_al> over samples [j seg, (j+1) seg):
    its fluctuation spectrum is the slow-clutter / residual-synchronisation background near zero delay."""
    s = np.asarray(s)
    nseg = len(s) // seg
    ra = np.asarray(r_ext[o:o + nseg * seg]).astype(np.complex128).reshape(nseg, seg)
    sv = s[:nseg * seg].astype(np.complex128).reshape(nseg, seg)
    return np.sum(sv * ra.conj(), 1) / np.maximum(np.sum(np.abs(ra) ** 2, 1), 1e-300)


def noise_floor(power, freqs, f_excl=5.0):
    """Robust floor of a CAF power map from cells with |f| >= f_excl (away from the zero-Doppler clutter ridge):
    median / ln 2 (the mean of an exponential variable).  Returns (floor, number of cells used)."""
    m = np.abs(freqs) >= f_excl
    v = power[:, m].ravel()
    return float(np.median(v) / np.log(2)), int(v.size)


def peaks_over(power, taus, freqs, floor, thr_db, exclude=None, max_n=50):
    """Cells whose power exceeds floor * 10^(thr_db/10), strongest first (local maxima over 3x3 only).
    exclude(tau, f) -> True to skip a cell (e.g. the cancelled zero-Doppler ridge).  Pure bookkeeping: a cell
    over threshold is a SIGNAL FEATURE, never a detection claim by itself."""
    thr = floor * 10 ** (thr_db / 10)
    P = power
    pad = np.pad(P, 1, constant_values=-np.inf)
    nb = np.max(np.stack([pad[1 + di:1 + di + P.shape[0], 1 + dj:1 + dj + P.shape[1]]
                          for di in (-1, 0, 1) for dj in (-1, 0, 1) if di or dj]), 0)
    idx = np.argwhere((P > thr) & (P >= nb))
    out = []
    for i, j in idx:
        t, f = int(taus[i]), float(freqs[j])
        if exclude is not None and exclude(t, f):
            continue
        out.append({"tau": t, "f_hz": f, "snr_db": float(10 * np.log10(P[i, j] / floor))})
    out.sort(key=lambda x: -x["snr_db"])
    return out[:max_n]


def cell(m, tau, f):
    """Power (linear) of map m at the nearest cell to (tau, f), and the max over the 3x3 neighbourhood."""
    i = int(np.argmin(np.abs(m["taus"] - tau)))
    j = int(np.argmin(np.abs(m["freqs"] - f)))
    P = m["power"]
    nb = P[max(0, i - 1):i + 2, max(0, j - 1):j + 2]
    return float(P[i, j]), float(nb.max())


def config_hash(cfg):
    """Stable short hash of a JSON-serialisable processing configuration (reproducibility key)."""
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]
