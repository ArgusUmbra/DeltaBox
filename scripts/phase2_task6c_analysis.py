"""Phase 2 Task 6C analysis: streaming reliability (blog vs osmocom), osmocom gain scan, retune confirmation.

Read-only on results/raw; writes compact JSON to results/processed/phase2_task6c/.
Usage: .venv\\Scripts\\python scripts\\phase2_task6c_analysis.py [stream|gain|retune|all]
"""
import collections
import glob
import importlib.util
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("t6b", os.path.join(HERE, "phase2_task6b_ab.py"))
t6b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t6b)
t2 = t6b.t2
sys.path.insert(0, os.path.join(t2.ROOT, "src"))
from deltabox.benchmarks import streamcheck as S  # noqa: E402

DRIVERS = t6b.DRIVERS
OUT = os.path.join(t2.PROCESSED, "phase2_task6c")
SMOKE = {"20261017_000011_stream_check_rf_USB-HUBA-P1"}
STATION_POINTS = (99_800_000, 90_000_000)
QUIET_POINT = 86_000_000


def jload(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def stream():
    rows = []
    for d in sorted(glob.glob(os.path.join(t2.RAW, "*_stream_check_*"))):
        rid = os.path.basename(d)
        if rid in SMOKE:
            continue
        man = jload(os.path.join(d, "manifest.json"))
        s = jload(os.path.join(d, "summary.json"))
        drv = DRIVERS.get(man["dll"]["sha256"], "UNKNOWN")
        exp = s.get("expected_bytes_over_span", 0) / 2
        dlv = s.get("delivered_bytes_over_span", 0) / 2
        rows.append({"run": rid, "rx": man["device"]["role"], "driver": drv, "mode": s["mode"],
                     "isolated": man["dll"]["isolated"], "requested_s": s["requested_s"], "wall_s": s["wall_s"],
                     "stream_span_s": s.get("stream_span_s"), "expected_samples": exp, "delivered_samples": dlv,
                     "missing_samples_est": exp - dlv, "count_ratio": s.get("count_ratio"),
                     "fit_ratio": s.get("throughput_ratio_fit"), "gap_ms": s.get("gap_ms"),
                     "uniform_buffers": s.get("uniform_buffer_sizes"), "counter": s.get("counter"), "rf": s.get("rf"),
                     "callback_analysis_ms": s.get("callback_analysis_ms"), "rc": s["rc"], "early_exit": s["early_exit"],
                     "device_count_after": s["device_count_after"], "cpu_proc_pct_median": s.get("cpu_proc_pct_median"),
                     "cpu_sys_pct_median": s.get("cpu_sys_pct_median"),
                     "driver_msgs_run": s.get("driver_msgs_run"), "first_cb_delay_ms": s.get("first_cb_delay_ms")})
    agg = {}
    for key in sorted({(r["rx"], r["driver"], r["mode"]) for r in rows}):
        rs = [r for r in rows if (r["rx"], r["driver"], r["mode"]) == key]
        loss = [100 * (1 - r["fit_ratio"]) for r in rs if r["fit_ratio"]]
        closs = [100 * (1 - r["count_ratio"]) for r in rs if r["count_ratio"]]
        agg["|".join(key)] = {"n": len(rs), "fit_loss_pct": loss, "count_loss_pct": closs,
                              "fit_loss_pct_mean": float(np.mean(loss)) if loss else None,
                              "gap_max_ms": [r["gap_ms"]["max"] for r in rs if r["gap_ms"]],
                              "gaps_over_queue": sum(r["gap_ms"]["over_queue"] for r in rs if r["gap_ms"]),
                              "counter_breaks": [r["counter"]["breaks"] for r in rs if r["counter"]],
                              "counter_in_packet": [r["counter"]["inside_packet"] for r in rs if r["counter"]],
                              "counter_boundary": [r["counter"]["packet_boundary"] for r in rs if r["counter"]],
                              "pinned_buffers": [r["rf"]["pinned_buffers"] for r in rs if r["rf"]],
                              "carrier_db_median": [r["rf"]["carrier_db_median"] for r in rs if r["rf"]],
                              "carrier_below_15": [r["rf"]["carrier_below_15db"] for r in rs if r["rf"]],
                              "clip_median": [r["rf"]["clip_frac_median"] for r in rs if r["rf"]],
                              "rms_median": [r["rf"]["rms_median"] for r in rs if r["rf"]],
                              "rc": [r["rc"] for r in rs], "early_exit": [r["early_exit"] for r in rs],
                              "devices_after": [r["device_count_after"] for r in rs],
                              "cpu_proc": [r["cpu_proc_pct_median"] for r in rs],
                              "cb_analysis_p99": [r["callback_analysis_ms"]["p99"] for r in rs if r["callback_analysis_ms"]],
                              "driver_msgs": sorted({m for r in rs for m in (r["driver_msgs_run"] or [])})}
    return {"runs": rows, "aggregate": agg}


def gain():
    out = {}
    for d in sorted(glob.glob(os.path.join(t2.RAW, "*_gain_scan_*"))):
        rid = os.path.basename(d)
        man = jload(os.path.join(d, "manifest.json"))
        rows = t2.jl(os.path.join(d, "gain_scan.jsonl"))
        meas = [r for r in rows if not r.get("health_check")]
        health = [r for r in rows if r.get("health_check")]
        per = []
        for g in sorted({r["gain_tenth_db"] for r in meas}):
            pts = {}
            for f in sorted({r["freq_hz"] for r in meas}):
                rs = [r for r in meas if r["gain_tenth_db"] == g and r["freq_hz"] == f]
                pts[f] = {"n": len(rs), "rms": float(np.median([r["rms"] for r in rs])),
                          "clip_max": float(max(r["clip_frac"] for r in rs)), "clip_median": float(np.median([r["clip_frac"] for r in rs])),
                          "mid_pct_max": float(max(r["mid_pct"] for r in rs)), "pinned_any": any(r["pinned"] for r in rs),
                          "floor_dbfs": float(np.median([r["floor_dbfs_per_bin"] for r in rs])),
                          "cfr_db": float(np.median([r["cfr_db"] for r in rs])) if "cfr_db" in rs[0] else None,
                          "cfr_spread_db": float(np.ptp([r["cfr_db"] for r in rs])) if "cfr_db" in rs[0] else None,
                          "carrier_dbfs": float(np.median([r["carrier_dbfs_per_bin"] for r in rs])) if "carrier_dbfs_per_bin" in rs[0] else None,
                          "pll_msgs": sum(r["pll_not_locked"] for r in rs)}
            hc = [h for h in health if h["gain_tenth_db"] == g]
            per.append({"gain_tenth_db": g, "points": {str(k): v for k, v in pts.items()},
                        "clip_max": max(pts[f]["clip_max"] for f in pts), "pinned": any(pts[f]["pinned_any"] for f in pts),
                        "pinned_at_station": any(pts[f]["pinned_any"] for f in STATION_POINTS if f in pts),
                        "cfr_min": min(pts[f]["cfr_db"] for f in STATION_POINTS if f in pts),
                        "quiet_rms": pts.get(QUIET_POINT, {}).get("rms"), "quiet_floor_dbfs": pts.get(QUIET_POINT, {}).get("floor_dbfs"),
                        "health_ref_carrier_db": [h["ref_carrier_db"] for h in hc], "health_ref_rms": [h["ref_rms"] for h in hc]})
        g_sel, why = S.pick_gain(per)
        # clarified rule: "pinned" is an ADC-floor FAILURE only where RF is known to be present (station points);
        # the quiet point has no station by design and is reported as a sensitivity metric instead
        g_cl, why_cl = S.pick_gain([dict(r, pinned=r["pinned_at_station"]) for r in per])
        out[rid] = {"rx": man["device"]["role"], "driver": DRIVERS.get(man["dll"]["sha256"], "UNKNOWN"),
                    "isolated": man["dll"]["isolated"], "per_gain": per, "selected_gain_tenth_db": g_sel, "rule": why,
                    "selected_gain_clarified_tenth_db": g_cl, "rule_clarified": why_cl,
                    "rule_text": "clip <= 0.1 % at every point, never pinned; maximise worst-case station carrier-to-floor; "
                                 "within 1 dB prefer the lower gain"}
    return out


def retune():
    runs = [t6b.trigger_run(os.path.basename(d)) for d in sorted(glob.glob(os.path.join(t2.RAW, "*_trigger_matrix_task6c_*")))]
    by = collections.defaultdict(list)
    for r in runs:
        by[(r["rx"], r["driver"])].append(r)
    gains = {r["run"]: jload(os.path.join(t2.RAW, r["run"], "manifest.json"))["config"]["gain"] for r in runs}
    return {"runs": [dict(r, gain_tenth_db=gains[r["run"]]) for r in runs],
            "pooled": {f"{rx}|{drv}": t6b.pool(rs) for (rx, drv), rs in by.items()}}


def main(what):
    os.makedirs(OUT, exist_ok=True)
    res = {}
    if what in ("stream", "all"):
        res["stream"] = stream()
        with open(os.path.join(OUT, "stream_summary.json"), "w", encoding="utf-8") as f:
            json.dump(res["stream"], f, indent=1, default=str)
        for k, v in res["stream"]["aggregate"].items():
            print(f"STREAM {k:45s} n={v['n']} fit-loss% {[round(x, 3) for x in v['fit_loss_pct']]} count-loss% {[round(x, 3) for x in v['count_loss_pct']]} "
                  f"gapmax {[round(x, 1) for x in v['gap_max_ms']]} >queue {v['gaps_over_queue']} counter {v['counter_breaks']} in-pkt {v['counter_in_packet']} "
                  f"bnd {v['counter_boundary']} pinned {v['pinned_buffers']} carrier {[round(x, 1) for x in v['carrier_db_median'] if x]} "
                  f"car<15 {v['carrier_below_15']} clip {[round(x, 3) for x in v['clip_median']]} rc {v['rc']} early {v['early_exit']} dev {v['devices_after']} "
                  f"cpu {v['cpu_proc']} cb-p99 {[round(x, 1) for x in v['cb_analysis_p99']]} msgs {v['driver_msgs']}")
    if what in ("gain", "all"):
        res["gain"] = gain()
        with open(os.path.join(OUT, "gain_scan_summary.json"), "w", encoding="utf-8") as f:
            json.dump(res["gain"], f, indent=1, default=str)
        for rid, g in res["gain"].items():
            print(f"GAIN {rid} {g['rx']} {g['driver']} isolated {g['isolated']} -> literal rule: {g['selected_gain_tenth_db']} ({g['rule']}) | "
                  f"clarified rule: {g['selected_gain_clarified_tenth_db']} ({g['rule_clarified']})")
            for p in g["per_gain"]:
                pts = p["points"]
                print(f"   g {p['gain_tenth_db']/10:4.1f}: cfr_min {p['cfr_min']:.1f} clip_max {p['clip_max']:.4f} pinned {p['pinned']} | "
                      + " | ".join(f"{int(f)/1e6:.1f}: rms {v['rms']:.1f} clip {v['clip_max']:.4f} floor {v['floor_dbfs']:.1f} cfr {v['cfr_db'] if v['cfr_db'] is None else round(v['cfr_db'], 1)}"
                                   for f, v in pts.items())
                      + f" | health ref {[round(x, 1) for x in p['health_ref_carrier_db']]}")
    if what in ("retune", "all"):
        res["retune"] = retune()
        with open(os.path.join(OUT, "retune_summary.json"), "w", encoding="utf-8") as f:
            json.dump(res["retune"], f, indent=1, default=str)
        for r in res["retune"]["runs"]:
            a = r["all_retunes"]
            print(f"RETUNE run {r['run'][:15]} {r['rx']} {r['driver']} gain {r['gain_tenth_db']} isolated {r['dll']['isolated']} aborted {r['aborted']} "
                  f"api med {a['api_median']:.1f} p95 {a['api_p95']:.1f} p99 {a['api_p99']:.1f} pll {a['pll_msgs']} rc {a['rc_errors']} stale {a['stale']} other {a['other_driver_msgs']}")
        for k, P in res["retune"]["pooled"].items():
            for key, p in P.items():
                print(f"   {k} {key}: HS {p['healthy_start']}/{p['attempted']} excl {p['excluded']} | API ok {p['api_ok']} RF ok {p['rf_ok_strict']} "
                      f"strict {p['strict']} level {p['level']} floor {p['floor']} reopen {p['reopen']} | api {p['api_median']}/{p['api_p95']}/{p['api_p99']} "
                      f"acq {p['acq_ms_median']} fresh {p['fresh']} rec {p['recovery']}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "all")
