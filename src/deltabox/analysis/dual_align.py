"""Phase 3 Task 002B: offline delay / CFO / drift measurement on a dual-capture recording.

Reads a deltabox-dual-iq/1 run (capture/dualfile.load_capture: memmapped raw IQ, never modified),
re-verifies every IQ hash against the manifest, and writes compact tables, a summary and plots to
results/processed/phase3_task002b/.  Host callback times are used ONLY to locate the stop request
(buffers delivered after rtlsdr_cancel_async are excluded from all fits and analysed separately);
every timing quantity comes from the IQ itself.  Corrected signals exist only in memory, per block.
"""
import csv
import json
import os
import time

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A

OUT_NAME = "phase3_task002b"
PARAMS = {"coarse_window_s": 0.5, "coarse_block_s": 0.05, "search_s": 0.020, "fine_window_s": 0.05,
          "fine_half_search_lags": 128, "benchmark_windows_s": [0.5, 0.2, 0.1, 0.05, 0.02, 0.01],
          "eval_block_s": 0.05, "acquisition_gate_fraction": 0.8, "warmup_skip_samples": 64,
          "confidence": {"p2f_db": A.CONFIDENT_P2F_DB, "ratio": A.CONFIDENT_RATIO, "ambiguous_ratio": A.AMBIGUOUS_RATIO,
                         "unresolved_hw": A.UNRESOLVED_HW},
          "channel": {"decim": A.CH_DECIM, "half_hz": A.CH_HALF_HZ, "band_hz": A.BAND_HZ, "disc_highpass_hz": A.HP_HZ,
                      "disc_notch_hz": A.PILOT_HZ}}


def _pre_cancel_end(buffers, cancel_s):
    """Raw sample index where the last buffer delivered before the stop request ends."""
    return max(b["sample_end"] for b in buffers if b["host_time_s"] <= cancel_s)


def _write_csv(path, rows, fields=None):
    if not rows:
        return
    fields = fields or list(rows[0])
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 6) if isinstance(v, float) else v) for k, v in r.items() if k in fields})


def _phase_fit(rows):
    t = np.array([r["t_s"] for r in rows])
    ph = np.unwrap([r["rho_phase"] for r in rows])
    jumps = np.abs(np.diff(ph))
    sl, ic = np.polyfit(t, ph, 1)
    q = np.polyfit(t, ph, 2)
    res = ph - (ic + sl * t)
    return {"slope_rad_s": float(sl), "intercept_rad": float(ic), "residual_rms_rad": float(np.sqrt(np.mean(res ** 2))),
            "residual_max_rad": float(np.max(np.abs(res))), "max_step_rad": float(jumps.max()) if len(jumps) else 0.0,
            "cfo_rate_hz_per_s": float(q[0] * 2 / (2 * np.pi)), "n": len(rows)}, res


def _stats(v):
    v = np.asarray([x for x in v if x is not None], float)
    if not len(v):
        return None
    return {"n": int(len(v)), "median": float(np.median(v)), "p10": float(np.percentile(v, 10)),
            "p90": float(np.percentile(v, 90)), "min": float(v.min()), "max": float(v.max())}


def _local(Phi, dPhi, tc):
    """Constant CFO + phase that reproduce a total-phase model Phi(t) (rad, surveillance time) at block centre tc."""
    return dPhi(tc) / (2 * np.pi), Phi(tc) - dPhi(tc) * tc


def evaluate(s, r, fs, cfo0, D_int, blocks, N, models):
    """Per-block coherence after successive correction stages.  models: {name: (D(t), Phi(t), dPhi(t))} fitted on
    OTHER data; Phi is the total carrier phase of s conj(r) (CFO included).  Baseline stages: none, constant
    integer delay, integer delay + constant CFO."""
    out = {k: [] for k in ("none", "integer", "integer_cfo", *models)}
    resid_tau = {k: [] for k in models}
    t = np.array([(p + N / 2) / fs for p in blocks])
    for p, tc in zip(blocks, t):
        out["none"].append(A.coherence(s[p:p + N], r[p:p + N]))
        out["integer"].append(A.coherence(s[p:p + N], r[p + D_int:p + D_int + N]))
        out["integer_cfo"].append(A.coherence(A.cfo_rotate(s[p:p + N], p, cfo0, fs), r[p + D_int:p + D_int + N]))
        for k, (D, Phi, dPhi) in models.items():
            cf, ph0 = _local(Phi, dPhi, tc)
            sc, ra = A.corrected_block(s, r, p, N, D(tc), cf, ph0, fs)
            out[k].append(A.coherence(sc, ra))
            resid_tau[k].append(A.frac_delay(sc, ra, fs)[0])
    res = {k: {"abs": _stats(np.abs(v)), "coherent_gain": float(abs(np.mean(v)) / np.mean(np.abs(v)))}
           for k, v in out.items()}
    for k in models:
        v = np.array(out[k])
        res[k].update(phase_rms_rad=float(np.sqrt(np.mean(np.angle(v) ** 2))),
                      phase_max_abs_rad=float(np.max(np.abs(np.angle(v)))),
                      residual_cfo_hz=float(np.polyfit(t, np.unwrap(np.angle(v)), 1)[0] / (2 * np.pi)),
                      residual_delay_rms=float(np.sqrt(np.mean(np.square(resid_tau[k])))),
                      residual_delay_mean=float(np.mean(resid_tau[k])))
    series = [{"t_s": float(ti), **{f"{k}_abs": float(abs(v[i])) for k, v in out.items()},
               **{f"{k}_phase": float(np.angle(out[k][i])) for k in models}} for i, ti in enumerate(t)]
    return res, series


def _poly_models(rows, c0, deg):
    """Delay and total-phase polynomials of degree deg from tracking rows measured after a c0 rotation."""
    t = np.array([f["t_s"] for f in rows])
    cd = np.polyfit(t, [f["delay"] for f in rows], deg)
    cp = np.polyfit(t, np.unwrap([f["rho_phase"] for f in rows]), deg)
    cp[-2] += 2 * np.pi * c0                         # add back the c0 rotation: total phase
    dcp = np.polyder(cp)
    return (lambda x: np.polyval(cd, x), lambda x: np.polyval(cp, x), lambda x: np.polyval(dcp, x)), cd, cp


def analyze(run_id, raw_root=None, out_root=None, params=None, out_name=OUT_NAME, plots=True):
    from ..provenance.runs import PROCESSED, RAW, code_fingerprint
    P = dict(PARAMS, **(params or {}))
    t_start = time.process_time()
    d = os.path.join(raw_root or RAW, run_id)
    out = os.path.join(out_root or PROCESSED, out_name)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(d, "manifest.json")) as f:
        man = json.load(f)
    meta, streams = DF.load_capture(d)
    summary = {"run_id": run_id, "params": P, "code_fingerprint": code_fingerprint(), "observations": {}, "inputs": {}}
    # --- input integrity: hashes, identities, configuration ---
    for lb in ("ref", "surv"):
        m = streams[lb]["meta"]
        fn = f"iq_{lb}.u8"
        sha = DF.sha256_file(os.path.join(d, fn))
        if sha != man["files"][fn]["sha256"]:
            raise SystemExit(f"{fn}: sha256 mismatch with manifest - refusing to analyse")
        summary["inputs"][lb] = {"sha256": sha, "bytes": man["files"][fn]["bytes"], "role": m["role"],
                                 "usb_port_path": m["usb_port_path"], "device_index": m["device_index"],
                                 "sample_rate": m["sample_rate"], "center_freq_hz": m["center_freq_hz"],
                                 "station_hz": m["station_hz"], "gain_tenth_db": m["configured"]["gain_tenth_db"],
                                 "cancel_call_s": m["cancel_call_s"]}
    ms, mr = streams["surv"]["meta"], streams["ref"]["meta"]
    if ms["sample_rate"] != mr["sample_rate"] or ms["center_freq_hz"] != mr["center_freq_hz"] or ms["station_hz"] != mr["station_hz"]:
        raise SystemExit("receivers were not configured identically")
    rate, offset, f_rf = mr["sample_rate"], mr["station_offset_hz"], mr["station_hz"]
    summary["inputs"]["dll_sha256"] = man["dll"]["sha256"]
    # --- channel extraction (whole stream incl. post-cancel tail; tail excluded from every fit) ---
    x, info = {}, {}
    for lb in ("ref", "surv"):
        bufs = streams[lb]["buffers"]
        n_all = bufs[-1]["sample_end"]
        pre = _pre_cancel_end(bufs, streams[lb]["meta"]["cancel_call_s"])
        x[lb], des = A.extract_stream(streams[lb]["iq"], 0, n_all, rate, offset)
        info[lb] = {"raw_samples": n_all, "pre_cancel_raw_samples": pre, "post_cancel_raw_samples": n_all - pre,
                    "ch_pre_end": pre // A.CH_DECIM, "ch_len": len(x[lb])}
    fs = des.ch_rate
    s, r = x["surv"], x["ref"]
    warm = len(des.ch_taps) // A.CH_DECIM + P["warmup_skip_samples"]
    s_rng, r_rng = (warm, info["surv"]["ch_pre_end"]), (warm, info["ref"]["ch_pre_end"])
    summary["inputs"]["ranges"] = {**info, "channel_rate": fs, "warmup_ch_samples": warm,
                                   "note": "D in channel samples (raw = 2 x channel); t = surveillance channel index / fs"}
    ds, dr = A.discriminator(s, fs), A.discriminator(r, fs)
    dsh, drh = A.highpass(ds, fs), A.highpass(dr, fs)

    # --- 1. independent coarse acquisition in successive windows ---
    coarse = A.track_coarse(s, r, ds, dr, dsh, drh, fs, P["coarse_window_s"], P["search_s"], P["coarse_block_s"],
                            s_rng, r_rng)
    _write_csv(os.path.join(out, "coarse_windows.csv"), coarse)
    conf = [w for w in coarse if w["confident"]]
    obs = summary["observations"]
    obs["coarse"] = {"windows": len(coarse), "confident": len(conf),
                     "status_counts": {k: sum(w["cx_status"] == k for w in coarse) for k in
                                       ("confident", "weak", "ambiguous", "unresolved", "edge")},
                     "disc_status_counts": {k: sum(w["disc_status"] == k for w in coarse) for k in
                                            ("confident", "weak", "ambiguous", "unresolved", "edge")},
                     "integer_lags": sorted({w["cx_lag"] for w in coarse}),
                     "cx_p2f_db": _stats([w["cx_p2f_db"] for w in coarse]),
                     "cx_second_ratio": _stats([w["cx_second_ratio"] for w in coarse]),
                     "disc_p2f_db": _stats([w["disc_p2f_db"] for w in coarse]),
                     "disc_second_ratio": _stats([w["disc_second_ratio"] for w in coarse]),
                     "cfo_hz": _stats([w["disc_cfo_hz"] for w in conf]),
                     "rho_abs": _stats([w.get("rho_abs") for w in conf]),
                     "tau_se": _stats([w.get("tau_se") for w in conf])}
    gate = len(conf) / max(len(coarse), 1)
    obs["coarse"]["confident_fraction"] = gate
    if gate < P["acquisition_gate_fraction"]:
        summary["stopped"] = (f"only {gate:.0%} of coarse windows confident (< {P['acquisition_gate_fraction']:.0%}): "
                              "synchronisation confidence insufficient, no correction attempted")
        _finish(summary, out, t_start)
        return summary
    cfo0 = float(np.median([w["disc_cfo_hz"] for w in conf]))
    a0, b0, keep0, sig0 = A.robust_line([w["t_s"] for w in conf], [w["delay"] for w in conf])
    obs["coarse"]["fit"] = {"delay_at_t0": a0, "slope_samples_per_s": b0, "ppm": b0 / fs * 1e6, "sigma": sig0,
                            "rejected": int((~keep0).sum())}
    obs["coarse"]["fit_residuals"] = [float(w["delay"] - (a0 + b0 * w["t_s"])) for w in conf]

    # --- 2. 50 ms tracking around the coarse model; discontinuities; refined model ---
    fine = A.track_fine(s, r, fs, cfo0, lambda t: a0 + b0 * t, P["fine_window_s"], s_rng, r_rng,
                        half=P["fine_half_search_lags"])
    fconf = [f for f in fine if f["status"] == "confident"]
    steps = A.detect_steps([f["t_s"] for f in fconf], [f["delay"] for f in fconf])
    bounds = [fconf[0]["t_s"] - 1] + [st["t_after"] - 1e-9 for st in steps] + [fconf[-1]["t_s"] + 1]
    segs = []
    for lo, hi in zip(bounds[:-1], bounds[1:]):
        rows = [f for f in fconf if lo < f["t_s"] < hi]
        if len(rows) >= 10:
            a, b, keep, sig = A.robust_line([f["t_s"] for f in rows], [f["delay"] for f in rows])
            segs.append({"t0": rows[0]["t_s"], "t1": rows[-1]["t_s"], "n": len(rows), "a": a, "b": b, "ppm": b / fs * 1e6,
                         "sigma": sig, "rejected": int((~keep).sum()), "rows": rows})
    main = max(segs, key=lambda g: g["n"])
    a1, b1 = main["a"], main["b"]
    model = lambda t: a1 + b1 * t                      # noqa: E731
    for f in fine:
        f["resid"] = f["delay"] - model(f["t_s"])
    _write_csv(os.path.join(out, "fine_50ms.csv"), fine)
    obs["fine_50ms"] = {"windows": len(fine), "confident": len(fconf),
                        "status_counts": {k: sum(f["status"] == k for f in fine) for k in
                                          ("confident", "weak", "ambiguous", "unresolved", "edge")},
                        "rho_abs": _stats([f["rho_abs"] for f in fconf]), "p2f_db": _stats([f["p2f_db"] for f in fconf]),
                        "steps": steps,
                        "segments": [{k: v for k, v in g.items() if k != "rows"} for g in segs],
                        "residual_rms": float(np.sqrt(np.mean([f["resid"] ** 2 for f in main["rows"]]))),
                        "residual_max_abs": float(np.max([abs(f["resid"]) for f in main["rows"]])),
                        "nonconfident_windows": [{k: f[k] for k in ("t_s", "status", "p2f_db", "second_ratio", "rho_abs")}
                                                 for f in fine if f["status"] != "confident"][:50]}

    # --- 3. carrier phase tracking: fine CFO, CFO evolution, phase stability ---
    rows = [f for f in main["rows"]]
    ph, ph_res = _phase_fit(rows)
    cfo_fine = cfo0 + ph["slope_rad_s"] / (2 * np.pi)
    per_s = []
    t_all = np.array([f["t_s"] for f in rows])
    for k in range(int(t_all.min()), int(t_all.max()) + 1):
        sel = [f for f in rows if k <= f["t_s"] < k + 1]
        if len(sel) >= 10:
            sl = np.polyfit([f["t_s"] for f in sel], np.unwrap([f["rho_phase"] for f in sel]), 1)[0]
            per_s.append({"t0_s": k, "cfo_hz": cfo0 + sl / (2 * np.pi), "n": len(sel)})
    obs["cfo"] = {"coarse_median_hz": cfo0, "coarse_per_window": _stats([w["disc_cfo_hz"] for w in conf]),
                  "fine_hz": cfo_fine, "phase_fit": ph, "per_second": per_s,
                  "per_second_spread_hz": float(np.ptp([p["cfo_hz"] for p in per_s])) if per_s else None}
    ppm = b1 / fs * 1e6
    obs["clock"] = {"delay_at_t0_samples": a1, "delay_at_t0_us": a1 / fs * 1e6, "drift_samples_per_s": b1, "ppm": ppm,
                    "predicted_cfo_from_timing_hz": f_rf * b1 / fs, "measured_cfo_hz": cfo_fine,
                    "implied_ppm_from_cfo": cfo_fine / f_rf * 1e6,
                    "note": "prediction assumes each receiver's LO and ADC share one crystal (consistency check only)"}

    # --- 4. window-length benchmark (residual against the refined model) ---
    bench = []
    for wl in P["benchmark_windows_s"]:
        rows_b = A.track_fine(s, r, fs, cfo_fine, model, wl, s_rng, r_rng, half=P["fine_half_search_lags"])
        rows_b = [f for f in rows_b if main["t0"] - 0.05 <= f["t_s"] <= main["t1"] + 0.05]
        cb = [f for f in rows_b if f["status"] == "confident"]
        res = np.array([f["delay"] - model(f["t_s"]) for f in cb])
        bench.append({"window_s": wl, "windows": len(rows_b), "confident": len(cb),
                      "confident_fraction": len(cb) / max(len(rows_b), 1),
                      "resid_rms": float(np.sqrt(np.mean(res ** 2))) if len(res) else None,
                      "resid_robust_sigma": float(1.4826 * np.median(np.abs(res - np.median(res)))) if len(res) else None,
                      "resid_max_abs": float(np.abs(res).max()) if len(res) else None,
                      "rho_abs_median": float(np.median([f["rho_abs"] for f in cb])) if cb else None,
                      "p2f_db_median": float(np.median([f["p2f_db"] for f in rows_b])) if rows_b else None})
    obs["window_benchmark"] = bench

    # --- 5. correction experiment: models fitted on data disjoint from the evaluated blocks ---
    N = int(P["eval_block_s"] * fs)
    tm = (main["t0"] + main["t1"]) / 2
    pad = 256
    blocks = [p for p in range(s_rng[0], s_rng[1] - N, N)
              if main["t0"] <= (p + N / 2) / fs <= main["t1"] and p + int(model(p / fs)) - pad >= r_rng[0]
              and p + int(model(p / fs)) + N + pad <= r_rng[1]]
    evals = {}
    for name, train, test in (("train_first_half_test_second", lambda t: t < tm, lambda t: t >= tm),
                              ("train_second_half_test_first", lambda t: t >= tm, lambda t: t < tm)):
        # training data = 50 ms tracking rows inside the training half only.  Their phases were measured after a
        # cfo0 rotation; _poly_models adds 2*pi*cfo0*t back, so the total-phase model (and the CFO used below)
        # is determined by training data alone - the rotation reference cancels exactly.
        tr = [f for f in main["rows"] if train(f["t_s"])]
        lin, cd1, cp1 = _poly_models(tr, cfo0, 1)
        quad, cd2, cp2 = _poly_models(tr, cfo0, 2)
        c0 = float(cp1[0] / (2 * np.pi))
        D_int = int(round(tr[0]["delay"]))
        tb = [p for p in blocks if test((p + N / 2) / fs)]
        res, series = evaluate(s, r, fs, c0, D_int, tb, N, {"full_linear": lin, "full_quadratic": quad})
        evals[name] = {"model": {"cfo_train_linear_hz": c0, "integer_delay": D_int, "train_rows": len(tr),
                                 "linear": {"delay_poly": cd1.tolist(), "phase_poly": cp1.tolist(),
                                            "ppm": cd1[0] / fs * 1e6, "cfo_hz": cp1[0] / (2 * np.pi)},
                                 "quadratic": {"delay_poly": cd2.tolist(), "phase_poly": cp2.tolist()}},
                       "test_blocks": len(tb), "metrics": res}
        _write_csv(os.path.join(out, f"eval_{name}.csv"), series)
    # interleaved: every odd 50 ms tracking window predicted from its two even neighbours (100 ms apart)
    rows = [f for f in main["rows"]]
    tt = np.array([f["t_s"] for f in rows])
    dd = np.array([f["delay"] for f in rows])
    pp = np.unwrap([f["rho_phase"] for f in rows]) + 2 * np.pi * cfo0 * tt
    il = []
    for i in range(1, len(rows) - 1, 2):
        if abs(tt[i + 1] - tt[i - 1] - 2 * P["fine_window_s"]) > 1e-6:
            continue
        w = (tt[i] - tt[i - 1]) / (tt[i + 1] - tt[i - 1])
        D = (1 - w) * dd[i - 1] + w * dd[i + 1]
        dP = (pp[i + 1] - pp[i - 1]) / (tt[i + 1] - tt[i - 1])
        Phi = (1 - w) * pp[i - 1] + w * pp[i + 1]
        p = rows[i]["p"]
        sc, ra = A.corrected_block(s, r, p, N, D, dP / (2 * np.pi), Phi - dP * tt[i], fs)
        rho = A.coherence(sc, ra)
        il.append({"t_s": float(tt[i]), "abs": abs(rho), "phase": float(np.angle(rho)),
                   "resid_tau": A.frac_delay(sc, ra, fs)[0], "pred_delay": float(D), "meas_delay": float(dd[i])})
    _write_csv(os.path.join(out, "eval_interleaved.csv"), il)
    ph_il = np.array([x["phase"] for x in il])
    evals["interleaved_100ms_neighbours"] = {
        "test_blocks": len(il), "abs": _stats([x["abs"] for x in il]),
        "coherent_gain": float(abs(np.mean([x["abs"] * np.exp(1j * x["phase"]) for x in il])) / np.mean([x["abs"] for x in il])),
        "phase_rms_rad": float(np.sqrt(np.mean(ph_il ** 2))), "phase_max_abs_rad": float(np.abs(ph_il).max()),
        "residual_delay_rms": float(np.sqrt(np.mean([x["resid_tau"] ** 2 for x in il]))),
        "prediction_minus_measured_delay_rms": float(np.sqrt(np.mean([(x["pred_delay"] - x["meas_delay"]) ** 2 for x in il])))}
    obs["correction"] = evals

    # --- 6. separate diagnostic: post-cancel tail (never used above) ---
    tail_rng = (info["surv"]["ch_pre_end"], len(s) - 1)
    tail = A.track_fine(s, r, fs, cfo_fine, model, P["fine_window_s"], tail_rng, (warm, len(r)),
                        half=P["fine_half_search_lags"])
    for f in tail:
        f["resid"] = f["delay"] - model(f["t_s"])
    _write_csv(os.path.join(out, "post_cancel_tail_50ms.csv"), tail)
    obs["post_cancel_tail"] = {"windows": len(tail), "confident": sum(f["status"] == "confident" for f in tail),
                               "resid": _stats([f["resid"] for f in tail if f["status"] == "confident"]),
                               "rho_abs": _stats([f["rho_abs"] for f in tail])}

    # --- 7. correlation shape vs reference autocorrelation (multipath / peak-shape evidence) ---
    w0 = conf[0]
    p0, L0 = w0["p"], w0["cx_lag"]
    B = int(P["coarse_block_s"] * fs)
    M = int(P["search_s"] * fs)
    a_blk = A.cfo_rotate(s[p0:p0 + B], p0, cfo0, fs)
    full_mag = np.abs(A.xcorr(a_blk, r[p0 - M:p0 + B + M], M))
    h = 64
    cross = np.abs(A.xcorr(a_blk, r[p0 + L0 - h:p0 + L0 + B + h], h))
    auto = np.abs(A.xcorr(r[p0 + L0:p0 + L0 + B], r[p0 + L0 - h:p0 + L0 + B + h], h))
    cn, an = cross / cross.max(), auto / auto.max()
    lags = np.arange(-h, h + 1)
    far = np.abs(lags) >= 8
    obs["peak_shape"] = {"window_t_s": w0["t_s"], "max_cross_minus_auto_beyond_8_lags": float(np.max(cn[far] - an[far])),
                         "cross_sidelobe_max_beyond_8": float(cn[far].max()), "auto_sidelobe_max_beyond_8": float(an[far].max()),
                         "cross_hw": int(np.sum(cn > 0.5) // 2), "auto_hw": int(np.sum(an > 0.5) // 2)}
    np.savez_compressed(os.path.join(out, "peak_shape.npz"), full_mag=full_mag.astype(np.float32),
                        cross=cn.astype(np.float32), auto=an.astype(np.float32))
    if plots:
        _plots(out, coarse, fine, main, model, evals, full_mag, M, cn, an, h, per_s, cfo_fine, rows, ph_res, tail)
    _finish(summary, out, t_start)
    return summary


def _finish(summary, out, t_start):
    summary["analysis_cpu_s"] = time.process_time() - t_start
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))


def _plots(out, coarse, fine, main, model, evals, full_mag, M, cn, an, h, per_s, cfo_fine, ph_rows, ph_res, tail):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(3, 2, figsize=(12, 11))
    lag_ms = np.arange(-M, M + 1) / 512.0
    ax[0, 0].plot(lag_ms, 20 * np.log10(full_mag + 1e-9), lw=0.6)
    ax[0, 0].set(title="complex |rho| over +-20 ms (first confident window, 50 ms block)", xlabel="lag (ms)", ylabel="dB")
    ax[0, 1].plot(np.arange(-h, h + 1), cn, label="cross (surv vs ref), centred on peak")
    ax[0, 1].plot(np.arange(-h, h + 1), an, "--", label="reference autocorrelation")
    ax[0, 1].set(title="peak shape", xlabel="lag (channel samples)", ylabel="normalised |rho|")
    ax[0, 1].legend(fontsize=8)
    cf = [w for w in coarse if w["confident"]]
    ax[1, 0].plot([f["t_s"] for f in fine], [f["delay"] - model(f["t_s"]) for f in fine], ".", ms=3, label="50 ms windows")
    ax[1, 0].plot([w["t_s"] for w in cf], [w["delay"] - model(w["t_s"]) for w in cf], "o", ms=5, label="0.5 s windows")
    if tail:
        ax[1, 0].plot([f["t_s"] for f in tail], [f["resid"] for f in tail], "x", ms=4, label="post-cancel tail (excluded)")
    ax[1, 0].set(title="delay residual vs linear drift model", xlabel="t (s)", ylabel="channel samples")
    ax[1, 0].legend(fontsize=8)
    ax[1, 1].plot([w["t_s"] for w in cf], [w["disc_cfo_hz"] for w in cf], "o", label="coarse CFO per 0.5 s window")
    if per_s:
        ax[1, 1].plot([p["t0_s"] + 0.5 for p in per_s], [p["cfo_hz"] for p in per_s], "s-", label="phase-tracked CFO per 1 s")
    ax[1, 1].axhline(cfo_fine, color="k", lw=0.8, label=f"fine CFO {cfo_fine:.2f} Hz")
    ax[1, 1].set(title="CFO", xlabel="t (s)", ylabel="Hz")
    ax[1, 1].legend(fontsize=8)
    ax[2, 0].plot([f["t_s"] for f in ph_rows], ph_res, ".", ms=3)
    ax[2, 0].set(title="carrier phase residual after linear (CFO) fit, 50 ms windows", xlabel="t (s)", ylabel="rad")
    ev = evals["train_first_half_test_second"]
    import csv as _csv
    with open(os.path.join(out, "eval_train_first_half_test_second.csv")) as f:
        rows = list(_csv.DictReader(f))
    for k in ("none", "integer", "integer_cfo", "full_linear", "full_quadratic"):
        ax[2, 1].plot([float(r["t_s"]) for r in rows], [float(r[f"{k}_abs"]) for r in rows], ".", ms=3, label=k)
    ax[2, 1].set(title=f"held-out |rho| per 50 ms block by correction stage ({ev['test_blocks']} blocks)",
                 xlabel="t (s)", ylabel="|rho|", ylim=(0, 1.05))
    ax[2, 1].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "alignment_overview.png"), dpi=90)
    plt.close(fig)
