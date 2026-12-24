"""Phase 3 Task 002C: what limits per-window delay precision (~0.04 channel samples in Task 002B)?

Every test is offline on existing recordings; hardware gains and antennas are untouched.  Each variant
measures delay on the SAME windows, and precision is reported two ways:
  diff_sigma   model-free: std of successive-window differences / sqrt(2) (white-noise equivalent)
  quad_sigma   robust spread about a quadratic drift fit
Hypotheses and tests:
  window length          - variants over 5..200 ms
  CFO residual           - constant fine CFO vs CFO tracked locally from the carrier phase
  channel filtering/band - identical narrower digital low-pass on BOTH receivers (+-60, +-40 kHz)
  analog response, gain, multipath (not separable offline) - relative transfer function H(f) estimated on
                           the first half, equalised on the second half
  estimator implementation - two alternative fractional-delay estimators on the same windows, plus the
                           standard estimator on synthetic data at matched coherence
  thermal-noise limit    - coherence-based delay bound per window (Carter): var = (1-g^2)/(g^2 2N (2 pi b/fs)^2)
  programme dependence   - correlation of residuals with deviation, RMS bandwidth and spectral asymmetry
"""
import numpy as np
from scipy import fft as sfft, signal

from ..dsp import align as A

WINDOWS = (0.005, 0.01, 0.02, 0.05, 0.1, 0.2)


def _cross(a, b, fs, band_hz, H=None):
    N = len(a)
    C = sfft.fft(a) * np.conj(sfft.fft(b))
    f = sfft.fftfreq(N, 1 / fs)
    if H is not None:
        C = C / H(f)
    sel = np.abs(f) < band_hz
    return C[sel], f[sel], N


def frac_ml(a, b, fs, band_hz=A.BAND_HZ, H=None):
    """Standard estimator (as align.frac_delay), optionally on an equalised cross-spectrum."""
    from scipy.optimize import minimize_scalar
    Cs, f, N = _cross(a, b, fs, band_hz, H)
    ws = 2 * np.pi * f / fs
    rho = lambda t: abs(np.sum(Cs * np.exp(-1j * ws * t)))           # noqa: E731
    grid = np.arange(-1.5, 1.5001, 0.05)
    g = grid[int(np.argmax([rho(t) for t in grid]))]
    return float(minimize_scalar(lambda t: -rho(t), bounds=(g - 0.05, g + 0.05), method="bounded",
                                 options={"xatol": 1e-4}).x)


def frac_phase_slope(a, b, fs, band_hz=A.BAND_HZ):
    """Alternative 1: weighted LS slope of the cross-spectrum phase (constant phase removed first)."""
    Cs, f, N = _cross(a, b, fs, band_hz)
    Cs = Cs * np.exp(-1j * np.angle(np.sum(Cs)))
    w = np.abs(Cs)
    ph = np.angle(Cs)
    slope = np.sum(w * f * ph) / np.sum(w * f * f)                     # through the origin (phase(0)=0)
    return float(slope * fs / (2 * np.pi))


def frac_parabolic(a, b, fs, up=16):
    """Alternative 2: parabolic fit to the peak of the 16x-upsampled |cross-correlation| (time domain)."""
    N = len(a)
    C = sfft.fft(a) * np.conj(sfft.fft(b))
    C = np.fft.fftshift(C)
    pad = np.zeros(N * up, complex)
    pad[(N * up - N) // 2:(N * up - N) // 2 + N] = C
    c = np.abs(sfft.ifft(np.fft.ifftshift(pad)))
    k = int(np.argmax(np.concatenate([c[-up * 2:], c[:up * 2 + 1]]))) - up * 2
    i0, im, ip = c[k % len(c)], c[(k - 1) % len(c)], c[(k + 1) % len(c)]
    d = 0.5 * (im - ip) / (im - 2 * i0 + ip)
    return float((k + d) / up)


def rms_bandwidth(x, fs, band_hz=A.BAND_HZ):
    X = np.abs(sfft.fft(x)) ** 2
    f = sfft.fftfreq(len(x), 1 / fs)
    sel = np.abs(f) < band_hz
    p = X[sel] / X[sel].sum()
    cen = float(np.sum(f[sel] * p))
    return float(np.sqrt(np.sum((f[sel] - cen) ** 2 * p))), cen


def carter_sigma(rho_abs, N, beta_hz, fs):
    g2 = min(rho_abs ** 2, 0.999999)
    return float(np.sqrt((1 - g2) / (g2 * 2 * N * (2 * np.pi * beta_hz / fs) ** 2)))


def common_lowpass(x, fs, half_hz):
    taps = signal.firwin(255, half_hz, fs=fs, window=("kaiser", 8.0))
    return signal.lfilter(taps, 1.0, x).astype(np.complex64)


def measure(s, r, fs, win_s, model, cfo_fn, rng_s, rng_r, band_hz=A.BAND_HZ, H=None, alt=False, features=False,
            half=128):
    """Delay per window around model(t) (+-half lags, as align.track_fine, so the median floor is not dominated
    by the main lobe); cfo_fn(t) gives the CFO used to de-rotate each window."""
    N = int(win_s * fs)
    rows = []
    for p in range(rng_s[0], rng_s[1] - N, N):
        tc = (p + N / 2) / fs
        Li = int(round(model(tc)))
        if p + Li - half < rng_r[0] or p + Li + N + half > rng_r[1]:
            continue
        a = A.cfo_rotate(s[p:p + N], p, cfo_fn(tc), fs)
        pa = A.peak_analysis(np.abs(A.xcorr(a, r[p + Li - half:p + Li + N + half], half)))
        if pa["status"] != "confident":
            continue
        L = Li + pa["lag"]
        b = r[p + L:p + L + N]
        tau = frac_ml(a, b, fs, band_hz, H)
        row = {"t": tc, "delay": L + tau}
        if alt:
            row["delay_phase_slope"] = L + frac_phase_slope(a, b, fs, band_hz)
            row["delay_parabolic"] = L + frac_parabolic(a, b, fs)
        if features:
            rho = abs(A.coherence(a, A.frac_shift(r[p + L - 64:p + L + N + 64], -tau)[64:64 + N]))
            beta, cen = rms_bandwidth(a, fs, band_hz)
            d = A.discriminator(a, fs)
            row.update(rho=rho, beta_hz=beta, centroid_hz=cen, dev_rms_hz=float(np.std(d)),
                       carter=carter_sigma(rho, N, beta, fs))
        rows.append(row)
    return rows


def precision(rows, key="delay"):
    t = np.array([x["t"] for x in rows])
    d = np.array([x[key] for x in rows])
    if len(d) < 8:
        return None
    res = d - np.polyval(np.polyfit(t, d, 2), t)
    return {"n": int(len(d)), "diff_sigma": float(np.std(np.diff(d)) / np.sqrt(2)),
            "quad_sigma": float(1.4826 * np.median(np.abs(res - np.median(res)))),
            "quad_rms": float(np.sqrt(np.mean(res ** 2))), "residuals": res}


def relative_response(s, r, fs, model, cfo_fn, rng_s, rng_r, t_max, nb=8192, smooth_hz=2000.0):
    """Average relative transfer function H(f) = <S R*> / <|R|^2> over aligned blocks with t < t_max
    (per-block carrier phase removed before averaging), smoothed over smooth_hz."""
    acc = np.zeros(nb, complex)
    den = np.zeros(nb)
    nblk = 0
    for p in range(rng_s[0], rng_s[1] - nb, nb):
        tc = (p + nb / 2) / fs
        if tc >= t_max:
            break
        D = model(tc)
        Li = int(np.floor(D))
        if p + Li - 64 < rng_r[0] or p + Li + nb + 64 > rng_r[1]:
            continue
        a = A.cfo_rotate(s[p:p + nb], p, cfo_fn(tc), fs)
        b = A.frac_shift(r[p + Li - 64:p + Li + nb + 64], -(D - Li))[64:64 + nb]
        S_, R_ = sfft.fft(a), sfft.fft(b)
        C = S_ * np.conj(R_)
        acc += C * np.exp(-1j * np.angle(C.sum()))
        den += np.abs(R_) ** 2
        nblk += 1
    f = sfft.fftfreq(nb, 1 / fs)
    order = np.argsort(f)
    k = max(1, int(smooth_hz / (fs / nb)))
    win = np.ones(k) / k
    Hs = np.convolve(acc[order], win, "same") / np.maximum(np.convolve(den[order], win, "same"), 1e-30)
    fo = f[order]
    H = lambda x: np.interp(x, fo, Hs.real) + 1j * np.interp(x, fo, Hs.imag)       # noqa: E731
    band = np.abs(fo) < A.BAND_HZ
    mag_db = 20 * np.log10(np.abs(Hs[band]) / np.abs(Hs[band]).mean())
    ph = np.unwrap(np.angle(Hs[band]))
    gd = -np.gradient(ph, 2 * np.pi * fo[band])                                       # seconds
    lin = np.polyfit(fo[band], ph, 1)
    return H, {"blocks": nblk, "mag_ripple_db_pp": float(np.ptp(mag_db)), "mag_ripple_db_rms": float(np.std(mag_db)),
               "group_delay_ripple_ns_pp": float(np.ptp(gd) * 1e9),
               "group_delay_ripple_ns_rms": float(np.std(gd - np.median(gd)) * 1e9),
               "phase_nonlinearity_rad_rms": float(np.std(ph - np.polyval(lin, fo[band]))),
               "freq_hz": fo[band][::8].tolist(), "mag_db": mag_db[::8].tolist(),
               "phase_nonlin_rad": (ph - np.polyval(lin, fo[band]))[::8].tolist()}
