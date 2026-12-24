"""Phase 4 Task 003A: passive-radar foundation - observability, synthetic ground truth, real-RF background.

Subcommands (python -m deltabox.analysis.radar_003a <cmd>):
  synthetic   SIMULATED: sign table, multi-target scene, cancellation retention, ideal-sync MDS, controls,
              bandwidth vs FM deviation.
  e2e         SIMULATED: raw-level u8 scenes (digital mixer, quantisation, drift, CFO, sample drops) through the
              Phase 3 live synchroniser (LiveSync, as on hardware), then CPIs and CAFs: causal vs smooth sync.
  real        MEASURED: verified Phase 3 recordings - bandwidth/ACF, direct-path correlation, CAF background per
              method and integration time, controls, direct-path stability spectrum, synthetic injection into the
              real background (labelled as such).
Raw IQ is only read.  Outputs: results/processed/phase4_task003a/{synthetic,e2e,real}/ (compact JSON + NPZ).
Every JSON carries 'data_kind' (synthetic | measured | synthetic_injection_into_measured) and the code fingerprint.
"""
import json
import os
import sys
import time

import numpy as np
from scipy import signal

from ..dsp import align as A
from ..dsp import caf as X
from ..dsp import cpi as P
from ..dsp import fmsim as S
from ..dsp import radarsim as RS
from ..provenance.runs import PROCESSED, RAW, code_fingerprint

OUT = os.path.join(PROCESSED, "phase4_task003a")
C0 = 299_792_458.0
F_STATION = 100_000_000.0
LAM = C0 / F_STATION
FS = 512_000
NB = 25_600                      # 50 ms Phase 3 block
THR_DB = 13.0                    # map-level feature threshold over the robust floor (justified by the controls)
TAUS = np.arange(-16, 49)
TAPS = tuple(range(-8, 17))
METHODS = {"none": None, "proj": dict(taps=(0,), seg=None), "eca": dict(taps=TAPS, seg=None),
           "ecab50": dict(taps=TAPS, seg=NB), "ecab500": dict(taps=TAPS, seg=10 * NB)}
GUARD = 20                       # 1 s guard blocks each side (validity and the smooth-sync fit span)
CONFIG = {"version": [X.VERSION, P.VERSION], "fs": FS, "block": NB, "L": 256, "win": "hann", "pad": 4,
          "taus": [int(TAUS[0]), int(TAUS[-1])], "taps": [TAPS[0], TAPS[-1]], "load": 1e-6, "guard_blocks": GUARD,
          "thr_db": THR_DB, "floor": "median/ln2 over |f|>=5 Hz", "frac_fir": "kaiser-sinc 64 taps beta 8",
          "sync_default": "smooth", "methods": {k: (None if v is None else {"taps": [v["taps"][0], v["taps"][-1]],
                                                                           "seg": v["seg"]}) for k, v in METHODS.items()}}


def _j(o):
    if isinstance(o, np.complexfloating):
        return [float(o.real), float(o.imag)]
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, complex):
        return [o.real, o.imag]
    raise TypeError(type(o))


def save(sub, name, obj):
    d = os.path.join(OUT, sub)
    os.makedirs(d, exist_ok=True)
    obj = dict(obj, code_fingerprint=code_fingerprint(), config=CONFIG, config_hash=X.config_hash(CONFIG))
    with open(os.path.join(d, name), "w") as f:
        json.dump(obj, f, indent=1, default=_j)
    return os.path.join(d, name)


def classify(p, T):
    f, t = abs(p["f_hz"]), p["tau"]
    dop = "zero_doppler" if f < 2.0 / T else ("slow" if f <= 3.0 else "fast")
    reg = "negative_delay_control" if t < 0 else ("zero_delay_cell" if t <= 3 else "positive_delay")
    return dop, reg


def maps_for(c, methods=("none", "proj", "eca", "ecab50"), taus=TAUS, fmax=50.0, keep=False):
    """CAF maps of one CPI under each method.  Returns {method: summary} (+ 'map' arrays if keep)."""
    out = {}
    for name in methods:
        kw = METHODS[name]
        if kw is None:
            e, inf = c["s"], {"suppression_db": 0.0}
        else:
            e, inf = X.cancel(c["s"], c["r_ext"], c["o"], **kw)
        m = X.caf(e, c["r_ext"], c["o"], taus, FS, fmax=fmax)
        fl, _ = X.noise_floor(m["power"], m["freqs"])
        feats = X.peaks_over(m["power"], m["taus"], m["freqs"], fl, THR_DB, max_n=400)
        hi = np.abs(m["freqs"]) >= 5.0
        prof = 10 * np.log10(np.median(m["power"][:, hi], 1) / np.log(2))
        z = list(m["taus"]).index(0) if 0 in m["taus"] else None
        o = {"suppression_db": inf["suppression_db"], "cond": inf.get("cond_max"), "floor_db": 10 * np.log10(fl),
             "max_snr_db": float(10 * np.log10(m["power"].max() / fl)),
             "floor_theory_db": m["floor_theory_db"], "features": feats, "n_features": len(feats),
             "floor_per_delay_db": prof, "peak_db": float(m["power_db"].max())}
        if z is not None:
            o["tau0_doppler_db_rel_floor"] = (m["power_db"][z] - 10 * np.log10(fl)).astype(np.float32)
        if keep:
            o["map_db"] = m["power_db"].astype(np.float32)
            o["map_rel_floor_db"] = (m["power_db"] - 10 * np.log10(fl)).astype(np.float32)
        o["freqs"] = m["freqs"]
        o["_e"] = e
        out[name] = o
    return out


def strip(d):
    return {k: v for k, v in d.items() if not k.startswith("_") and k not in ("map_db", "map_rel_floor_db", "freqs")}


# ===================================================================== theory =====================================
def theory():
    fs = FS
    res = {"data_kind": "theory", "lambda_m": LAM, "channel_rate": fs, "sample_path_m": C0 / fs,
           "sample_us": 1e6 / fs}
    res["doppler"] = [{"T_s": T, "rect_res_hz": 1 / T, "hann_3db_hz": 1.44 / T, "hann_null_hz": 2 / T,
                       "bins_per_hz_pad4": 4 * T} for T in (0.5, 1, 2, 4, 8)]
    res["doppler_ambiguity_hz"] = fs / 256 / 2
    res["max_bistatic_doppler_hz_per_mps"] = 2 / LAM
    res["motions"] = [{"motion": k, "v_mps": v, "fD_max_hz": 2 * v / LAM, "fD_typ_hz": v / LAM}
                      for k, v in (("slow walk", 0.5), ("walk", 1.0), ("brisk walk", 1.5), ("arm/board swing", 2.0),
                                   ("ceiling fan blade tip (0.6 m, 3 rev/s)", 2 * np.pi * 0.6 * 3))]
    rr = []
    for sig in (0.5, 1.0, 2.0):
        for R in (2.0, 3.0, 5.0, 10.0, 30.0):
            rr.append({"rcs_m2": sig, "R_rx_m": R, "echo_rel_direct_db": 10 * np.log10(sig / (4 * np.pi * R ** 2)),
                       "far_field": R > 2 * LAM})
    res["echo_strength_far_field"] = rr
    res["excess_path_near_receiver"] = {"formula": "dL ~= R_rx (1 - cos theta), theta = angle(target, Tx) seen from Rx",
                                        "R_rx_10m_max_m": 20.0, "in_samples": 20.0 / (C0 / fs)}
    return res


# ===================================================================== synthetic ==================================
def _alg(n, **kw):
    tm, tl = 64, 16
    s, r, truth = RS.scene(n=tm + n + tl, **kw)
    return {"s": s[tm:tm + n], "r_ext": r, "o": tm, "N": n}, truth


def syn_signs():
    rows = []
    for tau in (0, 2, 9, 30):
        for fd in (-17.0, -4.0, -1.5, 1.5, 4.0, 17.0):
            c, _ = _alg(256_000, seed=40 + tau, dpi=1.0, multipath=(), targets=((tau, 0.01, fd),),
                        ref_noise_db=-50, surv_noise_db=-50, prog_kw=dict(n_tones=32))
            e, _ = X.cancel(c["s"], c["r_ext"], c["o"], TAPS)
            m = X.caf(e, c["r_ext"], c["o"], np.arange(-16, 41), FS, fmax=25)
            i, j = np.unravel_index(np.argmax(m["power"]), m["power"].shape)
            rows.append({"tau_true": tau, "f_true": fd, "tau_found": int(m["taus"][i]), "f_found": float(m["freqs"][j]),
                         "ok": int(m["taus"][i]) == tau and abs(m["freqs"][j] - fd) <= 0.25})
    return rows


SCENE_MT = dict(seed=21, dpi=1.0, multipath=((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178)),
                ref_noise_db=-28.0, surv_noise_db=-28.0)
TARGETS_MT = [(5, 10 ** (-40 / 20), 12.0), (9, 10 ** (-45 / 20), -7.0), (0, 10 ** (-35 / 20), 2.5),
              (14, 10 ** (-40 / 20), -20.0, RS.step_env(1.0))]


def syn_multitarget():
    n = 2 * FS
    c, truth = _alg(n, targets=TARGETS_MT, **SCENE_MT)
    res = {"truth": truth, "methods": {}}
    keep = {}
    for name in ("none", "proj", "eca", "ecab50", "ecab500"):
        mm = maps_for(c, (name,), taus=np.arange(-16, 33), keep=True)[name]
        rec = []
        fl = 10 ** (mm["floor_db"] / 10)
        for t in truth["targets"]:
            near = [p for p in mm["features"] if abs(p["tau"] - t["tau"]) <= 1 and abs(p["f_hz"] - t["doppler_hz"]) <= 1.0]
            rec.append({"tau": t["tau"], "f": t["doppler_hz"], "power_db_rel_dpi": t["power_db_rel_dpi"],
                        "detected": bool(near), "snr_db": near[0]["snr_db"] if near else None,
                        "found_at": [near[0]["tau"], near[0]["f_hz"]] if near else None})
        others = [p for p in mm["features"] if not any(abs(p["tau"] - t["tau"]) <= 1 and abs(p["f_hz"] - t["doppler_hz"]) <= 1.0
                                                       for t in truth["targets"])]
        res["methods"][name] = {"suppression_db": mm["suppression_db"], "floor_db": mm["floor_db"], "targets": rec,
                                "other_features": others[:30], "n_other": len(others),
                                "n_other_zero_doppler": sum(abs(p["f_hz"]) < 1.0 for p in others)}
        keep[name] = mm["map_rel_floor_db"]
        keep["freqs"] = mm["freqs"]
    np.savez_compressed(os.path.join(OUT, "synthetic", "multitarget_maps.npz"), taus=np.arange(-16, 33), **keep)
    return res


def _raw(m):
    return m["chi"] * np.sqrt(m["Es"] * m["Er"])


def syn_retention():
    """Target retention vs Doppler: |CAF(P t)|^2 / |CAF(t)|^2 at the target cell (P = canceller from r only)."""
    n = 2 * FS
    tm = 64
    prog = S.program(31, n_tones=32)
    r = RS.receive(prog, tm + n + 16, FS, [(0.0, 1.0, 0.0, None)], noise_rms=10 ** (-30 / 20), seed=3)
    out = {}
    fds = (0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 20.0, 40.0)
    cans = {k: X.Canceller(r, tm, n, **METHODS[k]) for k in ("proj", "eca", "ecab50", "ecab500")}
    for tau in (0, 3):
        base = RS.receive(prog, tm + n + 16, FS, [(tau / FS, 1.0, 0.0, None)])[tm:tm + n]
        tt = np.arange(n) / FS
        for fd in fds:
            t = (base * np.exp(2j * np.pi * fd * tt)).astype(np.complex64)
            m0 = X.caf(t, r, tm, [tau], FS, fmax=50)
            ref = np.max(np.abs(_raw(m0)) ** 2)
            for k, cn in cans.items():
                e, _ = cn.apply(t)
                m1 = X.caf(e, r, tm, [tau], FS, fmax=50)
                j = int(np.argmin(np.abs(m1["freqs"] - fd)))
                v = np.max(np.abs(_raw(m1)[0, max(0, j - 2):j + 3]) ** 2)
                out.setdefault(f"tau{tau}", {}).setdefault(k, []).append({"f_hz": fd, "retention_db": 10 * np.log10(v / ref)})
    return {"T_s": 2.0, "dopplers": fds, "retention": out}


def detect_scan(Cbg, Ct, freqs, taus, tau, fd, a_db=np.arange(-100, 1, 1.0), f_excl=5.0):
    """Smallest a (dB rel. direct path) with: target cell (3x3 max) >= THR over the combined map's floor AND >= 3 dB
    over the background-only cell, holding for every larger a in the scan.  Cbg, Ct: unnormalised complex maps."""
    i = int(np.argmin(np.abs(taus - tau)))
    j = int(np.argmin(np.abs(freqs - fd)))
    sl = (slice(max(0, i - 1), i + 2), slice(max(0, j - 1), j + 2))
    hi = np.abs(freqs) >= f_excl
    bg_cell = np.max(np.abs(Cbg[sl]) ** 2)
    det = []
    for a in a_db:
        g = 10 ** (a / 20)
        Pm = np.abs(Cbg + g * Ct) ** 2
        fl = np.median(Pm[:, hi]) / np.log(2)
        cell = np.max(Pm[sl])
        det.append(cell >= fl * 10 ** (THR_DB / 10) and cell >= 2 * bg_cell)
    det = np.array(det)
    for k in range(len(a_db)):
        if det[k:].all():
            return float(a_db[k])
    return None


def mds_cpi(c, comps, methods=("eca", "ecab50"), taus=np.arange(-8, 17), fmax=30.0):
    """comps: {(tau, fd): unit target component aligned to c (same length)}.  Returns {method: {(tau,fd): MDS dB}}."""
    res = {}
    for k in methods:
        cn = X.Canceller(c["r_ext"], c["o"], c["N"], **METHODS[k])
        e, _ = cn.apply(c["s"])
        mb = X.caf(e, c["r_ext"], c["o"], taus, FS, fmax=fmax)
        Cbg = _raw(mb)
        for (tau, fd), t in comps.items():
            et, _ = cn.apply(t)
            Ct = _raw(X.caf(et, c["r_ext"], c["o"], taus, FS, fmax=fmax))
            res.setdefault(k, {})[f"{tau}:{fd}"] = detect_scan(Cbg, Ct, mb["freqs"], mb["taus"], tau, fd)
    return res


MDS_F = (0.25, 0.5, 1.0, 2.0, 5.0, 15.0)


def syn_mds():
    """Ideal synchronisation: background = direct path + static multipath + noise (levels as SCENE_MT)."""
    out = {}
    tm = 64
    for T in (1.0, 2.0, 4.0):
        n = int(T * FS)
        prog = S.program(51, n_tones=32)
        paths = [(0.0, 1.0, 0.0, None)] + [(t / FS, g, 0.0, None) for t, g in SCENE_MT["multipath"]]
        s = RS.receive(prog, tm + n + 16, FS, paths, noise_rms=10 ** (-28 / 20), seed=5)[tm:tm + n]
        r = RS.receive(prog, tm + n + 16, FS, [(0.0, 1.0, 0.0, None)], noise_rms=10 ** (-28 / 20), seed=6)
        c = {"s": s, "r_ext": r, "o": tm, "N": n}
        tt = np.arange(n) / FS
        comps = {}
        for tau in (0, 3):
            base = RS.receive(prog, tm + n + 16, FS, [(tau / FS, 1.0, 0.0, None)])[tm:tm + n]
            for fd in MDS_F:
                comps[(tau, fd)] = (base * np.exp(2j * np.pi * fd * (tt + tm / FS))).astype(np.complex64)
        out[str(T)] = mds_cpi(c, comps)
    return out


def syn_controls(n_trials=20):
    """Map-level false-feature behaviour on controls (2 s CPIs, ECA): noise-only surveillance, unrelated reference,
    clutter-only (direct path + multipath, no target)."""
    res = {}
    for kind in ("noise_only", "unrelated_reference", "clutter_only"):
        mx, cnt, feats = [], 0, []
        for t in range(n_trials):
            kw = dict(SCENE_MT, seed=100 + t, prog_kw=dict(n_tones=32))
            if kind == "noise_only":
                kw.update(dpi=0.0, multipath=())
            elif kind == "unrelated_reference":
                kw.update(ref_prog_seed=900 + t)
            c, _ = _alg(2 * FS, **kw)
            mm = maps_for(c, ("eca",))["eca"]
            mx.append(mm["max_snr_db"])
            cnt += mm["n_features"]
            feats.extend(dict(p, cls=classify(p, 2.0)) for p in mm["features"])
        res[kind] = {"trials": n_trials, "maps_with_features": int(sum(v >= THR_DB for v in mx)), "max_snr_db": mx,
                     "total_features": cnt, "features": feats[:40]}
    return res


def syn_bandwidth():
    out = []
    for dev in (1_000, 3_000, 10_000, 25_000, 40_000):
        prog = S.program(61, n_tones=32, dev_rms_hz=dev, pilot_dev_hz=min(7_500, dev / 3))
        x = RS.receive(prog, FS, FS, [(0.0, 1.0, 0.0, None)], noise_rms=10 ** (-30 / 20), seed=1)
        out.append(dict(dev_rms_hz=dev, **bw_stats(x)))
    return out


def bw_stats(x, fs=FS):
    """Occupied (99 %) and RMS bandwidth of x, and the -3 / -6 dB full width of |ACF| (zero-Doppler self-ambiguity)."""
    f, p = signal.welch(x, fs, nperseg=4096, return_onesided=False, detrend=False)
    f, p = np.fft.fftshift(f), np.fft.fftshift(p)
    c = np.cumsum(p) / p.sum()
    b99 = float(f[np.searchsorted(c, 0.995)] - f[np.searchsorted(c, 0.005)])
    fm = np.sum(f * p) / p.sum()
    brms = float(np.sqrt(np.sum((f - fm) ** 2 * p) / p.sum()))
    n = len(x)
    X_ = np.fft.fft(x, 2 * n)
    acf = np.fft.ifft(np.abs(X_) ** 2)
    M = 200
    a = np.abs(np.concatenate([acf[-M:], acf[:M + 1]]))
    a /= a[M]
    lags = np.arange(-M, M + 1)
    up = np.linspace(-M, M, 40 * M + 1)
    ai = np.interp(up, lags, a)

    def width(level):
        """Full width of the contiguous main lobe around lag 0 above `level`."""
        above = up[ai >= level]
        for sgm in np.split(above, np.where(np.diff(above) > 0.051)[0] + 1):
            if sgm[0] <= 0 <= sgm[-1]:
                return float(sgm[-1] - sgm[0])
        return 0.0
    w3, w6 = width(10 ** (-3 / 20)), width(0.5)
    side = float(np.max(a[np.abs(lags) > max(3, w6)])) if np.any(np.abs(lags) > max(3, w6)) else None
    return {"b99_hz": b99, "brms_hz": brms, "acf_3db_width_samples": w3, "acf_6db_width_samples": w6,
            "dL_res_3db_m": w3 * C0 / fs, "c_over_b99_m": C0 / b99, "acf_max_sidelobe_db": 20 * np.log10(side) if side else None}


def run_synthetic():
    os.makedirs(os.path.join(OUT, "synthetic"), exist_ok=True)
    t0 = time.time()
    res = {"data_kind": "synthetic", "label": "SYNTHETIC - simulated ground truth, not measured RF"}
    res["theory"] = theory()
    res["signs"] = syn_signs()
    print("signs", time.time() - t0, flush=True)
    res["multitarget"] = syn_multitarget()
    print("multitarget", time.time() - t0, flush=True)
    res["retention"] = syn_retention()
    print("retention", time.time() - t0, flush=True)
    res["mds_ideal_sync"] = syn_mds()
    print("mds", time.time() - t0, flush=True)
    res["controls"] = syn_controls()
    print("controls", time.time() - t0, flush=True)
    res["bandwidth_vs_deviation"] = syn_bandwidth()
    print(save("synthetic", "synthetic.json", res), time.time() - t0)


# ===================================================================== end-to-end (raw level) =====================
RAW_RATE, OFF = 1_024_000, 200_000


def live_rows(u8s, u8r, block_s=0.05, hist_s=0.5):
    """Phase 3 live synchroniser over complete u8 arrays (20 ms publications), rows and events as on hardware."""
    from ..dsp.live import LiveSync
    rows = []
    ls = LiveSync(RAW_RATE, OFF, block_s=block_s, hist_s=hist_s, row_sink=rows.append)
    raw = {"ref": u8r, "surv": u8s}
    lim = {lb: len(raw[lb]) // 2 for lb in raw}
    step_ = int(0.02 * RAW_RATE)
    k = 0
    while True:
        k += 1
        avail = {lb: min(lim[lb], k * step_) for lb in lim}
        ls.poll(raw, avail)
        while ls.can_advance() and ls.poll(raw, avail):
            pass
        if all(avail[lb] >= lim[lb] for lb in lim):
            break
    return rows, ls.cs.events, ls.summary()


E2E = {
    "drift_two_targets": dict(targets=((0, 10 ** (-30 / 20), 1.0), (4, 10 ** (-35 / 20), -6.0)), dur=10.0),
    "drops": dict(targets=((4, 10 ** (-35 / 20), -6.0),), dur=10.0, drops_s=((int(5.0 * RAW_RATE), 188),),
                  drops_r=((int(7.3 * RAW_RATE), 94),)),
    "quiet_programme": dict(targets=(), dur=4.0, prog_kw=dict(n_tones=32, dev_rms_hz=800.0, pilot_dev_hz=200.0,
                                                               stereo=False)),
    "noise_only_surveillance": dict(targets=(), dur=3.0, dpi=0.0, multipath=()),
    "unrelated_reference": dict(targets=(), dur=3.0, ref_prog_seed=77),
}


def e2e_scene(name, seed=71):
    sc = dict(E2E[name])
    dur = sc.pop("dur")
    n = int(dur * RAW_RATE)
    targets = tuple((2 * t[0], t[1], t[2]) for t in sc.pop("targets"))           # channel -> raw samples
    multipath = tuple((2 * t, g) for t, g in sc.pop("multipath", ((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316))))
    imp = dict(rate_ppm=-0.08, cfo_hz=7.5, cfo_rate_hz_s=-0.0065, phase0=0.4, carrier_hz=OFF)
    prog_kw = sc.pop("prog_kw", dict(n_tones=32))
    s, r, truth = RS.scene(seed=seed, n=n, fs=RAW_RATE, multipath=multipath, targets=targets, D0=2 * 2254.9,
                           impair=imp, ref_noise_db=-30, surv_noise_db=-30, prog_kw=prog_kw, **sc)
    truth["targets_channel"] = [{"tau": t[0] / 2, "amp_db": 20 * np.log10(t[1]), "f": t[2]} for t in targets]
    return S.to_u8(s, scale=20.0), S.to_u8(r, scale=40.0), truth


def run_e2e():
    from .radar_input import RecordingSource
    os.makedirs(os.path.join(OUT, "e2e"), exist_ok=True)
    res = {"data_kind": "synthetic", "label": "SYNTHETIC end-to-end: u8 IQ -> Phase 3 LiveSync -> CPI -> CAF"}
    for name in E2E:
        t0 = time.time()
        u8s, u8r, truth = e2e_scene(name)
        rows, ev, summ = live_rows(u8s, u8r)
        src = {"surv": RecordingSource(u8s, RAW_RATE, OFF), "ref": RecordingSource(u8r, RAW_RATE, OFF)}
        out = {"truth": truth, "blocks": len(rows), "valid_blocks": sum(r["valid"] for r in rows),
               "events": [e for e in ev if e["type"] in ("step", "acquisition_failed", "invalid_interval")][:20],
               "n_events": {t: sum(e["type"] == t for e in ev) for t in ("lock", "unlock", "step", "acquisition_failed")},
               "cpis": {}}
        for T in (2.0, 4.0):
            nb = int(T / 0.05)
            starts, rej = P.valid_starts(rows, nb, NB, ev, FS, guard=GUARD) if rows else ([], {})
            out["cpis"][str(T)] = {"valid": len(starts), "rejected": rej, "results": []}
            for k0 in starts[:3]:
                for mode in ("causal", "smooth"):
                    c = P.build(src["surv"], src["ref"], rows, k0, nb, FS, NB, mode=mode, events=ev, guard=GUARD)
                    mm = maps_for(c, ("eca",), taus=np.arange(-16, 33), fmax=25, keep=(T == 4.0 and k0 == starts[0]))
                    m = mm["eca"]
                    mc = X.caf(m["_e"], c["r_ext"], c["o"], np.arange(-16, 33), FS, fmax=25)
                    fl = 10 ** (m["floor_db"] / 10)
                    tg = []
                    for t in truth["targets_channel"]:
                        _, v = X.cell(mc, round(t["tau"]), t["f"])
                        _, vm = X.cell(mc, round(t["tau"]), -t["f"])
                        tg.append({"tau": t["tau"], "f": t["f"], "amp_db": t["amp_db"], "snr_db": 10 * np.log10(v / fl),
                                   "mirror_snr_db": 10 * np.log10(vm / fl)})
                    r_ = {"k0": k0, "t0_s": c["t0_s"], "mode": mode, "sync": c["sync"], "suppression_db": m["suppression_db"],
                          "floor_db": m["floor_db"], "targets": tg, "features": m["features"][:12], "n_features": m["n_features"]}
                    out["cpis"][str(T)]["results"].append(r_)
                    if "map_rel_floor_db" in m:
                        np.savez_compressed(os.path.join(OUT, "e2e", f"{name}_{mode}_T4_map.npz"), map=m["map_rel_floor_db"],
                                            taus=np.arange(-16, 33), freqs=m["freqs"])
        if name == "drops":
            # DEMONSTRATION ONLY: a CPI deliberately built ACROSS the surveillance loss (validity gate bypassed)
            stp = [e for e in ev if e["type"] == "step"]
            if stp:
                k_step = stp[0]["block_first"]
                k0 = k_step - 20
                c = P.build(src["surv"], src["ref"], rows, k0, 40, FS, NB, mode="causal", events=ev, guard=1,
                            check=False)
                mm = maps_for(c, ("eca",), taus=np.arange(-16, 33), fmax=25, keep=True)["eca"]
                out["unrejected_step_demo"] = {"k0": k0, "reason_it_would_be_rejected": c["unchecked_reason"],
                                               "suppression_db": mm["suppression_db"], "floor_db": mm["floor_db"],
                                               "n_features": mm["n_features"], "features": mm["features"][:12]}
                np.savez_compressed(os.path.join(OUT, "e2e", "drops_unrejected_step_map.npz"), map=mm["map_rel_floor_db"],
                                    taus=np.arange(-16, 33), freqs=mm["freqs"])
        res[name] = out
        print(name, round(time.time() - t0, 1), out["valid_blocks"], "/", out["blocks"],
              {T: v["valid"] for T, v in out["cpis"].items()}, flush=True)
    print(save("e2e", "e2e.json", res))


# ===================================================================== real RF =====================================
RUNS = ["20261018_000005_dual_capture_5s_1024000", "20261018_000006_dual_capture_15s_1024000",
        "20261018_000007_dual_capture_60s_1024000", "20261018_000008_dual_capture_15s_1024000",
        "20261018_000009_dual_capture_60s_1024000", "20261018_000010_dual_capture_600s_1024000"]
LONG = "20261018_000010_dual_capture_600s_1024000"


def valid_runs(rows):
    """Lengths (s) of maximal runs of consecutive valid blocks."""
    out, n = [], 0
    for r in rows:
        if P.block_ok(r):
            n += 1
        else:
            if n:
                out.append(n * 0.05)
            n = 0
    if n:
        out.append(n * 0.05)
    return out


def real_inventory(runs):
    res = []
    for rid, run in runs.items():
        rows = run["rows"]
        vr = valid_runs(rows)
        av = {}
        for T in (0.5, 1.0, 2.0, 4.0, 8.0):
            st, rej = P.valid_starts(rows, int(T / 0.05), NB, run["events"], FS, guard=GUARD)
            av[str(T)] = {"cpis": len(st), "possible": int(len(rows) * 0.05 // T), "rejected": rej}
        res.append({"run_id": rid, "verified": run["verified"], "settings": run["settings"], "blocks": len(rows),
                    "valid_fraction": float(np.mean([P.block_ok(r) for r in rows])),
                    "pred_abs_median": float(np.median([r["pred_abs"] for r in rows if P.block_ok(r)])),
                    "pred_abs_p10": float(np.percentile([r["pred_abs"] for r in rows if P.block_ok(r)], 10)),
                    "valid_run_s": {"n": len(vr), "median": float(np.median(vr)) if vr else None,
                                    "p90": float(np.percentile(vr, 90)) if vr else None, "max": max(vr) if vr else None},
                    "steps": sum(e["type"] == "step" for e in run["events"]), "availability": av})
    return res


def real_bandwidth(run, win_s=1.0):
    """Reference-only (no synchronisation needed): bandwidth and ACF width in 1 s windows over the whole run, with
    the fraction of invalid sync blocks in the same second."""
    src = run["src"]["ref"]
    rows = run["rows"]
    rk = {}
    for r in rows:
        rk.setdefault(int(r["t_s"] // win_s), []).append(P.block_ok(r))
    out = []
    n = int(win_s * FS)
    a = 1024
    while a + n < src.n - 1024:
        x = src.get(a, a + n)
        x = x - x.mean()
        b = bw_stats(x)
        sec = int((a + n / 2) / FS // win_s)
        v = rk.get(sec)
        b.update(t_s=(a + n / 2) / FS, invalid_fraction=None if not v else 1 - float(np.mean(v)))
        out.append(b)
        a += n
    return out


def real_maps(run, T, methods, max_cpis=None, keep_example=False, modes=("smooth",)):
    rows = run["rows"]
    nb = int(round(T / 0.05))
    starts, rej = P.valid_starts(rows, nb, NB, run["events"], FS, guard=GUARD)
    if max_cpis and len(starts) > max_cpis:
        starts = [starts[i] for i in np.linspace(0, len(starts) - 1, max_cpis).astype(int)]
    per, acc, ex = [], {}, {}
    prev = None
    for idx, k0 in enumerate(starts):
        for mode in modes:
            c = P.build(run["src"]["surv"], run["src"]["ref"], rows, k0, nb, FS, NB, mode=mode, events=run["events"],
                        guard=GUARD)
            from .radar_input import provenance
            mm = maps_for(c, methods, keep=True)
            rec = {"k0": k0, "mode": mode, "prov": provenance(run, c), "sync": c["sync"]}
            for k, v in mm.items():
                d = strip(v)
                d["features"] = [dict(p, cls=classify(p, T)) for p in v["features"]]
                d.pop("tau0_doppler_db_rel_floor", None)
                rec[k] = d
                acc.setdefault((mode, k), []).append(v["map_rel_floor_db"])
                acc.setdefault((mode, k, "tau0"), []).append(v["tau0_doppler_db_rel_floor"])
                freqs = v["freqs"]
            if "eca" in mm:
                gains = X.segment_gains(c["s"], c["r_ext"], c["o"], 3200)
                rec["dpi_gain_mean"] = complex(gains.mean())
                if mode == modes[0]:
                    e = mm["eca"]["_e"]
                    if prev is not None and len(prev["r_ext"]) == len(c["r_ext"]):
                        mu = X.caf(e, prev["r_ext"], prev["o"], TAUS, FS)
                        fl, _ = X.noise_floor(mu["power"], mu["freqs"])
                        fu = X.peaks_over(mu["power"], mu["taus"], mu["freqs"], fl, THR_DB, max_n=50)
                        rec["unrelated_ref_control"] = {"other_k0": prev["k0"], "floor_db": 10 * np.log10(fl),
                                                        "max_snr_db": float(10 * np.log10(mu["power"].max() / fl)),
                                                        "n_features": len(fu), "features": fu[:5]}
                    if idx % 3 == 0:
                        prev = {"r_ext": c["r_ext"], "o": c["o"], "k0": k0}
            if keep_example and idx == 0:
                ex[mode] = {k: v["map_rel_floor_db"] for k, v in mm.items()}
                ex[mode]["freqs"] = freqs
                ex["prov"] = rec["prov"]
            per.append(rec)
    summ = {}
    for key, lst in acc.items():
        arr = np.stack(lst)
        nm = "|".join(key)
        if key[-1] == "tau0":
            summ[nm] = {"median": np.median(arr, 0), "p90": np.percentile(arr, 90, 0)}
        else:
            summ[nm] = {"median": np.median(arr, 0), "p90": np.percentile(arr, 90, 0),
                        "frac_over_thr": np.mean(arr >= THR_DB, 0)}
    return {"T_s": T, "starts": starts, "rejected": rej, "per_cpi": per}, summ, ex, freqs if starts else None


def dpi_stability(run, T=4.0, max_cpis=40, modes=("smooth", "causal")):
    """Direct-path complex-gain fluctuation spectrum (dB/Hz relative to the direct path) from 6.25 ms segment
    gains over valid CPIs, per sync mode; plus the phase-wander spectrum of the per-block Phi_meas over long valid
    stretches (rows only, 20 Hz)."""
    rows = run["rows"]
    nb = int(T / 0.05)
    starts, _ = P.valid_starts(rows, nb, NB, run["events"], FS, guard=GUARD)
    if len(starts) > max_cpis:
        starts = [starts[i] for i in np.linspace(0, len(starts) - 1, max_cpis).astype(int)]
    fsg = FS / 3200
    out = {"fs_gain_hz": fsg, "cpis": len(starts)}
    for mode in modes:
        ps = []
        for k0 in starts:
            c = P.build(run["src"]["surv"], run["src"]["ref"], rows, k0, nb, FS, NB, mode=mode, events=run["events"],
                        guard=GUARD)
            g = X.segment_gains(c["s"], c["r_ext"], c["o"], 3200)
            x = g / g.mean() - 1.0
            f, p = signal.welch(x, fsg, nperseg=len(x), window="hann", return_onesided=False, detrend=False)
            ps.append(np.fft.fftshift(p))
        f = np.fft.fftshift(f)
        out[mode] = {"f_hz": f, "psd_db_per_hz_median": 10 * np.log10(np.median(ps, 0)),
                     "psd_db_per_hz_p90": 10 * np.log10(np.percentile(ps, 90, 0))}
    # rows-only phase wander over long valid stretches
    seqs, cur = [], []
    for r in rows:
        if P.block_ok(r):
            cur.append(r["Phi_meas"])
        else:
            if len(cur) >= 400:
                seqs.append(cur)
            cur = []
    if len(cur) >= 400:
        seqs.append(cur)
    psd = []
    for sq in seqs:
        ph = np.unwrap(np.array(sq))
        tt = np.arange(len(ph)) * 0.05
        for a in range(0, len(ph) - 400 + 1, 200):
            seg = ph[a:a + 400]
            ts = tt[a:a + 400]
            seg = seg - np.polyval(np.polyfit(ts, seg, 2), ts)
            f2, p2 = signal.welch(seg, 20.0, nperseg=200, window="hann", detrend=False)
            psd.append(p2)
    out["phi_meas_wander"] = {"stretches_ge_20s": len(seqs), "segments": len(psd),
                              "f_hz": f2 if psd else None,
                              "psd_db_rad2_per_hz_median": 10 * np.log10(np.median(psd, 0)) if psd else None}
    return out


def inject_mds(run, T=4.0, n_cpis=8, Ts=(2.0, 4.0)):
    """SYNTHETIC INJECTION INTO MEASURED BACKGROUND: unit echoes built from the CPI's own aligned reference
    (r_al[n - tau] exp(j 2 pi f n / fs), scaled by the measured direct-path gain) added AFTER synchronisation; MDS in
    dB relative to the measured direct path.  Excludes the echo's influence on the synchroniser (see e2e)."""
    rows = run["rows"]
    out = {}
    for Tc in Ts:
        nb = int(Tc / 0.05)
        starts, _ = P.valid_starts(rows, nb, NB, run["events"], FS, guard=GUARD)
        starts = [starts[i] for i in np.linspace(0, len(starts) - 1, min(n_cpis, len(starts))).astype(int)]
        lst = []
        for k0 in starts:
            c = P.build(run["src"]["surv"], run["src"]["ref"], rows, k0, nb, FS, NB, mode="smooth", events=run["events"],
                        guard=GUARD)
            g = complex(X.segment_gains(c["s"], c["r_ext"], c["o"], c["N"])[0])
            tt = (c["n0"] + np.arange(c["N"])) / FS
            comps = {}
            for tau in (0, 3):
                base = c["r_ext"][c["o"] - tau:c["o"] - tau + c["N"]]
                for fd in MDS_F:
                    comps[(tau, fd)] = (g * base * np.exp(2j * np.pi * fd * tt)).astype(np.complex64)
            lst.append({"k0": k0, "t0_s": c["t0_s"], "mds": mds_cpi(c, comps)})
            print("  inject", Tc, k0, flush=True)
        out[str(Tc)] = lst
    return out


def run_real(only_long=False):
    from .radar_input import open_run
    os.makedirs(os.path.join(OUT, "real"), exist_ok=True)
    t0 = time.time()
    runs = {}
    for rid in ([LONG] if only_long else RUNS):
        runs[rid] = open_run(os.path.join(RAW, rid), verify_iq=True)
        print("verified", rid, runs[rid]["verified"], round(time.time() - t0, 1), flush=True)
    res = {"data_kind": "measured", "label": "MEASURED RF - Phase 3 recordings; features are unvalidated signal features",
           "inventory": real_inventory(runs)}
    print("inventory", round(time.time() - t0, 1), flush=True)
    res["bandwidth"] = {rid: real_bandwidth(run) for rid, run in runs.items()}
    print("bandwidth", round(time.time() - t0, 1), flush=True)
    long = runs[LONG]
    res["maps"] = {}
    summaries, example = {}, None
    for T, methods, cap, modes in ((2.0, ("none", "proj", "eca", "ecab50"), None, ("smooth",)),
                                   (2.0, ("eca",), 40, ("causal",)),
                                   (0.5, ("eca",), 60, ("smooth",)), (1.0, ("eca",), 60, ("smooth",)),
                                   (4.0, ("eca", "ecab50"), None, ("smooth",))):
        r_, summ, ex, freqs = real_maps(long, T, methods, max_cpis=cap, keep_example=(T == 2.0 and modes == ("smooth",)),
                                        modes=modes)
        key = f"T{T}_{modes[0]}"
        res["maps"][key] = r_
        summaries[key] = (summ, freqs)
        if ex:
            example = ex
        print("maps", key, len(r_["starts"]), round(time.time() - t0, 1), flush=True)
    for rid, run in runs.items():
        if rid == LONG:
            continue
        r_, summ, _, freqs = real_maps(run, 2.0, ("none", "eca"), modes=("smooth",))
        res["maps"][f"T2.0_smooth_{rid}"] = r_
        summaries[f"T2.0_smooth_{rid}"] = (summ, freqs)
    print("short runs", round(time.time() - t0, 1), flush=True)
    npz = {}
    for key, (summ, freqs) in summaries.items():
        if freqs is None:
            continue
        npz[f"{key}__freqs"] = freqs
        for nm, d in summ.items():
            for stat, arr in d.items():
                npz[f"{key}__{nm}__{stat}"] = np.asarray(arr, np.float32)
    if example:
        for mode in ("smooth",):
            for k, v in example[mode].items():
                npz[f"example__{k}"] = np.asarray(v, np.float32)
        res["example_cpi"] = example["prov"]
    npz["taus"] = TAUS
    np.savez_compressed(os.path.join(OUT, "real", "real_maps_summary.npz"), **npz)
    res["dpi_stability"] = dpi_stability(long)
    print("stability", round(time.time() - t0, 1), flush=True)
    res["injection_mds"] = {"data_kind": "synthetic_injection_into_measured", **inject_mds(long)}
    print("inject", round(time.time() - t0, 1), flush=True)
    print(save("real", "real.json", res), round(time.time() - t0, 1))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "synthetic":
        run_synthetic()
    elif cmd == "e2e":
        run_e2e()
    elif cmd == "real":
        run_real(only_long="--long-only" in sys.argv)
    else:
        raise SystemExit(__doc__)
