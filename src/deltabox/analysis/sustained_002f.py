"""Phase 3 Task 002F: independent offline verification and long-run analysis of a sustained live-monitored capture.

Memory-bounded throughout (a 10-minute capture is 1.23 GB of raw IQ per stream; whole-stream channel arrays and
discriminators would need several GB):
  integrity   manifest hashes recomputed, streamed (writer-side) hash, sizes, sample counts, buffer tables.
  C1          exact replay: the live pipeline (LiveSync) over the recorded bytes in 20 ms publications up to the
              monitor's own pre-cancel stop limits, rows kept compactly.  Must be bit-identical to the live rows
              when the monitor never skipped.
  C2          established offline (Task 002C path: whole-window mean DC removal, complete arrays, CausalSync with
              acquisition retry) run INDEPENDENTLY on overlapping windows (default 62 s every 58 s).  Each window's
              acquisition is placed on the live block grid so blocks compare one to one; blocks within the first
              settle_s after a window's lock are excluded (tracker history not yet comparable).
  drift       step-corrected delay -> relative sample-rate offset per window; causal CFO per window; their ratio
              (common-crystal check) - timing and CFO are estimated independently and kept separate.
Raw IQ is only read (memmap); outputs go to results/processed/phase3_task002f/<run_id>/.
"""
import json
import os

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import causal as C
from ..dsp.live import LiveSync
from .live_compare import match_steps
from .live_monitor import load_rows

OUT = "phase3_task002f"
KEYS_NUM = ("D_hat", "cfo_hat", "D_meas", "Phi_meas", "pred_abs", "innov")
F_RF = 100_000_000.0


def _wrap(x):
    return float(np.angle(np.exp(1j * x)))


def _stats(v):
    v = np.asarray(v, float)
    if not len(v):
        return None
    a = np.abs(v)
    return {"n": int(len(v)), "median_abs": float(np.median(a)), "p95_abs": float(np.percentile(a, 95)),
            "p99_abs": float(np.percentile(a, 99)), "max_abs": float(a.max()), "mean": float(v.mean())}


def integrity(d):
    man = json.load(open(os.path.join(d, "manifest.json")))
    cap = json.load(open(os.path.join(d, "capture.json")))
    out = {"manifest_files": len(man["files"]), "files": {}, "recording_status": cap.get("recording_status"),
           "early_stop": cap.get("early_stop"), "early_stop_reason": cap.get("early_stop_reason")}
    for fn, rec in man["files"].items():
        p = os.path.join(d, fn)
        sha = DF.sha256_file(p)
        out["files"][fn] = {"sha256_ok": sha == rec["sha256"], "bytes_ok": os.path.getsize(p) == rec["bytes"]}
    out["all_hashes_ok"] = all(v["sha256_ok"] and v["bytes_ok"] for v in out["files"].values())
    out["read_only"] = all(not os.access(os.path.join(d, fn), os.W_OK) for fn in man["files"])
    for s in cap["streams"]:
        lb = s["label"]
        rows = DF.read_buffer_csv(os.path.join(d, f"buffers_{lb}.csv"))
        size = os.path.getsize(os.path.join(d, f"iq_{lb}.u8"))
        rec = s.get("recording", {})
        out[lb] = {"file_bytes": size, "samples": size // 2, "complete_pairs": size % 2 == 0,
                   "table_bytes": rows[-1]["byte_end"], "table_contiguous": all(
                       r["byte_start"] == (rows[k - 1]["byte_end"] if k else 0) for k, r in enumerate(rows)),
                   "meta_bytes": s["bytes"], "callbacks": len(rows),
                   "recording": {k: rec.get(k) for k in ("mode", "status", "bytes_written", "max_backlog_bytes",
                                                         "ring_bytes", "max_write_ms", "rejected_bytes", "overflow",
                                                         "write_error", "counters_agree")},
                   "streamed_sha_ok": rec.get("sha256_streamed") == man["files"][f"iq_{lb}.u8"]["sha256"],
                   "callback_max_ms": s.get("callback_max_ms"), "callbacks_over_1ms": s.get("callbacks_over_1ms"),
                   "timing": {k: s["timing"].get(k) for k in ("throughput_ratio", "envelope_deficit_ms",
                                                              "envelope_deficit_samples_est", "gaps_over_queue",
                                                              "buffers_after_cancel", "gap_ms")},
                   "suspected_interruptions_before_cancel": [x for x in s["timing"].get("suspected_interruptions", [])
                                                             if x["host_time_s"] <= s["cancel_call_s"]]}
        out[lb]["consistent"] = (size == rows[-1]["byte_end"] == s["bytes"] and out[lb]["table_contiguous"]
                                 and size % 2 == 0)
    return out


def exact_replay(d, live_cfg, stop_bytes):
    """C1 with bounded memory: compact rows via row_sink."""
    _, st = DF.load_capture(d)
    rows = []

    def sink(r):
        rows.append({k: r[k] for k in ("k", "p", "t_s", "valid", "status", "state") + KEYS_NUM})
    ls = LiveSync(live_cfg["rate"], live_cfg["offset_hz"], block_s=live_cfg["block_s"], hist_s=live_cfg["hist_s"],
                  max_backlog_s=live_cfg.get("max_backlog_s", 1.0), buffer_s=live_cfg.get("buffer_s", 4.0),
                  row_sink=sink)
    raw = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    lim = {lb: stop_bytes[lb] // 2 for lb in ("ref", "surv")}
    step_ = int(0.02 * live_cfg["rate"])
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


def window_offline(d, live_cfg, c0, c1, grid_p0, settle_s=2.5):
    """C2 on channel samples [c0, c1): independent established-offline replay with its first block on the live grid."""
    _, st = DF.load_capture(d)
    rate, off = live_cfg["rate"], live_cfg["offset_hz"]
    xs, des = A.extract_stream(st["surv"]["iq"], 2 * c0, 2 * c1, rate, off)
    xr, _ = A.extract_stream(st["ref"]["iq"], 2 * c0, 2 * c1, rate, off)
    fs = des.ch_rate
    warm = len(des.ch_taps) // A.CH_DECIM + 64
    ds, dr = A.discriminator(xs, fs), A.discriminator(xr, fs)
    disc = (ds, dr, A.highpass(ds, fs), A.highpass(dr, fs))
    block_s = live_cfg["block_s"]
    probe = C.CausalSync(fs, block_s, 0, 0)
    N, M, Na = probe.N, probe.M, probe.Na
    lo_rel = warm + M + int(C.CausalSync.ACQ_PREROLL_S * fs) + 64
    pa = lo_rel + ((grid_p0 - c0 - Na - lo_rel) % N)               # pa + Na lands on the live grid
    cs = C.CausalSync(fs, block_s, pa, pa - M, hist_s=live_cfg["hist_s"], raw_per_ch=A.CH_DECIM,
                      mix_cycles_per_ch=off / fs, diagnostics=False, keep_rows=True)
    end = len(xs) - 1
    while cs.step(xs, xr, end, len(xr), lambda lo, hi: disc):
        pass
    lock_t = next((e["t"] for e in cs.events if e["type"] == "lock"), None)
    t0 = c0 / fs
    rows = []
    for r in cs.rows:
        if lock_t is None or r["t_s"] < lock_t + settle_s:
            continue
        rows.append(dict({k: r[k] for k in ("valid", "status", "state") + KEYS_NUM}, p=r["p"] + c0, t_s=r["t_s"] + t0))
    ev = []
    for e in cs.events:
        e = dict(e)
        for key in ("t", "t_first", "t_detect"):
            if key in e:
                e[key] += t0
        ev.append(e)
    return rows, ev, {"c0": c0, "c1": c1, "lock_t": None if lock_t is None else lock_t + t0, "blocks": len(cs.rows),
                      "acq": cs.acq}


def clock_series(rows, events, fs, win_s=30.0):
    from .sync_repeat import step_corrected
    rr = [dict(r, k=float(r["k"])) for r in rows]
    t, dd, cc = step_corrected(rr, events)
    out = {"n": int(len(t))}
    if len(t) < 50:
        return out, t, dd, cc
    p1 = np.polyfit(t, dd, 1)
    p2 = np.polyfit(t, dd, 2)
    out.update(ppm_linear=float(p1[0] / fs * 1e6), ppm_start=float((p2[1] + 2 * p2[0] * t.min()) / fs * 1e6),
               ppm_end=float((p2[1] + 2 * p2[0] * t.max()) / fs * 1e6),
               resid_rms_linear=float(np.std(dd - np.polyval(p1, t))), resid_rms_quad=float(np.std(dd - np.polyval(p2, t))),
               cfo_first_30s=float(np.median(cc[t < t.min() + 30])), cfo_last_30s=float(np.median(cc[t > t.max() - 30])))
    wins = []
    for a in np.arange(t.min(), t.max(), win_s):
        m = (t >= a) & (t < a + win_s)
        if m.sum() < 50:
            continue
        b = np.polyfit(t[m], dd[m], 1)
        ppm_t = b[0] / fs * 1e6
        cfo = float(np.median(cc[m]))
        wins.append({"t0": float(a), "n": int(m.sum()), "ppm_timing": float(ppm_t), "cfo_hz": cfo,
                     "ppm_cfo": cfo / F_RF * 1e6, "delay_resid_rms": float(np.std(dd[m] - np.polyval(b, t[m])))})
    out["windows"] = wins
    return out, t, dd, cc


def per_minute(rows, events, t_end):
    mins = []
    for a in range(0, int(np.ceil(t_end / 60.0))):
        R = [r for r in rows if a * 60 <= r["t_s"] < (a + 1) * 60]
        V = [r for r in R if r["valid"]]
        ph = np.array([r["pred_phase_err"] for r in V]) if V and "pred_phase_err" in V[0] else np.array([])
        mins.append({"minute": a, "blocks": len(R), "valid": len(V),
                     "invalid": len(R) - len(V), "states": {s: sum(r["state"] == s for r in R) for s in
                                                           ("tracking", "pending", "step_declared",
                                                            "measurement_failed", "reacquired")},
                     "pred_abs_median": float(np.median([r["pred_abs"] for r in V])) if V else None,
                     "pred_abs_p10": float(np.percentile([r["pred_abs"] for r in V], 10)) if V else None,
                     "phase_err_rms": float(np.sqrt(np.mean(ph ** 2))) if len(ph) else None,
                     "steps": sum(1 for e in events if e["type"] == "step" and a * 60 <= e["t_first"] < (a + 1) * 60),
                     "unlocks": sum(1 for e in events if e["type"] == "unlock" and a * 60 <= e["t"] < (a + 1) * 60)})
    return mins


def analyze(run_id, win_s=62.0, hop_s=58.0, raw_root=None, out_root=None):
    from ..provenance.runs import PROCESSED, RAW, code_fingerprint
    d = os.path.join(raw_root or RAW, run_id)
    out = os.path.join(out_root or PROCESSED, OUT, run_id)
    os.makedirs(out, exist_ok=True)
    res = {"run_id": run_id, "code_fingerprint": code_fingerprint()}
    res["integrity"] = integrity(d)
    if not res["integrity"]["all_hashes_ok"]:
        raise SystemExit("hash mismatch: analysis stopped")
    cap = json.load(open(os.path.join(d, "capture.json")))
    live = json.load(open(os.path.join(d, "live_sync.json")))
    cfg = live["config"]
    fs = cfg["rate"] / A.CH_DECIM
    L_rows = load_rows(os.path.join(d, live.get("rows_file", "live_sync_rows.jsonl")))
    L_ev = live["events"]
    stop = cap["live_monitor"]["pre_cancel_stop_bytes"]

    # --- C1 ---------------------------------------------------------------------------------------------------
    c1_rows, c1_ev, c1_sum = exact_replay(d, cfg, stop)
    by_k = {r["k"]: r for r in c1_rows}
    diffs = {k: 0.0 for k in KEYS_NUM}
    mism = []
    for r in L_rows:
        o = by_k.get(r["k"])
        if o is None or r["status"] != o["status"] or r["state"] != o["state"]:
            mism.append(r["k"])
            continue
        for k in KEYS_NUM:
            diffs[k] = max(diffs[k], abs(r[k] - o[k]))
    ev_key = lambda E: [(e["type"], round(e.get("t", e.get("t_first", 0)), 6)) for e in E]   # noqa: E731
    res["C1_exact_replay"] = {"live_blocks": len(L_rows), "replay_blocks": len(c1_rows), "max_abs_diff": diffs,
                              "status_or_state_mismatches": len(mism), "events_identical": ev_key(L_ev) == ev_key(c1_ev),
                              "live_skipped": live["summary"]["skipped_blocks"],
                              "replay_skipped": c1_sum["skipped_blocks"]}
    del c1_rows

    # --- C2 windows ---------------------------------------------------------------------------------------------
    n_ch = min(stop["ref"], stop["surv"]) // 2 // A.CH_DECIM
    grid_p0 = L_rows[0]["p"]
    N = int(cfg["block_s"] * fs)
    if any((r["p"] - grid_p0) % N for r in L_rows):
        res["grid_note"] = "live block grid not uniform (skips/re-acquisitions); windows aligned to the first block"
    o_rows, o_ev, wins = {}, [], []
    c0 = 0
    while c0 < n_ch - int(5 * fs):
        c1 = min(n_ch, c0 + int(win_s * fs))
        rows, ev, info = window_offline(d, cfg, c0, c1, grid_p0)
        wins.append({k: v for k, v in info.items() if k != "acq"} | {"acq_D": (info["acq"] or {}).get("D"),
                                                                       "rows_compared": len(rows)})
        for r in rows:
            o_rows.setdefault(r["p"], r)                         # earlier window wins in overlaps (more settled)
        lo_t = (info["lock_t"] or c0 / fs) + 2.5
        o_ev += [e for e in ev if e["type"] == "step" and e["t_first"] >= lo_t
                 and not any(abs(e["t_first"] - f["t_first"]) < 0.2 for f in o_ev)]
        print(f"  C2 window {c0 / fs:7.1f}-{c1 / fs:7.1f} s: lock {info['lock_t']}, rows {len(rows)}, "
              f"steps {sum(e['type'] == 'step' for e in ev)}", flush=True)
        c0 += int(hop_s * fs)
    both = [(r, o_rows[r["p"]]) for r in L_rows if r["p"] in o_rows and r["valid"] and o_rows[r["p"]]["valid"]]
    covered = [r for r in L_rows if r["p"] in o_rows]
    dD = [a["D_meas"] - b["D_meas"] for a, b in both]
    dP = [_wrap(a["Phi_meas"] - b["Phi_meas"]) for a, b in both]
    dC = [a["cfo_hat"] - b["cfo_hat"] for a, b in both]
    covered_t = [(w["lock_t"] + 2.5, w["c1"] / fs) for w in wins if w["lock_t"] is not None]
    live_steps_cov = [e for e in L_ev if e["type"] == "step" and any(a <= e["t_first"] <= b for a, b in covered_t)]
    res["C2_windowed_offline"] = {
        "windows": wins, "live_blocks_covered": len(covered), "comparable_blocks": len(both),
        "delay_diff": _stats(dD), "phase_diff_rad": _stats(dP), "cfo_diff_hz": _stats(dC),
        "delay_target_met_fraction": float(np.mean(np.abs(dD) <= 0.01)) if dD else None,
        "phase_target_met_fraction": float(np.mean(np.abs(dP) <= 0.02)) if dP else None,
        "validity_agreement": float(np.mean([r["valid"] == o_rows[r["p"]]["valid"] for r in covered])) if covered else None,
        "steps_in_covered_spans": match_steps(live_steps_cov, o_ev, cfg["block_s"]),
        "steps_all": match_steps(L_ev, o_ev, cfg["block_s"])}
    worst = sorted(both, key=lambda ab: -abs(ab[0]["D_meas"] - ab[1]["D_meas"]))[:5]
    res["C2_windowed_offline"]["worst_delay_blocks"] = [
        {"t_s": a["t_s"], "dD": a["D_meas"] - b["D_meas"], "dPhi": _wrap(a["Phi_meas"] - b["Phi_meas"]),
         "pred_abs": a["pred_abs"]} for a, b in worst]

    # --- events, drift, per-minute -------------------------------------------------------------------------------
    t_end = L_rows[-1]["t_s"] if L_rows else 0.0
    res["events"] = {"steps": [e for e in L_ev if e["type"] == "step"],
                     "non_lock": [e for e in L_ev if e["type"] not in ("step", "lock", "unlock")],
                     "lock_unlock": [(e["type"], round(e["t"], 3), e.get("via")) for e in L_ev
                                     if e["type"] in ("lock", "unlock")],
                     "counts": live["summary"]["events"]}
    steps = res["events"]["steps"]
    res["sample_loss"] = {"steps": len(steps), "per_minute": len(steps) / (t_end / 60.0) if t_end else None,
                          "raw_samples_total": float(sum(abs(e["raw_samples"]) for e in steps)),
                          "by_stream": {s_: sum(1 for e in steps if e["lost_by"] == s_) for s_ in ("surveillance", "reference")},
                          "consistent_with_loss": sum(1 for e in steps if e["classification"] == "consistent_with_sample_loss"),
                          "quant_err_raw_max": max((e["quant_err_raw"] for e in steps), default=None),
                          "phase_err_abs_max": max((abs(e["phase_err_rad"]) for e in steps), default=None),
                          "multiples_of_94_raw": [round(e["raw_samples"] / 94.0, 3) for e in steps]}
    clk, t, dd, cc = clock_series(L_rows, L_ev, fs)
    res["clock"] = clk
    res["per_minute"] = per_minute(L_rows, L_ev, t_end)
    res["live_summary"] = live["summary"]
    res["monitor"] = {k: cap["live_monitor"].get(k) for k in ("ready_s", "finish_wait_s", "drain_s",
                                                              "unfinished_after_drain_limit", "child_process_totals")}
    res["monitor"]["producer"] = cap["live_monitor"]["process"].get("producer_dropped_bytes")
    res["monitor"]["producer_gaps"] = cap["live_monitor"]["process"].get("producer_gap_entries")
    res["monitor"]["producer_publish"] = cap["live_monitor"]["process"].get("producer_publish")
    cr = cap["live_monitor"]["child_resources"]
    if cr:
        res["monitor"]["child_cpu_pct"] = {"median": float(np.median([z["cpu_pct"] for z in cr])),
                                           "p99": float(np.percentile([z["cpu_pct"] for z in cr], 99)),
                                           "max": float(max(z["cpu_pct"] for z in cr))}
        rss = [z["rss_mb"] for z in cr]
        res["monitor"]["child_rss_mb"] = {"first": rss[0], "after_10s": rss[min(20, len(rss) - 1)], "max": max(rss),
                                          "last": rss[-1]}
    tel = [json.loads(x) for x in open(os.path.join(d, "telemetry.jsonl"))] if os.path.exists(
        os.path.join(d, "telemetry.jsonl")) else []
    res["telemetry"] = _telemetry_summary(tel, cfg["rate"])
    res["resources"] = _resources(d)
    _plots(out, L_rows, L_ev, t, dd, cc, clk, tel, cr, both, cfg["rate"], fs)
    with open(os.path.join(out, "analysis.json"), "w") as f:
        json.dump(res, f, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    return res


def _telemetry_summary(tel, rate):
    if not tel:
        return None
    out = {"rows": len(tel), "disk_free_first": tel[0]["disk_free"], "disk_free_last": tel[-1]["disk_free"],
           "disk_free_min": min(x["disk_free"] for x in tel), "parent_rss_mb": {
               "first": tel[0]["rss_mb"], "max": max(x["rss_mb"] for x in tel), "last": tel[-1]["rss_mb"]},
           "parent_cpu_pct_median": float(np.median([x["cpu_pct"] for x in tel[1:]])) if len(tel) > 1 else None}
    for lb in ("ref", "surv"):
        s = [x["streams"][lb] for x in tel]
        out[lb] = {"writer_backlog_s_max_sampled": max(z.get("backlog", 0) for z in s) / (2 * rate),
                   "writer_max_backlog_s": s[-1].get("max_backlog", 0) / (2 * rate),
                   "max_write_ms": s[-1].get("max_write_ms"), "cb_max_ms": s[-1]["cb_max_ms"],
                   "cb_over_1ms": s[-1]["cb_over_1ms"]}
    if "monitor" in tel[-1]:
        out["monitor_last"] = tel[-1]["monitor"]
    return out


def _resources(d):
    p = os.path.join(d, "resources.jsonl")
    if not os.path.exists(p):
        return None
    rows = [json.loads(x) for x in open(p)]
    if not rows:
        return None
    return {"samples": len(rows), "host_cpu_pct": {"median": float(np.median([r["sys_cpu_pct"] for r in rows])),
                                                   "p99": float(np.percentile([r["sys_cpu_pct"] for r in rows], 99)),
                                                   "max": float(max(r["sys_cpu_pct"] for r in rows))},
            "acq_proc_cpu_pct": {"median": float(np.median([r["proc_cpu_pct"] for r in rows])),
                                 "max": float(max(r["proc_cpu_pct"] for r in rows))},
            "acq_rss_mb": {"first": rows[0]["rss_mb"], "max": max(r["rss_mb"] for r in rows), "last": rows[-1]["rss_mb"]}}


def _plots(out, L_rows, L_ev, t, dd, cc, clk, tel, cr, both, rate, fs):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    steps = [e for e in L_ev if e["type"] == "step"]
    unl = [e["t"] for e in L_ev if e["type"] == "unlock"]
    # 1) synchronisation timeline
    fig, ax = plt.subplots(4, 1, figsize=(12, 11), sharex=True)
    tv = [r["t_s"] for r in L_rows if r["valid"]]
    ax[0].plot([r["t_s"] for r in L_rows], [r["D_meas"] for r in L_rows], ",", color="C0")
    ax[0].set(ylabel="measured delay D (ch samples)", title="Live delay (raw, steps included)")
    for e in steps:
        ax[0].axvline(e["t_first"], color="r", lw=0.6)
    if len(t):
        ax[1].plot(t, dd - np.polyval(np.polyfit(t, dd, 1), t), ",", color="C1")
    ax[1].set(ylabel="step-corrected delay\n minus linear fit", title="Delay residual after removing steps and a linear clock model")
    ax[2].plot(t, cc, ",", color="C2")
    ax[2].set(ylabel="causal CFO (Hz)", title="Carrier frequency offset (estimated independently of timing)")
    ax[3].plot([r["t_s"] for r in L_rows], [r["pred_abs"] for r in L_rows], ",", color="C0", label="causal |rho|")
    inv = [r["t_s"] for r in L_rows if not r["valid"]]
    ax[3].plot(inv, [0.5] * len(inv), "rx", ms=4, label=f"invalid blocks ({len(inv)})")
    ax[3].plot(unl, [0.45] * len(unl), "kv", ms=4, label=f"unlocks ({len(unl)})")
    for e in steps:
        ax[3].axvline(e["t_first"], color="r", lw=0.6)
    ax[3].set(ylabel="coherence", xlabel="t (s, surveillance stream index time)", ylim=(0.3, 1.02))
    ax[3].legend(fontsize=7, loc="lower left")
    fig.tight_layout()
    fig.savefig(os.path.join(out, "sync_timeline.png"), dpi=90)
    plt.close(fig)
    # 2) drift windows
    w = clk.get("windows", [])
    if w:
        fig, ax = plt.subplots(2, 1, figsize=(10, 6), sharex=True)
        tw = [x["t0"] + 15 for x in w]
        ax[0].plot(tw, [x["ppm_timing"] for x in w], "o-", label="timing (delay slope)")
        ax[0].plot(tw, [x["ppm_cfo"] for x in w], "s--", label="CFO / 100.0 MHz")
        ax[0].set(ylabel="relative offset (ppm)", title="Relative clock rate per 30 s window: timing vs carrier")
        ax[0].legend(fontsize=8)
        ax[1].plot(tw, [x["cfo_hz"] for x in w], "o-")
        ax[1].set(ylabel="CFO (Hz)", xlabel="t (s)")
        fig.tight_layout()
        fig.savefig(os.path.join(out, "drift_windows.png"), dpi=90)
        plt.close(fig)
    # 3) resources / backlog
    if tel:
        fig, ax = plt.subplots(2, 2, figsize=(12, 7))
        tt = [x["t"] for x in tel]
        for lb in ("ref", "surv"):
            ax[0, 0].plot(tt, [x["streams"][lb].get("backlog", 0) / (2 * rate) * 1e3 for x in tel], label=lb)
        ax[0, 0].set(title="writer backlog (sampled 1/s)", ylabel="ms of data", xlabel="t (s)")
        ax[0, 0].legend(fontsize=8)
        ax[0, 1].plot(tt, [x["rss_mb"] for x in tel], label="acquisition process")
        if cr:
            ax[0, 1].plot([z["t"] for z in cr], [z["rss_mb"] for z in cr], label="monitor process")
        ax[0, 1].set(title="process memory (RSS)", ylabel="MB", xlabel="t (s)")
        ax[0, 1].legend(fontsize=8)
        if cr:
            ax[1, 0].plot([z["t"] for z in cr], [z["cpu_pct"] for z in cr], lw=0.7, label="monitor")
        ax[1, 0].plot(tt, [x["cpu_pct"] for x in tel], lw=0.7, label="acquisition")
        ax[1, 0].set(title="CPU (% of one core)", xlabel="t (s)")
        ax[1, 0].legend(fontsize=8)
        ax[1, 1].plot(tt, [x["disk_free"] / 2**30 for x in tel])
        ax[1, 1].set(title="free disk (GiB)", xlabel="t (s)")
        fig.tight_layout()
        fig.savefig(os.path.join(out, "resources_backlog.png"), dpi=90)
        plt.close(fig)
    # 4) live vs windowed offline
    if both:
        fig, ax = plt.subplots(1, 2, figsize=(12, 4))
        tb = [a["t_s"] for a, b in both]
        ax[0].plot(tb, [a["D_meas"] - b["D_meas"] for a, b in both], ",")
        ax[0].axhline(0.01, color="r", lw=0.6)
        ax[0].axhline(-0.01, color="r", lw=0.6)
        ax[0].set(title="delay: live - independent offline (windows)", ylabel="ch samples", xlabel="t (s)")
        ax[1].plot(tb, [_wrap(a["Phi_meas"] - b["Phi_meas"]) for a, b in both], ",")
        ax[1].axhline(0.02, color="r", lw=0.6)
        ax[1].axhline(-0.02, color="r", lw=0.6)
        ax[1].set(title="phase: live - independent offline", ylabel="rad", xlabel="t (s)")
        fig.tight_layout()
        fig.savefig(os.path.join(out, "live_vs_offline.png"), dpi=90)
        plt.close(fig)


if __name__ == "__main__":
    import sys
    r = analyze(sys.argv[1])
    print(json.dumps({k: r[k] for k in ("integrity", "C1_exact_replay", "sample_loss", "clock", "telemetry")},
                     indent=1, default=str)[:12000])
    c2 = r["C2_windowed_offline"]
    print(json.dumps({k: c2[k] for k in c2 if k not in ("windows",)}, indent=1, default=str)[:6000])
