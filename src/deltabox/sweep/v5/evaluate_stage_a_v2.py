"""Evaluator for a v5 Stage A protocol run by hw_run_v2 (Phases 009G/009H).  Read-only on the session directories.

    python -m deltabox.sweep.v5.evaluate_stage_a_v2 PROTOCOL.json OUT_JSON SESSION_DIR [SESSION_DIR ...]

The frozen 009A evaluator (results/.../part8_protocol/evaluate_v5_stage_a.py) is unchanged and remains the
evaluator of the frozen 3de62595 protocol and of 009F A1.  This version keeps its criteria, groups and verdict
rules, with these differences:
  G_gain_policy        replaces G_gains_predeclared: gain_policy.evaluate() on acquisition_start.json - the SAME
                       decide() the start gate ran (applied readback == predeclared, safety scan within limits)
  I_provenance         reconcile_stream_v2 classified the session (HARDWARE for a hardware run, SYNTHETIC for a
                       dry run); a PROVENANCE_ERROR fails the run
  I_reconcile_integrity  reconcile_stream_v2 verdict INTEGRITY_OK (hardware: the seven real-recording checks)
  U_* (USB, explicit)  callback gap max; read_async rc 0 and no unexpected stream end on both receivers;
                       0 refused / lost transfers; stream-stall watchdog maximum below the stall limit
  S_* (shutdown)       outcome acquisition 0 and recorder 0; journalled ACQUISITION_STOPPED, RECORDER_DONE,
                       SESSION_END; monitor restarts and MONITOR_DIED events equal the run's expectation
  T_cycle_lateness_p99 (009H) every cycle's p99 within the SAME lateness_p99_ms_max as the aggregate, so a bad
                       cycle cannot hide inside the aggregate; per-cycle p99 / max / counts, USB callback gaps,
                       retune and loss outcomes and the cycle pattern (NONE / ISOLATED / INTERMITTENT /
                       PROGRESSIVE_OR_PERSISTENT, rank correlation of p99 with cycle index) are reported
  I_* also requires     no slot measurement-eligible without frequency verification (reported separately)
  W0 (009I)            a run may predeclare conditioning_cycles [0]: cycle 0 is then excluded ONLY from the scored
                       p99 criteria (aggregate T_lateness_p99 and T_cycle_lateness_p99 cover the scored cycles); its
                       p99 is reported and FLAGGED above the limit; W_* (its max lateness, callback gaps, retunes,
                       slots / frequency verification) and every run-wide G/U/L/R/I/M/S/X criterion still apply.
                       Any W_* failure is a severe W0 failure (W0_severe_failure): NO-GO, and the sequence stops
                       T_cycle_lateness_max: every cycle (W0 included) max <= lateness_max_ms_max
  D_* diagnostics      lateness breakdown (window-first, retune-overlap, callback-near-wake, counts > 1.5 ms);
                       values only, never criteria
Verdict: any failed G_ -> INCONCLUSIVE_SETUP; any other failure -> NO-GO; else PASS.  Dry runs are prefixed DRY_RUN_
and can never be PASS."""
import json
import os
import sys

import numpy as np

from ..tuning import SETTLE_S
from . import gain_policy as GP
from . import shm as SH

EVALUATOR_VERSION = "evaluate_stage_a_v2/3"


def jl(p):
    out = []
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _load(p):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None


def lateness_diagnostics(slots, wins, tls):
    lat = np.array([s["lateness_ms"] for s in slots]) if slots else np.zeros(0)
    if not len(lat):
        return {}
    first = np.array([bool(s["window_first"]) for s in slots])
    ft = {s["window"]: s["t_sched"] for s in slots if s["window_first"]}
    iv = [(ft[w - 1], v["ready_at"] - SETTLE_S) for w, v in wins.items() if w >= 2 and (w - 1) in ft]
    ret = np.array([any(a <= s["t_sched"] <= b for a, b in iv) for s in slots])
    cb = np.sort(np.concatenate(tls)) if tls else np.zeros(0)
    near = np.array([bool(np.any((cb >= s["t_sched"] - 1e-3) & (cb <= s["t_sched"] + s["lateness_ms"] / 1e3))) for s in slots])

    def d(m):
        x = lat[m]
        return {"n": int(len(x)), "n_gt_1_5ms": int((x > 1.5).sum()), "p99": float(np.percentile(x, 99)) if len(x) else None}
    return {"n_gt_1_5ms": int((lat > 1.5).sum()), "window_first": d(first), "not_first": d(~first),
            "during_retune": d(ret), "no_retune": d(~ret), "callback_near_wake": d(near), "no_callback_near_wake": d(~near)}


def _rank(x):
    o = np.argsort(x, kind="stable")
    r = np.empty(len(x))
    r[o] = np.arange(len(x))
    return r


def per_cycle(slots, wins, tls, obs_path, n_cycles, limit_p99, conditioning=()):
    obs = jl(obs_path)
    out = []
    for c in range(n_cycles):
        sc = [s for s in slots if s["cycle"] == c]
        lat = np.array([s["lateness_ms"] for s in sc])
        row = {"cycle": c, "role": "W0_CONDITIONING" if c in conditioning else "SCORED", "slots": len(sc),
               "lateness_p99_ms": float(np.percentile(lat, 99)) if len(lat) else None,
               "lateness_max_ms": float(lat.max()) if len(lat) else None,
               "slots_gt_1_5ms": int((lat > 1.5).sum()) if len(lat) else 0}
        if sc:
            lo, hi = sc[0]["t_start"], sc[-1]["t_end"]
            row["callback_gap_max_ms"] = {}
            for r, t in enumerate(tls):
                m = (t >= lo) & (t <= hi)
                g = np.diff(t[m]) * 1e3 if m.sum() > 1 else np.zeros(0)
                row["callback_gap_max_ms"][str(r)] = float(g.max()) if len(g) else None
        wc = [w for w in wins.values() if w["cycle"] == c]
        row["windows"] = len(wc)
        row["failed_windows"] = sum(1 for w in wc if w["driver_status"] != SH.DRIVER_CODES["OK"])
        row["windows_needing_retry"] = sum(1 for w in wc if w["attempts"] > 1)
        oc = [o for o in obs if o["cycle"] == c]
        row["slots_with_sample_loss"] = sum(1 for o in oc if o.get("loss_full_ms"))
        row["frequency_verified_slots"] = sum(1 for o in oc if o.get("frequency_verified"))
        row["measurement_eligible_slots"] = sum(1 for o in oc if o.get("baseline_eligible"))
        row["exceeds_p99_limit"] = row["lateness_p99_ms"] is None or row["lateness_p99_ms"] > limit_p99
        out.append(row)
    scored = [r for r in out if r["role"] == "SCORED"]
    bad = [r["cycle"] for r in scored if r["exceeds_p99_limit"]]       # scored cycles only; W0 is flagged separately
    if not bad:
        pattern = "NONE"
    elif len(bad) == 1:
        pattern = "ISOLATED"
    elif bad == [r["cycle"] for r in scored if r["cycle"] >= bad[0]]:
        pattern = "PROGRESSIVE_OR_PERSISTENT"           # every cycle from the first exceedance to the end
    else:
        pattern = "INTERMITTENT"
    p = np.array([r["lateness_p99_ms"] or 0.0 for r in scored])
    rho = float(np.corrcoef(_rank(np.arange(len(p))), _rank(p))[0, 1]) if len(p) > 2 and p.std() > 0 else None
    return {"cycles": out, "scored_cycles": [r["cycle"] for r in scored],
            "pattern": {"scope": "scored cycles", "exceeding_cycles": bad, "class": pattern,
                        "p99_rank_correlation_with_cycle": rho}}


def run_eval(P, sdir):
    C = P["criteria"]
    note = json.load(open(os.path.join(sdir, "hw_run_v2.json"), encoding="utf-8"))
    run_id, dry = note["run"], note["dry_run_mock"]
    spec = next(r for r in P["runs"] if r["id"] == run_id)
    summ = json.load(open(os.path.join(sdir, "summary.json"), encoding="utf-8"))
    cfg = json.load(open(os.path.join(sdir, "config.json"), encoding="utf-8"))
    st = summ["status"]
    a0 = json.load(open(os.path.join(sdir, "acquisition_start.json"), encoding="utf-8"))
    a1 = _load(os.path.join(sdir, "acquisition_end.json")) or {}
    r2 = json.load(open(os.path.join(sdir, "reconcile_v2", "reconcile_v2.json"), encoding="utf-8"))
    rec = _load(os.path.join(sdir, "reconcile_v2", "reconcile_summary.json"))
    ver = json.load(open(os.path.join(sdir, "VERIFIED.json"), encoding="utf-8"))
    hw = P["hardware"]
    pol = hw["gain_policy"]
    res = {"evaluator": EVALUATOR_VERSION, "run": run_id, "dry_run_mock": dry, "session": os.path.basename(sdir),
           "checks": {}, "values": {}}
    ck, val = res["checks"], res["values"]
    na = "not applicable (mock)"
    # ---- G gates ---------------------------------------------------------------------------------------------
    ck["G_backend"] = (a0.get("backend") == "mock-rtlsdr") if dry else (a0.get("backend") == "rtlsdr")
    ck["G_roles_ports"] = na if dry else all(a0["roles"].get(r, {}).get("port_path") == p for r, p in hw["receivers"].items())
    ck["G_driver_sha256"] = na if dry else (a0.get("driver", {}).get("sha256") == hw["driver"]["sha256"])
    ck["G_ownership_unclaimed"] = na if dry else all(not any(v["claimed"]) for v in a0.get("ownership", {}).values())
    ck["G_reference_start_healthy"] = all(v.get("healthy") for v in a0.get("reference_start", {}).values()) and bool(a0.get("reference_start"))
    ck["G_reference_end_healthy"] = all(v.get("healthy") for v in a1.get("reference_end", {}).values()) and bool(a1.get("reference_end"))
    g = GP.evaluate(a0, pol["predeclared_tenth_db"], pol["policy"])
    ck["G_gain_policy"] = g["ok"]
    val["gain_policy"] = g
    val["gains_tenth_db"] = a0.get("gains_tenth_db")
    ck["G_sample_rate"] = na if dry else all(v.get("actual_rate") == P["settings"]["rate"] for v in a0.get("configure", {}).values())
    # ---- I provenance and reconciliation (v2) ------------------------------------------------------------------
    want = "SYNTHETIC" if dry else "HARDWARE"
    ck["I_provenance"] = r2.get("verdict") != "PROVENANCE_ERROR" and (r2.get("provenance") or {}).get("recording_type") == want
    val["provenance"] = r2.get("provenance") or {"error": r2.get("error")}
    ck["I_reconcile_integrity"] = r2.get("verdict") == "INTEGRITY_OK"
    ck["I_eligibility_requires_frequency_verification"] = r2.get("eligible_without_frequency_verification") == 0
    val["frequency_verification"] = r2.get("frequency_verification")
    val["measurement_eligibility"] = r2.get("measurement_eligibility")
    val["reconcile_v2"] = {k: r2.get(k) for k in ("verdict", "content_comparison", "hardware_integrity_checks",
                                                  "manifest_mismatch_files")}
    if rec is None:                                       # no v1-format outputs (provenance error): nothing more to score
        for k in ("T_slots_executed", "L_loss_steps_per_min", "I_accounting_complete", "M_live_observation"):
            ck[k] = False
        return _verdict(res, dry)
    # ---- T timing --------------------------------------------------------------------------------------------
    pdir = os.path.join(sdir, "primary")
    slots = [x for f in sorted(os.listdir(pdir)) if f.startswith("slots_s") and f.endswith(".jsonl") for x in jl(os.path.join(pdir, f))]
    wins = {w["window"]: w for f in sorted(os.listdir(pdir)) if f.startswith("windows_s") and f.endswith(".jsonl")
            for w in jl(os.path.join(pdir, f))}
    cond = list(spec.get("conditioning_cycles", []))
    if cond not in ([], [0]) or spec["cycles"] < len(cond) + 1:
        raise ValueError(f"run {run_id}: conditioning_cycles must be [] or [0] followed by scored cycles")
    lat_all = np.array([x["lateness_ms"] for x in slots]) if slots else np.zeros(0)
    lat = np.array([x["lateness_ms"] for x in slots if x["cycle"] not in cond]) if slots else np.zeros(0)
    val["slots"] = len(slots)
    val["conditioning_cycles"] = cond
    val["lateness_ms"] = {"scope": "scored cycles", "p50": float(np.percentile(lat, 50)) if len(lat) else None,
                          "p99": float(np.percentile(lat, 99)) if len(lat) else None,
                          "max": float(lat.max()) if len(lat) else None}
    val["lateness_ms_all_cycles"] = {"p99": float(np.percentile(lat_all, 99)) if len(lat_all) else None,
                                     "max": float(lat_all.max()) if len(lat_all) else None}
    ck["T_slots_executed"] = len(slots) == spec["cycles"] * 402
    ck["T_lateness_p99"] = len(lat) > 0 and val["lateness_ms"]["p99"] <= C["lateness_p99_ms_max"]
    ck["T_lateness_max"] = len(lat_all) > 0 and val["lateness_ms_all_cycles"]["max"] <= C["lateness_max_ms_max"]
    t_lo = slots[0]["t_start"] if slots else 0.0
    t_hi = slots[-1]["t_end"] if slots else 0.0
    gaps, steps_pm, tls = {}, {}, []
    for r in range(2):
        parts = [np.fromfile(os.path.join(pdir, f), SH.TL_DTYPE) for f in sorted(os.listdir(pdir))
                 if f.startswith(f"tl_r{r}_s") and f.endswith(".bin")]
        tl = np.concatenate(parts) if parts else np.zeros(0, SH.TL_DTYPE)
        tls.append(tl["t"].astype(float))
        m = (tl["t"] >= t_lo) & (tl["t"] <= t_hi)
        gp = np.diff(tl["t"][m]) * 1e3 if m.sum() > 1 else np.zeros(0)
        gaps[str(r)] = {"max_ms": float(gp.max()) if len(gp) else None, "over_10ms": int((gp > 10).sum()),
                        "over_30ms": int((gp > 30).sum())}
        steps_pm[str(r)] = rec["loss_steps"].get(str(r), 0) / max(1e-9, (t_hi - t_lo) / 60.0)
    val["callback_gaps"], val["loss_steps_per_min"] = gaps, steps_pm
    val["D_lateness"] = lateness_diagnostics(slots, wins, tls)
    pcy = per_cycle(slots, wins, tls, os.path.join(sdir, "reconcile_v2", "reconciled_obs.jsonl"), spec["cycles"],
                    C["lateness_p99_ms_max"], cond)
    val["per_cycle"], val["cycle_pattern"] = pcy["cycles"], pcy["pattern"]
    ck["T_cycle_lateness_p99"] = len(pcy["cycles"]) == spec["cycles"] and bool(pcy["scored_cycles"]) \
        and not pcy["pattern"]["exceeding_cycles"]
    ck["T_cycle_lateness_max"] = all(r["lateness_max_ms"] is not None and r["lateness_max_ms"] <= C["lateness_max_ms_max"]
                                     for r in pcy["cycles"])
    for c in cond:                                        # W0: every safety criterion applies; only p99 is not scored
        w = pcy["cycles"][c]
        val["W0"] = {"cycle": c, "lateness_p99_ms": w["lateness_p99_ms"], "lateness_max_ms": w["lateness_max_ms"],
                     "p99_above_limit_FLAG": bool(w["exceeds_p99_limit"]), "slots_gt_1_5ms": w["slots_gt_1_5ms"]}
        ck["W_conditioning_lateness_max"] = w["lateness_max_ms"] is not None and w["lateness_max_ms"] <= C["lateness_max_ms_max"]
        ck["W_conditioning_callback_gap"] = all(v is not None and v <= C["callback_gap_ms_max"]
                                                for v in (w.get("callback_gap_max_ms") or {"-": None}).values())
        ck["W_conditioning_retunes"] = w["failed_windows"] == 0 and w["windows"] == 57
        ck["W_conditioning_slots"] = w["slots"] == 402 and w["frequency_verified_slots"] == 402
    # ---- U USB -----------------------------------------------------------------------------------------------
    ck["U_callback_gap_max"] = all(v["max_ms"] is not None and v["max_ms"] <= C["callback_gap_ms_max"] for v in gaps.values())
    ck["U_stream_rc_zero"] = all(st.get(f"stream_rc_{r}") == 0 and st.get(f"stream_ended_unexpectedly_{r}") == 0 for r in range(2)) \
        and a1.get("read_async_rc", [0, 0]) == [0, 0]
    ck["U_no_lost_or_refused_transfers"] = all(st[f"refused_transfers_{r}"] == 0 and st.get(f"lost_transfers_{r}", 0) == 0
                                               for r in range(2))
    ck["U_stall_watchdog"] = st.get("stall_watchdog_s_max", 0.0) < P["settings"]["stream_stall_s"]
    # ---- L sample loss ---------------------------------------------------------------------------------------
    val["loss_steps_per_min_total"] = sum(steps_pm.values())
    ck["L_loss_steps_per_min"] = val["loss_steps_per_min_total"] <= C["loss_steps_per_min_total_max"]
    # ---- R retunes ---------------------------------------------------------------------------------------------
    drv = rec["frequency_attribution"]
    ck["R_failed_windows"] = st["failed_windows"] <= C["failed_windows_max"] and st["abort_code"] == 0
    ck["R_frequency_attribution"] = all(drv[k] == 0 for k in ("window_center_mismatch", "freq_mismatch", "offset_mismatch",
                                                             "pass_pos_mismatch", "rx_assignment_mismatch",
                                                             "readback_mismatch_ok_windows", "seq_gaps",
                                                             "timing_discontinuities"))
    val["failed_windows"] = st["failed_windows"]
    # ---- I integrity -----------------------------------------------------------------------------------------
    acc = rec["accounting"]
    ck["I_state"] = summ["state"] == "PRIMARY_SEALED" and summ["fail"] is None
    ck["I_readback_verified"] = bool(ver["verified"])
    ck["I_all_acquired_recorded"] = all(v["all_acquired_bytes_recorded"] and v["contiguous"] for v in rec["reassembly"].values()) \
        and not rec["not_recorded"]
    ck["I_accounting_complete"] = bool(acc["complete"]) and acc["executed_slots_without_slot_record"] == 0
    ck["I_no_inconsistent"] = acc["statuses"].get("INCONSISTENT", 0) == 0 and sum(rec["mismatches"].values()) == 0
    val["statuses"] = acc["statuses"]
    # ---- M monitoring and S shutdown -------------------------------------------------------------------------
    av = rec["availability"]
    val["availability"] = av
    exp_restarts = spec.get("expected_monitor_restarts", 0)
    ck["M_drain_ack"] = summ["outcome"]["monitor"] == "DRAIN_ACK"
    ck["M_restarts"] = summ["monitor_restarts"] == exp_restarts
    ck["M_live_observation"] = av["live_observation_fraction"] is not None and av["live_observation_fraction"] >= C["live_observation_min"]
    ck["M_verified_fraction"] = av["post_run_verified_fraction"] is not None and av["post_run_verified_fraction"] >= C["post_run_verified_min"]
    if cfg["spool_mode"] == "extract":
        led = jl(os.path.join(sdir, "live", "ledger.jsonl"))
        ss = [e for e in led if e["event"] == "SPOOL_SUMMARY"]
        peak = max((e["peak_bytes"] for e in ss), default=None)
        val["spool_peak_bytes"] = peak
        ck["M_spool_copy"] = av["spool_copy_fraction"] >= C["spool_copy_min"]
        ck["M_spool_bounded"] = peak is not None and peak <= cfg["spool_cap_bytes"] and not cfg["spool_cap_below_required"]
        ck["M_spool_reclaimed"] = bool(ss) and ss[-1]["left"] == 0 and all(e["reclaim_mismatch"] == 0 for e in ss)
    js = [e.get("event") for e in jl(os.path.join(sdir, "journal_supervisor.jsonl"))]
    ck["S_ordered_shutdown"] = summ["outcome"]["acquisition"] == 0 and summ["outcome"]["recorder"] == 0 and all(
        e in js for e in ("ACQUISITION_STOPPED", "RECORDER_DONE", "SESSION_END"))
    ck["S_worker_failures_as_expected"] = sum(1 for e in js if e == "MONITOR_DIED") == exp_restarts
    # ---- X resources -----------------------------------------------------------------------------------------
    res_rows = jl(os.path.join(sdir, "resources.jsonl"))
    rss = {p: max((r[p]["rss"] for r in res_rows if p in r), default=0) / 2**20 for p in ("acquisition", "recorder", "monitor", "supervisor")}
    cpu = {}
    for p in ("acquisition", "recorder", "monitor"):
        rows = [(r["elapsed_s"], r[p]["cpu_s"], r[p]["pid"]) for r in res_rows if p in r]
        rows = [x for x in rows if x[2] == rows[-1][2]] if rows else []
        cpu[p] = (rows[-1][1] - rows[0][1]) / (rows[-1][0] - rows[0][0]) if len(rows) > 1 and rows[-1][0] > rows[0][0] else None
    val["rss_mb_max"], val["cpu_core_fraction"] = rss, cpu
    val["ring_fill_max"] = [st[f"fill_max_{r}"] for r in range(2)]
    val["rec_fsync_ms_max"] = st["rec_fsync_ms_max"]
    ck["X_rss"] = all(v <= C["rss_mb_max_per_process"] for v in rss.values())
    ck["X_cpu"] = all(v is None or v <= C["cpu_core_fraction_max"][p] for p, v in cpu.items())
    ck["X_ring_fill"] = max(val["ring_fill_max"]) <= C["ring_fill_max"]
    ck["X_fsync"] = st["rec_fsync_ms_max"] <= C["fsync_ms_max"]
    return _verdict(res, dry)


def _verdict(res, dry):
    failed = [k for k, v in res["checks"].items() if v is False]
    res["W0_severe_failure"] = any(k.startswith("W_") for k in failed)   # predeclared: NO-GO, sequence stops
    verdict = "INCONCLUSIVE_SETUP" if any(k.startswith("G_") for k in failed) else ("NO-GO" if failed else "PASS")
    res["failed_checks"] = failed
    res["verdict"] = ("DRY_RUN_" + verdict) if dry else verdict
    return res


def main(protocol, out, sessions):
    P = json.load(open(protocol, encoding="utf-8"))
    runs = [run_eval(P, s) for s in sessions]
    ids = [r["run"] for r in runs]
    dry = any(r["dry_run_mock"] for r in runs)
    required = [r["id"] for r in P["runs"]]
    if any(r["verdict"].endswith("INCONCLUSIVE_SETUP") for r in runs):
        overall = "INCONCLUSIVE"
    elif any(r["verdict"].endswith("NO-GO") for r in runs):
        overall = "NO-GO"
    elif sorted(ids) != sorted(required):
        overall = "INCOMPLETE"
    else:
        overall = "PASS"
    res = {"protocol_id": P["protocol_id"], "runs": runs, "verdict": ("DRY_RUN_" + overall) if dry else overall,
           "note": "a dry run exercises the evaluator on mock sessions; it is not a hardware result" if dry else None}
    with open(out, "x", encoding="utf-8", newline="\n") as f:
        json.dump(res, f, indent=1, default=str)
    print(json.dumps({"verdict": res["verdict"], "runs": {r["run"]: (r["verdict"], r["failed_checks"]) for r in runs}}, indent=1))
    return res


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
