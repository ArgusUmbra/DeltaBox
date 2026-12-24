"""Hybrid sweep v4 runner (Phase 008U): hybrid_v3 with the bounded monitoring path.  SOFTWARE ONLY: nothing in
this module has been run on hardware; hardware use requires a separately frozen and authorised protocol.

Identical to hybrid_v3 (same engine_v3.run_engine_v3 loop, TunerWorkerV2 workers, retune policy, start delay,
0.3 s tail, stream stop, clock anchors, setup identity, primary recording through hybrid_v3.write_run_v3 ->
hybrid_v2.write_run, accounting through live_monitor.account) except, when monitoring is on:
  - spool_v4.WindowEventsV4 / Spooler4 instead of engine_v3.WindowEvents / spool_v3.Spooler (bounded per-window
    work in the sweep process; no sample-loss computation in the sweep process)
  - live_monitor_v4.LiveSupervisorV4 (worker computes bounded certified provisional loss; worker self-reports
    resources, no psutil in the sweep process)
  - the run record names engine_version hybrid_v4/1 and the monitoring path versions
Usage (hardware, only under a separately authorised frozen protocol):
  python -m deltabox.sweep.hybrid_v4 --dwell 0.025 --out-dir DIR --setup-id ID --setup-record JSON --run-label L
         [--monitor on] [--monitor-kill-at-window K]"""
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
from . import hybrid_v3 as H3
from . import live_monitor as LM
from . import live_monitor_v4 as LM4
from . import loss_bounded as LB
from . import spool_v4 as SP4
from . import tuning as TU

VERSION = "hybrid_v4/1"
DEFAULT_MONITOR = dict(H3.DEFAULT_MONITOR)
PATH_VERSIONS = {"runner": VERSION, "engine": E3.VERSION, "spool": SP4.VERSION, "worker": LM4.VERSION,
                 "loss": LB.VERSION}


def prepare_monitor(monitor, rate=1_024_000):
    """As hybrid_v3.prepare_monitor (worker started BEFORE the streams), with LiveSupervisorV4."""
    cfg = dict(DEFAULT_MONITOR, **monitor)
    cfg["supervisor"] = LM4.LiveSupervisorV4(cfg["out_dir"], rate, cfg["queue_maxsize"], cfg["max_restarts"],
                                             cfg.get("crash_mode"), cfg.get("crash_after"), cfg.get("delay_s", 0.0))
    cfg["supervisor"].start()
    return cfg


def _count(xs):
    c = {}
    for x in xs:
        c[x] = c.get(x, 0) + 1
    return c


def finish_monitor(cfg, spool, sup, events, executed, sched):
    """Spool close, worker stop, per-slot accounting; returns the monitor summary (also written to out_dir)."""
    left = spool.close(cfg["spool_close_timeout_s"])
    undelivered = sup.stop(cfg["worker_stop_timeout_s"])
    status, acc = LM.account(sched, spool.log, list(events.evicted), [(d.get("cycle", 0), d["window"]) for d in left],
                             undelivered, cfg["out_dir"], executed)
    with open(os.path.join(cfg["out_dir"], "slot_delivery.jsonl"), "x", encoding="utf-8") as f:
        f.writelines(json.dumps(v) + "\n" for _, v in sorted(status.items()))
    recs, _, _, _, _ = LM.read_committed(cfg["out_dir"])
    lat = sorted(r["delivery"]["latency_s"] for r in recs.values())
    work = sorted(LM4.worker_work_s(cfg["out_dir"]))
    mon = {"versions": PATH_VERSIONS, "events": events.stats(), "spool": spool.stats(), "worker_events": sup.events,
           "restarts": sup.restarts, "queue_maxsize": cfg["queue_maxsize"],
           "worker_resources": LM.resource_summary(LM4.resources_from_ledger(cfg["out_dir"])),
           "queue_depth_max": max((d for _, d in sup.depth), default=None),
           "latency_s": {"p95": lat[int(0.95 * (len(lat) - 1))] if lat else None, "max": lat[-1] if lat else None},
           "worker_work_ms_max": 1e3 * work[-1] if work else None,
           "loss_uncertified_slots": sum(1 for r in recs.values() if not r.get("provisional_loss_certified", True)),
           "loss_certification_counts": _count((r.get("loss_detection") or {}).get("certification") for r in recs.values()),
           "spool_in_flight_at_close": spool.in_flight_at_close,
           "unspooled_windows": [d["window"] for d in left], "undelivered": undelivered, **acc}
    with open(os.path.join(cfg["out_dir"], "monitor_summary.json"), "x", encoding="utf-8") as f:
        json.dump(mon, f, indent=1, default=str)
    return mon


def run_core_v4(lib, devs, streams, roles, wins, seq, dwell, log, rate=1_024_000, monitor=None,
                anchor_period_s=5.0, settle_s=TU.SETTLE_S, api_budget_s=TU.API_BUDGET_S,
                max_attempts=TU.MAX_ATTEMPTS, start_delay_s=0.5, **abort):
    """hybrid_v3.run_core_v3 with the v4 monitoring path.  monitor: None (off) or dict with out_dir, spool_dir and
    DEFAULT_MONITOR overrides (simulation: crash_mode, crash_after, delay_s, corrupt_hook, io_delay_s)."""
    anchors = CA.AnchorLog(anchor_period_s).start()
    cfg = dict(DEFAULT_MONITOR, **(monitor or {})) if monitor else None
    events = sup = spool = None
    views = {r: SP4.view_for(st) for r, st in zip(roles, streams)}
    if cfg:
        events = SP4.WindowEventsV4(cfg["deque_maxlen"])
        if cfg.get("supervisor") is None:                 # not prepared: started here (after the streams)
            cfg = prepare_monitor(cfg, rate)
        sup = cfg["supervisor"]
        spool = SP4.Spooler4(events, views, rate, cfg["spool_dir"], q=sup.q, worker_available=sup.worker_available,
                             budget_bytes=cfg["budget_bytes"], corrupt_hook=cfg.get("corrupt_hook"),
                             io_delay_s=cfg.get("io_delay_s", 0.0))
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
    v4 = {"version": VERSION, "engine": E3.VERSION, "monitoring": bool(cfg)}
    if cfg:
        rx_of = {s["window"]: s["rx"] for s in res["slots"]}
        sched = [(c, q, w, rx_of.get(w)) for c, q, w, _ in H3.schedule_of(wins)]
        v4["monitor"] = finish_monitor(cfg, spool, sup, events, {(0, s["seq"]) for s in res["slots"]}, sched)
    v4["clock_anchors"] = anchors.stop()
    v4["clock_assessment"] = CA.assess(v4["clock_anchors"])
    out["v3"] = v4                                         # the key hybrid_v3.write_run_v3 reads
    return out


def write_run_v4(run_dir, art, rate, dwell, roles, gains, setup, extra=None, writer=None):
    """hybrid_v3.write_run_v3 (primary recording form unchanged), recording the v4 runner and path versions."""
    return H3.write_run_v3(run_dir, art, rate, dwell, roles, gains, setup,
                           {"engine_version": VERSION, "monitoring_path": PATH_VERSIONS, **(extra or {})}, writer=writer)


def main(argv=None):                                          # pragma: no cover - hardware path, not run in 008U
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
    ap.add_argument("--run-label", required=True, help="protocol run id, e.g. H1")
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
    rec_path = os.path.join(a.out_dir, f"v4_wrapper_record_{tag}.json")
    if os.path.exists(rec_path):
        raise SH.GateError(f"{rec_path} exists: one run per configuration (no repeats)")
    rec = {"utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dwell": a.dwell, "roles": roles,
           "argv": sys.argv, "stage": "gates", "engine": VERSION, "monitoring_path": PATH_VERSIONS, "setup": setup,
           "clock_sync": H3._clock_sync(), "run_label": a.run_label, "monitor_mode": a.monitor,
           "monitor_kill_at_window": a.monitor_kill_at_window}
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
        art = run_core_v4(lib, devs, streams, roles, wins, seq, a.dwell, log, rate=rate, monitor=monitor)
        sampler.stop_ev.set()
        run = Run(f"hybrid_v4_{int(a.dwell * 1000)}ms_100k_{rate}", {"dwell": a.dwell, "roles": roles, "run_label": a.run_label,
                                                                     "tools": os.path.abspath(a.tools), "monitor": a.monitor})
        write_run_v4(run.dir, art, rate, a.dwell, roles, gains, setup,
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
