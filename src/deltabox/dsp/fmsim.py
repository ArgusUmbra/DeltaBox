"""SIMULATION ONLY - exact-time broadcast-FM model for synchronisation ground truth (unit tests).
Never used on hardware data and never written to results/ (project rule).

The modulating signal is a sum of sinusoids (programme audio 30 Hz-15 kHz, optional stereo-like
sub-band 23-53 kHz, optional 19 kHz pilot), so the FM phase has a closed form and can be evaluated at
ANY time: delays, fractional delays and sample-rate offsets are exact, not interpolated.
"""
import numpy as np


def program(seed, n_tones=64, dev_rms_hz=25_000.0, pilot_dev_hz=7_500.0, audio=True, stereo=True, pilot=True):
    rng = np.random.default_rng(seed)
    f, d = [], []
    if audio:
        fa = np.exp(rng.uniform(np.log(30), np.log(15_000), n_tones))
        f.append(fa)
        d.append(1.0 / np.sqrt(fa / 30) * rng.uniform(0.5, 1.5, n_tones))     # pinkish
    if stereo:
        fs_ = rng.uniform(23_000, 53_000, n_tones // 2)
        f.append(fs_)
        d.append(0.15 * rng.uniform(0.5, 1.5, n_tones // 2))
    f = np.concatenate(f) if f else np.zeros(0)
    d = np.concatenate(d) if d else np.zeros(0)
    if len(d):
        d *= dev_rms_hz / np.sqrt(np.sum(d ** 2) / 2)
    if pilot:
        f, d = np.append(f, 19_000.0), np.append(d, pilot_dev_hz)
    return {"f": f, "d": d, "theta": rng.uniform(0, 2 * np.pi, len(f))}


def fm_phase(prog, t):
    """2*pi * integral of instantaneous frequency sum d_i sin(2 pi f_i t + theta_i)."""
    out = np.zeros(len(t))
    for fi, di, th in zip(prog["f"], prog["d"], prog["theta"]):
        out -= (di / fi) * np.cos(2 * np.pi * fi * t + th)
    return out


def receive(prog, n, fs, start_s=0.0, rate_ppm=0.0, cfo_hz=0.0, phase0=0.0, carrier_hz=0.0, paths=((0.0, 1.0),),
            snr_db=None, seed=0, drops=(), chunk=65536, cfo_rate_hz_s=0.0, paths_after=None, change_index=None):
    """Complex baseband samples x[k] = sum_p g_p exp(j fm_phase(t_k - tau_p)) * exp(j(2 pi (cfo+carrier) t_k + phase0))
    + noise, at t_k = start_s + k / (fs (1 + rate_ppm 1e-6)).  drops: (index, count) removed from the
    output stream (count samples missing after output index `index`), applied in order.
    cfo_rate_hz_s: linear CFO drift (phase term pi * rate * t^2).  paths_after/change_index: the multipath
    set switches to paths_after from generated sample change_index on (no samples lost)."""
    extra = sum(c for _, c in drops)
    m = n + extra
    x = np.empty(m, np.complex128)
    for a in range(0, m, chunk):
        k = np.arange(a, min(m, a + chunk))
        t = start_s + k / (fs * (1 + rate_ppm * 1e-6))
        v = np.zeros(len(k), np.complex128)
        for tau, g in paths:
            v += g * np.exp(1j * fm_phase(prog, t - tau))
        if paths_after is not None:
            v2 = np.zeros(len(k), np.complex128)
            for tau, g in paths_after:
                v2 += g * np.exp(1j * fm_phase(prog, t - tau))
            v = np.where(k >= change_index, v2, v)
        x[a:a + len(k)] = v * np.exp(1j * (2 * np.pi * (cfo_hz + carrier_hz) * t + np.pi * cfo_rate_hz_s * t ** 2 + phase0))
    for idx, cnt in drops:
        x = np.concatenate([x[:idx], x[idx + cnt:]])
    x = x[:n]
    if snr_db is not None:
        rng = np.random.default_rng(seed)
        sig = np.sqrt(np.mean(np.abs(x) ** 2) / 10 ** (snr_db / 10) / 2)
        x = x + sig * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return x.astype(np.complex64)


def to_u8(x, scale=40.0, dc=(0.0, 0.0)):
    """Quantise complex samples to interleaved offset-binary uint8 like the RTL2832U (offset 127.4)."""
    out = np.empty(2 * len(x), np.uint8)
    out[0::2] = np.clip(np.round(x.real * scale + 127.4 + dc[0]), 0, 255)
    out[1::2] = np.clip(np.round(x.imag * scale + 127.4 + dc[1]), 0, 255)
    return out
