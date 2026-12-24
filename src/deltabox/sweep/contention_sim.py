"""Acquisition-path contention simulation for the hybrid sweep monitoring paths (Phase 008U).  SIMULATION ONLY:
no receiver is opened; results are not hardware results.

Why 008S simulation missed the 008T failure: sweep.sim.SimStream records an IDEAL callback time (t_due + 0.5 ms)
whatever the host does, and runs a few seconds only, so neither a delayed callback nor per-window work growing with
the recording could appear.  CallbackStream reproduces the part of streaming.AsyncStream that matters for timing:
  - one "USB" thread per receiver; transfer k completes at its ideal time T_k = t0 + (k + 1) * buf_len / 2 / rate
    (plus upstream sample loss); the thread sleeps with the GIL released, then must re-acquire the GIL to run the
    callback, as librtlsdr's native thread must (PyGILState_Ensure) for the ctypes callback
  - the callback body is AsyncStream._callback's: timestamp perf_counter() FIRST, memmove into the buffer, append
    cb_bytes / cb_time; so GIL waits show up in cb_time exactly as on hardware
  - libusb keeps buf_num transfers in flight: a callback more than buf_num transfers behind its ideal time is a
    lost transfer (overflow count), as a real host would lose samples
  - preroll_s: the timeline already holds preroll_s seconds of earlier callbacks (a long recording) at start
  - injected faults: delayed callbacks [(t_s, delay_s)], upstream sample loss [(t_s, samples)]
  - IQ: a recorded byte source tiled into a ring buffer (iq[b0:b1] addresses absolute byte offsets)
run_session runs `sweeps` consecutive 402-slot hybrid sweeps (hybrid_v2.plan_sweep, engine_v3.run_engine_v3 with
sim.SimLib tuners) on two CallbackStreams with monitoring off, v3 (spool_v3 / live_monitor) or v4 (spool_v4 /
live_monitor_v4), and returns timing, callback, spool, queue, worker and accounting metrics.
substitute (v3 only, mechanism tests): replace spool_v3.provisional_loss with an operation of the same duration:
'sleep' (no CPU, no GIL), 'nogil_cpu' (hashlib over a buffer: CPU with the GIL released), 'python_cpu' (a Python
busy loop: CPU holding the GIL), 'none' (skip it)."""
import hashlib
import json
import multiprocessing as mp
import os
import sys
import threading
import time

import numpy as np

from . import engine_v3 as E3
from . import hybrid_v2 as H
from . import hybrid_v3 as H3
from . import hybrid_v4 as H4
from . import live_monitor as LM
from . import live_monitor_v4 as LM4
from . import sim
from . import spool_v3 as SP
from . import spool_v4 as SP4

VERSION = "contention_sim/1"
RATE = 1_024_000


class _RingIQ:
    def __init__(self, n):
        self.buf = np.zeros(n, np.uint8)
        self.n = n

    def write(self, b, src):
        i, L = b % self.n, len(src)
        k = min(L, self.n - i)
        self.buf[i:i + k] = src[:k]
        if k < L:
            self.buf[:L - k] = src[k:]

    def __getitem__(self, sl):
        b0, b1 = sl.start, sl.stop
        if b1 - b0 > self.n:
            raise IndexError("read longer than the ring")
        i = b0 % self.n
        if i + (b1 - b0) <= self.n:
            return self.buf[i:i + b1 - b0]
        return np.concatenate([self.buf[i:], self.buf[:b1 - b0 - (self.n - i)]])


class CallbackStream:
    def __init__(self, source, rate=RATE, buf_len=16384, buf_num=32, max_seconds=30.0, preroll_s=0.0,
                 ring_bytes=64 * 2**20, delays=None, drops=None):
        self.rate, self.buf_len, self.buf_num = rate, buf_len, buf_num
        self.src = source
        self.ring = _RingIQ(ring_bytes)
        self.iq = self.ring
        self.cb_s = buf_len / 2 / rate
        self.n_pre = int(preroll_s / self.cb_s)
        nmax = self.n_pre + int(max_seconds / self.cb_s) + 16
        self.cb_bytes = np.zeros(nmax, np.int64)
        self.cb_time = np.zeros(nmax, np.float64)
        self.cb_ideal = np.zeros(nmax, np.float64)
        self.n_cb, self.bytes = 0, 0
        self.delays = sorted(delays or [])
        self.drops = sorted(drops or [])
        self.overflow, self.rc, self.lost_transfers, self.lost_samples = False, 0, 0, 0
        self.cb_max_s, self.preroll_s = 0.0, preroll_s
        self._stop = threading.Event()
        self._t = None

    def _callback(self, k, t_ideal):               # AsyncStream._callback's order: time first, copy, append
        now = time.perf_counter()
        b = self.bytes
        if self.n_cb >= len(self.cb_time):
            self.overflow = True
            self._stop.set()
            return
        off = (b // self.buf_len * self.buf_len) % len(self.src)
        self.ring.write(b, self.src[off:off + self.buf_len] if off + self.buf_len <= len(self.src) else self.src[:self.buf_len])
        self.bytes = b + self.buf_len
        self.cb_bytes[self.n_cb] = self.bytes
        self.cb_time[self.n_cb] = now
        self.cb_ideal[self.n_cb] = t_ideal
        self.n_cb += 1
        d = time.perf_counter() - now
        if d > self.cb_max_s:
            self.cb_max_s = d

    def _run(self):
        k, t0 = 0, self.t0
        delays, drops = list(self.delays), list(self.drops)
        while not self._stop.is_set():
            t_rel = k * self.cb_s
            while drops and t_rel >= drops[0][0]:
                self.lost_samples += drops.pop(0)[1]
            t_ideal = t0 + (k + 1) * self.cb_s + self.lost_samples / self.rate
            extra = 0.0
            while delays and t_rel >= delays[0][0]:
                extra += delays.pop(0)[1]
            d = t_ideal + extra - time.perf_counter()
            if d > 0:
                time.sleep(d)                        # GIL released; re-acquired to run the callback
            if time.perf_counter() - t_ideal > self.buf_num * self.cb_s:
                self.lost_transfers += 1             # libusb ran out of transfers: these samples are gone
                self.lost_samples += self.buf_len // 2
                k += 1
                continue
            self._callback(k, t_ideal)
            k += 1

    def start(self):
        now = time.perf_counter()
        if self.n_pre:                              # an already-long recording: ideal earlier callbacks
            i = np.arange(self.n_pre)
            self.cb_time[:self.n_pre] = now - (self.n_pre - i) * self.cb_s
            self.cb_ideal[:self.n_pre] = self.cb_time[:self.n_pre]
            self.cb_bytes[:self.n_pre] = (i + 1) * self.buf_len
            self.n_cb, self.bytes = self.n_pre, self.n_pre * self.buf_len
        self.t0 = now                                # live transfers continue the byte count from here
        self._t = threading.Thread(target=self._run, daemon=True, name="usb-sim")
        self._t.start()
        while self.n_cb == self.n_pre:
            time.sleep(0.001)

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._t:
            self._t.join(timeout)

    def timeline(self):
        n = self.n_cb
        return self.cb_bytes[:n].copy(), self.cb_time[:n].copy()

    def iq_bytes(self):
        return self.ring.buf[:self.bytes].copy() if self.n_pre == 0 and self.bytes <= self.ring.n else np.zeros(0, np.uint8)

    def throughput_ratio(self, skip_s=0.5):
        b, t = self.timeline()
        b, t = b[self.n_pre:], t[self.n_pre:]
        m = t > t[0] + skip_s if len(t) else t
        if len(t) == 0 or m.sum() < 2:
            return None
        return float((b[m][-1] - b[m][0]) / 2 / self.rate / (t[m][-1] - t[m][0]))


# ---------------------------------------------------------------------------------------------- v3 instrumentation
class _Timed:
    def __init__(self):
        self.rows = []


def _instrument_v3(substitute, per_cb_s, nogil_bytes_per_s):
    """Wrap spool_v3's module functions (this process only) to time them; optionally substitute provisional_loss."""
    rec = _Timed()
    orig_r, orig_p, orig_tl = SP.slot_ranges, SP.provisional_loss, SP.ArrayStreamView.timeline
    blob = np.zeros(64 * 2**20, np.uint8)

    def ranges(b, t, rate, slots):
        p0 = time.perf_counter()
        out = orig_r(b, t, rate, slots)
        rec.rows.append(("ranges", len(t), 1e3 * (time.perf_counter() - p0)))
        return out

    def prov(b, t, rate, slots):
        p0 = time.perf_counter()
        dur = per_cb_s * len(t)
        if substitute is None:
            out = orig_p(b, t, rate, slots)
        else:
            out = {s["seq"]: [] for s in slots}
            if substitute == "sleep":
                time.sleep(dur)
            elif substitute == "python_cpu":
                end = time.perf_counter() + dur
                while time.perf_counter() < end:
                    pass
            elif substitute == "nogil_cpu":
                left = int(dur * nogil_bytes_per_s)
                while left > 0:
                    k = min(left, len(blob))
                    hashlib.sha256(memoryview(blob)[:k]).digest()
                    left -= k
        rec.rows.append(("provisional", len(t), 1e3 * (time.perf_counter() - p0)))
        return out

    def tl(self):
        p0 = time.perf_counter()
        out = orig_tl(self)
        rec.rows.append(("timeline_copy", len(out[1]), 1e3 * (time.perf_counter() - p0)))
        return out
    SP.slot_ranges, SP.provisional_loss, SP.ArrayStreamView.timeline = ranges, prov, tl

    def restore():
        SP.slot_ranges, SP.provisional_loss, SP.ArrayStreamView.timeline = orig_r, orig_p, orig_tl
    return rec, restore


class _CycleEvents3(E3.WindowEvents):
    cycle = 0

    def push(self, d):
        d["cycle"] = self.cycle
        super().push(d)


def _hog(stop):
    while not stop.is_set():
        for _ in range(100000):
            pass


class _ProcSampler(threading.Thread):
    def __init__(self, period=0.5):
        super().__init__(daemon=True)
        import psutil
        self.p, self.period, self.rows = psutil.Process(), period, []
        self.stop_ev = threading.Event()

    def run(self):
        self.p.cpu_percent(None)
        while not self.stop_ev.wait(self.period):
            self.rows.append((time.perf_counter(), self.p.cpu_percent(None), self.p.memory_info().rss))


def calibrate(seconds=0.3):
    """Per-callback cost of attribution_v2.localise_steps and hashlib throughput on this host."""
    from . import attribution_v2 as AV
    n = 4000
    t = np.arange(n) * 0.008
    b = (np.arange(n) + 1) * 16384
    p0 = time.perf_counter()
    AV.localise_steps(b, t, RATE)
    per_cb = (time.perf_counter() - p0) / n
    blob = np.zeros(32 * 2**20, np.uint8)
    p0 = time.perf_counter()
    hashlib.sha256(memoryview(blob)).digest()
    return {"localise_steps_s_per_callback": per_cb, "sha256_bytes_per_s": len(blob) / (time.perf_counter() - p0)}


def _gaps(st, t_lo, t_hi):
    n = st.n_cb
    t = st.cb_time[st.n_pre:n]
    ideal = st.cb_ideal[st.n_pre:n]
    m = (t >= t_lo) & (t <= t_hi)
    g = np.diff(t[m]) * 1e3 if m.sum() > 1 else np.zeros(0)
    late = (t[m] - ideal[m]) * 1e3
    return {"gap_ms_max": float(g.max()) if len(g) else None, "gap_ms_p999": float(np.percentile(g, 99.9)) if len(g) else None,
            "late_ms_p99": float(np.percentile(late, 99)) if len(late) else None,
            "late_ms_max": float(late.max()) if len(late) else None, "callbacks": int(m.sum())}


def run_session(mode, out_dir, source, sweeps=1, preroll_s=0.0, dwell=0.025, faults=None, delays=None, drops=None,
                hogs=0, io_delay_s=0.0, worker_delay_s=0.0, crash_mode=None, crash_after=None, queue_maxsize=32,
                deque_maxlen=64, switch_interval=None, substitute=None, calib=None, max_restarts=2,
                gap_between_s=0.3, keep_timelines=False):
    """mode: off | v3 | v4.  Returns a metrics dict (also written to out_dir/session_summary.json)."""
    os.makedirs(out_dir, exist_ok=False)
    calib = calib or calibrate()
    old_si = sys.getswitchinterval()
    if switch_interval:
        sys.setswitchinterval(switch_interval)
    hog_stop, hog_procs = None, []
    if hogs:
        ctx = mp.get_context("spawn")
        hog_stop = ctx.Event()
        hog_procs = [ctx.Process(target=_hog, args=(hog_stop,), daemon=True) for _ in range(hogs)]
        for p in hog_procs:
            p.start()
    restore = None
    rec3 = None
    plan, seq, wins = H.plan_sweep(rate=RATE)
    roles = ["S0", "S1"]
    lib = sim.SimLib(faults=faults or {})
    devs = [sim.SimDev(lib, 0), sim.SimDev(lib, 1)]
    log = sim.SimLog(lib)
    secs = sweeps * (len(seq) * dwell + 3.0) + 6.0
    sup = spool = events = None
    mon_dir = os.path.join(out_dir, "monitor")
    try:
        if mode in ("v3", "v4"):
            os.makedirs(mon_dir)
            Sup = LM.LiveSupervisor if mode == "v3" else LM4.LiveSupervisorV4
            sup = Sup(os.path.join(mon_dir, "live"), RATE, queue_maxsize, max_restarts, crash_mode, crash_after,
                      worker_delay_s)
            sup.start()
        streams = [CallbackStream(source, max_seconds=secs, preroll_s=preroll_s, delays=(delays or {}).get(i),
                                  drops=(drops or {}).get(i)) for i in range(2)]
        for s in streams:
            s.start()
        time.sleep(0.5)
        if mode == "v3":
            rec3, restore = _instrument_v3(substitute, calib["localise_steps_s_per_callback"], calib["sha256_bytes_per_s"])
            events = _CycleEvents3(deque_maxlen)
            views = {r: SP.view_for(s) for r, s in zip(roles, streams)}
            spool = SP.Spooler(events, views, RATE, os.path.join(mon_dir, "spool"), q=sup.q,
                               worker_available=sup.worker_available, budget_bytes=2_000_000_000)
        elif mode == "v4":
            events = SP4.WindowEventsV4(deque_maxlen)
            views = {r: SP4.view_for(s) for r, s in zip(roles, streams)}
            spool = SP4.Spooler4(events, views, RATE, os.path.join(mon_dir, "spool"), q=sup.q,
                                 worker_available=sup.worker_available, budget_bytes=2_000_000_000, io_delay_s=io_delay_s)
        if spool:
            spool.start()
        sampler = _ProcSampler()
        sampler.start()
        per_sweep, sched, executed, slot_rows = [], [], set(), []
        for c in range(sweeps):
            if events is not None:
                events.cycle = c
            lock = threading.Lock()
            workers = [E3.TunerWorkerV2(r, d, log, lock) for r, d in zip(roles, devs)]
            for w in workers:
                w.start()
            res = E3.run_engine_v3(workers, wins, dwell, pass_info=[(s[1], s[2]) for s in seq], start_delay_s=0.5,
                                   on_window_complete=events.offer if events is not None else None)
            for w in workers:
                w.q.put(None)
            for w in workers:
                w.done.wait(5)
            lat = [s["lateness_ms"] for s in res["slots"]]
            g = {r: _gaps(s, res["T0"], res["t_end"]) for r, s in zip(roles, streams)}
            per_sweep.append({"cycle": c, "slots": len(res["slots"]), "aborted": res["aborted"],
                              "lateness_ms_p50": float(np.percentile(lat, 50)), "lateness_ms_p99": float(np.percentile(lat, 99)),
                              "lateness_ms_max": float(max(lat)), "slots_over_2.6ms": int(sum(x > 2.6 for x in lat)),
                              "callback_gap_ms_max": max(v["gap_ms_max"] or 0 for v in g.values()),
                              "callback_late_ms_max": max(v["late_ms_max"] or 0 for v in g.values()),
                              "callbacks": g, "recording_s_at_end": preroll_s + (streams[0].n_cb - streams[0].n_pre) * streams[0].cb_s,
                              "failed_windows": res["failed_windows_known_live"],
                              "retune_rc_errors": sum(1 for w in workers for h in w.history if h.get("rc") not in (0, None))})
            rx_of = {s["window"]: s["rx"] for s in res["slots"]}
            sched += [(c, q, w, rx_of.get(w)) for _, q, w, _ in H3.schedule_of(wins)]
            executed |= {(c, s["seq"]) for s in res["slots"]}
            slot_rows += [{"cycle": c, "seq": s["seq"], "rx": s["rx"], "window": s["window"], "t_start": s["t_start"],
                           "t_end": s["t_end"]} for s in res["slots"]]
            time.sleep(gap_between_s)
        time.sleep(1.0)
        sampler.stop_ev.set()
        for s in streams:
            s.stop()
        for v in (views.values() if spool else []):
            v.stopped = True
        out = {"version": VERSION, "mode": mode, "sweeps": sweeps, "preroll_s": preroll_s, "dwell_s": dwell,
               "switch_interval_s": sys.getswitchinterval(), "substitute": substitute, "hogs": hogs,
               "io_delay_s": io_delay_s, "worker_delay_s": worker_delay_s, "crash": [crash_mode, crash_after],
               "faults": {str(k): v for k, v in (faults or {}).items()}, "delays": delays, "drops": drops,
               "calibration": calib, "per_sweep": per_sweep,
               "streams": [{"lost_transfers": s.lost_transfers, "lost_samples_total": s.lost_samples,
                            "callback_body_ms_max": 1e3 * s.cb_max_s, "n_cb": int(s.n_cb)} for s in streams],
               "sweep_process": {"cpu_pct_max": max((x[1] for x in sampler.rows), default=None),
                                 "rss_mb_max": max((x[2] for x in sampler.rows), default=0) / 2**20}}
        allat = [x for p in per_sweep for x in [p["lateness_ms_p99"]]]
        out["lateness_ms_p99_max_over_sweeps"] = max(allat)
        out["lateness_ms_max"] = max(p["lateness_ms_max"] for p in per_sweep)
        out["callback_gap_ms_max"] = max(p["callback_gap_ms_max"] for p in per_sweep)
        if spool:
            if mode == "v3":
                left = spool.close(30.0)
                undelivered = sup.stop(30.0)
                status, acc = LM.account(sched, spool.log, list(events.evicted), [(d.get("cycle", 0), d["window"]) for d in left],
                                         undelivered, os.path.join(mon_dir, "live"), executed)
                rows = rec3.rows
                work = {}
                for kind, n, ms in rows:
                    work.setdefault(kind, []).append((n, ms))
                out["spool_v3_work"] = {k: {"calls": len(v), "ms_max": max(m for _, m in v), "ms_sum": sum(m for _, m in v),
                                            "n_max": max(n for n, _ in v)} for k, v in work.items()}
                per_win = [r for r in spool.log]
                out["monitor"] = {"spool": spool.stats(), "events": events.stats(), **acc,
                                  "queue_depth_max": max((d for _, d in sup.depth), default=None),
                                  "worker_resources": LM.resource_summary(sup.resources), "restarts": sup.restarts,
                                  "worker_events": sup.events}
                lat = sorted(r["delivery"]["latency_s"] for r in LM.read_committed(os.path.join(mon_dir, "live"))[0].values())
                out["monitor"]["latency_s"] = {"p95": lat[int(0.95 * (len(lat) - 1))] if lat else None, "max": lat[-1] if lat else None}
                del per_win
            else:
                cfg = dict(H4.DEFAULT_MONITOR, out_dir=os.path.join(mon_dir, "live"), spool_close_timeout_s=30.0)
                out["monitor"] = H4.finish_monitor(cfg, spool, sup, events, executed, sched)
                w = [sum(r["cost_ms"].values()) for r in spool.log]
                out["spool_v4_work_ms"] = {"max": max(w, default=None), "median": float(np.median(w)) if w else None,
                                           "per_step_max": {k: max(r["cost_ms"].get(k, 0) for r in spool.log)
                                                            for k in ("slice_ms", "ranges_ms", "read_ms", "write_ms", "sha256_ms", "offer_ms")}}
            out["hook_ms_max"] = out["monitor"]["events"]["hook_ms_max"]
        if keep_timelines:
            with open(os.path.join(out_dir, "slots.json"), "x", encoding="utf-8") as f:
                json.dump(slot_rows, f)
            np.savez(os.path.join(out_dir, "timelines.npz"),
                     **{f"t{i}": s.cb_time[:s.n_cb] for i, s in enumerate(streams)},
                     **{f"b{i}": s.cb_bytes[:s.n_cb] for i, s in enumerate(streams)})
    finally:
        if restore:
            restore()
        sys.setswitchinterval(old_si)
        if hog_stop is not None:
            hog_stop.set()
            for p in hog_procs:
                p.join(5)
    with open(os.path.join(out_dir, "session_summary.json"), "x", encoding="utf-8") as f:
        json.dump(out, f, indent=1, default=str)
    return out
