"""Deterministic real-time replay of a recorded v2-form run through the v4 monitoring path (Phase 008U).
SIMULATION: no hardware; the recording is opened read-only.

replay_v3.run_replay with the v4 classes (spool_v4.WindowEventsV4 / Spooler4, live_monitor_v4.LiveSupervisorV4):
the same ReplayStream (recorded bytes on the recorded callback timeline, rebased to now, optionally tiled), the
same descriptors (replay_v3.descriptors / _shift) pushed at the moment the engine hook would fire, the same
accounting (live_monitor.account) and summary fields, plus the v4 spool's per-window work figures."""
import json
import os
import time

import numpy as np

from . import hybrid_v4 as H4
from . import live_monitor_v4 as LM4
from . import replay_v3 as RP
from . import spool_v4 as SP4


def run_replay4(run_dir, out_dir, cycles=1, deque_maxlen=64, queue_maxsize=32, max_restarts=2, crash_mode=None,
                crash_after=None, delay_s=0.0, budget_bytes=2_000_000_000, corrupt_hook=None, lead_s=0.5,
                lookahead_s=SP4.LOOKAHEAD_S, io_delay_s=0.0):
    desc, meta = RP.descriptors(run_dir)
    rate, roles = meta["rate"], meta["roles"]
    t_ref = min(float(np.load(os.path.join(run_dir, f"timeline_{r}.npz"))["cb_time"][0]) for r in roles)
    t_base = time.perf_counter() + lead_s + 3.0                          # room for the worker to start
    period_samples = max(os.path.getsize(os.path.join(run_dir, f"iq_{r}.u8")) // 2 for r in roles) + rate  # +1 s gap
    streams = {r: RP.ReplayStream(os.path.join(run_dir, f"iq_{r}.u8"), os.path.join(run_dir, f"timeline_{r}.npz"), rate,
                                  t_base - t_ref, cycles, period_samples) for r in roles}
    period = streams[roles[0]].period_s
    views = {r: SP4.ArrayStreamView4(s) for r, s in streams.items()}
    os.makedirs(out_dir, exist_ok=False)
    events = SP4.WindowEventsV4(deque_maxlen)
    sup = LM4.LiveSupervisorV4(os.path.join(out_dir, "live"), rate, queue_maxsize, max_restarts, crash_mode, crash_after,
                               delay_s)
    sup.start()
    spool = SP4.Spooler4(events, views, rate, os.path.join(out_dir, "spool"), q=sup.q,
                         worker_available=sup.worker_available, budget_bytes=budget_bytes, corrupt_hook=corrupt_hook,
                         lookahead_s=lookahead_s, io_delay_s=io_delay_s)
    spool.start()
    for s in streams.values():
        s.start()
    plan = sorted(((d["t_hook"] + t_base - t_ref + c * period), c, d) for c in range(cycles) for d in desc)
    lateness, push_s = [], []
    for t_due, c, d in plan:
        while True:
            dd = t_due - time.perf_counter()
            if dd <= 0:
                break
            time.sleep(min(dd, 0.002))
        lateness.append(time.perf_counter() - t_due)
        e = RP._shift(d, t_base - t_ref + c * period, c)
        t0 = time.perf_counter()
        events.push(e)
        push_s.append(time.perf_counter() - t0)
    t_prod_end = time.perf_counter()
    last_cb = max(float(s.cb_time[-1]) for s in streams.values())
    while time.perf_counter() < min(last_cb, t_prod_end + 2.0):
        time.sleep(0.01)
    for r, s in streams.items():
        s.stop()
        views[r].stopped = True
    slots_all = [(c, s["seq"], d["window"], d["rx"]) for c in range(cycles) for d in desc for s in d["slots"]]
    cfg = dict(H4.DEFAULT_MONITOR, out_dir=os.path.join(out_dir, "live"), spool_close_timeout_s=30.0,
               worker_stop_timeout_s=30.0)
    mon = H4.finish_monitor(cfg, spool, sup, events, {(c, q) for c, q, _, _ in slots_all}, slots_all)
    summ = {"run_dir_name": os.path.basename(os.path.normpath(run_dir)), "cycles": cycles, "rate": rate,
            "dwell_s": meta["dwell"], "slots_scheduled_per_cycle": meta.get("planned_slots") or len(slots_all) // cycles,
            "period_s": period, "producer_s": t_prod_end - t_base, "producer_lateness_ms_max": 1e3 * max(lateness),
            "push_us_max": 1e6 * max(push_s), "push_us_median": 1e6 * float(np.median(push_s)),
            "sample_shift_per_cycle": period_samples, **mon}
    with open(os.path.join(out_dir, "replay_summary.json"), "x", encoding="utf-8") as f:
        json.dump(summ, f, indent=1, default=str)
    return summ
