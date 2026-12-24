"""Phase 2 Task 2: analyse trigger-matrix runs (read-only on results/raw) -> results/processed/phase2_task2/.

Usage:  .venv\\Scripts\\python scripts\\phase2_task2_triggers.py [run_id ...]
Without arguments: every trigger_matrix run with 30 repeats (the 2-repeat pilot is reported separately).
"""
import collections
import glob
import json
import math
import os
import sys

import numpy as np
from scipy.stats import fisher_exact

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from deltabox.benchmarks import trigger as T  # noqa: E402
from deltabox.provenance.results_root import bound_paths  # noqa: E402  (011S: active results root)
_RAW, PROCESSED = bound_paths()

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RAW, OUT = _RAW, os.path.join(PROCESSED, "phase2_task2")
ABNORMAL = ("ADC_FLOOR", "abnormal_low_no_rf")


def jl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def wilson(k, n, z=1.96):
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def relabel(events, man):
    """Re-derive every event's outcome with the FINAL rules (identical for all runs):
    reference = level-aware carrier check; others = recorded label + same-frequency-baseline subtype."""
    ref_hz = man["reference"]["hz"]
    base = {int(k): v for k, v in (man.get("baseline") or {}).items()}
    strict = [e["rms"] for e in events.values() if e.get("to_hz") == ref_hz and e.get("ref_carrier_db", -99) >= 20]
    ref_level = float(np.median(strict)) if strict else None
    for e in events.values():
        if "label" not in e:
            continue
        pinned = e["rms"] < 0.75 and e["pct_iq_both_127_128"] >= 90 and e["unique_values"] <= 6
        if e["to_hz"] == ref_hz:
            if T.ref_healthy(e["ref_carrier_db"], e["rms"], ref_level):
                o = "HEALTHY"
            elif pinned:
                o = "ADC_FLOOR"
            elif ref_level and 20 * np.log10(ref_level / max(e["rms"], 1e-6)) >= 15 and e["ref_carrier_db"] < 8:
                o = "abnormal_low_no_rf"
            else:
                o = "AMBIGUOUS_other"
        elif e["label"] == "AMBIGUOUS":
            o = T.subtype(e, "AMBIGUOUS", base.get(e["to_hz"])) or "AMBIGUOUS_other"
        else:
            o = e["label"]
        e["outcome"] = o
    return ref_level


def outcome(ev):
    return ev["outcome"]


def main(run_ids):
    os.makedirs(OUT, exist_ok=True)
    tables, transitions = [], []
    for rid in run_ids:
        d = os.path.join(RAW, rid)
        man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
        rx = man["device"]["role"]
        ev = {e["i"]: e for e in jl(os.path.join(d, "events.jsonl"))}
        trials = jl(os.path.join(d, "trials.jsonl"))
        ref_level = relabel(ev, man)
        changed = sum(1 for e in ev.values() if "label" in e and e["to_hz"] == man["reference"]["hz"]
                      and (e["label"] == "HEALTHY") != (e["outcome"] == "HEALTHY"))
        print(f"{rid}: reference level {ref_level:.1f} rms; reference verdicts changed by final rule: {changed}")
        tests = man["tests"]
        for name, (f0, f1) in tests.items():
            rs = [t for t in trials if t["test"] == name]
            done = [t for t in rs if t["status"] == "done"]
            oc = collections.Counter(outcome(ev[t["dest_event"]]) for t in done)
            rec = collections.Counter(t.get("recovery") for t in done if outcome(ev[t["dest_event"]]) in ABNORMAL)
            nxt = {t["trial"]: ev[t["dest_event"] + 1]["outcome"] for t in done if t["dest_event"] + 1 in ev and "outcome" in ev[t["dest_event"] + 1]}
            post_bad = sum(1 for t in done if nxt.get(t["trial"]) != "HEALTHY")
            ab_next = collections.Counter(nxt.get(t["trial"]) for t in done if outcome(ev[t["dest_event"]]) in ABNORMAL)
            ab = sum(oc[k] for k in ABNORMAL)
            tables.append({"run": rid, "rx": rx, "test": name, "from_mhz": f0 / 1e6, "to_mhz": f1 / 1e6,
                           "trials": len(rs), "healthy_start": len(done),
                           "no_healthy_start": sum(1 for t in rs if t["status"] == "no_healthy_start"),
                           "stopped": sum(1 for t in rs if t["status"] in ("condition_stopped", "aborted")),
                           "dest": dict(oc), "abnormal": ab, "abnormal_ci95": wilson(ab, len(done)),
                           "adc_floor": oc["ADC_FLOOR"], "abnormal_low": oc["abnormal_low_no_rf"],
                           "ambiguous_other": oc["AMBIGUOUS_other"], "healthy": oc["HEALTHY"],
                           "post_ref_not_healthy": post_bad, "recovery_of_abnormal": dict(rec),
                           "next_ref_after_abnormal": dict(ab_next),
                           "pll_msgs": sum(1 for t in done if t.get("pll_not_locked")),
                           "pll_msgs_on_abnormal": sum(1 for t in done if t.get("pll_not_locked")
                                                       and outcome(ev[t["dest_event"]]) in ABNORMAL),
                           "api_ms_median": sorted(t["api_ms"] for t in done)[len(done) // 2] if done else None,
                           "approach_failures": dict(collections.Counter(t.get("approach_failure") for t in rs
                                                                          if t["status"] == "no_healthy_start"))})
        # every retune whose PREVIOUS snapshot was verified HEALTHY (any role) -> one transition observation
        order = sorted(ev)
        for a, b in zip(order, order[1:]):
            p, e = ev[a], ev[b]
            if "outcome" not in p or "outcome" not in e or p["outcome"] != "HEALTHY" or e.get("from_hz") is None:
                continue
            if e["role"].startswith("calib"):
                continue                       # calibration targets were labelled before baselines existed
            transitions.append({"rx": rx, "run": rid, "role": e["role"], "from_hz": e["from_hz"], "to_hz": e["to_hz"],
                                "jump_hz": e["to_hz"] - e["from_hz"], "dest_upper": e["to_hz"] >= 104_000_000,
                                "crosses_mux": e.get("crosses_mux_range"), "crosses_div": e.get("crosses_divider"),
                                "outcome": outcome(e), "pll_not_locked": e.get("pll_not_locked")})

    with open(os.path.join(OUT, "trial_table.json"), "w", encoding="utf-8") as f:
        json.dump(tables, f, indent=1)
    with open(os.path.join(OUT, "transitions.jsonl"), "w", encoding="utf-8") as f:
        for t in transitions:
            f.write(json.dumps(t) + "\n")

    print("== designed transitions (healthy start verified) ==")
    for t in tables:
        lo, hi = t["abnormal_ci95"]
        print(f"{t['rx']} {t['test']} {t['from_mhz']:.0f}->{t['to_mhz']:.0f}: start ok {t['healthy_start']}/{t['trials']} "
              f"(approach fail {t['approach_failures']}, stopped {t['stopped']}) | FLOOR {t['adc_floor']} LOW {t['abnormal_low']} "
              f"AMB {t['ambiguous_other']} OK {t['healthy']} | abnormal {t['abnormal']}/{t['healthy_start']} "
              f"[{lo:.2f},{hi:.2f}] | next ref after abnormal {t['next_ref_after_abnormal']} | pll msgs {t['pll_msgs']} "
              f"(on abnormal {t['pll_msgs_on_abnormal']}) | api {t['api_ms_median']:.1f} ms" if t["api_ms_median"] else "")

    def group(key, label):
        print(f"== all verified-healthy-start transitions by {label} ==")
        g = collections.defaultdict(list)
        for t in transitions:
            g[(t["rx"],) + key(t)].append(t)
        rows = []
        for k, ts in sorted(g.items(), key=lambda kv: str(kv[0])):
            ab = sum(1 for t in ts if t["outcome"] in ABNORMAL)
            fl = sum(1 for t in ts if t["outcome"] == "ADC_FLOOR")
            lo, hi = wilson(ab, len(ts))
            rows.append((k, len(ts), ab, fl))
            print(f"  {k}: n={len(ts)} abnormal {ab} (floor {fl}) rate {ab / len(ts):.2f} [{lo:.2f},{hi:.2f}]")
        return rows

    by_pair = group(lambda t: (round(t["from_hz"] / 1e6, 1), round(t["to_hz"] / 1e6, 1)), "pair")
    by_dir = group(lambda t: ("up" if t["jump_hz"] > 0 else ("down" if t["jump_hz"] < 0 else "same"),
                              "dest>=104" if t["dest_upper"] else "dest<104",
                              "|jump|>=5MHz" if abs(t["jump_hz"]) >= 5e6 else "|jump|<5MHz"), "direction/destination/size")
    by_start = group(lambda t: ("from 88" if t["from_hz"] == 88_000_000 else "from other",
                                "up" if t["jump_hz"] > 0 else "down"), "start frequency")
    by_mux = group(lambda t: ("crosses mux range" if t["crosses_mux"] else "same mux range",), "tracking-filter range")

    print("== Fisher exact tests (pooled receivers, abnormal vs not) ==")
    def fisher(name, sel_a, sel_b):
        A = [t for t in transitions if sel_a(t)]; B = [t for t in transitions if sel_b(t)]
        a1 = sum(t["outcome"] in ABNORMAL for t in A); b1 = sum(t["outcome"] in ABNORMAL for t in B)
        if A and B:
            _, p = fisher_exact([[a1, len(A) - a1], [b1, len(B) - b1]])
            print(f"  {name}: {a1}/{len(A)} vs {b1}/{len(B)}  p={p:.3g}")
            return {"name": name, "a": [a1, len(A)], "b": [b1, len(B)], "p": p}
    tests = [fisher("up vs down", lambda t: t["jump_hz"] > 0, lambda t: t["jump_hz"] < 0),
             fisher("up into >=104 vs up into <104", lambda t: t["jump_hz"] > 0 and t["dest_upper"],
                    lambda t: t["jump_hz"] > 0 and not t["dest_upper"]),
             fisher("up from 88 vs up from elsewhere", lambda t: t["jump_hz"] > 0 and t["from_hz"] == 88_000_000,
                    lambda t: t["jump_hz"] > 0 and t["from_hz"] != 88_000_000),
             fisher("up |jump|>=10 vs up |jump|<10 MHz", lambda t: t["jump_hz"] >= 10e6, lambda t: 0 < t["jump_hz"] < 10e6),
             fisher("RX-A vs RX-B (all)", lambda t: t["rx"] == "RX-A", lambda t: t["rx"] == "RX-B")]
    with open(os.path.join(OUT, "groups.json"), "w", encoding="utf-8") as f:
        json.dump({"by_pair": by_pair, "by_direction": by_dir, "by_start": by_start, "by_mux": by_mux,
                   "fisher": [t for t in tests if t]}, f, indent=1, default=str)


if __name__ == "__main__":
    # main runs: RX-A (strict reference check; final rule changes no RX-A verdict - printed above) and the
    # RX-B re-run.  20261017_000009 (RX-B, first run) is superseded: its too-strict reference check caused
    # spurious recoveries/reopens and stopped condition B; pass it explicitly to analyse it on its own.
    args = [x for x in sys.argv[1:] if not x.startswith("--out=")]
    outs = [x[6:] for x in sys.argv[1:] if x.startswith("--out=")]
    ids = args or ["20261017_000008_trigger_matrix_RX-A_2048000", "20261017_000010_trigger_matrix_RX-B_2048000"]
    if outs:
        OUT = os.path.join(PROCESSED, outs[0])
    elif args:
        OUT = os.path.join(OUT, "_".join(i[:15] for i in ids))
    main(ids)
