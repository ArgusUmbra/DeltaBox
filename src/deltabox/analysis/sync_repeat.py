"""Phase 3 Task 002C: repeatability, causal-replay benchmark, hardware negative controls and the
delay-precision floor, on existing dual-capture recordings (raw IQ is only read, via memmap).

Outputs (compact) go to results/processed/phase3_task002c/.  Host callback times are used only to
locate the stop request; post-cancel buffers are excluded everywhere except the separate tail
diagnostic inside dual_align.analyze.
"""
import json
import os
import time

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import causal as C
from . import dual_align, precision_floor as PF

OUT = "phase3_task002c"
CAUSAL_GRID = [(u, h) for u in (0.025, 0.05, 0.1, 0.25) for h in (0.25, 0.5, 1.0) if h >= 2 * u]


def _json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))


def load(run_id, raw_root=None, station_offset=None, include_tail=False):
    """Hash-verified channel streams (station mixed to 0 Hz unless station_offset given per label)."""
    from ..provenance.runs import RAW
    d = os.path.join(raw_root or RAW, run_id)
    with open(os.path.join(d, "manifest.json")) as f:
        man = json.load(f)
    meta, st = DF.load_capture(d)
    out = {"run_id": run_id, "meta": meta}
    for lb in ("ref", "surv"):
        fn = f"iq_{lb}.u8"
        if DF.sha256_file(os.path.join(d, fn)) != man["files"][fn]["sha256"]:
            raise SystemExit(f"{run_id}/{fn}: sha256 mismatch")
        m = st[lb]["meta"]
        pre = max(b["sample_end"] for b in st[lb]["buffers"] if b["host_time_s"] <= m["cancel_call_s"])
        n = st[lb]["buffers"][-1]["sample_end"] if include_tail else pre
        off = (station_offset or {}).get(lb, m["station_offset_hz"])
        x, des = A.extract_stream(st[lb]["iq"], 0, n, m["sample_rate"], off)
        out[lb] = x
        out[f"{lb}_pre_end"] = pre // A.CH_DECIM
        out[f"{lb}_meta"] = m
    out["fs"] = des.ch_rate
    out["warm"] = len(des.ch_taps) // A.CH_DECIM + 64
    return out


def _discs(L):
    fs = L["fs"]
    ds, dr = A.discriminator(L["surv"], fs), A.discriminator(L["ref"], fs)
    return ds, dr, A.highpass(ds, fs), A.highpass(dr, fs)


def causal_benchmark(L, grid=CAUSAL_GRID, latency_cases=((0.05, 0.5, 1), (0.1, 0.5, 1))):
    s, r, fs = L["surv"], L["ref"], L["fs"]
    ds, dr, dsh, drh = _discs(L)
    rng_s, rng_r = (L["warm"], L["surv_pre_end"]), (L["warm"], L["ref_pre_end"])
    res, keep_rows = [], None
    for u, h, lat in [(u, h, 0) for u, h in grid] + list(latency_cases):
        t0 = time.process_time()
        rows, ev, acq = C.replay(s, r, ds, dr, dsh, drh, fs, u, rng_s, rng_r, hist_s=h, latency_blocks=lat,
                                 raw_per_ch=A.CH_DECIM, mix_cycles_per_ch=L["ref_meta"]["station_offset_hz"] / fs)
        sm = C.summarise(rows, ev, u, h, lat)
        sm["acquisition"] = acq
        sm["cpu_s"] = time.process_time() - t0
        res.append(sm)
        if (u, h, lat) == (0.05, 0.5, 0):
            keep_rows = rows
    return res, keep_rows


def negative_controls(L, L_other=None, empty_offset_hz=None, other_station_offset_hz=None, raw_root=None,
                      other_lowpass_hz=60_000):
    """Control A: surveillance vs reference shifted by >= 0.5 s, and vs another run's reference.
    Control B: reference station vs surveillance mixed to an (observed) empty frequency / another station.
    Same coarse acquisition and confidence gate as the alignment analysis."""
    fs = L["fs"]
    out = {}

    def gate(s, r, label):
        ds, dr = A.discriminator(s, fs), A.discriminator(r, fs)
        rows = A.track_coarse(s, r, ds, dr, A.highpass(ds, fs), A.highpass(dr, fs), fs, 0.5, 0.02, 0.05,
                              (L["warm"], len(s)), (L["warm"], len(r)))
        out[label] = {"windows": len(rows), "confident": sum(w["confident"] for w in rows),
                      "cx_status": {k: sum(w["cx_status"] == k for w in rows) for k in
                                    ("confident", "weak", "ambiguous", "unresolved", "edge")},
                      "cx_p2f_db_max": float(max(w["cx_p2f_db"] for w in rows)) if rows else None,
                      "cx_p2f_db_median": float(np.median([w["cx_p2f_db"] for w in rows])) if rows else None,
                      "cx_second_ratio_min": float(min(w["cx_second_ratio"] for w in rows)) if rows else None}
    s, r = L["surv"][:L["surv_pre_end"]], L["ref"][:L["ref_pre_end"]]
    n = min(len(s), len(r), int(30 * fs))
    gate(s[:n], r[:n], "POSITIVE_same_station_simultaneous")
    for sh in (0.6, 2.0):
        k = int(sh * fs)
        gate(s[:n - k], r[k:n], f"A_shift_ref_by_{sh}s")
    if L_other is not None:
        so = L_other["ref"][:L_other["ref_pre_end"]]
        m = min(n, len(so))
        gate(s[:m], so[:m], f"A_cross_run_ref_{L_other['run_id']}")
    if empty_offset_hz is not None:
        E = load(L["run_id"], raw_root, station_offset={"surv": empty_offset_hz, "ref": L["ref_meta"]["station_offset_hz"]})
        m = min(n, E["surv_pre_end"])
        gate(E["surv"][:m], r[:m], f"B_station_vs_empty_{empty_offset_hz:+d}Hz")
        del E
    if other_station_offset_hz is not None:
        O = load(L["run_id"], raw_root, station_offset={"surv": other_station_offset_hz,
                                                         "ref": L["ref_meta"]["station_offset_hz"]})
        m = min(n, O["surv_pre_end"])
        so = PF.common_lowpass(O["surv"][:m], fs, other_lowpass_hz) if other_lowpass_hz else O["surv"][:m]
        gate(so, r[:m], f"B_station_vs_occupied_{other_station_offset_hz:+d}Hz_lp{(other_lowpass_hz or 0) // 1000}k")
        del O
    return out


def spectrum_survey(run_id, raw_root=None, nfft=4096, seconds=20.0):
    """Average PSD of each raw stream (first `seconds`), dB relative to the median bin; carriers listed."""
    from ..provenance.runs import RAW
    meta, st = DF.load_capture(os.path.join(raw_root or RAW, run_id))
    out = {}
    for lb in ("ref", "surv"):
        raw = st[lb]["iq"]
        rate = st[lb]["meta"]["sample_rate"]
        n = min(len(raw) // 2, int(seconds * rate))
        acc = np.zeros(nfft)
        cnt = 0
        for a in range(0, n - nfft, 64 * nfft):
            seg = np.asarray(raw[2 * a:2 * (a + 32 * nfft)]).astype(np.float32) - 127.4
            x = seg[0::2] + 1j * seg[1::2]
            m = len(x) // nfft
            acc += (np.abs(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1)) ** 2).sum(0)
            cnt += m
        p = 10 * np.log10(np.fft.fftshift(acc / cnt) + 1e-12)
        f = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
        p -= np.median(p[np.abs(f) < 0.4 * rate])
        out[lb] = {"freq_hz": f, "db": p}
    return out


def channel_power(survey, lb, offset_hz, half_hz=75_000):
    f, p = survey[lb]["freq_hz"], survey[lb]["db"]
    sel = np.abs(f - offset_hz) <= half_hz
    return {"offset_hz": offset_hz, "max_db": float(p[sel].max()), "mean_db": float(10 * np.log10(np.mean(10 ** (p[sel] / 10))))}


def floor_study(L, cfo_fine, model_poly, phase_rows=None, windows=PF.WINDOWS):
    """Precision-floor variants on one recording (pre-cancel only)."""
    s, r, fs = L["surv"], L["ref"], L["fs"]
    rng_s, rng_r = (L["warm"], L["surv_pre_end"]), (L["warm"], L["ref_pre_end"])
    model = lambda t: np.polyval(model_poly, t)                       # noqa: E731
    const = lambda t: cfo_fine                                         # noqa: E731
    out = {"windows_s": list(windows)}
    # local CFO from the carrier phase of 50 ms tracking rows (piecewise linear derivative)
    if phase_rows:
        tt = np.array([x["t_s"] for x in phase_rows])
        ph = np.unwrap([x["rho_phase"] for x in phase_rows])
        inst = np.gradient(ph, tt) / (2 * np.pi)
        local = lambda t: cfo_fine + float(np.interp(t, tt, inst))     # noqa: E731
    else:
        local = const
    variants = {"baseline": dict(cfo=const), "local_cfo": dict(cfo=local)}
    for name, kw in variants.items():
        out[name] = {}
        for w in windows:
            rows = PF.measure(s, r, fs, w, model, kw["cfo"], rng_s, rng_r, alt=(name == "baseline" and w in (0.01, 0.05)),
                              features=(name == "baseline" and w in (0.01, 0.05)))
            pr = PF.precision(rows)
            entry = {k: v for k, v in pr.items() if k != "residuals"} if pr else None
            if name == "baseline" and w in (0.01, 0.05) and rows:
                for alt in ("delay_phase_slope", "delay_parabolic"):
                    pa = PF.precision(rows, alt)
                    entry[alt] = {k: v for k, v in pa.items() if k != "residuals"}
                    entry[alt]["corr_with_ml"] = float(np.corrcoef(PF.precision(rows)["residuals"], pa["residuals"])[0, 1])
                res = pr["residuals"]
                feats = {}
                for fk in ("dev_rms_hz", "beta_hz", "centroid_hz", "rho"):
                    v = np.array([x[fk] for x in rows])
                    feats[fk] = {"pearson_r": float(np.corrcoef(v, res)[0, 1]), "mean": float(v.mean()), "std": float(v.std())}
                entry["feature_correlation_with_residual"] = feats
                entry["carter_sigma_median"] = float(np.median([x["carter"] for x in rows]))
                ac = np.correlate(res - res.mean(), res - res.mean(), "full")[len(res) - 1:]
                entry["residual_autocorr_lag1_5_10"] = [float(ac[k] / ac[0]) for k in (1, 5, 10) if k < len(ac)]
            out[name][str(w)] = entry
    # identical narrower digital filtering on both receivers
    for half in (60_000, 40_000):
        sf, rf = PF.common_lowpass(s, fs, half), PF.common_lowpass(r, fs, half)
        out[f"common_lowpass_{half // 1000}k"] = {}
        for w in (0.01, 0.05, 0.1):
            pr = PF.precision(PF.measure(sf, rf, fs, w, model, const, rng_s, rng_r, band_hz=half - 5_000))
            out[f"common_lowpass_{half // 1000}k"][str(w)] = {k: v for k, v in pr.items() if k != "residuals"} if pr else None
        del sf, rf
    # relative-response equalisation: H from the first half, applied on the second half (and baseline there)
    t_end = rng_s[1] / fs
    H, hinfo = PF.relative_response(s, r, fs, model, const, rng_s, rng_r, t_end / 2)
    out["relative_response"] = hinfo
    half_rng = (int(t_end / 2 * fs), rng_s[1])
    out["equalised_second_half"], out["baseline_second_half"] = {}, {}
    for w in (0.01, 0.05, 0.1):
        pe = PF.precision(PF.measure(s, r, fs, w, model, const, half_rng, rng_r, H=H))
        pb = PF.precision(PF.measure(s, r, fs, w, model, const, half_rng, rng_r))
        out["equalised_second_half"][str(w)] = {k: v for k, v in pe.items() if k != "residuals"} if pe else None
        out["baseline_second_half"][str(w)] = {k: v for k, v in pb.items() if k != "residuals"} if pb else None
    return out


def step_corrected(rows, events):
    """Delay series with every detected step removed (D_meas minus the sizes of all steps detected at or before
    that block), confident tracking blocks only; plus the per-block causal CFO estimate."""
    st = sorted([e for e in events if e["type"] == "step"], key=lambda e: e["block_detect"])
    t, d, c = [], [], []
    for x in rows:
        if x["status"] != "confident" or x["state"] not in ("tracking", "step_declared", "reacquired"):
            continue
        k = int(x["k"])
        corr = sum(e["size"] for e in st if e["block_detect"] <= k)
        if any(e["block_first"] - 1 <= k < e["block_detect"] for e in st):
            continue                                                # straddle / pending blocks excluded
        t.append(float(x["t_s"]))
        d.append(float(x["D_meas"]) - corr)
        c.append(float(x["cfo_hat"]))
    return np.array(t), np.array(d), np.array(c)


def compare(run_ids, out_dir, f_rf=100_000_000, fs=512_000):
    """Cross-run comparison from the causal 50 ms / 0.5 s / latency-0 replay (step-corrected delay, causal CFO)."""
    import csv
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    table = []
    fig, ax = plt.subplots(2, 2, figsize=(12, 8))
    for i, rid in enumerate(run_ids):
        g = json.load(open(os.path.join(out_dir, f"causal_{rid}.json")))["grid"]
        ref = [x for x in g if x["block_s"] == 0.05 and x["hist_s"] == 0.5 and x["latency_blocks"] == 0][0]
        rows = list(csv.DictReader(open(os.path.join(out_dir, f"causal_rows_50ms_{rid}.csv"))))
        for x in rows:
            for k_ in ("k", "t_s", "D_meas", "cfo_hat"):
                x[k_] = float(x[k_])
        t, d, c = step_corrected(rows, ref["events"])
        q = np.polyfit(t, d, 2)
        res = d - np.polyval(q, t)
        col = f"C{i}"
        lab = rid[9:15]
        ax[0, 0].plot(t, d - np.polyval(np.polyfit(t, d, 1), t), ".", ms=2, color=col, label=lab)
        sec = np.arange(int(t.min()), int(t.max()))
        cfo_s = [float(np.median(c[(t >= k) & (t < k + 1)])) for k in sec if ((t >= k) & (t < k + 1)).sum() >= 5]
        sec = [k for k in sec if ((t >= k) & (t < k + 1)).sum() >= 5]
        ax[0, 1].plot(np.array(sec) + 0.5, cfo_s, "-", color=col, label=lab)
        ax[1, 0].plot(np.array(sec) + 0.5, np.array(cfo_s) / f_rf * 1e6, "-", color=col, label=f"{lab} CFO")
        ax[1, 0].plot(t[::20], (q[1] + 2 * q[0] * t[::20]) / fs * 1e6, "--", color=col, label=f"{lab} timing")
        for x in g:
            if x["latency_blocks"] == 0 and x["hist_s"] == max(h for u, h in CAUSAL_GRID if u == x["block_s"]):
                cc = x.get("causal_tracking_only") or x["causal"]
                ax[1, 1].plot(x["block_s"] * 1e3, cc["coherent_gain"], "s", color=col)
                ax[1, 1].plot(x["block_s"] * 1e3, cc["median"], "o", mfc="none", color=col)
        steps = [e for e in ref["events"] if e["type"] == "step"]
        ent = {"run_id": rid, "tracked_s": float(t.max() - t.min()), "D_first": float(d[0]),
               "acquisition": ref["acquisition"], "ppm_start": float((q[1] + 2 * q[0] * t.min()) / fs * 1e6),
               "ppm_end": float((q[1] + 2 * q[0] * t.max()) / fs * 1e6), "ppm_rate_per_s": float(2 * q[0] / fs * 1e6),
               "ppm_mean_linear": float(np.polyfit(t, d, 1)[0] / fs * 1e6),
               "cfo_first_s": cfo_s[0] if cfo_s else None, "cfo_last_s": cfo_s[-1] if cfo_s else None,
               "cfo_mean": float(np.mean(cfo_s)) if cfo_s else None, "cfo_ppm_mean": float(np.mean(cfo_s) / f_rf * 1e6) if cfo_s else None,
               "timing_minus_cfo_ppm": float(np.polyfit(t, d, 1)[0] / fs * 1e6 - np.mean(c) / f_rf * 1e6),
               "corrected_delay_resid_quad_rms": float(np.sqrt(np.mean(res ** 2))),
               "corrected_delay_diff_sigma": float(np.std(np.diff(d)) / np.sqrt(2)),
               "steps": len(steps), "steps_consistent": sum(e["classification"] == "consistent_with_sample_loss" for e in steps),
               "step_sizes_raw": [round(e["raw_samples"], 3) for e in steps],
               "step_sizes_in_94_raw_units": [round(e["raw_samples"] / 94, 3) for e in steps],
               "lost_raw_samples": {"surveillance": float(sum(e["raw_samples"] for e in steps if e["size"] > 0)),
                                    "reference": float(-sum(e["raw_samples"] for e in steps if e["size"] < 0))},
               "confident_fraction": ref["confident_fraction"], "blocks": ref["blocks"]}
        table.append(ent)
    ax[0, 0].set(title="step-corrected delay minus linear fit (causal 50 ms)", xlabel="t (s)", ylabel="channel samples")
    ax[0, 1].set(title="CFO per 1 s (causal tracker)", xlabel="t (s)", ylabel="Hz")
    ax[1, 0].set(title="relative clock error: CFO/f_rf (solid) vs timing slope (dashed)", xlabel="t (s)", ylabel="ppm")
    ax[1, 1].set(title="causal, tracking-only blocks: coherent gain (s), |rho| median (o)", xlabel="update interval (ms)",
                 ylim=(0, 1.05))
    for a_ in ax.flat[:3]:
        a_.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "repeatability_overview.png"), dpi=90)
    plt.close(fig)
    _json(os.path.join(out_dir, "repeatability_table.json"), table)
    return table


def plot_causal_and_floor(out_dir, run_ids, floor_runs):
    """Causal benchmark (tracking-only and overall, vs update interval) and precision-floor variants."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 3, figsize=(15, 4.5))
    for i, rid in enumerate(run_ids):
        g = json.load(open(os.path.join(out_dir, f"causal_{rid}.json")))["grid"]
        best = {}
        for x in g:
            if x["latency_blocks"] == 0 and x["hist_s"] == 0.5 or (x["block_s"] == 0.25 and x["hist_s"] == 1.0 and x["latency_blocks"] == 0):
                best[x["block_s"]] = x
        us = sorted(best)
        ax[0].plot([u * 1e3 for u in us], [best[u]["causal_tracking_only"]["phase_rms_rad"] for u in us], "o-", color=f"C{i}",
                   label=f"{rid[9:15]} tracking-only")
        ax[0].plot([u * 1e3 for u in us], [best[u]["causal"]["phase_rms_rad"] for u in us], "x--", color=f"C{i}",
                   label=f"{rid[9:15]} incl. loss episodes")
        ax[1].plot([u * 1e3 for u in us], [best[u]["offline_interp_noncausal"]["phase_rms_rad"] for u in us], "s:", color=f"C{i}")
        ax[1].plot([u * 1e3 for u in us], [best[u]["causal_tracking_only"]["phase_rms_rad"] for u in us], "o-", color=f"C{i}",
                   label=rid[9:15])
    ax[0].set(yscale="log", title="causal residual phase RMS (H=0.5 s; 250 ms: H=1 s)", xlabel="update interval (ms)", ylabel="rad")
    ax[0].legend(fontsize=6)
    ax[1].set(yscale="log", title="causal tracking-only (o) vs offline interpolation, non-causal (s)", xlabel="update interval (ms)")
    ax[1].legend(fontsize=7)
    for j, fr in enumerate(floor_runs):
        f = json.load(open(os.path.join(out_dir, f"floor_{fr}.json")))
        ws = [w for w in f["windows_s"] if f["baseline"].get(str(w))]
        for var, mk in (("baseline", "o-"), ("local_cfo", "s-")):
            ax[2].plot([w * 1e3 for w in ws], [f[var][str(w)]["diff_sigma"] for w in ws], mk, color=f"C{j}",
                       label=f"{fr[9:15]} {'constant CFO' if var == 'baseline' else 'local CFO'}")
    ax[2].set(xscale="log", yscale="log", title="delay noise (diff sigma) vs window", xlabel="window (ms)", ylabel="channel samples")
    ax[2].legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "causal_and_floor.png"), dpi=90)
    plt.close(fig)


def synthetic_floor(windows=PF.WINDOWS, snr_db=23.0, seed=41):
    """Standard estimator on a SIMULATED pair at matched coherence (in-memory only; never written as data)."""
    from ..dsp import fmsim as S
    fs, n = 512_000, int(6.0 * 512_000)
    pr = S.program(seed)
    r = S.receive(pr, n, fs, snr_db=snr_db, seed=1)
    s = S.receive(pr, n, fs, start_s=2478.3 / fs, rate_ppm=-0.8, cfo_hz=77.0, snr_db=snr_db, seed=2)
    model = lambda t: 2478.3 + 0.8e-6 * fs * t                         # noqa: E731
    out = {}
    for w in windows:
        rows = PF.measure(s, r, fs, w, model, lambda t: 77.0, (64, n), (64, n), features=(w in (0.01, 0.05)))
        pr_ = PF.precision(rows)
        if pr_ is None:
            out[str(w)] = {"n": len(rows), "note": "fewer than 8 confident windows"}
            continue
        e = {k: v for k, v in pr_.items() if k != "residuals"}
        if w in (0.01, 0.05):
            e["rho_median"] = float(np.median([x["rho"] for x in rows]))
            e["carter_sigma_median"] = float(np.median([x["carter"] for x in rows]))
        out[str(w)] = e
    return out
