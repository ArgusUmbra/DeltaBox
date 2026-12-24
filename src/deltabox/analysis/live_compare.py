"""Phase 3 Task 002D: compare the live monitor's output with offline analyses of the SAME immutable recording.

  C1 exact replay      same CausalSync code + same causal channelizer (fixed DC), offline over the recorded IQ up to
                       the monitor's own pre-cancel stop limits.  Without monitor overruns it must reproduce the live
                       blocks exactly: proves the monitor saw exactly the recorded samples and ran deterministically.
  C2 established       the Task 002C offline causal replay (whole-stream mean DC removal, 002C pre-cancel boundary).
     offline replay    Compared block by block on blocks valid in BOTH (clean, comparable): delay, phase, CFO,
                       coherence; step events matched within the benchmark tolerance (4 blocks, same sign, size
                       +-0.25 channel samples).
  C3 non-causal        the Task 002B offline analysis (dual_align, single smooth model): delay only, inside its main
     offline           step-free segment, against step-free live blocks (drift-corrected to the same time).
Raw IQ is only read; results go to results/processed/phase3_task002d/<run_id>/.
"""
import json
import os

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import causal as C
from ..dsp.live import DC
from . import dual_align, sync_repeat as SR

OUT = "phase3_task002d"
KEYS_NUM = ("D_hat", "cfo_hat", "D_meas", "Phi_meas", "pred_abs", "innov")


def _wrap(x):
    return float(np.angle(np.exp(1j * x)))


def match_steps(a, b, block_s, tol_blocks=4, size_tol=0.25):
    a = [e for e in a if e["type"] == "step"]
    b = [e for e in b if e["type"] == "step"]
    used, pairs = set(), []
    for e in a:
        c = [(abs(e["t_first"] - f["t_first"]), j) for j, f in enumerate(b) if j not in used
             and np.sign(e["size"]) == np.sign(f["size"]) and abs(e["size"] - f["size"]) <= size_tol
             and abs(e["t_first"] - f["t_first"]) <= tol_blocks * block_s]
        if c:
            j = min(c)[1]
            used.add(j)
            pairs.append({"t_live": e["t_first"], "t_offline": b[j]["t_first"], "size_live": e["size"],
                          "size_offline": b[j]["size"], "dt_s": e["t_first"] - b[j]["t_first"],
                          "dsize": e["size"] - b[j]["size"]})
    return {"live": len(a), "offline": len(b), "matched": len(pairs), "pairs": pairs,
            "live_only": [round(e["t_first"], 3) for i, e in enumerate(a) if all(p["t_live"] != e["t_first"] for p in pairs)],
            "offline_only": [round(f["t_first"], 3) for j, f in enumerate(b) if j not in used]}


def compare(run_id, raw_root=None, out_root=None):
    from ..provenance.runs import PROCESSED, RAW, code_fingerprint
    d = os.path.join(raw_root or RAW, run_id)
    out = os.path.join(out_root or PROCESSED, OUT, run_id)
    os.makedirs(out, exist_ok=True)
    man = json.load(open(os.path.join(d, "manifest.json")))
    files = ["live_sync.json", "iq_ref.u8", "iq_surv.u8"]
    if "live_sync_rows.jsonl" in man["files"]:
        files.append("live_sync_rows.jsonl")
    for fn in files:
        if DF.sha256_file(os.path.join(d, fn)) != man["files"][fn]["sha256"]:
            raise SystemExit(f"{fn}: sha256 mismatch with manifest")
    live = json.load(open(os.path.join(d, "live_sync.json")))
    cap = json.load(open(os.path.join(d, "capture.json")))
    cfg = live["config"]
    res = {"run_id": run_id, "code_fingerprint": code_fingerprint(), "live_config": cfg, "live_summary": live["summary"],
           "live_code_fingerprint": cfg.get("code_fingerprint")}
    if "rows" in live:                                     # Task 002D format (rows embedded)
        L_rows = live["rows"]
    else:                                                  # Task 002E format (rows streamed to a JSONL file)
        from .live_monitor import load_rows
        L_rows = load_rows(os.path.join(d, live.get("rows_file", "live_sync_rows.jsonl")))
    L_ev = live["events"]
    block_s = cfg["block_s"]

    # --- C1: exact replay of the live algorithm on the recorded samples -------------------------------------
    stop = cap["live_monitor"]["pre_cancel_stop_bytes"]
    meta, st = DF.load_capture(d)
    rate, off = cfg["rate"], cfg["offset_hz"]
    # the live pipeline itself (LiveSync: incremental channelizer, bounded buffers, windowed acquisition inputs,
    # CausalSync), fed the recorded bytes in 20 ms publications up to the monitor's own stop limits
    from ..dsp.live import LiveSync
    ls = LiveSync(rate, off, block_s=block_s, hist_s=cfg["hist_s"], max_backlog_s=cfg.get("max_backlog_s", 1.0),
                  buffer_s=cfg.get("buffer_s", 4.0), keep_rows=True)
    raw = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    lim = {lb: stop[lb] // 2 for lb in ("ref", "surv")}
    step_ = int(0.02 * rate)
    k = 0
    while True:
        k += 1
        avail = {lb: min(lim[lb], k * step_) for lb in lim}
        ls.poll(raw, avail)
        while ls.can_advance() and ls.poll(raw, avail):
            pass
        if all(avail[lb] >= lim[lb] for lb in lim):
            break
    cs = ls.cs
    fs = ls.fs
    by_k = {r["k"]: r for r in cs.rows}
    diffs = {k: [] for k in KEYS_NUM}
    mism = []
    for r in L_rows:
        o = by_k.get(r["k"])
        if o is None:
            mism.append(r["k"])
            continue
        for k in KEYS_NUM:
            diffs[k].append(abs(r[k] - o[k]))
        if r["status"] != o["status"] or r["state"] != o["state"]:
            mism.append(r["k"])
    skipped = live["summary"]["skipped_blocks"]
    res["C1_exact_replay"] = {
        "live_blocks": len(L_rows), "replay_blocks": len(cs.rows), "skipped_live_blocks": skipped,
        "max_abs_diff": {k: (float(max(v)) if v else None) for k, v in diffs.items()},
        "status_or_state_mismatches": len(mism), "first_mismatch_k": mism[0] if mism else None,
        "events_identical": [(e["type"], round(e.get("t", e.get("t_first", 0)), 6)) for e in L_ev]
                            == [(e["type"], round(e.get("t", e.get("t_first", 0)), 6)) for e in cs.events],
        "replay_skipped_blocks": ls.counts["skipped_blocks"],
        "note": "exact equality is expected only without monitor overruns (skipped blocks change tracker state)"}
    del ls, cs

    # --- C2: established 002C offline causal replay ---------------------------------------------------------
    Lo = SR.load(run_id, raw_root)
    ds, dr, dsh, drh = SR._discs(Lo)
    o_rows, o_ev, o_acq = C.replay(Lo["surv"], Lo["ref"], ds, dr, dsh, drh, Lo["fs"], block_s,
                                   (Lo["warm"], Lo["surv_pre_end"]), (Lo["warm"], Lo["ref_pre_end"]),
                                   hist_s=cfg["hist_s"], raw_per_ch=A.CH_DECIM, mix_cycles_per_ch=off / Lo["fs"],
                                   retry_acquisition=True)        # same acquisition-retry policy as the live engine
    ob = {r["k"]: r for r in o_rows}
    both = [(r, ob[r["k"]]) for r in L_rows if r["k"] in ob and r["valid"] and ob[r["k"]]["valid"]]
    dD = np.array([a["D_meas"] - b["D_meas"] for a, b in both])
    dP = np.array([_wrap(a["Phi_meas"] - b["Phi_meas"]) for a, b in both])
    dC = np.array([a["cfo_hat"] - b["cfo_hat"] for a, b in both])
    dR = np.array([a["pred_abs"] - b["pred_abs"] for a, b in both])
    # absolute phase offsets are re-anchored after each discontinuity (epoch) in both; compare within epochs
    def stats(v):
        return {"n": int(len(v)), "median_abs": float(np.median(np.abs(v))), "p95_abs": float(np.percentile(np.abs(v), 95)),
                "max_abs": float(np.max(np.abs(v))), "mean": float(np.mean(v))} if len(v) else None
    valid_live = {r["k"]: r["valid"] for r in L_rows}
    valid_off = {r["k"]: r["valid"] for r in o_rows}
    common = sorted(set(valid_live) & set(valid_off))
    res["C2_vs_established_offline"] = {
        "comparable_blocks": len(both), "live_blocks": len(L_rows), "offline_blocks": len(o_rows),
        "delay_diff": stats(dD), "phase_diff_rad": stats(dP), "cfo_diff_hz": stats(dC), "pred_coherence_diff": stats(dR),
        "delay_target_met_fraction": float(np.mean(np.abs(dD) <= 0.01)) if len(dD) else None,
        "phase_target_met_fraction": float(np.mean(np.abs(dP) <= 0.02)) if len(dP) else None,
        "validity_agreement": float(np.mean([valid_live[k] == valid_off[k] for k in common])) if common else None,
        "valid_fraction": {"live": float(np.mean(list(valid_live.values()))) if valid_live else None,
                           "offline": float(np.mean(list(valid_off.values()))) if valid_off else None},
        "steps": match_steps(L_ev, o_ev, block_s),
        "acquisition": {"live": live["acquisition"], "offline": o_acq}}
    # clock: step-corrected delay -> ppm; CFO
    clock = {}
    for name, rows, ev in (("live", L_rows, L_ev), ("offline", o_rows, o_ev)):
        rr = [dict(r, k=float(r["k"])) for r in rows]
        t, dd, cc = SR.step_corrected(rr, ev)
        if len(t) > 20:
            q = np.polyfit(t, dd, 2)
            clock[name] = {"ppm_linear": float(np.polyfit(t, dd, 1)[0] / fs * 1e6),
                           "ppm_start": float((q[1] + 2 * q[0] * t.min()) / fs * 1e6),
                           "ppm_end": float((q[1] + 2 * q[0] * t.max()) / fs * 1e6),
                           "cfo_mean_hz": float(np.mean(cc)), "cfo_first_s": float(np.median(cc[t < t.min() + 1])),
                           "cfo_last_s": float(np.median(cc[t > t.max() - 1])),
                           "delay_noise_diff_sigma": float(np.std(np.diff(dd)) / np.sqrt(2))}
    res["clock"] = clock
    tr = lambda rows, key: [r[key] for r in rows if r["valid"]]                    # noqa: E731
    res["causal_quality"] = {
        name: {"pred_abs_median": float(np.median(tr(rows, "pred_abs"))) if tr(rows, "pred_abs") else None,
               "phase_err_rms_valid": float(np.sqrt(np.mean(np.square(tr(rows, "pred_phase_err"))))) if tr(rows, "pred_abs") else None}
        for name, rows in (("live", L_rows), ("offline", o_rows))}

    # --- C3: non-causal 002B offline (delay only, main step-free segment) -----------------------------------
    sm = dual_align.analyze(run_id, raw_root=raw_root, out_root=out_root, out_name=f"{OUT}/{run_id}/offline_002b",
                            plots=False)
    seg = sm["observations"]["fine_50ms"]["segments"]
    c3 = None
    if seg:
        g = max(seg, key=lambda z: z["n"])
        import csv
        rows3 = [x for x in csv.DictReader(open(os.path.join(out, "offline_002b", "fine_50ms.csv")))
                 if x["status"] == "confident" and g["t0"] <= float(x["t_s"]) <= g["t1"]]
        steps_t = [e["t_first"] for e in L_ev if e["type"] == "step"]
        lt = np.array([r["t_s"] for r in L_rows if r["valid"]])
        ld = np.array([r["D_meas"] for r in L_rows if r["valid"]])
        diffs3 = []
        for x3 in rows3:
            t3 = float(x3["t_s"])
            i = int(np.argmin(np.abs(lt - t3))) if len(lt) else None
            if i is None or abs(lt[i] - t3) > block_s or any(min(lt[i], t3) <= ts <= max(lt[i], t3) for ts in steps_t):
                continue
            diffs3.append(float(x3["delay"]) - (ld[i] + g["b"] * (t3 - lt[i])))
        diffs3 = np.array(diffs3)
        c3 = {"segment": {k: g[k] for k in ("t0", "t1", "n", "ppm")}, "compared": int(len(diffs3)),
              "delay_diff": stats(diffs3) if len(diffs3) else None,
              "note": "002B uses one constant CFO per segment (biased ~0.04 samples, Task 002C) and a different window grid"}
    res["C3_vs_noncausal_002B"] = c3

    # --- capture health / processing -----------------------------------------------------------------------
    lm = cap["live_monitor"]
    ls_ = live["summary"]
    feed99 = ls_["feed_ms"]["p99"] if isinstance(ls_.get("feed_ms"), dict) else ls_.get("feed_ms_p99")
    bl99 = ls_["backlog_s"]["p99"] if isinstance(ls_.get("backlog_s"), dict) else ls_.get("backlog_s_p99")
    res["processing"] = {"proc_ms_median": ls_["proc_ms_median"], "proc_ms_p99": ls_["proc_ms_p99"],
                         "feed_ms_p99": feed99, "max_backlog_s": ls_["max_backlog_s"],
                         "backlog_s_p99": bl99, "skipped_blocks": skipped,
                         "monitor_data_gaps": ls_.get("monitor_data_gaps"),
                         "producer": lm["process"].get("producer_dropped_bytes"),
                         "drain_s": lm["drain_s"], "ready_s": lm["ready_s"], "child_totals": lm["child_process_totals"],
                         "child_cpu_pct_median": float(np.median([z["cpu_pct"] for z in lm["child_resources"]])) if lm["child_resources"] else None,
                         "child_rss_mb_max": float(max(z["rss_mb"] for z in lm["child_resources"])) if lm["child_resources"] else None}
    res["live_events"] = [e for e in L_ev if e["type"] != "step"]
    res["offline_steps"] = [e for e in o_ev if e["type"] == "step"]
    _plot(out, L_rows, o_rows, both, live, None)
    with open(os.path.join(out, "live_vs_offline.json"), "w") as f:
        json.dump(res, f, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    return res


def _plot(out, L_rows, o_rows, both, live, cs):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(2, 2, figsize=(12, 7))
    t = [a["t_s"] for a, b in both]
    ax[0, 0].plot(t, [a["D_meas"] - b["D_meas"] for a, b in both], ".", ms=2)
    ax[0, 0].axhline(0.01, color="r", lw=0.6)
    ax[0, 0].axhline(-0.01, color="r", lw=0.6)
    ax[0, 0].set(title="delay: live - established offline (valid in both)", xlabel="t (s)", ylabel="channel samples")
    ax[0, 1].plot(t, [_wrap(a["Phi_meas"] - b["Phi_meas"]) for a, b in both], ".", ms=2)
    ax[0, 1].axhline(0.02, color="r", lw=0.6)
    ax[0, 1].axhline(-0.02, color="r", lw=0.6)
    ax[0, 1].set(title="phase: live - established offline", xlabel="t (s)", ylabel="rad")
    tl = live["timeline"]
    t0 = tl[0][0] if tl else 0
    bl = [((x[0] - t0), (min(x[1], x[2]) // 2 - x[4]) / 512_000) for x in tl if x[4] > 0]
    if bl:
        ax[1, 0].plot(*zip(*bl), "-", lw=0.8)
    ax[1, 0].set(title="monitor backlog (newest available - next block)", xlabel="monitor wall time (s)", ylabel="s")
    ax[1, 1].plot([r["t_s"] for r in L_rows], [r["pred_abs"] for r in L_rows], ".", ms=2, label="live causal |rho|")
    ax[1, 1].plot([r["t_s"] for r in L_rows if not r["valid"]], [0.5] * sum(not r["valid"] for r in L_rows), "rx", ms=4,
                  label="live invalid blocks")
    ax[1, 1].set(title="live coherence and invalidity mask", xlabel="t (s)", ylim=(0, 1.05))
    ax[1, 1].legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "live_vs_offline.png"), dpi=90)
    plt.close(fig)
