"""Phase 2 Task 6B: rtl-sdr-blog (A) vs osmocom 2.0.3 (B) driver A/B analysis.

Driver identity comes from the SHA-256 recorded in each run's manifest (dll_info), never from folder names.
Trigger blocks: `trigger-matrix --preset task6b-block`; settle runs: patterns t88_98,t88_881,c89_98.
Reuses Task 3/5 code: session baselines, post-hoc healthy-start gate, strict + level rules.
Usage: .venv\\Scripts\\python scripts\\phase2_task6b_ab.py   -> results/processed/phase2_task6b/ab.json
"""
import collections
import glob
import importlib.util
import json
import os

import numpy as np
from scipy.stats import fisher_exact

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("t3", os.path.join(HERE, "phase2_task3_boundary.py"))
t3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t3)
t2 = t3.t2
DRIVERS = {"0fa7f8bf4b7e07918a0a9e98228007cccac3109dbaac7497e116e416135d58a5": "A:rtl-sdr-blog",
           "7f61e3b5e949781c19d6c82432ad35503fa2e9df5e5968ecf2fc339c0b4af3d3": "B:osmocom-2.0.3"}
PAIRS = {(88_000_000, 98_000_000): "88.0->98.0", (88_000_000, 88_100_000): "88.0->88.1", (89_000_000, 98_000_000): "89.0->98.0"}
OUT = os.path.join(t2.PROCESSED, "phase2_task6b")


def pinned(e):
    return e["rms"] < 0.75 and e["pct_iq_both_127_128"] >= 90 and e["unique_values"] <= 6


def pct(v, q):
    return float(np.percentile(v, q)) if len(v) else None


def trigger_run(rid):
    d = os.path.join(t2.RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    drv = DRIVERS.get(man["dll"].get("sha256"), "UNKNOWN:" + str(man["dll"].get("sha256")))
    ev = {e["i"]: e for e in t2.jl(os.path.join(d, "events.jsonl"))}
    trials = t2.jl(os.path.join(d, "trials.jsonl"))
    base = t3.session_baselines(ev)
    t3.relabel_session(ev, man, base)
    start_ev = {e["trial"]: e for e in ev.values() if e.get("role") == "start"}
    pairs = collections.defaultdict(lambda: collections.defaultdict(list))
    for t in trials:
        key = PAIRS[(t["from_hz"], t["to_hz"])]
        P = pairs[key]
        P["attempted"].append(t["trial"])
        if t["status"] != "done":
            P["excluded"].append(t["status"] + (":" + str(t.get("approach_failure")) if t.get("approach_failure") else ""))
            if t.get("recovery") == "reopen":
                P["reopen"].append(t["trial"])
            continue
        st = start_ev.get(t["trial"])
        if st is None or st["outcome"] != "HEALTHY":
            P["excluded"].append("start_not_healthy_posthoc:" + (st["outcome"] if st else "none"))
            continue
        e = ev[t["dest_event"]]
        b = base.get(e["to_hz"])
        below = 20 * np.log10(b["rms"] / max(e["rms"], 1e-6)) if b else None
        P["healthy_start"].append(t["trial"])
        P["api_ms"].append(e["api_ms"])
        P["acq_ms"].append(e["snapshot_ms"])
        P["fresh"].append(bool(e.get("fresh", True)))
        P["api_ok"].append(e["rc"] == 0 and e["readback_hz"] == e["to_hz"])
        P["rf_ok_strict"].append(e["outcome"] == "HEALTHY")
        P["strict"].append(e["outcome"] in ("abnormal_low_no_rf", "ADC_FLOOR"))
        P["level"].append(pinned(e) or (below is not None and below >= 15))
        P["floor"].append(e["outcome"] == "ADC_FLOOR")
        P["pll_msg"].append(bool(e["pll_not_locked"]))
        P["recovery"].append(t.get("recovery"))
        if t.get("recovery") == "reopen":
            P["reopen"].append(t["trial"])
    E = [e for e in ev.values() if "api_ms" in e]
    refs = [e for e in ev.values() if e.get("to_hz") == man["reference"]["hz"] and "rms" in e]
    run = {"run": rid, "driver": drv, "rx": man["device"]["role"], "port": man["device"]["port_path"],
           "dll": {k: man["dll"].get(k) for k in ("loaded_module_path", "sha256", "isolated", "rtlsdr_modules_in_process")},
           "seed": man["config"].get("seed"), "aborted": man.get("aborted"),
           "all_retunes": {"n": len(E), "api_median": pct([e["api_ms"] for e in E], 50), "api_p95": pct([e["api_ms"] for e in E], 95),
                           "api_p99": pct([e["api_ms"] for e in E], 99), "rc_errors": sum(e["rc"] != 0 for e in E),
                           "readback_mismatch": sum(e["readback_hz"] != e["to_hz"] for e in E),
                           "stale": sum(1 for e in E if e.get("fresh") is False),
                           "pll_msgs": sum(e["pll_not_locked"] for e in E),
                           "other_driver_msgs": dict(collections.Counter(m for e in E for m in e["driver_msgs"] if "PLL not locked" not in m))},
           "reference_rms_median": pct([e["rms"] for e in refs if e.get("outcome") == "HEALTHY"], 50),
           "reference_carrier_db_median": pct([e["ref_carrier_db"] for e in refs if e.get("outcome") == "HEALTHY"], 50),
           "baseline_rms": {str(k): v["rms"] for k, v in base.items()},
           "pairs": {k: {kk: (vv if kk in ("excluded",) else vv) for kk, vv in v.items()} for k, v in pairs.items()}}
    return run


def pool(runs):
    out = {}
    for key in PAIRS.values():
        acc = collections.defaultdict(list)
        for r in runs:
            for kk, vv in r["pairs"].get(key, {}).items():
                acc[kk] += vv
        n = len(acc["healthy_start"])
        out[key] = {"attempted": len(acc["attempted"]), "healthy_start": n,
                    "excluded": dict(collections.Counter(acc["excluded"])),
                    "api_ok": sum(acc["api_ok"]), "rf_ok_strict": sum(acc["rf_ok_strict"]),
                    "strict": sum(acc["strict"]), "level": sum(acc["level"]), "floor": sum(acc["floor"]),
                    "reopen": len(acc["reopen"]), "pll_msgs": sum(acc["pll_msg"]),
                    "recovery": dict(collections.Counter(x for x in acc["recovery"] if x and not str(x).startswith("immediate"))),
                    "api_median": pct(acc["api_ms"], 50), "api_p95": pct(acc["api_ms"], 95), "api_p99": pct(acc["api_ms"], 99),
                    "acq_ms_median": pct(acc["acq_ms"], 50), "fresh": sum(acc["fresh"]),
                    "strict_ci95": t2.wilson(sum(acc["strict"]), n), "level_ci95": t2.wilson(sum(acc["level"]), n)}
    return out


def settle_runs():
    """Time from call start/return to IQ-verified valid RF, for the A/B transitions (high-confidence only)."""
    from deltabox.cli_ext import analyze_settle, is_high_confidence  # noqa
    res = []
    for d in sorted(glob.glob(os.path.join(t2.RAW, "*_settle_*"))):
        man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
        if man["config"].get("patterns") != "t88_98,t88_881,c89_98":
            continue
        rid = os.path.basename(d)
        p = os.path.join(t2.PROCESSED, rid, "settle.jsonl")
        if not os.path.exists(p):
            analyze_settle(rid)
        rows = t2.jl(p)
        drv = DRIVERS.get(man["dll"].get("sha256"), "UNKNOWN")
        per = {}
        for key_pair, key in PAIRS.items():
            rs = [r for r in rows if (r["from_hz"], r["to_hz"]) == key_pair]
            hc = [r for r in rs if is_high_confidence(r)]
            per[key] = {"n": len(rs), "ok": sum(r["status"] == "ok" for r in rs), "hc": len(hc),
                        "deaf_ref": sum(1 for r in rs if r.get("b_rms", 99) < 0.62),
                        "valid_from_start_median": pct([r["valid_from_start_ms"] for r in hc], 50),
                        "valid_from_start_p95": pct([r["valid_from_start_ms"] for r in hc], 95),
                        "valid_from_start_max": float(max([r["valid_from_start_ms"] for r in hc])) if hc else None,
                        "valid_from_return_median": pct([r["valid_from_end_ms"] for r in hc], 50),
                        "valid_from_return_max": float(max([r["valid_from_end_ms"] for r in hc])) if hc else None,
                        "api_median": pct([r["api_ms"] for r in rs], 50), "glitch_ms_max": float(max([r["glitch_frames"] * r["frame_ms"] for r in hc])) if hc else None}
        res.append({"run": rid, "driver": drv, "rx": man["device"]["role"], "isolated": man["dll"].get("isolated"),
                    "throughput": man["stream"]["throughput_ratio"], "pairs": per})
    return res


def main():
    import sys
    sys.path.insert(0, os.path.join(t2.ROOT, "src"))
    runs = [trigger_run(os.path.basename(d)) for d in sorted(glob.glob(os.path.join(t2.RAW, "*_trigger_matrix_task6b-block_*")))]
    by = collections.defaultdict(list)
    for r in runs:
        by[(r["rx"], r["driver"])].append(r)
    pooled = {f"{rx}|{drv}": pool(rs) for (rx, drv), rs in sorted(by.items())}
    tests = []
    for rx in sorted({r["rx"] for r in runs}) + ["ALL"]:
        for key in PAIRS.values():
            for rule in ("strict", "level"):
                def cnt(drv):
                    rs = [r for r in runs if r["driver"] == drv and (rx == "ALL" or r["rx"] == rx)]
                    p = pool(rs)[key]
                    return p[rule], p["healthy_start"]
                (a, na), (b, nb) = cnt("A:rtl-sdr-blog"), cnt("B:osmocom-2.0.3")
                if na and nb:
                    tests.append({"rx": rx, "pair": key, "rule": rule, "A": [a, na], "B": [b, nb],
                                  "p": fisher_exact([[a, na - a], [b, nb - b]])[1]})
    api_all = {}
    for (rx, drv), rs in by.items():
        v = [x for r in rs for x in [r["all_retunes"]]]
        api_all[f"{rx}|{drv}"] = {"median_of_blocks": [x["api_median"] for x in v], "p99_of_blocks": [x["api_p99"] for x in v],
                                  "n": sum(x["n"] for x in v), "rc_errors": sum(x["rc_errors"] for x in v),
                                  "readback_mismatch": sum(x["readback_mismatch"] for x in v), "stale": sum(x["stale"] for x in v),
                                  "pll_msgs": sum(x["pll_msgs"] for x in v),
                                  "reference_rms": [r["reference_rms_median"] for r in rs], "aborted": [r["aborted"] for r in rs],
                                  "isolated": [r["dll"]["isolated"] for r in rs]}
    st = settle_runs()
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "ab.json"), "w", encoding="utf-8") as f:
        json.dump({"runs": runs, "pooled": pooled, "fisher": tests, "api_all": api_all, "settle": st}, f, indent=1, default=str)
    print("== runs")
    for r in runs:
        print(f"  {r['run'][:15]} {r['rx']:18s} {r['driver']:16s} seed {r['seed']} isolated {r['dll']['isolated']} aborted {r['aborted']} "
              f"api med {r['all_retunes']['api_median']:.1f} p99 {r['all_retunes']['api_p99']:.1f} pll {r['all_retunes']['pll_msgs']} "
              f"rc {r['all_retunes']['rc_errors']} stale {r['all_retunes']['stale']} other {r['all_retunes']['other_driver_msgs']} ref {r['reference_rms_median']}")
    print("== pooled per receiver/driver")
    for k, P in pooled.items():
        for key, p in P.items():
            print(f"  {k:35s} {key}: HS {p['healthy_start']}/{p['attempted']} excl {p['excluded']} | API ok {p['api_ok']} RF ok {p['rf_ok_strict']} "
                  f"| strict {p['strict']} level {p['level']} floor {p['floor']} reopen {p['reopen']} | api {p['api_median']:.1f}/{p['api_p95']:.1f}/{p['api_p99']:.1f} "
                  f"acq {p['acq_ms_median']:.1f} fresh {p['fresh']} pll {p['pll_msgs']} rec {p['recovery']}" if p["healthy_start"] else
                  f"  {k:35s} {key}: HS 0/{p['attempted']} excl {p['excluded']}")
    print("== Fisher A vs B")
    for t in tests:
        print(f"  {t['rx']:18s} {t['pair']} {t['rule']:6s} A {t['A'][0]}/{t['A'][1]} B {t['B'][0]}/{t['B'][1]} p={t['p']:.3g}")
    print("== all-retune API / errors")
    for k, v in api_all.items():
        print(f"  {k:35s} {v}")
    print("== settle (time to valid RF, HC)")
    for s in st:
        for key, p in s["pairs"].items():
            print(f"  {s['run'][:15]} {s['rx']:18s} {s['driver']:16s} {key}: n {p['n']} ok {p['ok']} HC {p['hc']} deafref {p['deaf_ref']} "
                  f"| valid-from-start med {p['valid_from_start_median']} p95 {p['valid_from_start_p95']} max {p['valid_from_start_max']} "
                  f"| from-return med {p['valid_from_return_median']} max {p['valid_from_return_max']} | api {p['api_median']} glitch max {p['glitch_ms_max']}")


if __name__ == "__main__":
    main()
