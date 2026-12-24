"""RESEARCH ONLY (Phase 5 Task 005A): reproducible diagnostic benchmark of dual-SDR synchronisation quality.

Read-only on RAW: every recording is opened through analysis.radar_input.open_run (manifest SHA-256 of the sync rows,
events and both IQ files checked before anything is read; IQ is memmapped read-only).  Nothing here is imported by
capture, the live monitor or the 003B/003C acceptance pipeline, and nothing here changes a frozen rule:
  * block validity is the unchanged dsp/cpi.block_ok
  * accepted CPIs are the unchanged dsp/cpi.valid_starts with the 003B parameters (T = 2 s, 40 blocks, guard 20,
    hop 40), exactly the call broadcast_003b.starts_for makes
  * recordings without live-monitor rows are replayed through the unchanged live engine (dsp/live.LiveSync ->
    dsp/causal.CausalSync) on the recorded bytes; such rows are labelled REPLAY and are never used by any frozen
    analysis.

Per block it adds programme-content and level features computed from the recorded IQ (reference at p + D_hat,
surveillance at p, as the monitor aligned them):
  ref_dev_hz        std of the instantaneous frequency of the reference channel (FM deviation proxy)
  ref_bw_hz         rms bandwidth of the reference channel about its spectral centroid (timing information)
  ref_carrier_db    power fraction within +-500 Hz of the carrier
  ref/surv_dbfs     raw-byte rms level re full scale (127.5 LSB);  ref/surv_clip  fraction of bytes at 0 or 255
  hw, second, p2f_re  main-lobe half-width / second-peak ratio / peak-to-floor of the block cross-correlation,
                    recomputed with the unchanged align.xcorr + align.peak_analysis at the logged D_hat and CFO
                    (status_re must reproduce the logged status - a determinism check)
  sigma_info        information proxy for the timing measurement: 1 / (2 pi (bw/fs) sqrt(2 N snr)), snr from the
                    logged in-block coherence |rho|^2 / (1 - |rho|^2).  A relative scale only (it ignores multipath
                    and non-white noise); calibrated empirically against measured noise in the report.
"""
import csv
import json
import os

import numpy as np

from ..analysis.radar_input import RecordingSource, open_run
from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import cpi as P

FS = 512_000
NB = 25_600
T_CPI, NBLK, GUARD = 2.0, 40, 20                  # 003B: broadcast_003b.starts_for(rid, 2.0) -> valid_starts(guard=20)
VERSION = "syncdiag-research-0.1"
LABEL = "RESEARCH - diagnostic benchmark; block validity and CPI counts use the unchanged frozen rules"

# label -> (run id, rows source, context)
RUNS = {
    "h170700": ("20261018_000006_dual_capture_15s_1024000", "live", "Oct 18 17:07, Phase 3 setup"),
    "h171010": ("20261018_000007_dual_capture_60s_1024000", "live", "Oct 18 17:10, Phase 3 setup"),
    "h214711": ("20261018_000008_dual_capture_15s_1024000", "live", "Oct 18 21:47, Phase 3 setup"),
    "h214926": ("20261018_000009_dual_capture_60s_1024000", "live", "Oct 18 21:49, Phase 3 setup"),
    "h600": ("20261018_000010_dual_capture_600s_1024000", "live", "Oct 18 21:58, Phase 3 setup, 600 s"),
    "T2o": ("20261021_000002_dual_capture_60s_1024000", "live", "003C T2 original (antennas swapped), Oct 22 00:02"),
    "T3o": ("20261022_000001_dual_capture_60s_1024000", "live", "003C T3 original, Oct 22 00:14"),
    "T2r": ("20261023_000001_dual_capture_60s_1024000", "live", "003C T2 repeat (antennas swapped), Oct 23 00:08"),
    "T3r": ("20261023_000002_dual_capture_60s_1024000", "live", "003C T3 repeat, Oct 23 00:19"),
    "r123213": ("20261018_000001_dual_capture_60s_1024000", "replay", "Oct 18 12:37, Phase 3 setup (no live monitor)"),
    "r123934": ("20261018_000002_dual_capture_60s_1024000", "replay", "Oct 18 12:44, Phase 3 setup (no live monitor)"),
    "r124648": ("20261018_000003_dual_capture_60s_1024000", "replay", "Oct 18 12:51, Phase 3 setup (no live monitor)"),
    "r153516": ("20261018_000004_dual_capture_60s_1024000", "replay", "Oct 18 15:40, Phase 3 setup (monitor rows not kept)"),
}


def raw_root():
    from ..provenance.runs import RAW
    return RAW


# ===================================================================== loading
def verify_iq(run_dir):
    man = json.load(open(os.path.join(run_dir, "manifest.json")))
    out = {}
    for fn in ("iq_ref.u8", "iq_surv.u8"):
        ok = DF.sha256_file(os.path.join(run_dir, fn)) == man["files"][fn]["sha256"]
        out[fn] = ok
        if not ok:
            raise ValueError(f"manifest SHA-256 mismatch for {fn}: analysis stopped")
    return out


def replay_rows(run_dir, rate=1_024_000, offset_hz=200_000, block_s=0.05, hist_s=0.5):
    """Rows/events of the unchanged live engine run over the recorded bytes (no backlog skipping: complete arrays).
    The stop limit is the shorter stream minus 0.2 s (the post-cancel tail is unknown for pre-002D captures)."""
    from ..dsp.live import LiveSync
    meta, st = DF.load_capture(run_dir)
    raw = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    n = min(len(raw["ref"]), len(raw["surv"])) // 2 - int(0.2 * rate)
    ls = LiveSync(rate, offset_hz, block_s=block_s, hist_s=hist_s, max_backlog_s=2.0, buffer_s=4.0, keep_rows=True)
    step_, k = int(0.02 * rate), 0
    while True:
        k += 1
        avail = {lb: min(n, k * step_) for lb in raw}
        ls.poll(raw, avail)
        while ls.can_advance() and ls.poll(raw, avail):
            pass
        if all(v >= n for v in avail.values()):
            break
    return meta, st, ls.cs.rows, ls.cs.events, ls.counts


def load_run(label, root=None):
    rid, kind, ctx = RUNS[label]
    d = os.path.join(root or raw_root(), rid)
    if kind == "live":
        run = open_run(d, verify_iq=True)
        run.update(label=label, kind=kind, context=ctx)
        meta = run["meta"]
    else:
        ver = verify_iq(d)
        meta, st, rows, events, counts = replay_rows(d)
        src = {lb: RecordingSource(st[lb]["iq"], 1_024_000, 200_000) for lb in ("ref", "surv")}
        run = {"run_id": rid, "dir": d, "meta": meta, "rows": rows, "events": events, "src": src, "fs": FS, "N": NB,
               "verified": ver, "label": label, "kind": kind, "context": ctx, "replay_counts": counts}
    run["started_wall"] = meta.get("started_wall")
    run["gain"] = {s["label"]: s["configured"]["gain_tenth_db"] / 10 for s in meta["streams"]}
    return run


# ===================================================================== per-block features
def _raw_level(iq, c0, c1):
    b = np.asarray(iq[4 * c0:4 * c1], np.float64)          # channel c <-> raw sample 2c, 2 bytes per raw sample
    if not len(b):
        return np.nan, np.nan
    rms = np.sqrt(np.mean((b - 127.4) ** 2))
    return 20 * np.log10(max(rms, 1e-9) / 127.5), float(np.mean((b == 0) | (b == 255)))


def _content(x):
    x = x.astype(np.complex128)
    f_inst = np.angle(x[1:] * np.conj(x[:-1])) * FS / (2 * np.pi)
    X = np.abs(np.fft.fft(x)) ** 2
    fr = np.fft.fftfreq(len(x), 1 / FS)
    p = X / X.sum()
    fc = float(np.sum(p * fr))
    bw = float(np.sqrt(np.sum(p * (fr - fc) ** 2)))
    carr = float(10 * np.log10(max(X[np.abs(fr) < 500].sum() / X.sum(), 1e-12)))
    return float(np.std(f_inst)), bw, carr


def block_features(run, half=64):
    """Feature table (dict of arrays, one entry per row) - see module docstring."""
    rows, src = run["rows"], run["src"]
    iq = {lb: run.get("_iq", {}).get(lb) for lb in ("ref", "surv")}
    if iq["ref"] is None:
        _, st = DF.load_capture(run["dir"])
        iq = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    keys = ("k", "t", "ok", "ref_dev_hz", "ref_bw_hz", "ref_carrier_db", "ref_dbfs", "surv_dbfs", "ref_clip",
            "surv_clip", "hw", "second", "p2f_re", "status_re", "sigma_info")
    out = {k: [] for k in keys}
    for r in rows:
        p, D, cf = int(r["p"]), float(r["D_hat"]), float(r["cfo_hat"])
        Li = int(round(D))
        try:
            s = src["surv"].get(p, p + NB)
            rx = src["ref"].get(p + Li - half, p + Li + NB + half)
        except IndexError:
            continue
        a = A.cfo_rotate(s, p, cf, FS)
        pa = A.peak_analysis(np.abs(A.xcorr(a, rx, half)))
        dev, bw, carr = _content(rx[half:half + NB])
        rl, rc = _raw_level(iq["ref"], p + Li, p + Li + NB)
        sl, sc = _raw_level(iq["surv"], p, p + NB)
        rho = min(float(r.get("oracle_abs", 0.0)), 0.999999)
        snr = rho ** 2 / (1 - rho ** 2)
        sig = 1 / (2 * np.pi * (bw / FS) * np.sqrt(2 * NB * max(snr, 1e-9)))
        for k, v in (("k", int(r["k"])), ("t", float(r["t_s"])), ("ok", P.block_ok(r)), ("ref_dev_hz", dev),
                     ("ref_bw_hz", bw), ("ref_carrier_db", carr), ("ref_dbfs", rl), ("surv_dbfs", sl), ("ref_clip", rc),
                     ("surv_clip", sc), ("hw", pa["mainlobe_hw"]), ("second", pa["second_ratio"]),
                     ("p2f_re", pa["p2f_db"]), ("status_re", pa["status"]), ("sigma_info", sig)):
            out[k].append(v)
    return {k: np.asarray(v) for k, v in out.items()}


# ===================================================================== run-level metrics
def runs_of(mask):
    """(start, length) of runs of True."""
    m = np.concatenate([[False], np.asarray(mask, bool), [False]])
    d = np.diff(m.astype(int))
    s, e = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    return list(zip(s.tolist(), (e - s).tolist()))


def cpi_starts(rows, events):
    """The unchanged 003B CPI gate (identical call to broadcast_003b.starts_for(rid, 2.0)): (starts, rejections)."""
    return P.valid_starts(rows, NBLK, NB, events, FS, guard=GUARD)


def _q(x, ps=(10, 50, 90)):
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    return [round(float(np.percentile(x, p)), 4) for p in ps] if len(x) else None


def host_diagnostics(run):
    d = run["dir"]
    out = {}
    rows = run["rows"]
    pm = np.array([r.get("proc_ms", np.nan) for r in rows], float)
    out["proc_ms_p50_p99_max"] = [round(float(np.nanpercentile(pm, 50)), 2), round(float(np.nanpercentile(pm, 99)), 2),
                                  round(float(np.nanmax(pm)), 2)] if np.isfinite(pm).any() else None
    lj = os.path.join(d, "live_sync.json")
    if os.path.exists(lj) and run["kind"] == "live":
        s = json.load(open(lj))["summary"]
        out["monitor"] = {"skipped_blocks": s.get("skipped_blocks"), "monitor_data_gaps": s.get("monitor_data_gaps"),
                          "max_backlog_s": s.get("max_backlog_s"),
                          "buffer_dropped_protected": s.get("buffer_dropped_protected")}
    # USB callback timing from the buffer tables (host arrival times of each 8192-sample buffer)
    try:
        meta, st = DF.load_capture(d)
        cb = {}
        tmax = max((float(r["t_s"]) for r in rows), default=0.0) + 0.05
        for s in meta["streams"]:
            v = DF.verify_stream(d, s, s["sample_rate"], s["station_offset_hz"], s["buf_len"])
            seq_t = {int(b["seq"]): b["sample_end"] / s["sample_rate"] for b in st[s["label"]]["buffers"]}
            ints = v["timing"].get("suspected_interruptions", [])
            tt = [seq_t.get(x["after_seq"]) for x in ints]
            cb[s["label"]] = {"suspected_interruptions_total": len(ints),
                              "within_analysed_blocks": int(sum(1 for t in tt if t is not None and t <= tmax)),
                              "max_gap_ms": round(max((x["gap_ms"] for x in ints), default=0.0), 1),
                              "buffer_table_contiguous": v.get("contiguous", v.get("ok"))}
        out["usb_callbacks"] = cb
    except Exception as e:                                  # older captures may lack fields
        out["usb_callbacks"] = {"error": repr(e)[:120]}
    tj = os.path.join(d, "telemetry.jsonl")
    if os.path.exists(tj):
        tel = [json.loads(x) for x in open(tj) if x.strip()]
        cbmax = {lb: max((t["streams"][lb].get("cb_max_ms", 0) for t in tel if lb in t.get("streams", {})), default=None)
                 for lb in ("ref", "surv")}
        out["telemetry"] = {"cpu_pct_median": float(np.median([t["cpu_pct"] for t in tel if "cpu_pct" in t])) if tel else None,
                            "cb_max_ms": cbmax,
                            "write_backlog_max": max((t["streams"][lb].get("max_backlog", 0) for t in tel
                                                      for lb in t.get("streams", {})), default=None)}
    rj = os.path.join(d, "resources.jsonl")
    if os.path.exists(rj):
        res = [json.loads(x) for x in open(rj) if x.strip()]
        out["resources"] = {"proc_cpu_pct_median": float(np.median([x["proc_cpu_pct"] for x in res])) if res else None,
                            "sys_cpu_pct_median": float(np.median([x["sys_cpu_pct"] for x in res])) if res else None,
                            "rss_mb_max": float(max(x["rss_mb"] for x in res)) if res else None}
    return out


def step_effects(rows, events, ok):
    """Sample-loss steps: size (and multiple of 47 channel samples = 94 raw), blocks lost around the step, post-step
    delay innovation (does alignment resume at the new delay?)."""
    k = np.array([int(r["k"]) for r in rows])
    idx = {kk: i for i, kk in enumerate(k)}
    out = []
    for e in events:
        if e.get("type") != "step":
            continue
        i0 = idx.get(int(e["block_first"]))
        if i0 is None:
            continue
        j = i0
        while j < len(rows) and not ok[j]:
            j += 1
        nxt = [abs(float(rows[q]["innov"])) for q in range(j, min(j + 20, len(rows))) if ok[q]]
        out.append({"t": round(float(e["t_first"]), 3), "size": round(float(e["size"]), 3),
                    "size_over_47": round(float(e["size"]) / 47.0, 3), "via": e.get("via"), "lost_by": e.get("lost_by"),
                    "classification": e.get("classification"), "raw_samples": round(float(e.get("raw_samples", 0.0)), 2),
                    "blocks_to_next_valid": int(j - i0), "post_step_innov_rms_20": round(float(np.sqrt(np.mean(np.square(nxt)))), 4) if nxt else None})
    return out


def run_metrics(run, feats=None):
    from .predsync import meas_noise, series
    rows, ev = run["rows"], run["events"]
    ok = np.array([P.block_ok(r) for r in rows])
    n = len(rows)
    dur = n * 0.05
    bad = runs_of(~ok)
    good = runs_of(ok)
    st = np.array([r["status"] for r in rows])
    state = np.array([r["state"] for r in rows])
    starts, rej = cpi_starts(rows, ev)
    sr = series(rows, ev)
    mn = meas_noise(sr)
    tr = ok
    innov = np.array([float(r["innov"]) for r in rows])
    presid = np.array([float(r["phase_resid"]) for r in rows])
    pa = np.array([float(r["pred_abs"]) for r in rows])
    unl = [e for e in ev if e.get("type") == "unlock"]
    lk = [e for e in ev if e.get("type") == "lock"]
    lens = np.array([l for _, l in bad]) if bad else np.array([], int)
    m = {"label": run["label"], "run_id": run["run_id"], "kind": run["kind"], "context": run["context"],
         "started_wall": run["started_wall"], "gain_db": run["gain"], "verified": run["verified"],
         "blocks": n, "valid_fraction": float(ok.mean()), "longest_valid_blocks": int(max((l for _, l in good), default=0)),
         "longest_valid_s": round(max((l for _, l in good), default=0) * 0.05, 2),
         "invalid_episodes_per_min": round(len(bad) / (dur / 60), 2),
         "episode_len_hist_1_2_3to10_gt10": [int((lens == 1).sum()), int((lens == 2).sum()),
                                             int(((lens >= 3) & (lens <= 10)).sum()), int((lens > 10).sum())],
         "valid_runs_ge_80": int(sum(1 for _, l in good if l >= 80)),
         "p_clean_4s_poisson": round(float(np.exp(-4 * len(bad) / dur)), 4),
         "cpi_003b_accepted": len(starts), "cpi_003b_per_min": round(len(starts) / (dur / 60), 2),
         "cpi_003b_rejected": rej,
         "cpi_grid_positions": int(max(0, (n - 2 * GUARD - NBLK) // NBLK + 1)),
         "status_counts": {s: int((st == s).sum()) for s in sorted(set(st))},
         "state_counts": {s: int((state == s).sum()) for s in sorted(set(state))},
         "lock_events": len(lk), "unlock_events": len(unl),
         "unlock_via": {v: sum(1 for e in unl if e.get("via") == v) for v in sorted({e.get("via") for e in unl})},
         "steps": step_effects(rows, ev, ok),
         "timing_error": {"meas_noise_delay_samples": mn["D"]["sigma_robust"], "meas_noise_phase_rad": mn["Phi"]["sigma_robust"],
                          "innov_rms_valid_samples": float(np.sqrt(np.mean(innov[tr] ** 2))) if tr.any() else None,
                          "phase_resid_rms_valid_rad": float(np.sqrt(np.mean(presid[tr] ** 2))) if tr.any() else None},
         "pred_abs_valid_invalid_median": [float(np.median(pa[ok])) if ok.any() else None,
                                           float(np.median(pa[~ok])) if (~ok).any() else None],
         "p2f_db_valid_invalid_median": [float(np.median([r["p2f_db"] for r, o in zip(rows, ok) if o])),
                                         float(np.median([r["p2f_db"] for r, o in zip(rows, ok) if not o])) if (~ok).any() else None]}
    if run["kind"] == "replay":
        m["replay_counts"] = run["replay_counts"]
    if feats is not None:
        f = feats
        okf = f["ok"].astype(bool)
        m["content"] = {k: {"all": _q(f[k]), "valid": _q(f[k][okf]), "invalid": _q(f[k][~okf]) if (~okf).any() else None}
                        for k in ("ref_dev_hz", "ref_bw_hz", "ref_carrier_db", "ref_dbfs", "surv_dbfs", "ref_clip",
                                  "surv_clip", "hw", "sigma_info")}
        logged = np.array([r["status"] for r in rows])[:len(f["status_re"])]
        m["status_reproduced_fraction"] = float(np.mean(logged == f["status_re"]))
        m["frac_blocks_dev_below_15k"] = float(np.mean(f["ref_dev_hz"] < 15_000))
    m["host"] = host_diagnostics(run)
    return m


# ===================================================================== explanatory model (which conditions matter)
FEATS = ("ref_dev_khz", "ref_bw_khz", "ref_carrier_db", "ref_dbfs", "surv_dbfs", "surv_clip")


def design(f, cols=FEATS):
    X = []
    for c in cols:
        if c == "ref_dev_khz":
            X.append(f["ref_dev_hz"] / 1e3)
        elif c == "ref_bw_khz":
            X.append(f["ref_bw_hz"] / 1e3)
        else:
            X.append(np.asarray(f[c], float))
    return np.column_stack(X)


def logistic_fit(X, y, l2=1e-3, iters=50):
    """Newton/IRLS L2-regularised logistic regression on standardised features; returns (w, mu, sd)."""
    mu, sd = X.mean(0), X.std(0) + 1e-12
    Z = np.column_stack([np.ones(len(X)), (X - mu) / sd])
    w = np.zeros(Z.shape[1])
    for _ in range(iters):
        p = 1 / (1 + np.exp(-Z @ w))
        g = Z.T @ (p - y) + l2 * np.r_[0, w[1:]]
        H = (Z * (p * (1 - p))[:, None]).T @ Z + l2 * np.diag(np.r_[0, np.ones(len(w) - 1)])
        dw = np.linalg.solve(H, g)
        w -= dw
        if np.max(np.abs(dw)) < 1e-8:
            break
    return w, mu, sd


def logistic_predict(model, X):
    w, mu, sd = model
    return 1 / (1 + np.exp(-np.clip(np.column_stack([np.ones(len(X)), (X - mu) / sd]) @ w, -50, 50)))


def auc(y, s):
    y = np.asarray(y, bool)
    if y.all() or (~y).all():
        return None
    o = np.argsort(s)
    r = np.empty(len(s))
    r[o] = np.arange(1, len(s) + 1)
    return float((r[y].sum() - y.sum() * (y.sum() + 1) / 2) / (y.sum() * (~y).sum()))


def explain(feats_by_label, cols=FEATS):
    """Leave-one-recording-out: fit P(invalid | features) on all other recordings, predict the held-out one.
    Reports per-recording AUC and predicted vs observed invalid fraction, and single-feature AUCs."""
    labs = [l for l in feats_by_label if len(feats_by_label[l]["k"])]
    out = {"cols": list(cols), "loro": {}, "single_feature_auc_pooled": {}}
    Xall = {l: design(feats_by_label[l], cols) for l in labs}
    yall = {l: (~feats_by_label[l]["ok"].astype(bool)).astype(float) for l in labs}
    for l in labs:
        tr = [x for x in labs if x != l]
        mdl = logistic_fit(np.vstack([Xall[x] for x in tr]), np.concatenate([yall[x] for x in tr]))
        p = logistic_predict(mdl, Xall[l])
        out["loro"][l] = {"observed_invalid": float(yall[l].mean()), "predicted_invalid": float(p.mean()),
                          "auc": auc(yall[l], p)}
    X = np.vstack([Xall[l] for l in labs])
    y = np.concatenate([yall[l] for l in labs])
    for j, c in enumerate(cols):
        a = auc(y, X[:, j])
        out["single_feature_auc_pooled"][c] = None if a is None else round(max(a, 1 - a), 4)
    mdl = logistic_fit(X, y)
    out["pooled_standardised_weights"] = dict(zip(["intercept"] + list(cols), [round(float(v), 3) for v in mdl[0]]))
    return out


def save_features(path, f):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        keys = list(f.keys())
        w.writerow(keys)
        for i in range(len(f["k"])):
            w.writerow([f[k][i] for k in keys])
