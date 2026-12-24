"""SIMULATION ONLY - source-discrimination scenes for Task 003B.  Never used on hardware data; every output written
from it is labelled 'synthetic'.

Extends radarsim (exact-time FM paths) with components that are NOT the broadcast and with receiver impairments:
  carriers     (f_hz, power_db, where[, ref_db, phase])  CW tone at channel frequency f_hz; power relative to the
               surveillance direct path; where = 'surv' (surveillance antenna only) or 'both' (also in the reference at
               ref_db relative to the reference direct path, independent constant phase)
  modulated    dict(f_hz, power_db, dev_hz, rate_hz, where, on=(t0, t1) | None, drift_hz_s, seed): narrowband FM
               (random multi-tone audio, deviation dev_hz) - an independently modulated transmission, optionally
               gated and drifting
  cochannel    dict(power_db, prog_seed, f_hz, where, ref_db): a second broadcast-like FM programme
  mains        {h: (gain_db, phase_db)}: multiplicative power-line ripple of the SURVEILLANCE chain relative to the
               reference, lines at h * mains_hz (gain_db / phase_db = sideband-pair power of the AM / PM part)
  wander       dict(level_db_hz, f_ref_hz, slope): slow relative phase wander, PSD level_db_hz (rad^2/Hz) at f_ref_hz
               falling as f^-slope (residual synchronisation error / oscillator wander)
  timing       dict(amp_samples, f_hz): sinusoidal relative timing wander of the surveillance DIRECT path, evaluated
               exactly (fm_phase at t + d(t)) - residual delay error of the per-CPI synchronisation model
  cfo_resid_hz residual carrier offset of the surveillance after synchronisation (phase ramp)
  spur         (f_hz, power_db[, df_hz]): a receiver-intrinsic spur in BOTH receivers at nominally the same channel
               frequency; each follows its own crystal, so after synchronisation the surveillance copy is offset by
               df_hz (default 5 Hz, i.e. ~0.05 ppm of 99 MHz plus the CFO correction) - incoherent between channels
MAINS_MEASURED approximates the line levels measured on the Phase 3 recordings (Task 003B, relative residual q).
"""
import numpy as np

from . import fmsim as S
from . import radarsim as RS

MAINS_MEASURED = {1: (-50.0, -54.0), 2: (-32.0, -28.0), 3: (-62.0, -62.0), 4: (-55.0, -41.0), 6: (-42.0, -37.5),
                  8: (-48.0, -43.0), 10: (-60.0, -54.0), 12: (-56.0, -54.0), 14: (-60.0, -54.0), 16: (-52.0, -51.0),
                  18: (-52.0, -54.0), 20: (-63.0, -54.0), 22: (-66.0, -56.0), 24: (-59.0, -58.0)}


def _t(n, fs, start_s=0.0):
    return start_s + np.arange(n) / fs


def nbfm(n, fs, f_hz, dev_hz=2500.0, rate_hz=3000.0, seed=0, drift_hz_s=0.0, start_s=0.0):
    """Unit-power narrowband FM: random multi-tone audio up to rate_hz, deviation dev_hz, carrier f_hz (+ drift)."""
    rng = np.random.default_rng(seed)
    fa = rng.uniform(100.0, rate_hz, 8)
    da = rng.uniform(0.5, 1.0, 8)
    da *= dev_hz / np.sqrt(np.sum(da ** 2) / 2)
    th = rng.uniform(0, 2 * np.pi, 8)
    t = _t(n, fs, start_s)
    ph = 2 * np.pi * (f_hz * t + 0.5 * drift_hz_s * t ** 2) + rng.uniform(0, 2 * np.pi)
    for f, d, p in zip(fa, da, th):
        ph -= (d / f) * np.cos(2 * np.pi * f * t + p)
    return np.exp(1j * ph)


def wander_phase(n, fs, level_db_hz=-30.0, f_ref_hz=0.25, slope=2.0, f_min=0.05, seed=0):
    """Gaussian phase process with one-sided PSD level * (f_ref / f)^slope for f >= f_min (flat below)."""
    rng = np.random.default_rng(seed)
    m = 1 << int(np.ceil(np.log2(n)))
    f = np.fft.rfftfreq(m, 1 / fs)
    psd = 10 ** (level_db_hz / 10) * (f_ref_hz / np.maximum(f, f_min)) ** slope
    psd[0] = 0.0
    spec = np.sqrt(psd * fs * m / 2) * (rng.standard_normal(len(f)) + 1j * rng.standard_normal(len(f)))
    return np.fft.irfft(spec, m)[:n]


def mains_mod(n, fs, lines, mains_hz=60.0, seed=0, start_s=0.0):
    """Complex multiplicative factor (1 + a(t)) exp(j p(t)) with lines at h * mains_hz."""
    rng = np.random.default_rng(seed)
    t = _t(n, fs, start_s)
    a = np.zeros(n)
    p = np.zeros(n)
    for h, (gdb, pdb) in lines.items():
        w = 2 * np.pi * h * mains_hz * t
        a += np.sqrt(2 * 10 ** (gdb / 10)) * np.cos(w + rng.uniform(0, 2 * np.pi))
        p += np.sqrt(2 * 10 ** (pdb / 10)) * np.cos(w + rng.uniform(0, 2 * np.pi))
    return (1 + a) * np.exp(1j * p)


def scene(seed=1, n=1 << 20, fs=512_000, dpi=1.0, multipath=((1.0, 0.10), (2.6, 0.05), (7.0, 0.0316)), targets=(),
          carriers=(), modulated=(), cochannel=(), spur=None, mains=None, mains_hz=60.0, wander=None,
          timing=None, cfo_resid_hz=0.0, ref_noise_db=-28.0, surv_noise_db=-28.0, prog_kw=None, ref_prog_seed=None,
          tm=64, tail=48):
    """Aligned CPI dict like analysis.radar_003a._alg: s (length n), r_ext with offset tm (r_al[m] = r_ext[m + tm]).
    multipath: (tau samples, amplitude) static paths; targets: (tau, amplitude, doppler_hz[, env]) as radarsim.
    Returns (cpi, truth)."""
    L = tm + n + tail
    prog = S.program(seed, **(prog_kw or {}))
    prog_r = prog if ref_prog_seed is None else S.program(ref_prog_seed, **(prog_kw or {}))
    paths = []
    if dpi and not timing:
        paths.append((0.0, dpi, 0.0, None))
    for tau, g in multipath:
        paths.append((tau / fs, g * (dpi or 1.0), 0.0, None))
    for tg in targets:
        paths.append((tg[0] / fs, tg[1] * (dpi or 1.0), tg[2], tg[3] if len(tg) > 3 else None))
    s = RS.receive(prog, L, fs, paths).astype(np.complex128) if paths else np.zeros(L, np.complex128)
    if dpi and timing:
        tt = np.arange(L) / fs
        d = timing["amp_samples"] * np.sin(2 * np.pi * timing["f_hz"] * tt) / fs
        s += dpi * np.exp(1j * S.fm_phase(prog, tt + d))
    r = RS.receive(prog_r, L, fs, [(0.0, 1.0, 0.0, None)]).astype(np.complex128)
    rng = np.random.default_rng(seed * 13 + 5)
    t = _t(L, fs, -tm / fs)
    ref_amp = 1.0
    sa = dpi or 1.0
    for cr in carriers:
        f, pdb, where = cr[0], cr[1], cr[2]
        ph = cr[4] if len(cr) > 4 else rng.uniform(0, 2 * np.pi)
        x = np.exp(1j * (2 * np.pi * f * t + ph))
        s += sa * 10 ** (pdb / 20) * x
        if where == "both":
            rdb = cr[3] if len(cr) > 3 and cr[3] is not None else pdb
            r += ref_amp * 10 ** (rdb / 20) * x * np.exp(1j * rng.uniform(0, 2 * np.pi))
    for md in modulated:
        x = nbfm(L, fs, md["f_hz"], md.get("dev_hz", 2500.0), md.get("rate_hz", 3000.0), md.get("seed", 0),
                 md.get("drift_hz_s", 0.0), start_s=-tm / fs)
        if md.get("on"):
            t0, t1 = md["on"]
            x = x * ((t >= t0) & (t < t1))
        s += sa * 10 ** (md["power_db"] / 20) * x
        if md.get("where") == "both":
            r += 10 ** (md.get("ref_db", md["power_db"]) / 20) * x * np.exp(1j * rng.uniform(0, 2 * np.pi))
    for cc in cochannel:
        p2 = S.program(cc["prog_seed"], **(prog_kw or {}))
        x = RS.receive(p2, L, fs, [(0.0, 1.0, 0.0, None)]).astype(np.complex128) * np.exp(2j * np.pi * cc.get("f_hz", 0.0) * t)
        s += sa * 10 ** (cc["power_db"] / 20) * x
        if cc.get("where") == "both":
            r += 10 ** (cc.get("ref_db", cc["power_db"]) / 20) * x * np.exp(1j * rng.uniform(0, 2 * np.pi))
    if spur:
        f, pdb = spur[:2]
        df = spur[2] if len(spur) > 2 else 5.0
        s += sa * 10 ** (pdb / 20) * np.exp(1j * (2 * np.pi * (f + df) * t + rng.uniform(0, 2 * np.pi)))
        r += 10 ** (pdb / 20) * np.exp(1j * (2 * np.pi * f * t + rng.uniform(0, 2 * np.pi)))
    if mains:
        s *= mains_mod(L, fs, mains, mains_hz, seed=seed * 3 + 1, start_s=-tm / fs)
    if wander:
        s *= np.exp(1j * wander_phase(L, fs, seed=seed * 3 + 2, **wander))
    if cfo_resid_hz:
        s *= np.exp(2j * np.pi * cfo_resid_hz * t)
    nz = lambda db, k: 10 ** (db / 20) / np.sqrt(2) * (np.random.default_rng(seed * 7 + k).standard_normal(L)
                                                       + 1j * np.random.default_rng(seed * 7 + k + 100).standard_normal(L))
    s += sa * nz(surv_noise_db, 1)
    r += nz(ref_noise_db, 2)
    truth = {"synthetic": True, "dpi": dpi, "multipath": [list(m) for m in multipath],
             "targets": [{"tau": tg[0], "amp_db": float(20 * np.log10(tg[1])), "doppler_hz": tg[2],
                          "env": tg[3].__name__ if len(tg) > 3 else None} for tg in targets],
             "carriers": [list(c[:4]) for c in carriers], "modulated": [{k: v for k, v in m.items()} for m in modulated],
             "cochannel": [dict(c) for c in cochannel], "spur": spur, "mains": mains is not None,
             "mains_hz": mains_hz if mains else None, "wander": wander,
             "timing": timing, "cfo_resid_hz": cfo_resid_hz, "ref_noise_db": ref_noise_db,
             "surv_noise_db": surv_noise_db, "unrelated_reference": ref_prog_seed is not None, "prog_kw": prog_kw}
    c = {"s": s[tm:tm + n].astype(np.complex64), "r_ext": r.astype(np.complex64), "o": tm, "N": n, "n0": 0,
         "tail": tail, "synthetic": True}
    return c, truth


def ramp_env(t0, t1, g0=0.0, g1=1.0):
    """Path strength changing linearly from g0 at t0 to g1 at t1 (amplitude-changing propagation path)."""
    def ramp(t):
        return g0 + (g1 - g0) * np.clip((t - t0) / (t1 - t0), 0.0, 1.0)
    return ramp
