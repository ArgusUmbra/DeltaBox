"""SIMULATION ONLY - passive-radar ground-truth scenes (Phase 4 Task 003A).  Never used on hardware data; outputs are
labelled 'synthetic' wherever they are written.

Built on fmsim's exact-time FM model: every path is evaluated at its exact (fractional) delay, so ground truth is not
interpolated.  A path is (tau_s, gain, doppler_hz, env): the received component
    gain * env(t) * exp(j fm_phase(t - tau_s)) * exp(j 2 pi doppler_hz t)
at receiver time t; with the CAF conventions of dsp/caf.py an echo with excess delay tau_s and doppler_hz > 0 peaks at
(tau = tau_s * fs, f = +doppler_hz) after alignment on the direct path.  Receiver impairments as in fmsim.receive:
start offset, sample-rate offset (ppm), CFO (+ linear drift), phase, drops (samples removed), additive noise.
"""
import numpy as np

from . import fmsim as S


def receive(prog, n, fs, paths, start_s=0.0, rate_ppm=0.0, cfo_hz=0.0, cfo_rate_hz_s=0.0, phase0=0.0, carrier_hz=0.0,
            noise_rms=0.0, seed=0, drops=(), chunk=1 << 16):
    """paths: iterable of (tau_s, gain, doppler_hz, env) - env None or a function of receiver time t (s).
    noise_rms: complex noise standard deviation per sample (absolute, so path gains set every ratio explicitly)."""
    extra = sum(c for _, c in drops)
    m = n + extra
    x = np.empty(m, np.complex128)
    for a in range(0, m, chunk):
        k = np.arange(a, min(m, a + chunk))
        t = start_s + k / (fs * (1 + rate_ppm * 1e-6))
        v = np.zeros(len(k), np.complex128)
        for tau, g, fd, env in paths:
            c = g * np.exp(1j * (S.fm_phase(prog, t - tau) + 2 * np.pi * fd * t))
            v += c if env is None else c * env(t)
        x[a:a + len(k)] = v * np.exp(1j * (2 * np.pi * (cfo_hz + carrier_hz) * t + np.pi * cfo_rate_hz_s * t ** 2
                                           + phase0))
    for idx, cnt in drops:
        x = np.concatenate([x[:idx], x[idx + cnt:]])
    x = x[:n]
    if noise_rms:
        rng = np.random.default_rng(seed)
        x = x + noise_rms / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return x.astype(np.complex64)


def step_env(t_on, t_off=None, g_after=1.0, g_before=0.0):
    """Reflector strength change: g_before before t_on, g_after from t_on (until t_off)."""
    def env(t):
        on = (t >= t_on) & (t < (t_off if t_off is not None else np.inf))
        return np.where(on, g_after, g_before)
    return env


def scene(seed=1, n=None, fs=512_000, dpi=1.0, multipath=((1.0, 0.10), (2.6, 0.05), (7.0, 0.03)), targets=(),
          ref_noise_db=-30.0, surv_noise_db=-30.0, prog_kw=None, D0=0.0, impair=None, ref_prog_seed=None,
          drops_s=(), drops_r=()):
    """Channel-level (or raw-level, with impair carrier_hz) reference/surveillance pair.
    multipath: (tau samples, amplitude) static echoes at 0 Hz; targets: (tau samples, amplitude, doppler Hz[, env]).
    Amplitudes are relative to the direct path of the surveillance channel (dpi).  Noise levels in dB relative to
    each channel's direct-path power.  D0: surveillance stream starts D0 samples later (s[n] ~ r[n + D0]).
    ref_prog_seed: different programme for the reference (unrelated-reference control); dpi = 0 and no paths gives
    a noise-only surveillance channel.  Returns (s, r, truth)."""
    prog = S.program(seed, **(prog_kw or {}))
    prog_r = prog if ref_prog_seed is None else S.program(ref_prog_seed, **(prog_kw or {}))
    imp = dict(impair or {})
    paths = []
    if dpi:
        paths.append((0.0, dpi, 0.0, None))
    for tau, g in multipath:
        paths.append((tau / fs, g * (dpi or 1.0), 0.0, None))
    for tg in targets:
        tau, g, fd = tg[:3]
        env = tg[3] if len(tg) > 3 else None
        paths.append((tau / fs, g * (dpi or 1.0), fd, env))
    nz_s = (dpi or 1.0) * 10 ** (surv_noise_db / 20)
    s = receive(prog, n, fs, paths, start_s=D0 / fs, noise_rms=nz_s, seed=seed * 7 + 1, drops=drops_s, **imp)
    rimp = {"carrier_hz": imp["carrier_hz"]} if "carrier_hz" in imp else {}
    r = receive(prog_r, n, fs, [(0.0, 1.0, 0.0, None)], noise_rms=10 ** (ref_noise_db / 20), seed=seed * 7 + 2,
                drops=drops_r, **rimp)
    truth = {"synthetic": True, "D0": D0, "dpi": dpi, "multipath": [list(m) for m in multipath],
             "targets": [{"tau": t[0], "amp": t[1], "doppler_hz": t[2], "power_db_rel_dpi": float(20 * np.log10(t[1])),
                          "env": t[3].__name__ if len(t) > 3 else None} for t in targets],
             "ref_noise_db": ref_noise_db, "surv_noise_db": surv_noise_db, "impair": imp,
             "unrelated_reference": ref_prog_seed is not None, "drops_s": list(drops_s), "drops_r": list(drops_r)}
    return s, r, truth
