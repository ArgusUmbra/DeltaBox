"""Phase 2 Task 5: old (shared Hub A) vs new (Hub A + Hub B) USB topology, same rules for every run.

For transitions 88.0->98.0, 88.0->88.1 and 89.0->98.0 in every trigger-matrix run, counts healthy-start
trials and abnormal outcomes under two rules:
  strict = Task 2/3 classifier (ABNORMAL_LOW + ADC_FLOOR)
  level  = pinned, or >= 15 dB below the verified same-frequency session level (station peak ignored)
Chain steps count only if the step's own starting position was HEALTHY.
Usage: .venv\\Scripts\\python scripts\\phase2_task5_compare.py   (writes results/processed/phase2_task5/compare.json)
"""
import collections
import glob
import importlib.util
import json
import os

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("t3", os.path.join(HERE, "phase2_task3_boundary.py"))
t3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t3)
t2 = t3.t2
PAIRS = {(88_000_000, 98_000_000): "88.0->98.0", (88_000_000, 88_100_000): "88.0->88.1", (89_000_000, 98_000_000): "89.0->98.0"}
SUPERSEDED = {"20261017_000009_trigger_matrix_RX-B_2048000", "20261017_000007_trigger_matrix_RX-B_2048000"}


def pinned(e):
    return e["rms"] < 0.75 and e["pct_iq_both_127_128"] >= 90 and e["unique_values"] <= 6


def run_rows(rid):
    d = os.path.join(t2.RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    ev = {e["i"]: e for e in t2.jl(os.path.join(d, "events.jsonl"))}
    trials = t2.jl(os.path.join(d, "trials.jsonl"))
    base = t3.session_baselines(ev)
    t3.relabel_session(ev, man, base)
    start_ev = {e["trial"]: e for e in ev.values() if e.get("role") == "start"}
    out = collections.defaultdict(lambda: {"n": 0, "strict": 0, "level": 0, "floor": 0, "api": []})
    for t in trials:
        if t["status"] != "done" or start_ev.get(t["trial"], {}).get("outcome") != "HEALTHY":
            continue
        path = t.get("path") or [t["from_hz"], t["to_hz"]]
        step_events = [s["event"] for s in t["steps"]] if t.get("steps") else [t["dest_event"]]
        prev_ok = True
        for k, ei in enumerate(step_events):
            pair = (path[k], path[k + 1])
            e = ev[ei]
            if pair in PAIRS and prev_ok:
                o = out[PAIRS[pair]]
                o["n"] += 1
                strict = e["outcome"] in ("abnormal_low_no_rf", "ADC_FLOOR")
                b = base.get(e["to_hz"])
                level = pinned(e) or (b is not None and 20 * np.log10(b["rms"] / max(e["rms"], 1e-6)) >= 15)
                o["strict"] += int(strict)
                o["level"] += int(level)
                o["floor"] += int(e["outcome"] == "ADC_FLOOR")
                o["api"].append(e["api_ms"])
            prev_ok = e["outcome"] == "HEALTHY"
    api_all = [e["api_ms"] for e in ev.values() if "api_ms" in e]
    return man, {k: dict(v, api=None, api_median=float(np.median(v["api"])) if v["api"] else None) for k, v in out.items()}, \
        {"median": float(np.median(api_all)), "p99": float(np.percentile(api_all, 99)), "n": len(api_all)}


def main():
    rows = []
    for d in sorted(glob.glob(os.path.join(t2.RAW, "*_trigger_matrix_*"))):
        rid = os.path.basename(d)
        if rid in SUPERSEDED:
            continue
        man, pairs, api = run_rows(rid)
        topo = "new: Hub A / Hub B separate" if man.get("preset") == "task5" else "old: both on shared Hub A"
        rows.append({"run": rid, "role": man["device"]["role"], "port": man["device"]["port_path"], "topology": topo,
                     "preset": man.get("preset", "task2"), "pairs": pairs, "api": api})
    os.makedirs(os.path.join(t2.PROCESSED, "phase2_task5"), exist_ok=True)
    with open(os.path.join(t2.PROCESSED, "phase2_task5", "compare.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    for r in rows:
        ps = " | ".join(f"{k}: strict {v['strict']}/{v['n']} level {v['level']}/{v['n']} floor {v['floor']}" for k, v in sorted(r["pairs"].items()))
        print(f"{r['role']:12s} {r['run'][:15]} {r['preset']:15s} {r['topology'][:4]} api med {r['api']['median']:.1f} p99 {r['api']['p99']:.1f} | {ps}")


if __name__ == "__main__":
    main()
