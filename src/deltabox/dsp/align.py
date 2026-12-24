"""Offline delay / CFO / clock-drift measurement between two independently clocked receivers
(Phase 3 Task 002B).  Measurement code only: no live synchronisation, no radar processing.

Conventions (all estimators, tests and reports):
  s = surveillance channel, r = reference channel; complex baseband at the channel rate fs
      (raw rate / CH_DECIM), the shared FM station mixed to 0 Hz with the NOMINAL offset.
  delay D (channel samples):  s[n] ~ r[n + D]   (D > 0: surveillance stream started later)
  CFO (Hz):                   apparent carrier frequency of s minus that of r
  rate offset eps = dD/dn     (ppm = 1e6 * eps); samples lost by s raise D, lost by r lower it
  If each receiver's tuner LO and ADC run from one crystal, CFO = f_rf * eps.  That is a
  CONSISTENCY CHECK between two independent measurements, never an input to an estimator.

Pipeline per window:
  1. CFO-insensitive coarse search: FM discriminator outputs (instantaneous frequency = the wideband
     FM modulation), high-passed with the 19 kHz pilot notched, normalised cross-correlation over
     +-search; the discriminator difference at that lag gives the CFO (modulation cancels, CFO remains
     as its mean).
  2. Complex IQ search after CFO correction: normalised complex cross-correlation in short blocks,
     combined non-coherently (robust to residual CFO), over the same +-search range.
  3. Fractional delay from the in-band cross-spectrum phase slope (adjacent-bin product), and the
     complex correlation at that exact delay (its magnitude = coherence, its phase = carrier phase).
Every correlation is classified by peak_analysis(); only 'confident' results are used for fits.
"""
import numpy as np
from scipy import fft as sfft, signal

from . import fm

CH_DECIM = 2                 # 1.024 MS/s -> 512 kS/s: FM channel (+-~100 kHz) oversampled ~2.5x
CH_HALF_HZ = 110_000
BAND_HZ = 90_000             # bins used by the fractional-delay estimator
HP_HZ = 300.0                # discriminator high-pass (removes CFO/DC and slow programme content)
PILOT_HZ = 19_000.0          # notched out of the discriminator: periodic, gives no unique timing
# fixed BEFORE any hardware analysis, from the synthetic positive/negative controls (tests/unit/test_align.py)
CONFIDENT_P2F_DB = 20.0      # peak over median correlation magnitude
CONFIDENT_RATIO = 0.5        # strongest peak outside the main lobe / main peak
AMBIGUOUS_RATIO = 0.7
UNRESOLVED_HW = 64           # main lobe half-width (lags) beyond which the peak carries no timing


def channel_design(rate):
    return fm.design(rate, channel_half_hz=CH_HALF_HZ, ch_target=rate // CH_DECIM)


def iq_mean(raw, n0, n1, chunk=1 << 20):
    si = sq = 0.0
    for a in range(n0, n1, chunk):
        seg = np.asarray(raw[2 * a:2 * min(n1, a + chunk)]).astype(np.float64)
        si += seg[0::2].sum()
        sq += seg[1::2].sum()
    return si / (n1 - n0), sq / (n1 - n0)


def extract_stream(raw, n0, n1, rate, offset_hz, chunk=1 << 20, dc=None):
    """Raw interleaved uint8 IQ samples [n0, n1) -> complex64 channel at rate/CH_DECIM.
    DC removal (mean over the span), station mixed from offset_hz to 0 Hz (phase uses the absolute
    sample index), FIR low-pass, decimation.  Chunked with >= ntaps of history per chunk, so the
    result equals a single pass exactly; output j corresponds to raw sample n0 + CH_DECIM*j.
    The first len(taps)/CH_DECIM outputs are filter warm-up (callers exclude them).
    dc: fixed DC value subtracted from I and Q instead of the span mean (causal; used by the live monitor -
    the DC line lands at -offset after mixing and is removed by the channel filter either way)."""
    d = channel_design(rate)
    mi, mq = iq_mean(raw, n0, n1) if dc is None else (dc, dc)
    n1 = n0 + (n1 - n0) // d.decim * d.decim
    chunk -= chunk % d.decim
    pad = -(-len(d.ch_taps) // d.decim) * d.decim
    out = np.empty((n1 - n0) // d.decim, np.complex64)
    for a in range(n0, n1, chunk):
        b = min(n1, a + chunk)
        s0 = max(n0, a - pad)
        seg = np.asarray(raw[2 * s0:2 * b]).astype(np.float32)
        x = ((seg[0::2] - mi) + 1j * (seg[1::2] - mq)).astype(np.complex64)
        y = fm.extract_channel(x, d, offset_hz, s0)
        k0 = (a - s0) // d.decim
        out[(a - n0) // d.decim:(b - n0) // d.decim] = y[k0:k0 + (b - a) // d.decim]
    return out, d


def discriminator(x, fs):
    """Instantaneous frequency (Hz) of complex baseband; same length as x."""
    d = np.empty(len(x), np.float32)
    d[1:] = np.angle(x[1:] * np.conj(x[:-1])) * (fs / (2 * np.pi))
    d[0] = d[1] if len(x) > 1 else 0.0
    return d


def highpass(d, fs, fc=HP_HZ, notch_hz=PILOT_HZ):
    """Timing observable from the discriminator: high-pass, and the 19 kHz stereo pilot notched out so
    that timing comes from the wideband programme modulation, not from a periodic tone."""
    sos = signal.butter(4, fc, "highpass", fs=fs, output="sos")
    y = signal.sosfilt(sos, d)
    if notch_hz:
        b, a = signal.iirnotch(notch_hz, 10.0, fs=fs)
        y = signal.lfilter(b, a, y)
    return y.astype(np.float32)


def xcorr(a, b_ext, M):
    """Normalised cross-correlation rho[L] = sum_n a[n] conj(b_ext[n+L+M]) / norms, L = -M..M.
    b_ext must hold len(a) + 2M samples (a's span extended by M on each side)."""
    N = len(a)
    if len(b_ext) != N + 2 * M:
        raise ValueError("b_ext must have len(a) + 2M samples")
    nfft = sfft.next_fast_len(N + 2 * M)
    c = np.conj(sfft.ifft(np.conj(sfft.fft(a, nfft)) * sfft.fft(b_ext, nfft))[:2 * M + 1])
    e = np.concatenate([[0.0], np.cumsum(np.abs(b_ext).astype(np.float64) ** 2)])
    eb = e[N:N + 2 * M + 1] - e[:2 * M + 1]
    return c / np.sqrt(float(np.sum(np.abs(a).astype(np.float64) ** 2)) * np.maximum(eb, 1e-30))


def peak_analysis(mag, excl_min=4):
    """Main peak of a correlation magnitude over lags -M..M, its main-lobe half-width (> half peak),
    the strongest value outside the main lobe (excluded +-max(4*hw, excl_min)) and the median floor.
    status: confident | weak | ambiguous (another peak >= AMBIGUOUS_RATIO) | unresolved (main lobe too
    wide to carry timing, e.g. a near-CW signal) | edge (peak at the search-range limit)."""
    mag = np.asarray(mag, np.float64)
    M = (len(mag) - 1) // 2
    k = int(np.argmax(mag))
    pk = float(mag[k])
    hw = 0
    while (k - hw - 1 >= 0 and mag[k - hw - 1] > pk / 2) or (k + hw + 1 < len(mag) and mag[k + hw + 1] > pk / 2):
        hw += 1
        if hw > M:
            break
    excl = max(4 * hw, excl_min)
    outside = np.abs(np.arange(len(mag)) - k) > excl
    sk = int(np.argmax(np.where(outside, mag, -1.0))) if outside.any() else k
    second = float(mag[sk]) if outside.any() else 0.0
    floor = float(np.median(mag))
    p2f = 20 * np.log10(pk / max(floor, 1e-15)) if pk > 0 else -np.inf
    ratio = second / pk if pk > 0 else 1.0
    if hw > min(UNRESOLVED_HW, M // 8):
        status = "unresolved"
    elif abs(k - M) >= M - excl:
        status = "edge"
    elif ratio > AMBIGUOUS_RATIO:
        status = "ambiguous"
    elif p2f >= CONFIDENT_P2F_DB and ratio <= CONFIDENT_RATIO:
        status = "confident"
    else:
        status = "weak"
    return {"lag": k - M, "peak": pk, "floor": floor, "p2f_db": float(p2f), "second_ratio": float(ratio),
            "second_lag": sk - M, "mainlobe_hw": hw, "status": status}


def cfo_rotate(x, n0, cfo_hz, fs, phase=0.0):
    """x * exp(-j(2*pi*cfo*(n0+n)/fs + phase)): CFO correction with a digital complex oscillator."""
    n = np.arange(len(x), dtype=np.float64) + n0
    return (x * np.exp(-1j * (2 * np.pi * ((cfo_hz * n) % fs) / fs + phase))).astype(np.complex64)


def coarse_window(dsh, drh, ds, dr, p, N, M):
    """Discriminator search for window s[p:p+N] over lags -M..M; CFO = mean of the discriminator
    difference at that lag.  A NEGATIVE correlation peak means inverted FM sense
    (e.g. I/Q swap) and is reported as such."""
    rho = xcorr(dsh[p:p + N].astype(np.float64), drh[p - M:p + N + M].astype(np.float64), M).real
    pa = peak_analysis(np.abs(rho))
    L = pa["lag"]
    pa["sign"] = int(np.sign(rho[L + M]))
    diff = ds[p:p + N].astype(np.float64) - dr[p + L:p + L + N].astype(np.float64)
    pa["cfo_hz"] = float(diff.mean())       # = net phase change / N (telescoping); coarse, refined by phase tracking
    return pa


def complex_window(s, r, p, N, M, cfo_hz, fs, block):
    """Complex IQ search over lags -M..M: CFO-corrected blocks, |rho|^2 averaged over blocks."""
    nb = max(1, N // block)
    P = np.zeros(2 * M + 1)
    for i in range(nb):
        b0 = p + i * block
        a = cfo_rotate(s[b0:b0 + block], b0, cfo_hz, fs)
        P += np.abs(xcorr(a, r[b0 - M:b0 + block + M], M)) ** 2
    mag = np.sqrt(P / nb)
    pa = peak_analysis(mag)
    pa["blocks"] = nb
    return pa, mag


_GRID_CACHE = {}


def _frac_grid(N, fs, band_hz, span):
    """In-band bin selection, bin frequencies (rad/sample) and the grid-evaluation matrix
    E[g, k] = exp(-j ws_k t_g) for t_g = -span..span step 0.05.  Depends only on (N, fs, band, span): cached."""
    key = (N, fs, band_hz, span)
    if key not in _GRID_CACHE:
        if len(_GRID_CACHE) > 8:
            _GRID_CACHE.clear()
        f = sfft.fftfreq(N, 1 / fs)
        sel = np.abs(f) < band_hz
        ws = 2 * np.pi * f[sel] / fs
        grid = np.arange(-span, span + 1e-9, 0.05)
        _GRID_CACHE[key] = (sel, ws, grid, np.exp(-1j * np.outer(grid, ws)))
    return _GRID_CACHE[key]


def frac_delay(a, b, fs, band_hz=BAND_HZ, span=1.5):
    """Fractional delay tau with a[n] ~ b[n + tau] (|tau| <= span), and the normalised complex correlation
    at exactly that delay.  Maximum of |rho(tau)|, rho(tau) = sum_k C_k exp(-j 2 pi f_k tau / fs) / norm over
    the in-band cross-spectrum C = A conj(B): a 0.05-sample grid, then a bounded scalar refinement.
    The grid is evaluated as one product with a cached matrix (Task 002E; same grid and refinement as
    before - only the summation order of the grid values differs).  Assumes residual CFO << fs/len(a)."""
    from scipy.optimize import minimize_scalar
    N = len(a)
    C = sfft.fft(a) * np.conj(sfft.fft(b))
    sel, ws, grid, E = _frac_grid(N, fs, band_hz, span)
    Cs = C[sel]
    norm = N * np.sqrt(np.sum(np.abs(a).astype(np.float64) ** 2) * np.sum(np.abs(b).astype(np.float64) ** 2))

    def rho(t):
        return np.sum(Cs * np.exp(-1j * ws * t)) / norm
    g = grid[int(np.argmax(np.abs(E @ Cs)))]
    opt = minimize_scalar(lambda t: -abs(rho(t)), bounds=(g - 0.05, g + 0.05), method="bounded",
                          options={"xatol": 1e-4})
    tau = float(opt.x)
    # |rho| uses in-band bins only (out-of-band bins are filter skirts/noise): coherence of the channel
    return tau, complex(rho(tau))


def fine_window(s, r, p, N, L, cfo_hz, fs, block):
    """Fractional delay per block at integer lag L; returns mean tau, its empirical standard error,
    coherent (complex-mean) and non-coherent block correlation."""
    nb = max(1, N // block)
    taus, rhos = [], []
    for i in range(nb):
        b0 = p + i * block
        a = cfo_rotate(s[b0:b0 + block], b0, cfo_hz, fs)
        t, rho = frac_delay(a, r[b0 + L:b0 + L + block], fs)
        taus.append(t)
        rhos.append(rho)
    taus, rhos = np.array(taus), np.array(rhos)
    return {"tau": float(taus.mean()), "tau_se": float(taus.std(ddof=1) / np.sqrt(nb)) if nb > 1 else None,
            "rho_abs": float(np.abs(rhos).mean()), "rho_coherent": complex(rhos.mean()), "nb": nb}


def track_coarse(s, r, ds, dr, dsh, drh, fs, win_s, search_s, block_s, s_range, r_range):
    """Independent full-range acquisition in successive windows (no use of earlier windows)."""
    N, M, B = int(win_s * fs), int(search_s * fs), int(block_s * fs)
    rows = []
    p = max(s_range[0], r_range[0] + M)
    while p + N <= s_range[1] and p + N + M <= r_range[1]:
        cd = coarse_window(dsh, drh, ds, dr, p, N, M)
        cx, _ = complex_window(s, r, p, N, M, cd["cfo_hz"], fs, B)
        row = {"p": p, "t_s": (p + N / 2) / fs, "win_s": win_s,
               **{f"disc_{k}": v for k, v in cd.items()}, **{f"cx_{k}": v for k, v in cx.items()}}
        row["agree"] = abs(cd["lag"] - cx["lag"]) <= 2
        # uniqueness is decided by the complex search over the full range; the discriminator stage supplies
        # the CFO (a wrong discriminator lag gives a wrong CFO and the complex search then fails) and must
        # agree and not be inverted.  Its own status is reported (MPX structure gives it real sidelobes).
        row["confident"] = cx["status"] == "confident" and row["agree"] and cd["sign"] > 0
        if row["confident"]:
            fw = fine_window(s, r, p, N, cx["lag"], cd["cfo_hz"], fs, B)
            row.update(tau=fw["tau"], tau_se=fw["tau_se"], delay=cx["lag"] + fw["tau"], rho_abs=fw["rho_abs"],
                       rho_coh_abs=abs(fw["rho_coherent"]))
        rows.append(row)
        p += N
    return rows


def track_fine(s, r, fs, cfo_hz, model, win_s, s_range, r_range, half=128):
    """Short-window tracking around a delay model D(t) = model(t) (t = surveillance time, s):
    complex search +-half lags around the prediction, fractional delay and exact-delay correlation."""
    N = int(win_s * fs)
    rows = []
    p = s_range[0]
    while p + N <= s_range[1]:
        Dp = model((p + N / 2) / fs)
        Li = int(round(Dp))
        if p + Li - half < r_range[0] or p + Li + N + half > r_range[1]:
            p += N
            continue
        a = cfo_rotate(s[p:p + N], p, cfo_hz, fs)
        pa = peak_analysis(np.abs(xcorr(a, r[p + Li - half:p + Li + N + half], half)))
        L = Li + pa["lag"]
        tau, rho = frac_delay(a, r[p + L:p + L + N], fs)
        rows.append({"p": p, "t_s": (p + N / 2) / fs, "win_s": win_s, "status": pa["status"], "p2f_db": pa["p2f_db"],
                     "second_ratio": pa["second_ratio"], "lag": L, "tau": tau, "delay": L + tau,
                     "pred": Dp, "rho_abs": abs(rho), "rho_phase": float(np.angle(rho))})
        p += N
    return rows


def robust_line(t, y, k=4.0, iters=5):
    """LS line with iterative rejection of |residual| > k * 1.4826 * MAD.  Returns (a, b, keep, sigma)."""
    t, y = np.asarray(t, float), np.asarray(y, float)
    keep = np.ones(len(t), bool)
    for _ in range(iters):
        b, a = np.polyfit(t[keep], y[keep], 1)
        res = y - (a + b * t)
        sig = 1.4826 * np.median(np.abs(res[keep] - np.median(res[keep]))) + 1e-12
        new = np.abs(res) <= k * sig
        if (new == keep).all() or new.sum() < max(2, len(t) // 2):     # never reject most of the data
            break
        keep = new
    return float(a), float(b), keep, float(sig)


def detect_steps(t, delay, min_step=0.1, k=8.0, persist=3):
    """Abrupt delay changes (sample discontinuities) vs gradual drift.  Detrend with the median slope of
    successive differences; flag a jump between windows i and i+1 if it exceeds max(min_step, k*sigma)
    (sigma = robust spread of successive residual differences) AND the residual level stays shifted
    (median of the next `persist` windows minus median of the previous `persist`)."""
    t, d = np.asarray(t, float), np.asarray(delay, float)
    if len(t) < 2 * persist + 2:
        return []
    slope = float(np.median(np.diff(d) / np.diff(t)))
    res = d - slope * t
    dr = np.diff(res)
    sig = 1.4826 * np.median(np.abs(dr - np.median(dr))) / np.sqrt(2) + 1e-12
    thr = max(min_step, k * sig)
    steps = []
    for i in np.nonzero(np.abs(dr) > thr)[0]:
        before = res[max(0, i + 1 - persist):i + 1]
        after = res[i + 1:i + 1 + persist]
        if len(after) == 0:
            continue
        size = float(np.median(after) - np.median(before))
        if abs(size) > thr and np.sign(size) == np.sign(dr[i]):
            if steps and i - steps[-1]["index"] < persist:
                continue
            steps.append({"index": int(i), "t_before": float(t[i]), "t_after": float(t[i + 1]), "size": size,
                          "lost_by": "surveillance" if size > 0 else "reference"})
    return steps


def frac_shift(x, delta):
    """y[n] = x(n - delta) for band-limited x (FFT phase ramp; circular, callers pad and trim)."""
    f = sfft.fftfreq(len(x))
    return sfft.ifft(sfft.fft(x) * np.exp(-2j * np.pi * f * delta)).astype(np.complex64)


def corrected_block(s, r, p, N, D, cfo_hz, phase, fs, pad=64):
    """Surveillance block s[p:p+N] with CFO + phase removed, and the reference resampled at n + D
    (integer + fractional, FFT interpolation over a padded segment).  Derivatives only."""
    Li = int(np.floor(D))
    df = D - Li
    seg = r[p + Li - pad:p + Li + N + pad]
    r_al = frac_shift(seg, -df)[pad:pad + N]
    return cfo_rotate(s[p:p + N], p, cfo_hz, fs, phase), r_al


def coherence(a, b):
    """Normalised zero-lag complex correlation sum a conj(b) / sqrt(sum|a|^2 sum|b|^2)."""
    return complex(np.vdot(b, a) / np.sqrt(np.vdot(a, a).real * np.vdot(b, b).real))
