"""Deterministic real-time replay of a recorded v2 run through the v3 monitoring path (Phase 008S).  SIMULATION:
no hardware; the recording is opened read-only.

ReplayStream delivers the recorded iq_<rx>.u8 bytes on the recorded callback timeline, rebased to now (and tiled
`cycles` times, each cycle shifted by the recording's sample-time length, for sustained load).  It exposes the
AsyncStream attributes the spool uses (iq, bytes, n_cb, cb_bytes, cb_time).  A producer thread pushes, at the moment
the engine hook would fire (the start of each window's last slot), the same descriptor engine_v3.WindowEvents.offer
builds, reconstructed from the run's slots_v2.jsonl and tuning histories.  Spooler, LiveSupervisor and accounting
are the production classes.  run_replay returns the delivery accounting, timing and resource figures."""
import json
import os
import threading
import time

import numpy as np

from . import engine_v3 as E3
from . import live_monitor as LM
from . import spool_v3 as SP


class _TiledIQ:
    """Cycle c occupies bytes [c * shift, c * shift + len(recording)); the gap up to the next cycle never appears
    in the timeline, so no read can reach it (a read that would is refused by the view's byte count)."""

    def __init__(self, mm, shift_bytes):
        self.mm, self.shift = mm, shift_bytes

    def __getitem__(self, sl):
        b0, b1 = sl.start, sl.stop
        c = b0 // self.shift
        if (b1 - 1) // self.shift != c or b1 - c * self.shift > len(self.mm):
            raise IndexError("replay read crosses a cycle boundary")
        return self.mm[b0 - c * self.shift:b1 - c * self.shift]


class ReplayStream:
    def __init__(self, iq_path, timeline_path, rate, t_shift, cycles=1, period_samples=None):
        """period_samples: one common cycle length for ALL receivers of a run (time shift = samples / rate), so
        every receiver's host-time/sample-time relation and the descriptors move together."""
        mm = np.memmap(iq_path, np.uint8, "r")
        z = np.load(timeline_path)
        cb_b, cb_t = z["cb_bytes"].astype(np.int64), z["cb_time"].astype(float)
        self.period_samples = int(period_samples or len(mm) // 2)
        self.period_s = self.period_samples / rate
        shift = 2 * self.period_samples
        self.cb_bytes = np.concatenate([cb_b + c * shift for c in range(cycles)])
        self.cb_time = np.concatenate([cb_t + t_shift + c * self.period_s for c in range(cycles)])
        self.iq = _TiledIQ(mm, shift)
        self.n_cb, self.bytes, self.total_bytes = 0, 0, len(mm)
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        for i, t in enumerate(self.cb_time):
            while not self._stop.is_set():
                d = t - time.perf_counter()
                if d <= 0:
                    break
                time.sleep(min(d, 0.002))
            if self._stop.is_set():
                return
            self.bytes = int(self.cb_bytes[i])
            self.n_cb = i + 1

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()
        self._t.join(2)


def descriptors(run_dir):
    """Per-window descriptors as engine_v3.WindowEvents.offer would build them (recorded times)."""
    slots = [json.loads(x) for x in open(os.path.join(run_dir, "slots_v2.jsonl"), encoding="utf-8")]
    meta = json.load(open(os.path.join(run_dir, "run_v2.json"), encoding="utf-8"))
    hist = {r: [json.loads(x) for x in open(os.path.join(run_dir, f"tuning_history_{r}.jsonl"), encoding="utf-8")]
            for r in meta["roles"]}
    wins = {}
    for s in slots:
        wins.setdefault(s["window"], []).append(s)
    out = []
    for k, ss in sorted(wins.items()):
        rx = ss[0]["rx"]
        out.append({"window": k, "rx": rx, "center_hz": ss[0]["center_hz"], "t_window_end": ss[-1]["t_end"],
                    "t_hook": ss[-1]["t_start"],
                    "slots": [{"seq": s["seq"], "pass": s["pass"], "pos_index": s["pos_index"], "freq_hz": s["freq_hz"],
                               "offset_hz": s["offset_hz"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in ss],
                    "driver": {"status": ss[0]["driver_status"],
                               "attempts": ss[0]["attempts"], "ready_at": ss[0]["ready_at"],
                               "history": [h for h in hist[rx] if h["window"] == k]}})
    return out, meta


def _shift(d, dt, cycle):
    e = json.loads(json.dumps(d))
    e["cycle"] = cycle
    for key in ("t_window_end", "t_hook"):
        e[key] += dt
    if e["driver"]["ready_at"] is not None:
        e["driver"]["ready_at"] += dt
    for s in e["slots"]:
        s["t_start"] += dt
        s["t_end"] += dt
    for h in e["driver"]["history"]:
        for key in ("t_start", "t_end", "deadline", "ready_if_ok"):
            if h.get(key) is not None:
                h[key] += dt
    return e


def run_replay(run_dir, out_dir, cycles=1, deque_maxlen=64, queue_maxsize=32, max_restarts=2, crash_mode=None,
               crash_after=None, delay_s=0.0, budget_bytes=2_000_000_000, corrupt_hook=None, lead_s=0.5,
               lookahead_s=SP.LOOKAHEAD_S):
    desc, meta = descriptors(run_dir)
    rate, roles = meta["rate"], meta["roles"]
    t_ref = min(float(np.load(os.path.join(run_dir, f"timeline_{r}.npz"))["cb_time"][0]) for r in roles)
    t_base = time.perf_counter() + lead_s + 3.0                          # room for the worker to start
    period_samples = max(os.path.getsize(os.path.join(run_dir, f"iq_{r}.u8")) // 2 for r in roles) + rate  # +1 s gap
    streams = {r: ReplayStream(os.path.join(run_dir, f"iq_{r}.u8"), os.path.join(run_dir, f"timeline_{r}.npz"), rate,
                               t_base - t_ref, cycles, period_samples) for r in roles}
    period = streams[roles[0]].period_s
    views = {r: SP.ArrayStreamView(s) for r, s in streams.items()}
    os.makedirs(out_dir, exist_ok=False)
    events = E3.WindowEvents(deque_maxlen)
    sup = LM.LiveSupervisor(os.path.join(out_dir, "live"), rate, queue_maxsize, max_restarts, crash_mode, crash_after, delay_s)
    sup.start()
    spool = SP.Spooler(events, views, rate, os.path.join(out_dir, "spool"), q=sup.q,
                       worker_available=sup.worker_available, budget_bytes=budget_bytes, corrupt_hook=corrupt_hook,
                       lookahead_s=lookahead_s)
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
        e = _shift(d, t_base - t_ref + c * period, c)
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
    left = spool.close(30.0)
    undelivered = sup.stop(30.0)
    slots_all = [(c, s["seq"], d["window"], d["rx"]) for c in range(cycles) for d in desc for s in d["slots"]]
    sched_n = meta.get("planned_slots") or len(slots_all)
    status, acc = LM.account(slots_all, spool.log, list(events.evicted), [(d.get("cycle", 0), d["window"]) for d in left],
                             undelivered, os.path.join(out_dir, "live"), {(c, q) for c, q, _, _ in slots_all})
    with open(os.path.join(out_dir, "live", "slot_delivery.jsonl"), "x", encoding="utf-8") as f:
        f.writelines(json.dumps(v) + "\n" for _, v in sorted(status.items()))
    recs, _, _, _, _ = LM.read_committed(os.path.join(out_dir, "live"))
    lat = sorted(r["delivery"]["latency_s"] for r in recs.values())
    summ = {"run_dir_name": os.path.basename(os.path.normpath(run_dir)), "cycles": cycles, "rate": rate,
            "dwell_s": meta["dwell"], "slots_scheduled_per_cycle": sched_n, "period_s": period,
            "producer_s": t_prod_end - t_base, "producer_lateness_ms_max": 1e3 * max(lateness),
            "push_us_max": 1e6 * max(push_s), "push_us_median": 1e6 * float(np.median(push_s)),
            "events": events.stats(), "spool": spool.stats(), "worker_events": sup.events, "restarts": sup.restarts,
            "queue_depth_max": max((x for _, x in sup.depth), default=None), "queue_maxsize": queue_maxsize,
            "latency_s": {"median": lat[len(lat) // 2] if lat else None,
                          "p95": float(np.percentile(lat, 95)) if lat else None, "max": lat[-1] if lat else None},
            "sample_shift_per_cycle": period_samples, **acc}
    with open(os.path.join(out_dir, "replay_summary.json"), "x", encoding="utf-8") as f:
        json.dump(summ, f, indent=1, default=str)
    return summ
