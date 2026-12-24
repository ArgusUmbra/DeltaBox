"""Delta Box CPU readiness check (Phase 009S; ADVISORY ONLY - no protocol uses it yet).  Read-only: it never stops,
suspends or re-prioritises any process; it only reads counters and runs two short probes in its own process.

  python scripts/cpu_headroom.py [--seconds 10] [--need-cores 1.5] [--json OUT]

Measures over --seconds:
  - logical / physical CPU count; system utilisation every 0.5 s (mean, p95, max)
  - every process's CPU use over the window (cpu_times delta, in cores); "significant" = >= 0.25 core on average.
    Processes are reported by measured use only - no name is allowed or disallowed (a busy process matters through
    the headroom it removes, not through what it is)
  - headroom = logical CPUs x (1 - mean utilisation)
  - probes (in this process, 2 s each, after the window): a 1 ms timed sleep (wake overshoot) and a yielding loop
    (time.sleep(0); the longest interval the thread was not run) - the two waits the v5 scheduler uses
Verdict for an experiment needing --need-cores of CPU:
  BLOCKED  headroom < need, or a probe delay > 10 ms (the per-slot limit)
  WARNING  headroom < need + 2 cores, or utilisation p95 > 85 %, or a probe delay > 5 ms
  READY    otherwise
The probes are short: a READY is a snapshot, not a guarantee (009R.1 showed rare stalls need long observation)."""
import argparse
import json
import os
import threading
import time

import psutil


def _probe_sleep(seconds):
    over = []
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        a = time.perf_counter()
        time.sleep(0.001)
        over.append((time.perf_counter() - a - 0.001) * 1e3)
    return over


def _probe_yield(seconds):
    gaps = []
    last = time.perf_counter()
    end = last + seconds
    while last < end:
        time.sleep(0)
        now = time.perf_counter()
        gaps.append((now - last) * 1e3)
        last = now
    return gaps


def _pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p / 100 * (len(v) - 1)))] if v else None


def measure(seconds=10.0, need_cores=1.5, exclude_pids=()):
    me = os.getpid()
    t0 = time.perf_counter()
    snap0 = {}
    for p in psutil.process_iter(["name"]):
        try:
            c = p.cpu_times()
            snap0[p.pid] = (p.info["name"], p.create_time(), c.user + c.system)
        except (psutil.Error, OSError):
            pass
    psutil.cpu_percent(None)
    util = []
    while time.perf_counter() - t0 < seconds:
        time.sleep(0.5)
        util.append(psutil.cpu_percent(None))
    wall = time.perf_counter() - t0
    procs = []
    for p in psutil.process_iter(["name"]):
        if p.pid in (0, me) or p.pid in exclude_pids or p.pid not in snap0:
            continue
        try:
            name, ct, cpu0 = snap0[p.pid]
            if p.create_time() != ct:
                continue
            c = p.cpu_times()
            cores = (c.user + c.system - cpu0) / wall
            if cores >= 0.25:
                procs.append({"pid": p.pid, "name": name, "cores": round(cores, 2), "priority_class": p.nice()})
        except (psutil.Error, OSError):
            pass
    procs.sort(key=lambda x: -x["cores"])
    n = psutil.cpu_count()
    mean = sum(util) / len(util)
    res = {"logical_cpus": n, "physical_cpus": psutil.cpu_count(logical=False), "window_s": round(wall, 1),
           "utilisation_pct": {"mean": round(mean, 1), "p95": _pct(util, 95), "max": max(util)},
           "headroom_cores": round(n * (1 - mean / 100), 2), "significant_processes": procs,
           "significant_cores_total": round(sum(x["cores"] for x in procs), 2)}
    s = _probe_sleep(2.0)
    g = _probe_yield(2.0)
    res["probe"] = {"sleep_1ms_overshoot_ms": {"p50": _pct(s, 50), "p99": _pct(s, 99), "max": max(s), "n": len(s)},
                    "yield_gap_ms": {"p99": _pct(g, 99), "max": max(g), "gt1": sum(x > 1 for x in g), "n": len(g)}}
    worst = max(res["probe"]["sleep_1ms_overshoot_ms"]["max"], res["probe"]["yield_gap_ms"]["max"])
    reasons, verdict = [], "READY"
    if res["headroom_cores"] < need_cores:
        verdict = "BLOCKED"
        reasons.append(f"headroom {res['headroom_cores']} cores < needed {need_cores}")
    if worst > 10:
        verdict = "BLOCKED"
        reasons.append(f"probe delay {worst:.2f} ms > 10 ms")
    if verdict != "BLOCKED":
        if res["headroom_cores"] < need_cores + 2:
            verdict = "WARNING"
            reasons.append(f"headroom {res['headroom_cores']} cores < needed {need_cores} + 2")
        if res["utilisation_pct"]["p95"] > 85:
            verdict = "WARNING"
            reasons.append(f"utilisation p95 {res['utilisation_pct']['p95']} % > 85 %")
        if worst > 5:
            verdict = "WARNING"
            reasons.append(f"probe delay {worst:.2f} ms > 5 ms")
    res.update(need_cores=need_cores, verdict=verdict, reasons=reasons or ["headroom and probes within limits"])
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--need-cores", type=float, default=1.5)
    ap.add_argument("--json")
    a = ap.parse_args()
    r = measure(a.seconds, a.need_cores)
    if a.json:
        with open(a.json, "x", encoding="utf-8", newline="\n") as f:
            json.dump(r, f, indent=1)
    print(f"CPU readiness: {r['verdict']} - " + "; ".join(r["reasons"]))
    print(f"  {r['logical_cpus']} logical CPUs; utilisation mean {r['utilisation_pct']['mean']} % p95 {r['utilisation_pct']['p95']} %;"
          f" headroom {r['headroom_cores']} cores (need {r['need_cores']})")
    for p in r["significant_processes"]:
        print(f"  {p['cores']:5.2f} cores  {p['name']} ({p['pid']})")
    pr = r["probe"]
    print(f"  probe: 1 ms sleep overshoot p99 {pr['sleep_1ms_overshoot_ms']['p99']:.3f} max {pr['sleep_1ms_overshoot_ms']['max']:.3f} ms;"
          f" yield gap p99 {pr['yield_gap_ms']['p99']:.3f} max {pr['yield_gap_ms']['max']:.3f} ms")
    return 0 if r["verdict"] != "BLOCKED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
