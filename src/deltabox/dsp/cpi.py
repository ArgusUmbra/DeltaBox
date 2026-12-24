"""Coherent processing intervals (CPIs) for passive radar from the Phase 3 synchronisation rows (Task 003A).

Input: two channel-sample sources addressed by ABSOLUTE channel index (index 0 = each stream's first sample, the
Phase 3 convention), and the per-block rows of dsp.causal.CausalSync (live_sync_rows.jsonl on hardware, a replay in
simulation).  Row k covers surveillance samples [p, p + N) and carries the CAUSAL correction that was applied live:
  delay D_hat (s[n] ~ r[n + D]), carrier model Phi(n) = Phi_hat + 2 pi cfo_hat (n/fs - t_s)  (Phi_hat = Phi_meas -
  phase_resid), plus the block's own measurement (D_meas, Phi_meas) and its validity.
Sync modes (both use only established, validated Phase 3 quantities; no threshold is changed):
  'causal'  the live correction of each block, exactly (piecewise per 50 ms block).
  'smooth'  non-causal offline: a line through D_meas and a quadratic through unwrapped Phi_meas over the CPI and
            its guard blocks; one continuous model per CPI (absorbs only components slower than ~1/T_cpi).
Validity: every CPI block AND one guard block on each side must be valid ('tracking', confident) and on the
contiguous block grid, and no Phase 3 discontinuity event (step, invalid interval, monitor gap) may touch the span.
Rejected CPIs are reported with the reason; nothing is interpolated or patched across a gap.
The aligned reference r_al[m] = r[m + D] uses a Kaiser-windowed-sinc fractional-delay FIR (ntap 64): the Phase 3
FFT shift with 64-sample pads is accurate for coherence scoring but rings at about -46 dB near block edges.
"""
import numpy as np

from . import align as A

VERSION = "cpi-1.0"
DISCONTINUITY_EVENTS = ("step", "invalid_interval", "monitor_data_gap", "acquisition_failed", "transient")


class ArraySource:
    """Channel samples held in an array whose element 0 is absolute index `base`."""

    def __init__(self, arr, base=0):
        self.arr, self.base = arr, base

    def get(self, a, b):
        if a < self.base or b > self.base + len(self.arr) or a > b:
            raise IndexError(f"source read [{a},{b}) outside [{self.base},{self.base + len(self.arr)})")
        return np.asarray(self.arr[a - self.base:b - self.base])


def frac_fir(df, ntap=64, beta=8.0):
    """FIR h with y[m] = sum_k h[k] x[m + k - ntap/2 + 1] ~ x(m + df), 0 <= df < 1 (band-limited x)."""
    k = np.arange(ntap) - (ntap // 2 - 1)
    h = np.sinc(k - df) * np.kaiser(ntap, beta)
    return h / h.sum()


def shift_read(src, m0, m1, D, ntap=64):
    """r_al[m] = r(m + D) for m in [m0, m1), from integer samples of src (needs [m0+floor(D)-31, m1+floor(D)+33))."""
    Li = int(np.floor(D))
    df = D - Li
    h = frac_fir(df, ntap)
    lo = m0 + Li - (ntap // 2 - 1)
    x = src.get(lo, m1 + Li + ntap // 2 + 1).astype(np.complex128)
    y = np.convolve(x, h[::-1], mode="valid")
    return y[:m1 - m0]


def index_rows(rows):
    return {int(r["k"]): r for r in rows}


def phi_hat(r):
    return float(r["Phi_meas"] - r["phase_resid"])


def block_ok(r):
    return bool(r is not None and r.get("valid") and r.get("status") == "confident" and r.get("state") == "tracking")


def check_span(rk, k0, nblk, N, events, fs, guard=1):
    """Validity of blocks k0..k0+nblk-1 (+guard each side).  Returns None if usable, else a rejection reason."""
    ks = range(k0 - guard, k0 + nblk + guard)
    for k in ks:
        if not block_ok(rk.get(k)):
            return f"block {k} not valid ({'missing' if rk.get(k) is None else rk[k].get('state')})"
    for k in list(ks)[1:]:
        if rk[k]["p"] != rk[k - 1]["p"] + N:
            return f"block grid discontinuous at {k}"
    t0 = rk[k0 - guard]["p"] / fs
    t1 = (rk[k0 + nblk + guard - 1]["p"] + N) / fs
    for e in events or ():
        if e.get("type") not in DISCONTINUITY_EVENTS:
            continue
        a = e.get("t_first", e.get("t_from", e.get("t")))
        b = e.get("t_detect", e.get("t_to", a))
        if a is None:
            continue
        if a - 0.1 <= t1 and b + 0.1 >= t0:
            return f"discontinuity event '{e['type']}' at {a:.3f}-{b:.3f} s"
    return None


def valid_starts(rows, nblk, N, events, fs, hop=None, guard=1):
    """Non-overlapping (hop = nblk) or hopped CPI start blocks that pass check_span; plus rejection tallies."""
    rk = index_rows(rows)
    ks = sorted(rk)
    hop = hop or nblk
    out, rej = [], {}
    k = ks[0] + guard
    while k + nblk + guard - 1 <= ks[-1]:
        why = check_span(rk, k, nblk, N, events, fs, guard)
        if why is None:
            out.append(k)
        else:
            key = why.split(" ")[0] if not why.startswith("discontinuity") else "discontinuity"
            key = "invalid_block" if why.startswith("block") and "not valid" in why else key
            rej[key] = rej.get(key, 0) + 1
        k += hop
    return out, rej


CFO_AGREE_HZ = 1.0               # smooth model vs causal tracker CFO: larger disagreement means a modelling fault


def unwrap_blocks(t, phi, cfo):
    """Continuous carrier phase from per-block phases sampled every ~50 ms.  np.unwrap alone is wrong once
    |CFO| > 1 / (2 dt) = 10 Hz (more than pi per block); the expected advance 2 pi cfo dt (tracker CFO) is added
    and only the deviation from it is wrapped."""
    dt = np.diff(t)
    adv = 2 * np.pi * 0.5 * (cfo[1:] + cfo[:-1]) * dt
    dev = np.angle(np.exp(1j * (np.diff(phi) - adv)))
    return np.concatenate([[phi[0]], phi[0] + np.cumsum(adv + dev)])


def models(rk, k0, nblk, fs, mode, guard=1):
    """Per-block (D, phase function) for the CPI blocks."""
    ks = list(range(k0, k0 + nblk))
    if mode == "causal":
        out = []
        for k in ks:
            r = rk[k]
            cf, ph, tc = float(r["cfo_hat"]), phi_hat(r), float(r["t_s"])
            out.append((lambda t, D=float(r["D_hat"]): D, lambda n, cf=cf, ph=ph, tc=tc: 2 * np.pi * cf * (n / fs - tc) + ph))
        return out, {"mode": "causal"}
    if mode != "smooth":
        raise ValueError(mode)
    kg = list(range(k0 - guard, k0 + nblk + guard))
    t = np.array([rk[k]["t_s"] for k in kg])
    d = np.array([rk[k]["D_meas"] for k in kg])
    ph = unwrap_blocks(t, np.array([rk[k]["Phi_meas"] for k in kg]), np.array([rk[k]["cfo_hat"] for k in kg]))
    tr = float(t.mean())
    cd = np.polyfit(t - tr, d, 1)
    cp = np.polyfit(t - tr, ph, 2) if len(t) >= 4 else np.polyfit(t - tr, ph, 1)
    info = {"mode": "smooth", "t_ref": tr, "delay_poly": cd.tolist(), "phase_poly": cp.tolist(),
            "delay_resid_rms": float(np.std(d - np.polyval(cd, t - tr))),
            "phase_resid_rms": float(np.std(ph - np.polyval(cp, t - tr))),
            "cfo_hz_mid": float(cp[-2] / (2 * np.pi))}
    cfo_trk = float(np.median([rk[k]["cfo_hat"] for k in kg]))
    if abs(info["cfo_hz_mid"] - cfo_trk) > CFO_AGREE_HZ:
        raise ValueError(f"smooth phase model CFO {info['cfo_hz_mid']:.2f} Hz disagrees with the tracker "
                         f"({cfo_trk:.2f} Hz): CPI refused")
    out = []
    for k in ks:
        out.append((lambda t, cd=cd, tr=tr: float(np.polyval(cd, t - tr)), lambda n, cp=cp, tr=tr: np.polyval(cp, n / fs - tr)))
    return out, info


def build(src_s, src_r, rows, k0, nblk, fs, N, tmax=64, tail=16, mode="causal", events=None, guard=1, ntap=64,
          sub=None, check=True):
    """Aligned CPI from blocks k0..k0+nblk-1.  Returns dict with s (corrected surveillance), r_ext and o (aligned
    reference r_al[m] = r_ext[m + o], m in [-tmax, n + tail)), provenance, or raises ValueError with the reason.
    sub: delay pieces per block (default 1 for 'causal' = the live correction exactly; 8 for 'smooth', so the
    modelled delay drift is applied in 6.25 ms steps: a once-per-block delay step would put a line at 20 Hz).
    check=False skips the validity gate: SIMULATION DEMONSTRATION ONLY (shows what an unrejected discontinuity does);
    the CPI is then marked 'unchecked' and must never be used on hardware data."""
    sub = sub or (1 if mode == "causal" else 8)
    if N % sub:
        raise ValueError("block length must be a whole number of delay pieces")
    rk = rows if isinstance(rows, dict) else index_rows(rows)
    why = check_span(rk, k0, nblk, N, events, fs, guard)
    if why and check:
        raise ValueError(why)
    if not check and mode == "smooth":
        raise ValueError("unchecked CPIs are causal-mode demonstrations only")
    mods, info = models(rk, k0, nblk, fs, mode, guard)
    p0 = int(rk[k0]["p"])
    n = nblk * N
    s_raw = src_s.get(p0, p0 + n).astype(np.complex128)
    s = np.empty(n, np.complex64)
    r_ext = np.empty(tmax + n + tail, np.complex64)
    Ds = []
    q = N // sub
    for i, (Df, phf) in enumerate(mods):
        a = i * N
        idx = np.arange(p0 + a, p0 + a + N, dtype=np.float64)
        s[a:a + N] = s_raw[a:a + N] * np.exp(-1j * phf(idx))
        for j in range(sub):
            b = a + j * q
            D = Df((p0 + b + q / 2) / fs)
            Ds.append(D)
            m0 = p0 + b - (tmax if i == 0 and j == 0 else 0)
            m1 = p0 + b + q + (tail if i == nblk - 1 and j == sub - 1 else 0)
            r_ext[m0 - p0 + tmax:m1 - p0 + tmax] = shift_read(src_r, m0, m1, D, ntap)
    return {"s": s, "r_ext": r_ext, "o": tmax, "tail": tail, "n0": p0, "N": n, "k0": k0, "nblk": nblk,
            "blocks": [int(k) for k in range(k0, k0 + nblk)], "t0_s": p0 / fs, "t1_s": (p0 + n) / fs,
            "surv_raw_index": None, "D_first": Ds[0], "D_last": Ds[-1], "sync": info, "mode": mode, "sub": sub,
            "checked": bool(check), "unchecked_reason": None if check else why,
            "version": VERSION}
