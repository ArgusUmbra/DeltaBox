"""Hybrid sweep v3 runner (Phase 008S): the v2 runner plus clock anchors, a required setup identity and an
optional live monitoring path (engine_v3 window events -> spool_v3 -> live_monitor worker).  SOFTWARE ONLY:
nothing in this module has been run on hardware.

run_core_v3 follows hybrid_v2.run_core step for step (same TunerWorkerV2 workers, same retune policy, same
start delay, same 0.3 s tail, same stream stop and artefacts) and differs only in:
  - engine_v3.run_engine_v3 with on_window_complete = WindowEvents.offer when monitoring is on (None when off);
  - clock_anchor.AnchorLog anchors (start, every anchor_period_s, around the engine, stop);
  - when monitoring is on: a LiveSupervisor (worker process) and a Spooler thread, both outside the engine thread;
    after the streams stop the spool finishes or reports what it could not spool, the worker is shut down, and
    every scheduled slot is accounted (live_monitor.account).
write_run_v3 writes the PRIMARY recording with hybrid_v2.write_run, unchanged in form (run_v2.json schema
deltabox.sweep.run/2, so attribution_v2 and spectral_obs read it as is), adding only run-record fields
(engine_version, setup identity, clock anchors and their assessment, monitoring summary).  The spool and the
monitoring output are written OUTSIDE the primary run directory.
Usage (hardware, requires a separately authorised frozen protocol; not run in 008S):
  python -m deltabox.sweep.hybrid_v3 --dwell 0.025 --out-dir DIR --setup-id ID --setup-record JSON [--monitor on]"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import threading
import time

from . import clock_anchor as CA
from . import engine_v3 as E3
from . import hybrid_v2 as H
from . import live_monitor as LM
from . import spool_v3 as SP
from . import tuning as TU

VERSION = "hybrid_v3/1"
DEFAULT_MONITOR = {"deque_maxlen": 64, "queue_maxsize": 32, "max_restarts": 2, "budget_bytes": 200_000_000,
                   "spool_close_timeout_s": 10.0, "worker_stop_timeout_s": 30.0}


def schedule_of(wins, cycle=0):
    out, seq = [], 0
    for w in wins:
        for _ in w.positions:
            out.append((cycle, seq, w.index, None))
            seq += 1
    return out


def prepare_monitor(monitor, rate=1_024_000):
    """Start the monitoring worker BEFORE the streams start: its process start-up (about 0.2-2 s on Windows) must
    not delay the sweep or consume the streams' fixed IQ capacity.  Returns the config with 'supervisor' set."""
    cfg = dict(DEFAULT_MONITOR, **monitor)
    cfg["supervisor"] = LM.LiveSupervisor(cfg["out_dir"], rate, cfg["queue_maxsize"], cfg["max_restarts"],
                                          cfg.get("crash_mode"), cfg.get("crash_after"), cfg.get("delay_s", 0.0))
    cfg["supervisor"].start()
    return cfg


def run_core_v3(lib, devs, streams, roles, wins, seq, dwell, log, rate=1_024_000, monitor=None,
                anchor_period_s=5.0, settle_s=TU.SETTLE_S, api_budget_s=TU.API_BUDGET_S,
                max_attempts=TU.MAX_ATTEMPTS, start_delay_s=0.5, **abort):
    """monitor: None (off) or dict with out_dir, spool_dir and DEFAULT_MONITOR overrides (tests: crash_mode,
    crash_after, delay_s, corrupt_hook).  Returns the hybrid_v2.run_core artefacts plus a 'v3' section."""
    anchors = CA.AnchorLog(anchor_period_s).start()
    cfg = dict(DEFAULT_MONITOR, **(monitor or {})) if monitor else None
    events = sup = spool = None
    views = {r: SP.view_for(st) for r, st in zip(roles, streams)}
    if cfg:
        events = E3.WindowEvents(cfg["deque_maxlen"])
        if cfg.get("supervisor") is None:                 # not prepared: started here (after the streams)
            cfg = prepare_monitor(cfg, rate)
        sup = cfg["supervisor"]
        spool = SP.Spooler(events, views, rate, cfg["spool_dir"], q=sup.q, worker_available=sup.worker_available,
                           budget_bytes=cfg["budget_bytes"], corrupt_hook=cfg.get("corrupt_hook"))
        spool.start()
    lock = threading.Lock()
    workers = [E3.TunerWorkerV2(r, d, log, lock, settle_s, api_budget_s, max_attempts) for r, d in zip(roles, devs)]
    for w in workers:
        w.start()
    try:
        anchors.mark("engine_start")
        res = E3.run_engine_v3(workers, wins, dwell, pass_info=[(s[1], s[2]) for s in seq],
                               start_delay_s=start_delay_s, on_window_complete=events.offer if events else None, **abort)
        anchors.mark("engine_end")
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
    for v in views.values():
        v.stopped = True
    v3 = {"version": VERSION, "engine": E3.VERSION, "monitoring": bool(cfg)}
    if cfg:
        left = spool.close(cfg["spool_close_timeout_s"])
        undelivered = sup.stop(cfg["worker_stop_timeout_s"])
        executed = {(0, s["seq"]) for s in res["slots"]}
        rx_of = {s["window"]: s["rx"] for s in res["slots"]}
        sched = [(c, q, w, rx_of.get(w)) for c, q, w, _ in schedule_of(wins)]
        status, acc = LM.account(sched, spool.log, list(events.evicted), [(0, d["window"]) for d in left],
                                 undelivered, cfg["out_dir"], executed)
        with open(os.path.join(cfg["out_dir"], "slot_delivery.jsonl"), "x", encoding="utf-8") as f:
            f.writelines(json.dumps(v) + "\n" for _, v in sorted(status.items()))
        v3["monitor"] = {"events": events.stats(), "spool": spool.stats(), "worker_events": sup.events,
                         "restarts": sup.restarts, "queue_maxsize": cfg["queue_maxsize"],
                         "worker_resources": LM.resource_summary(sup.resources),
                         "queue_depth_max": max((d for _, d in sup.depth), default=None),
                         "unspooled_windows": [d["window"] for d in left], "undelivered": undelivered, **acc}
        with open(os.path.join(cfg["out_dir"], "monitor_summary.json"), "x", encoding="utf-8") as f:
            json.dump(v3["monitor"], f, indent=1, default=str)
    v3["clock_anchors"] = anchors.stop()
    v3["clock_assessment"] = CA.assess(v3["clock_anchors"])
    out["v3"] = v3
    return out


def write_run_v3(run_dir, art, rate, dwell, roles, gains, setup, extra=None, writer=None):
    """Primary recording via hybrid_v2.write_run (unchanged form); setup = {setup_id, setup_record_sha256, ...}."""
    if not setup or not setup.get("setup_id"):
        raise ValueError("engine v3 requires an explicit setup identity")
    v3 = art.get("v3", {})
    mon = v3.get("monitor")
    fields = {"engine_version": VERSION, "setup": setup, "clock_anchors": v3.get("clock_anchors"),
              "clock_assessment": v3.get("clock_assessment"), "clock_sync": (extra or {}).pop("clock_sync", None),
              "monitoring": {"enabled": bool(v3.get("monitoring")),
                             **({k: mon[k] for k in ("delivery_counts", "observation_loss_slots", "accounting_complete",
                                                     "restarts", "queue_depth_max")} if mon else {})}}
    return H.write_run(run_dir, art, rate, dwell, roles, gains, {**fields, **(extra or {})}, writer=writer)


def _clock_sync():                                           # pragma: no cover - hardware host only
    import subprocess
    try:
        r = subprocess.run(["w32tm", "/query", "/status"], capture_output=True, text=True, timeout=10)
        return {"w32tm_status": r.stdout.strip().splitlines(), "rc": r.returncode}
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": str(e)}


def main(argv=None):                                          # pragma: no cover - hardware path, not run in 008S
    from . import attribution_v2 as AV
    from . import safe_hybrid as SH
    from .. import cli_dual
    from ..benchmarks import retune as R
    from ..cli_hybrid import ResourceSampler
    from ..devices import registry, rtlsdr
    from ..provenance.runs import ROOT, Run
    from ..streaming.stream import AsyncStream
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dwell", type=float, required=True)
    ap.add_argument("--receivers", default=SH.DEFAULT_RECEIVERS)
    ap.add_argument("--tools", default=SH.REGISTERED_TOOLS)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--budget-gb", type=float, default=0.25)
    ap.add_argument("--setup-id", required=True)
    ap.add_argument("--setup-record", required=True)
    ap.add_argument("--monitor", choices=("on", "off"), default="off")
    ap.add_argument("--monitor-kill-at-window", type=int, default=None)
    ap.add_argument("--run-label", required=True, help="protocol run id, e.g. L1")
    a = ap.parse_args(argv)
    rate = 1_024_000
    roles = a.receivers.split(",")
    with open(a.setup_record, "rb") as f:
        setup_bytes = f.read()
    setup_rec = json.loads(setup_bytes)
    if setup_rec.get("setup_id", setup_rec.get("id")) not in (a.setup_id, None):
        raise SH.GateError("setup record does not name the given setup id")
    setup = {"setup_id": a.setup_id, "setup_record": os.path.abspath(a.setup_record),
             "setup_record_sha256": hashlib.sha256(setup_bytes).hexdigest()}
    os.makedirs(a.out_dir, exist_ok=True)
    tag = f"{a.run_label}_{int(a.dwell * 1000)}ms_{a.monitor}"
    rec_path = os.path.join(a.out_dir, f"v3_wrapper_record_{tag}.json")
    if os.path.exists(rec_path):
        raise SH.GateError(f"{rec_path} exists: one run per configuration (no repeats)")
    rec = {"utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dwell": a.dwell, "roles": roles,
           "argv": sys.argv, "stage": "gates", "engine": VERSION, "setup": setup, "clock_sync": _clock_sync(),
           "run_label": a.run_label, "monitor_mode": a.monitor, "monitor_kill_at_window": a.monitor_kill_at_window}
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
        plan, seq, wins = H.plan_sweep(rate=rate)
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
        monitor = None
        if a.monitor == "on":
            mdir = os.path.join(a.out_dir, f"monitor_{tag}")
            os.makedirs(mdir, exist_ok=False)
            monitor = {"out_dir": os.path.join(mdir, "live"), "spool_dir": os.path.join(mdir, "spool")}
            if a.monitor_kill_at_window is not None:
                monitor.update(crash_mode="before_write", crash_after=a.monitor_kill_at_window)
            monitor = prepare_monitor(monitor, rate)             # before the streams start
        for d in devs:
            st = AsyncStream(d, max_seconds=secs, keep_iq=True)
            st.start()
            streams.append(st)
        time.sleep(0.5)
        sampler = ResourceSampler()
        sampler.start()
        art = run_core_v3(lib, devs, streams, roles, wins, seq, a.dwell, log, rate=rate, monitor=monitor)
        sampler.stop_ev.set()
        run = Run(f"hybrid_v3_{int(a.dwell * 1000)}ms_100k_{rate}", {"dwell": a.dwell, "roles": roles, "run_label": a.run_label,
                                                                     "tools": os.path.abspath(a.tools), "monitor": a.monitor})
        write_run_v3(run.dir, art, rate, a.dwell, roles, gains, setup,
                     {"driver": rec["driver"], "clock_sync": rec["clock_sync"]}, writer=run)
        run.write_jsonl("resources.jsonl", sampler.rows)
        run.note(engine=VERSION, dll=rtlsdr.dll_info(lib), driver_msgs_total=log.close())
        run.finalize()
        rec["run_id"] = run.id
        rec["monitor"] = art["v3"].get("monitor")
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
