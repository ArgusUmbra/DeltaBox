"""Phase 2 Task 4 analysis: physical 76-108 MHz sweeps (Test A) and the 88 MHz transition set (Test B).

Read-only on results/raw.  Usage:
  .venv\\Scripts\\python scripts\\phase2_task4_sweep.py --sweep <run_id> ... --b <run_id> ...
Writes results/processed/phase2_task4/<run_id>.json
"""
import collections
import importlib.util
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("t3", os.path.join(HERE, "phase2_task3_boundary.py"))
t3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t3)
t2 = t3.t2
ROOT = t2.ROOT
OUT = os.path.join(t2.PROCESSED, "phase2_task4")
LOW_DB, AMBIG_DB, NEIGH_HZ = 15.0, 10.0, 200_000


def pinned(e):
    return e["rms"] < 0.75 and e["pct_iq_both_127_128"] >= 90 and e["unique_values"] <= 6


def sweep_levels(pos_events, cluster_db=6.0):
    """Healthy level per frequency: upper cluster of all sweeps' snapshots at f and its +-200 kHz neighbours.
    Adjacent 100 kHz positions share ~95 % of the 2.048 MHz window, so their healthy levels are comparable;
    an empty region is consistently quiet in every sweep and keeps a low level (never flagged)."""
    by = collections.defaultdict(list)
    for e in pos_events:
        by[e["to_hz"]].append(e)
    lv = {}
    for f in by:
        pool = [e for g in by if abs(g - f) <= NEIGH_HZ for e in by[g] if not pinned(e)]
        if len(pool) < 3:
            lv[f] = None
            continue
        top = np.percentile([e["rms"] for e in pool], 90)
        mem = [e["rms"] for e in pool if e["rms"] >= top * 10 ** (-cluster_db / 20)]
        lv[f] = float(np.median(mem))
    return lv


def classify_pos(e, level):
    if pinned(e):
        return "ADC_FLOOR"
    if level is None:
        return "AMBIGUOUS"
    below = 20 * np.log10(level / max(e["rms"], 1e-6))
    if below >= LOW_DB:
        return "LOW_NO_RF" if (e.get("station_excess_db") or 0) < 8 else "LOW_ATTENUATED"
    return "AMBIGUOUS" if below >= AMBIG_DB else "HEALTHY"


def analyse_sweep(rid):
    d = os.path.join(t2.RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    ev = {e["i"]: e for e in t2.jl(os.path.join(d, "events.jsonl"))}
    sweeps = t2.jl(os.path.join(d, "sweeps.jsonl"))
    pos = [e for e in ev.values() if e.get("role") == "sweep"]
    lv = sweep_levels(pos)
    for e in pos:
        e["level"] = lv.get(e["to_hz"])
        e["cls"] = classify_pos(e, e["level"])
    res = {"run": rid, "rx": man["device"]["role"], "snapshot_ms": man["snapshot_bytes"] / 2 / man["config"]["rate"] * 1e3,
           "sweeps": []}
    plan = list(range(man["plan"]["start_hz"], man["plan"]["stop_hz"] + 1, man["plan"]["step_hz"]))
    for s in sweeps:
        se = sorted((e for e in pos if e["sweep"] == s["sweep"]), key=lambda e: e["pos"])
        freqs = [e["to_hz"] for e in se]
        abn = [e["cls"] in ("ADC_FLOOR", "LOW_NO_RF", "LOW_ATTENUATED") for e in se]
        episodes, cur = [], []
        for e, a in zip(se, abn):
            if a:
                cur.append(e)
            elif cur:
                episodes.append(cur); cur = []
        if cur:
            episodes.append(cur)
        ep_out = []
        for ep in episodes:
            k0 = ep[0]["pos"]
            prev = se[k0 - 1]["to_hz"] if k0 > 0 else None
            f0 = ep[0]["to_hz"]
            rel = "before 88.0" if f0 < 88_000_000 else ("at 88.0" if f0 == 88_000_000 else
                                                        ("at 88.1 (leaving 88.0)" if f0 == 88_100_000 else "after 88.1"))
            later = [e for e in se if e["pos"] > ep[-1]["pos"]]
            ep_out.append({"first_mhz": f0 / 1e6, "prev_mhz": prev / 1e6 if prev else None, "length": len(ep),
                           "last_mhz": ep[-1]["to_hz"] / 1e6, "classes": dict(collections.Counter(e["cls"] for e in ep)),
                           "relation_to_88": rel, "recovered_later_in_sweep": any(e["cls"] == "HEALTHY" for e in later),
                           "recovered_at_next_position": bool(later) and later[0]["cls"] == "HEALTHY"})
        cyc = [e["cycle_ms"] for e in se]
        res["sweeps"].append({
            "sweep": s["sweep"], "status": s["status"], "positions_done": len(se), "planned": len(plan),
            "order_correct": freqs == plan[:len(freqs)], "skipped": len(plan) - len(freqs) if s["status"] == "complete" else None,
            "pre_health": s["pre_health"], "post_health": s.get("post_health"), "post_recovery": s.get("post_recovery"),
            "stopped_at_mhz": s.get("stopped_at_hz", 0) / 1e6 if s.get("stopped_at_hz") else None,
            "last_unpinned_mhz": s.get("last_unpinned_hz", 0) / 1e6 if s.get("last_unpinned_hz") else None,
            "wall_s": s.get("sweep_wall_s"), "cycle_ms_median": float(np.median(cyc)), "cycle_ms_p95": float(np.percentile(cyc, 95)),
            "api_ms_median": float(np.median([e["api_ms"] for e in se])), "snapshot_ms_median": float(np.median([e["snapshot_ms"] for e in se])),
            "stale_snapshots": sum(1 for e in se if not e["fresh"]), "rc_errors": sum(1 for e in se if e["rc"] != 0),
            "readback_mismatch": sum(1 for e in se if e["readback_hz"] != e["to_hz"]),
            "pll_msgs": sum(1 for e in se if e["pll_not_locked"]),
            "classes": dict(collections.Counter(e["cls"] for e in se)), "episodes": ep_out,
            "at_88": {f"{f / 1e6:.1f}": next((e["cls"] for e in se if e["to_hz"] == f), None)
                      for f in (87_800_000, 87_900_000, 88_000_000, 88_100_000, 88_200_000, 88_300_000)}})
    q = [lv[f] for f in lv if lv[f] and f < 88_000_000]
    b = [lv[f] for f in lv if lv[f] and f >= 88_000_000]
    res["healthy_level_median_76_88"] = float(np.median(q)) if q else None
    res["healthy_level_median_88_108"] = float(np.median(b)) if b else None
    res["healthy_level_min_76_88"] = float(min(q)) if q else None
    res["pinned_level_reference"] = 0.5
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{rid}.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=str)
    print(f"== Test A {res['rx']} {rid}: healthy-level median 76-88 {res['healthy_level_median_76_88']:.1f} "
          f"(min {res['healthy_level_min_76_88']:.1f}) | 88-108 {res['healthy_level_median_88_108']:.1f}; snapshot {res['snapshot_ms']:.1f} ms")
    for s in res["sweeps"]:
        print(f"  sweep {s['sweep']}: {s['status']} {s['positions_done']}/{s['planned']} order_ok {s['order_correct']} "
              f"| wall {s['wall_s']:.1f}s cycle {s['cycle_ms_median']:.1f} (p95 {s['cycle_ms_p95']:.1f}) api {s['api_ms_median']:.1f} snap {s['snapshot_ms_median']:.1f} ms "
              f"| stale {s['stale_snapshots']} rc {s['rc_errors']} readback {s['readback_mismatch']} pll {s['pll_msgs']} | {s['classes']}")
        print(f"     pre {s['pre_health']} post {s['post_health']} rec {s['post_recovery']} | around 88: {s['at_88']}")
        for ep in s["episodes"]:
            print(f"     episode {ep['first_mhz']:.1f}-{ep['last_mhz']:.1f} (len {ep['length']}, prev {ep['prev_mhz']}) {ep['classes']} "
                  f"{ep['relation_to_88']} | next ok {ep['recovered_at_next_position']} later ok {ep['recovered_later_in_sweep']}")
    return res


def analyse_b(rid):
    d = os.path.join(t2.RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    ev = {e["i"]: e for e in t2.jl(os.path.join(d, "events.jsonl"))}
    trials = t2.jl(os.path.join(d, "trials.jsonl"))
    base = t3.session_baselines(ev)
    t3.relabel_session(ev, man, base)
    start_ev = {e["trial"]: e for e in ev.values() if e.get("role") == "start"}
    lab = lambda o: t3.LABEL.get(o, o)
    rows = []
    for name, path in man["tests"].items():
        rs = [t for t in trials if t["test"] == name]
        ok = [t for t in rs if t["status"] == "done" and start_ev.get(t["trial"], {}).get("outcome") == "HEALTHY"]
        per_step = []
        for k, f in enumerate(path[1:]):
            outs = collections.Counter(lab(ev[t["steps"][k]["event"]]["outcome"]) for t in ok)
            per_step.append({"to_mhz": f / 1e6, "outcomes": dict(outs),
                             "abnormal": outs["ABNORMAL_LOW"] + outs["ADC_FLOOR"]})
        nxt = collections.Counter(lab(ev[t["dest_event"] + 1]["outcome"]) for t in ok if t["dest_event"] + 1 in ev)
        any_ab = sum(1 for t in ok if any(lab(ev[s["event"]]["outcome"]) in ("ABNORMAL_LOW", "ADC_FLOOR") for s in t["steps"]))
        rec = collections.Counter(t.get("recovery") for t in ok
                                  if any(lab(ev[s["event"]]["outcome"]) in ("ABNORMAL_LOW", "ADC_FLOOR") for s in t["steps"]))
        rows.append({"test": name, "path_mhz": [f / 1e6 for f in path], "trials": len(rs), "healthy_start": len(ok),
                     "excluded": len(rs) - len(ok), "per_step": per_step, "trials_with_any_abnormal": any_ab,
                     "return_to_reference": dict(nxt), "recovery": dict(rec)})
    res = {"run": rid, "rx": man["device"]["role"], "session_baseline": {str(k): v for k, v in base.items()},
           "calibration_baseline": man["baseline"], "rows": rows}
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{rid}.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=str)
    print(f"== Test B {res['rx']} {rid}")
    print("   baseline calib -> session:", {round(int(k) / 1e6, 1): (round(man['baseline'][k]['rms'], 1) if k in man['baseline'] else None,
                                                                     round(v['rms'], 1)) for k, v in res["session_baseline"].items()})
    for r in rows:
        print(f"  {r['test']} {r['path_mhz']}: healthy-start {r['healthy_start']}/{r['trials']} | "
              + " | ".join(f"->{p['to_mhz']}: {p['outcomes']}" for p in r["per_step"])
              + f" | any abnormal {r['trials_with_any_abnormal']} | return-to-ref {r['return_to_reference']} | recovery {r['recovery']}")
    return res


if __name__ == "__main__":
    mode = None
    for a in sys.argv[1:]:
        if a in ("--sweep", "--b"):
            mode = a
        elif mode == "--sweep":
            analyse_sweep(a)
        elif mode == "--b":
            analyse_b(a)
