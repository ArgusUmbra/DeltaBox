"""EXPERIMENTAL (Phase 5 Task 006B): deterministic synthetic benchmark scenes for broadcast-programme leakage.

Every scene is labelled synthetic and fully determined by (kind, seed, echoes, impairments).  The FM programme is
generated as an instantaneous-frequency series (so time-varying programmes are possible), the reference and the
surveillance channel carry the same programme, and injected echoes are delayed, Doppler-shifted copies with explicit
ground truth.  Output CPIs have the layout of the aligned CPIs used by discriminate.explain (s, r_ext, o, N, n0).

Programme kinds:
  music    - 32 steady tones, log-uniform 30 Hz - 15 kHz, pinkish weights, 25 kHz rms deviation, 19 kHz pilot, stereo
             subcarrier tones (the fmsim.program recipe, re-implemented here with a private generator);
  bass     - music plus three bass tones at 40-60 Hz carrying half of the audio deviation power, each with a slow
             (0.2-0.5 Hz) amplitude envelope;
  speech   - a voiced source (fundamental 100-220 Hz drifting, 12 harmonics, 1/k weights) gated on and off in
             80-300 ms syllables, 15 kHz rms deviation while voiced, pilot always on;
  low_mod  - music with 800 Hz rms deviation, 200 Hz pilot, no stereo (the 003B C08 low-modulation recipe).
"""
import numpy as np

VERSION = "programme-bench-0.1-experimental"
FS = 512_000
N = 1_024_000                    # 2 s CPI (the 005B x100 configuration)
TM, TAIL = 64, 64
MULTIPATH = ((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178), (35.0, 0.01))   # 003B static multipath
KINDS = ("music", "bass", "speech", "low_mod")


def _tones(rng, n_tones, dev_rms, stereo, pilot, pilot_dev):
    fa = np.exp(rng.uniform(np.log(30), np.log(15_000), n_tones))
    d = 1.0 / np.sqrt(fa / 30) * rng.uniform(0.5, 1.5, n_tones)
    f, w = [fa], [d]
    if stereo:
        f.append(rng.uniform(23_000, 53_000, n_tones // 2))
        w.append(0.15 * rng.uniform(0.5, 1.5, n_tones // 2))
    f, w = np.concatenate(f), np.concatenate(w)
    w *= dev_rms / np.sqrt(np.sum(w ** 2) / 2)
    th = rng.uniform(0, 2 * np.pi, len(f))
    if pilot:
        f, w, th = np.append(f, 19_000.0), np.append(w, pilot_dev), np.append(th, rng.uniform(0, 2 * np.pi))
    return f, w, th


def instantaneous_frequency(kind, seed, n, fs=FS):
    """Programme instantaneous frequency (Hz) for n samples, plus a description of its bass lines (truth)."""
    if kind not in KINDS:
        raise ValueError(f"unknown programme kind {kind!r}")
    rng = np.random.default_rng([seed, KINDS.index(kind), 6])
    t = np.arange(n) / fs
    info = {"kind": kind, "seed": int(seed), "bass_hz": []}
    if kind == "speech":
        f0 = 100 + 120 * rng.uniform() + 20 * np.sin(2 * np.pi * rng.uniform(0.2, 0.6) * t + rng.uniform(0, 6.3))
        ph0 = 2 * np.pi * np.cumsum(f0) / fs
        x = sum(np.sin(k * ph0 + rng.uniform(0, 6.3)) / k for k in range(1, 13))
        gate = np.zeros(n)
        i = 0
        while i < n:
            ln = int(rng.uniform(0.08, 0.30) * fs)
            gate[i:i + ln] = rng.uniform() < 0.6
            i += ln
        g = np.convolve(gate, np.ones(512) / 512, "same")             # 1 ms attack/decay
        x = x * g
        x *= 15_000.0 / max(np.sqrt(np.mean(x[g > 0.5] ** 2)) if np.any(g > 0.5) else 1.0, 1e-12)
        x += 7_500.0 * np.sin(2 * np.pi * 19_000.0 * t + rng.uniform(0, 6.3))
        return x, info
    low = kind == "low_mod"
    f, w, th = _tones(rng, 32, 800.0 if low else 25_000.0, not low, True, 200.0 if low else 7_500.0)
    x = np.zeros(n)
    for fi, wi, ti in zip(f, w, th):
        x += wi * np.sin(2 * np.pi * fi * t + ti)
    if kind == "bass":
        audio_rms = 25_000.0 / np.sqrt(2)                             # half of the audio deviation power to the bass
        fb = np.sort(rng.uniform(40.0, 60.0, 3))
        for fbk in fb:
            env = 0.6 + 0.4 * np.sin(2 * np.pi * rng.uniform(0.2, 0.5) * t + rng.uniform(0, 6.3))
            x += audio_rms * np.sqrt(2 / 3) * env * np.sin(2 * np.pi * fbk * t + rng.uniform(0, 6.3))
        info["bass_hz"] = [float(v) for v in fb]
    return x, info


def _delayed(phase, tau, n0, n):
    """exp(j phase(t - tau)) on samples n0 .. n0+n-1 (tau in samples, fractional by linear interpolation of the
    unwrapped phase; phase is smooth relative to the sample rate)."""
    k = np.arange(n0, n0 + n) - tau
    return np.exp(1j * np.interp(k, np.arange(len(phase)), phase))


def _slow_gain(rng, n, fs, rel_rms, hz):
    """Complex band-limited (|nu| <= hz) random gain fluctuation with rms rel_rms."""
    nb = int(np.ceil(2 * hz * n / fs)) + 1
    F = np.zeros(n, np.complex128)
    F[:nb] = rng.standard_normal(nb) + 1j * rng.standard_normal(nb)
    F[-nb + 1:] = rng.standard_normal(nb - 1) + 1j * rng.standard_normal(nb - 1)
    wv = np.fft.ifft(F)
    return wv * rel_rms / np.sqrt(np.mean(np.abs(wv) ** 2))


def scene(kind, seed, echoes=(), n=N, fs=FS, multipath=MULTIPATH, wander_db=-30.0, wander_hz=0.5,
          timing_samples=0.02, timing_hz=0.6, ref_noise_db=-28.0, surv_noise_db=-28.0, mp_wander=None):
    """Aligned synthetic CPI and its truth.  echoes: iterable of (tau_samples, amplitude_db_re_direct, doppler_hz).
    Direct path gain 1 with slow complex gain wander (band-limited random walk, rms wander_db re direct, |nu| <=
    wander_hz) and sinusoidal timing wander (timing_samples peak at timing_hz); static multipath; reference noise and
    surveillance noise in dB re the direct path power per sample.  mp_wander: {path index: (relative rms, hz)} slow
    gain wander of individual multipath paths (a time-varying near-delay channel; the Task 006B ridge hypothesis)."""
    rng = np.random.default_rng([seed, KINDS.index(kind), 7])
    rng_mp = np.random.default_rng([seed, KINDS.index(kind), 8])
    m = TM + n + TAIL + 128
    fi, info = instantaneous_frequency(kind, seed, m, fs)
    phase = 2 * np.pi * np.cumsum(fi) / fs
    t = (np.arange(n)) / fs
    tt = np.arange(n) / fs
    # direct path with timing wander
    d = timing_samples * np.sin(2 * np.pi * timing_hz * tt + rng.uniform(0, 6.3))
    k = np.arange(TM + 64, TM + 64 + n) - d
    direct = np.exp(1j * np.interp(k, np.arange(m), phase))
    if wander_db is not None:
        direct = direct * (1 + _slow_gain(rng, n, fs, 10 ** (wander_db / 20), wander_hz))
    s = direct
    for i, (tau, g) in enumerate(multipath):
        p = g * _delayed(phase, tau, TM + 64, n)
        if mp_wander and i in mp_wander:
            rel, hz = mp_wander[i]
            p = p * (1 + _slow_gain(rng_mp, n, fs, rel, hz))
        s = s + p
    truth = []
    for tau, adb, fd in echoes:
        a = 10 ** (adb / 20)
        s = s + a * _delayed(phase, tau, TM + 64, n) * np.exp(2j * np.pi * fd * t)
        truth.append({"tau": float(tau), "amplitude_db": float(adb), "doppler_hz": float(fd)})
    s = s + 10 ** (surv_noise_db / 20) / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    lr = TM + n + TAIL
    r = np.exp(1j * phase[64:64 + lr])
    r = r + 10 ** (ref_noise_db / 20) / np.sqrt(2) * (rng.standard_normal(lr) + 1j * rng.standard_normal(lr))
    c = {"s": s.astype(np.complex64), "r_ext": r.astype(np.complex64), "o": TM, "N": n, "n0": 0,
         "synthetic": True}
    return c, {"programme": info, "echoes": truth, "impairments": {
        "multipath": [list(x) for x in multipath], "wander_db": wander_db, "wander_hz": wander_hz,
        "timing_samples": timing_samples, "timing_hz": timing_hz, "ref_noise_db": ref_noise_db,
        "surv_noise_db": surv_noise_db, "mp_wander": {str(k): list(v) for k, v in (mp_wander or {}).items()}},
        "version": VERSION}
