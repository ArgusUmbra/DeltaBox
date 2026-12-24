"""Phase 2 Task 3: tracking-filter-boundary analysis of trigger-matrix --preset task3 runs.

Reuses the Task 2 re-labelling (scripts/phase2_task2_triggers.py: relabel) so classification rules are identical.
Usage:  .venv\\Scripts\\python scripts\\phase2_task3_boundary.py <run_id> [<run_id> ...]
Writes results/processed/phase2_task3/<run_id>.json
"""
import collections
import importlib.util
import json
import os
import sys

import numpy as np
from scipy.stats import chi2_contingency, fisher_exact

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("t2", os.path.join(HERE, "phase2_task2_triggers.py"))
t2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t2)
ROOT = t2.ROOT
OUT = os.path.join(t2.PROCESSED, "phase2_task3")
LABEL = {"HEALTHY": "HEALTHY", "abnormal_low_no_rf": "ABNORMAL_LOW", "ADC_FLOOR": "ADC_FLOOR",
         "AMBIGUOUS_other": "AMBIGUOUS", "STALE_OR_MISSING": "STALE_OR_MISSING"}


def session_baselines(ev, min_n=5, cluster_db=6.0):
    """Healthy level per frequency from the UPPER cluster of every snapshot at that frequency in the session
    (rms within cluster_db of its 90th percentile).  Assumes abnormal states only LOWER the level, as in
    every abnormal event of Tasks 1-2.  Used because Task-3 RX-A calibration ran in the low state."""
    by = collections.defaultdict(list)
    for e in ev.values():
        if "rms" in e:
            by[e["to_hz"]].append(e)
    out = {}
    for f, es in by.items():
        if len(es) < min_n:
            continue
        top = np.percentile([e["rms"] for e in es], 90)
        mem = [e for e in es if e["rms"] >= top * 10 ** (-cluster_db / 20)]
        out[f] = {"rms": float(np.median([e["rms"] for e in mem])), "n": len(mem), "n_all": len(es),
                  "station_excess_db": float(np.median([e["station_excess_db"] for e in mem]))}
    return out


def relabel_session(ev, man, base):
    """Like task2.relabel, but non-reference events are fully re-classified against session baselines."""
    t2.relabel(ev, man)                          # reference events (absolute carrier rule) + defaults
    quiet = min(b["rms"] for b in base.values())
    for e in ev.values():
        if "rms" not in e or e["to_hz"] == man["reference"]["hz"]:
            continue
        lab, _ = t2.T.health(e, base.get(e["to_hz"]), quiet)
        if lab == "AMBIGUOUS":
            lab = t2.T.subtype(e, "AMBIGUOUS", base.get(e["to_hz"])) or "AMBIGUOUS_other"
        e["outcome"] = lab


def analyse(rid):
    d = os.path.join(t2.RAW, rid)
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    ev = {e["i"]: e for e in t2.jl(os.path.join(d, "events.jsonl"))}
    trials = t2.jl(os.path.join(d, "trials.jsonl"))
    calib_base = {int(k): v for k, v in man["baseline"].items()}
    base = session_baselines(ev)
    relabel_session(ev, man, base)
    # post-hoc healthy-start gate: the trial's own start snapshot must be HEALTHY against the session baseline
    start_ev = {e["trial"]: e for e in ev.values() if e.get("role") == "start"}
    for t in trials:
        if t["status"] == "done":
            st = start_ev.get(t["trial"])
            if st is None or st["outcome"] != "HEALTHY":
                t["status"] = "start_not_healthy_posthoc"
                t["posthoc_start_outcome"] = st["outcome"] if st else None
    calib_targets = [e for e in ev.values() if e.get("role") == "calib:target"]
    calib_state = collections.Counter(LABEL.get(e["outcome"], e["outcome"]) for e in calib_targets)
    rows = []
    for name, (f0, f1) in man["tests"].items():
        rs = [t for t in trials if t["test"] == name]
        done = [t for t in rs if t["status"] == "done"]
        lab = collections.Counter(LABEL[ev[t["dest_event"]]["outcome"]] for t in done)
        ab = lab["ABNORMAL_LOW"] + lab["ADC_FLOOR"]
        lvl = {k: [20 * np.log10(max(ev[t["dest_event"]]["rms"], 1e-6) / base[f1]["rms"]) for t in done
                   if LABEL[ev[t["dest_event"]]["outcome"]] == k] for k in ("HEALTHY", "ABNORMAL_LOW", "ADC_FLOOR")}
        # what happened next: the return to the reference (dest -> 99.8)
        nxt = collections.Counter(LABEL[ev[t["dest_event"] + 1]["outcome"]] for t in done
                                  if t["dest_event"] + 1 in ev and "outcome" in ev[t["dest_event"] + 1])
        rec = collections.Counter(t.get("recovery") for t in done if LABEL[ev[t["dest_event"]]["outcome"]] in ("ABNORMAL_LOW", "ADC_FLOOR"))
        # approach: reference -> start, for every trial that reached the start step
        appr = collections.Counter()
        for t in rs:
            starts = [e for e in ev.values() if e.get("trial") == t["trial"] and e.get("role") == "start"]
            for e in starts:
                appr[LABEL[e["outcome"]]] += 1
        lo, hi = t2.wilson(ab, len(done))
        rows.append({"test": name, "from_mhz": f0 / 1e6, "to_mhz": f1 / 1e6,
                     "mux_range_from": (man.get("mux_range_mhz") or {}).get(str(f0)) or t2.T.mux_range(f0, man["tuner_plan_from_source"]["if_hz"]),
                     "trials": len(rs), "healthy_start": len(done),
                     "no_healthy_start": sum(1 for t in rs if t["status"] == "no_healthy_start"),
                     "excluded_posthoc": sum(1 for t in rs if t["status"] == "start_not_healthy_posthoc"),
                     "excluded_start_outcomes": dict(collections.Counter(t.get("posthoc_start_outcome") for t in rs
                                                                         if t["status"] == "start_not_healthy_posthoc")),
                     "stopped": sum(1 for t in rs if t["status"] in ("condition_stopped", "aborted")),
                     "labels": dict(lab), "abnormal": ab, "rate": ab / len(done) if done else None, "ci95": [lo, hi],
                     "level_db_vs_dest_baseline_median": {k: (float(np.median(v)) if v else None) for k, v in lvl.items()},
                     "next_return_to_reference": dict(nxt), "recovery_of_abnormal": dict(rec),
                     "approach_to_start": dict(appr),
                     "api_ms_median": float(np.median([t["api_ms"] for t in done])) if done else None,
                     "pll_msgs": sum(1 for t in done if t.get("pll_not_locked")),
                     "pll_msgs_on_abnormal": sum(1 for t in done if t.get("pll_not_locked")
                                                 and LABEL[ev[t["dest_event"]]["outcome"]] in ("ABNORMAL_LOW", "ADC_FLOOR")),
                     "rc_errors": sum(1 for t in done if ev[t["dest_event"]]["rc"] != 0)})

    by = {r["test"]: r for r in rows}

    def counts(names):
        a = sum(by[n]["abnormal"] for n in names if n in by)
        n = sum(by[n]["healthy_start"] for n in names if n in by)
        return a, n

    def fisher(name, A, B):
        (a1, n1), (b1, n2) = counts(A), counts(B)
        if n1 and n2:
            _, p = fisher_exact([[a1, n1 - a1], [b1, n2 - b1]])
            return {"name": name, "a": [a1, n1], "b": [b1, n2], "p": p}

    below = ["S88.0", "S88.1", "S88.2", "S88.3"]
    above = ["S88.4", "S88.5", "S89.0", "S90.0"]
    tests = [fisher("88.3 vs 88.4", ["S88.3"], ["S88.4"]),
             fisher("below boundary (88.0-88.3) vs above (88.4-90.0)", below, above),
             fisher("88.0 vs 88.1-88.3", ["S88.0"], ["S88.1", "S88.2", "S88.3"]),
             fisher("88.1-88.3 vs above boundary", ["S88.1", "S88.2", "S88.3"], above)]

    def homogeneity(names):
        tab = [[by[n]["abnormal"], by[n]["healthy_start"] - by[n]["abnormal"]] for n in names if by.get(n, {}).get("healthy_start")]
        if len(tab) < 2 or sum(r[0] for r in tab) == 0:
            return {"names": names, "p": None, "note": "no abnormal outcomes" if tab else "no data"}
        chi2, p, _, exp = chi2_contingency(tab)
        return {"names": names, "chi2": float(chi2), "p": float(p), "min_expected": float(np.min(exp))}

    res = {"run": rid, "rx": man["device"]["role"], "if_hz": man["tuner_plan_from_source"]["if_hz"],
           "calibration_baseline": man["baseline"], "session_baseline": {str(k): v for k, v in base.items()},
           "calibration_target_states": dict(calib_state), "rows": rows, "fisher": [t for t in tests if t],
           "homogeneity_below": homogeneity(below), "homogeneity_above": homogeneity(above), "aborted": man.get("aborted")}
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{rid}.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=str)

    print(f"== {rid} ({res['rx']}), IF {res['if_hz']} Hz, aborted: {res['aborted']}")
    print("  calibration-target states (vs session baseline):", res["calibration_target_states"])
    print("  baseline rms calib -> session:", {round(f / 1e6, 1): (round(calib_base[f]["rms"], 1) if f in calib_base else None,
                                                                round(b["rms"], 1), b["n"]) for f, b in sorted(base.items())})
    for r in rows:
        lo, hi = r["ci95"]
        lv = r["level_db_vs_dest_baseline_median"]
        print(f"  {r['test']:8s} {r['from_mhz']:.1f}->{r['to_mhz']:.1f} (range {r['mux_range_from']}): start ok {r['healthy_start']}/{r['trials']} "
              f"(excluded post-hoc {r['excluded_posthoc']} {r['excluded_start_outcomes']}) stopped {r['stopped']} | {r['labels']} | abnormal {r['abnormal']}/{r['healthy_start']} [{lo:.2f},{hi:.2f}] "
              f"| level dB healthy {lv['HEALTHY'] if lv['HEALTHY'] is None else round(lv['HEALTHY'], 1)} low {lv['ABNORMAL_LOW'] if lv['ABNORMAL_LOW'] is None else round(lv['ABNORMAL_LOW'], 1)} "
              f"| next ref {r['next_return_to_reference']} | recovery {r['recovery_of_abnormal']} | approach {r['approach_to_start']} "
              f"| api {r['api_ms_median']:.1f} pll {r['pll_msgs']}({r['pll_msgs_on_abnormal']}) rc_err {r['rc_errors']}")
    for t in res["fisher"]:
        print(f"  Fisher {t['name']}: {t['a'][0]}/{t['a'][1]} vs {t['b'][0]}/{t['b'][1]}  p={t['p']:.3g}")
    print("  homogeneity below:", res["homogeneity_below"])
    print("  homogeneity above:", res["homogeneity_above"])
    return res


if __name__ == "__main__":
    for rid in sys.argv[1:]:
        analyse(rid)
