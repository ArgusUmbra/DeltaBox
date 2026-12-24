"""Hybrid sweep v2 runner (Phase 008J): the v2 engine on two receivers, run record, offline attribution.

run_core() takes already-open devices and streams, so the same code path runs on hardware (rtlsdr.Device +
streaming.AsyncStream) or in simulation (sweep/sim.py).  main() is the hardware entry point; it reuses the 008H
gates of sweep/safe_hybrid.py (disk budget with the 3 GiB floor, registered driver folder + hash before and after
load, registry roles, WinUSB ownership, reference-station checks before and after) and writes a NEW run kind
('hybrid_v2_...').  The frozen cli_hybrid / sweep/engine.py are not used, patched or redirected.
NOTHING IN THIS MODULE HAS BEEN RUN ON HARDWARE (Phase 008J stops at the hardware authorisation gate).
Usage (hardware, requires separate authorisation):
  python -m deltabox.sweep.hybrid_v2 --dwell 0.05 --out-dir DIR [--budget-gb 0.25]"""
import argparse
import json
import os
import shutil
import sys
import threading
import time

import numpy as np

from . import engine_v2 as E2
from . import tuning as TU
from .plan import SweepPlan, flatten

SCHEMA = "deltabox.sweep.run/2"


def plan_sweep(start_mhz="88.0", stop_mhz="108.0", step_khz="100", direction="bounce", passes=2, rate=1_024_000,
               channel_half_khz=100, usable_fraction=0.8):
    """The 008H sweep plan: windows from the frozen planner (sweep/windows.py, imported, unchanged)."""
    from .windows import plan_windows
    plan = SweepPlan.from_mhz(start_mhz, stop_mhz, step_khz, direction)
    seq = flatten(plan.passes(passes))
    wins = plan_windows([s[3] for s in seq], rate, channel_half_khz * 1000, usable_fraction, 0)
    return plan, seq, wins


def run_core(lib, devs, streams, roles, wins, seq, dwell, log, settle_s=TU.SETTLE_S, api_budget_s=TU.API_BUDGET_S,
             max_attempts=TU.MAX_ATTEMPTS, start_delay_s=0.5, **abort):
    """devs: [dev with .lib/.h] in role order; streams already started.  Returns the run artefacts."""
    lock = threading.Lock()
    workers = [E2.TunerWorkerV2(r, d, log, lock, settle_s, api_budget_s, max_attempts) for r, d in zip(roles, devs)]
    for w in workers:
        w.start()
    try:
        res = E2.run_engine_v2(workers, wins, dwell, pass_info=[(s[1], s[2]) for s in seq],
                               start_delay_s=start_delay_s, **abort)
        time.sleep(0.3)
    finally:
        for w in workers:
            w.q.put(None)
        for w in workers:
            w.done.wait(5)
    out = {"result": res, "history": {w.rx: w.history for w in workers},
           "windows": [{"index": w.index, "center_hz": w.center_hz, "positions": w.positions} for w in wins],
           "streams": {}}
    for r, st in zip(roles, streams):
        st.stop()
        b, t = st.timeline()
        out["streams"][r] = {"cb_bytes": b, "cb_time": t, "iq": st.iq_bytes(),
                             "meta": {"throughput_ratio": st.throughput_ratio(), "bytes": int(st.bytes),
                                      "callbacks": int(st.n_cb), "overflow": bool(st.overflow), "rc": st.rc}}
    return out


def write_run(run_dir, art, rate, dwell, roles, gains, extra=None, writer=None):
    """Write a v2 run directory (plain files; on hardware the provenance Run writer is used instead)."""
    w = writer or _PlainWriter(run_dir)
    res = art["result"]
    w.write_jsonl("slots_v2.jsonl", res["slots"])
    for r in roles:
        w.write_jsonl(f"tuning_history_{r}.jsonl", art["history"][r])
        np.savez_compressed(w.path(f"timeline_{r}.npz"), cb_bytes=art["streams"][r]["cb_bytes"],
                            cb_time=art["streams"][r]["cb_time"])
        art["streams"][r]["iq"].tofile(w.path(f"iq_{r}.u8"))
    w.write_json("windows.json", art["windows"])
    meta = {"schema": SCHEMA, "rate": rate, "dwell": dwell, "roles": roles, "gains_tenth_db": gains,
            "T0": res["T0"], "t_end": res["t_end"], "aborted": res["aborted"], "planned_slots": res["planned_slots"],
            "planned_windows": res["planned_windows"], "abort_limits": res["abort_limits"],
            "policy": {"max_attempts": TU.MAX_ATTEMPTS, "api_budget_s": TU.API_BUDGET_S, "settle_s": TU.SETTLE_S},
            "streams": {r: art["streams"][r]["meta"] for r in roles}, **(extra or {})}
    w.write_json("run_v2.json", meta)
    return meta


class _PlainWriter:
    def __init__(self, d):
        os.makedirs(d, exist_ok=False)
        self.dir = d

    def path(self, n):
        return os.path.join(self.dir, n)

    def write_json(self, n, o):
        with open(self.path(n), "x") as f:
            json.dump(o, f, indent=1, default=str)

    def write_jsonl(self, n, rows):
        with open(self.path(n), "x") as f:
            for r in rows:
                f.write(json.dumps(r, default=str) + "\n")


def main(argv=None):                                        # pragma: no cover - hardware path, not run in 008J
    from . import attribution_v2 as AV
    from . import safe_hybrid as SH
    from .. import cli_dual
    from ..benchmarks import retune as R
    from ..devices import registry, rtlsdr
    from ..provenance.runs import ROOT, Run
    from ..streaming.stream import AsyncStream
    from ..cli_hybrid import ResourceSampler
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dwell", type=float, required=True)
    ap.add_argument("--receivers", default=SH.DEFAULT_RECEIVERS)
    ap.add_argument("--tools", default=SH.REGISTERED_TOOLS)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--budget-gb", type=float, default=0.25)
    a = ap.parse_args(argv)
    rate = 1_024_000
    roles = a.receivers.split(",")
    os.makedirs(a.out_dir, exist_ok=True)
    rec_path = os.path.join(a.out_dir, f"v2_wrapper_record_{int(a.dwell * 1000)}ms.json")
    if os.path.exists(rec_path):
        raise SH.GateError(f"{rec_path} exists: one run per dwell (no repeats)")
    rec = {"utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dwell": a.dwell, "roles": roles,
           "argv": sys.argv, "stage": "gates", "engine": "hybrid sweep v2"}
    devs, streams = [], []
    try:
        SH.check_budget(int(a.budget_gb * 1e9), shutil.disk_usage(ROOT).free)
        dll = SH.check_driver_file(a.tools, cli_dual.OSMOCOM_SHA256)
        if rtlsdr.loaded_rtlsdr_modules():
            raise SH.GateError("driver gate: rtlsdr already loaded")
        rec["ownership"] = SH.ownership(roles)
        lib = rtlsdr.load_lib(os.path.abspath(a.tools))
        rec["driver"] = rtlsdr.dll_info(lib)
        SH.check_loaded(rec["driver"], dll, cli_dual.OSMOCOM_SHA256)
        rec["stage"] = "reference_pre"
        rec["reference_pre"] = SH.reference_check(lib, roles)
        if not all(v["healthy"] for v in rec["reference_pre"].values()):
            raise SH.GateError("pre-sweep reference check failed")
        plan, seq, wins = plan_sweep(rate=rate)
        rec["stage"] = "sweep"
        resolved = registry.resolve_many(lib, roles)
        log = rtlsdr.DriverLog()
        gains = {}
        for r in roles:
            d = rtlsdr.Device(lib, resolved[r][0])
            d.configure(rate, wins[0].center_hz, None)
            g, _ = R.pick_gain_band(lib, d, log=log)
            gains[r] = g
            lib.rtlsdr_set_center_freq(d.h, 98_000_000)
            devs.append(d)
        log.drain()
        secs = len(seq) * a.dwell + 8
        for d in devs:
            st = AsyncStream(d, max_seconds=secs, keep_iq=True)
            st.start()
            streams.append(st)
        time.sleep(0.5)
        sampler = ResourceSampler(); sampler.start()
        art = run_core(lib, devs, streams, roles, wins, seq, a.dwell, log)
        sampler.stop_ev.set()
        run = Run(f"hybrid_v2_{int(a.dwell * 1000)}ms_100k_{rate}", {"dwell": a.dwell, "roles": roles,
                                                                     "tools": os.path.abspath(a.tools)})
        write_run(run.dir, art, rate, a.dwell, roles, gains, {"driver": rec["driver"]}, writer=run)
        run.write_jsonl("resources.jsonl", sampler.rows)
        run.note(engine="hybrid sweep v2", dll=rtlsdr.dll_info(lib), driver_msgs_total=log.close())
        run.finalize()
        rec["run_id"] = run.id
        rec["stage"] = "reference_post"
        for d in devs:
            d.close()
        devs = []
        rec["reference_post"] = SH.reference_check(lib, roles)
        rec["stage"] = "attribution"
        out = os.path.join(ROOT, "results", "processed", run.id)
        rec["attribution"] = AV.analyse(run.dir, out, rec)["summary"]
        rec["stage"] = "done"
    except SystemExit as e:
        rec["stopped"] = str(e)
        raise
    finally:
        for st in streams:
            st.stop()
        for d in devs:
            d.close()
        rec["utc_end"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(rec_path, "x") as f:
            json.dump(rec, f, indent=1, default=str)


if __name__ == "__main__":
    main()
