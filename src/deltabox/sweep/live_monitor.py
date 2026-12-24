"""Live frequency-aware monitoring worker for the hybrid sweep v3 (Phase 008S).  SOFTWARE ONLY so far.

The worker is a separate spawned process at below-normal priority.  It takes spool messages (spool_v3) from a
bounded queue, verifies the spool file's sha256, and writes one PROVISIONAL record per slot.  It never reads the
primary recording, never writes outside its output directory, and never marks anything verified:
  state_live      DRIVER_OK_RF_PENDING (driver OK and ready at the slot) | RETUNE_FAILED | NOT_READY
  quality_live    LIVE_MEASURED | LIVE_DC | LIVE_SAMPLE_LOSS | LIVE_RECEIVER_FLOOR | LIVE_NOT_READY |
                  LIVE_RETUNE_FAILED | LIVE_DATA_UNAVAILABLE | LIVE_SPOOL_MISMATCH | LIVE_SPOOL_MISSING
  verified        False, always (RF confirmation needs the post-run band map)
  baseline_eligible False, always (only reconcile_v3 output can be eligible)
Measurements: obs_stream.measure_fast (the 008P definitions; 008Q-equivalent) on LIVE_MEASURED and LIVE_DC slots.

Per message the worker appends START to worker_ledger.jsonl, then all the window's records in ONE write, then DONE.
Records of a window without DONE are uncommitted (an interrupted write leaves at most a partial last line, which
readers skip).  The LiveSupervisor starts the worker (waits for its ready event), restarts it after a crash within
max_restarts, reports worker_available() to the spool, and shuts it down with a sentinel and a deadline."""
import hashlib
import json
import multiprocessing as mp
import os
import queue
import threading
import time

import numpy as np

from . import health as HE
from . import obs_stream as OS

SCHEMA = "deltabox.sweep.live_obs/1"
VERSION = "live_monitor/1"


def classify_live(slot, drv, rng, raw, loss_ms):
    if drv.get("status") != "OK":
        return "RETUNE_FAILED", "LIVE_RETUNE_FAILED", None
    ra = drv.get("ready_at")
    if ra is None or ra > slot["t_start"]:
        return "NOT_READY", "LIVE_NOT_READY", None
    if rng is None or raw is None:
        return "DRIVER_OK_RF_PENDING", "LIVE_DATA_UNAVAILABLE", None
    st = HE.raw_stats(raw)
    if HE.is_floor(st):
        return "DRIVER_OK_RF_PENDING", "LIVE_RECEIVER_FLOOR", st
    if loss_ms:
        return "DRIVER_OK_RF_PENDING", "LIVE_SAMPLE_LOSS", st
    if slot["offset_hz"] == 0:
        return "DRIVER_OK_RF_PENDING", "LIVE_DC", st
    return "DRIVER_OK_RF_PENDING", "LIVE_MEASURED", st


def live_records(msg, rate, cycle=0):
    d = msg["descriptor"]
    data, integrity = None, "SPOOL_OK"
    try:
        with open(msg["spool_path"], "rb") as f:
            b = f.read()
        if hashlib.sha256(b).hexdigest() != msg["sha256"]:
            integrity = "SPOOL_MISMATCH"
        else:
            data = np.frombuffer(b, np.uint8)
    except OSError:
        integrity = "SPOOL_MISSING"
    recs = []
    for s in d["slots"]:
        rng = msg["ranges"].get(s["seq"])
        raw = None
        if data is not None and rng is not None:
            lo, hi = 2 * rng[0] - msg["byte_offset"], 2 * rng[1] - msg["byte_offset"]
            raw = data[lo:hi] if 0 <= lo and hi <= len(data) else None
        loss = (msg["provisional_loss_ms"] or {}).get(s["seq"], [])
        if integrity != "SPOOL_OK":
            state, q, st = (("DRIVER_OK_RF_PENDING" if d["driver"].get("status") == "OK" else "RETUNE_FAILED"),
                            "LIVE_" + integrity, None)
        else:
            state, q, st = classify_live(s, d["driver"], rng, raw, loss)
        m = OS.measure_fast(raw, s["offset_hz"], rate, s["seq"]) if q in ("LIVE_MEASURED", "LIVE_DC") else None
        recs.append({"schema": SCHEMA, "cycle": cycle, "seq": s["seq"], "window": d["window"], "rx": d["rx"],
                     "requested_hz": s["freq_hz"], "center_hz": d["center_hz"], "offset_hz": s["offset_hz"],
                     "pass_index": s["pass"], "readback_hz": (d["driver"]["history"][-1]["readback_hz"]
                                                              if d["driver"].get("history") else None),
                     "driver_status": d["driver"].get("status"), "state_live": state, "quality_live": q,
                     "sample_range": list(rng) if rng is not None else None, "provisional_loss_ms": loss,
                     "spool_integrity": integrity, "adc": ({k: st[k] for k in ("rms", "clip_frac", "mid_pct", "unique_values")}
                                                           if st else None),
                     "measurement": m, "verified": False, "baseline_eligible": False, "provisional": True})
    return recs


def _terminate_partial_line(p):
    """A predecessor that died mid-write may have left a partial last line: end it, so it stays one isolated
    unreadable line instead of corrupting the first record this incarnation appends."""
    if os.path.exists(p) and os.path.getsize(p):
        with open(p, "rb+") as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")


def worker_main(q, out_dir, rate, incarnation, ready, crash_mode=None, crash_after=None, delay_s=0.0):
    try:
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if hasattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS") else 10)
    except Exception:
        pass
    for n in ("worker_ledger.jsonl", "live_observations.jsonl"):
        _terminate_partial_line(os.path.join(out_dir, n))
    led = open(os.path.join(out_dir, "worker_ledger.jsonl"), "a", encoding="utf-8")
    obs = open(os.path.join(out_dir, "live_observations.jsonl"), "a", encoding="utf-8")
    led.write(json.dumps({"event": "WORKER_START", "incarnation": incarnation, "pid": os.getpid(), "t": time.perf_counter()}) + "\n")
    led.flush()
    ready.set()
    done = 0
    while True:
        msg = q.get()
        if msg is None:
            break
        cycle = msg.get("cycle", 0)
        k = msg["descriptor"]["window"]
        t_deq = time.perf_counter()
        led.write(json.dumps({"event": "START", "cycle": cycle, "window": k, "incarnation": incarnation, "t": t_deq}) + "\n")
        led.flush()
        crash_now = crash_after is not None and done >= crash_after
        if crash_now and crash_mode == "before_write":
            os._exit(3)
        if delay_s:
            time.sleep(delay_s)
        recs = live_records(msg, rate, cycle)
        t_done = time.perf_counter()
        for r in recs:
            r["delivery"] = {"t_window_end": msg["descriptor"]["t_window_end"], "t_offer": msg["t_offer"],
                             "t_dequeued": t_deq, "t_done": t_done, "latency_s": t_done - msg["descriptor"]["t_window_end"],
                             "incarnation": incarnation}
        payload = "".join(json.dumps(r) + "\n" for r in recs)
        if crash_now and crash_mode == "mid_write":
            obs.write(payload[:len(payload) // 2])          # an interrupted write: a partial record set
            obs.flush()
            os._exit(4)
        obs.write(payload)
        obs.flush()
        led.write(json.dumps({"event": "DONE", "cycle": cycle, "window": k, "n": len(recs), "t": time.perf_counter()}) + "\n")
        led.flush()
        done += 1
    led.write(json.dumps({"event": "WORKER_STOP", "incarnation": incarnation, "t": time.perf_counter()}) + "\n")
    led.close()
    obs.close()


class LiveSupervisor:
    def __init__(self, out_dir, rate, maxsize=32, max_restarts=2, crash_mode=None, crash_after=None, delay_s=0.0):
        os.makedirs(out_dir, exist_ok=False)
        self.out_dir, self.rate = out_dir, rate
        self.ctx = mp.get_context("spawn")
        self.q = self.ctx.Queue(maxsize=maxsize)
        self.maxsize, self.max_restarts = maxsize, max_restarts
        self.crash_mode, self.crash_after, self.delay_s = crash_mode, crash_after, delay_s
        self.proc, self.incarnation, self.restarts, self.events = None, 0, 0, []
        self.depth, self.resources = [], []          # resources: (t, pid, cpu_s, rss_bytes) every ~0.5 s
        self._stop = threading.Event()
        self._watch = None

    def _start_worker(self, inject):
        ready = self.ctx.Event()
        self.incarnation += 1
        args = (self.q, self.out_dir, self.rate, self.incarnation, ready) + \
            ((self.crash_mode, self.crash_after, self.delay_s) if inject else (None, None, self.delay_s))
        self.proc = self.ctx.Process(target=worker_main, args=args, daemon=True)
        t0 = time.perf_counter()
        self.proc.start()
        while not ready.wait(0.05):
            if not self.proc.is_alive() or time.perf_counter() - t0 > 60:
                self.events.append({"event": "worker_start_failed", "exitcode": self.proc.exitcode, "t": time.perf_counter()})
                return False
        self.events.append({"event": "worker_started", "incarnation": self.incarnation, "pid": self.proc.pid,
                            "startup_s": time.perf_counter() - t0, "t": time.perf_counter()})
        return True

    def start(self):
        ok = self._start_worker(inject=True)
        self._watch = threading.Thread(target=self._watch_loop, daemon=True)
        self._watch.start()
        return ok

    def _watch_loop(self):
        while not self._stop.is_set():
            p = self.proc
            if p is not None and not p.is_alive() and p.exitcode not in (0, None):
                self.events.append({"event": "worker_died", "incarnation": self.incarnation, "exitcode": p.exitcode,
                                    "t": time.perf_counter()})
                if self.restarts < self.max_restarts:
                    self.restarts += 1
                    self._start_worker(inject=False)
                else:
                    self.events.append({"event": "restart_limit_reached", "t": time.perf_counter()})
                    self.proc = None
                    return
            try:
                self.depth.append((time.perf_counter(), self.q.qsize()))
            except NotImplementedError:
                pass
            if p is not None and p.is_alive() and (not self.resources or time.perf_counter() - self.resources[-1][0] >= 0.5):
                try:
                    import psutil
                    ps = psutil.Process(p.pid)
                    ct = ps.cpu_times()
                    self.resources.append((time.perf_counter(), p.pid, ct.user + ct.system, ps.memory_info().rss))
                except Exception:
                    pass
            time.sleep(0.02)

    def worker_available(self):
        """False only once the restart limit is spent and no worker is alive: no worker will ever take messages."""
        return not (self.restarts >= self.max_restarts and (self.proc is None or not self.proc.is_alive())
                    and any(e["event"] in ("worker_died", "worker_start_failed") for e in self.events))

    def stop(self, timeout_s=30.0):
        t_lim = time.perf_counter() + timeout_s
        while time.perf_counter() < t_lim:
            p = self.proc
            if p is not None and p.is_alive():
                try:
                    self.q.put(None, timeout=0.2)
                    break
                except queue.Full:
                    continue
            elif not self.worker_available() or p is None:
                break
            time.sleep(0.05)
        p = self.proc
        if p is not None:
            p.join(max(0.0, t_lim - time.perf_counter()))
            if p.is_alive():
                p.terminate()
                self.events.append({"event": "worker_terminated_at_shutdown", "t": time.perf_counter()})
        self._stop.set()
        if self._watch:
            self._watch.join(2)
        left = []
        while True:
            try:
                it = self.q.get_nowait()
            except (queue.Empty, OSError, ValueError):
                break
            if it is not None:
                left.append((it.get("cycle", 0), it["descriptor"]["window"]))
        self.q.close()
        return left


# ---------------------------------------------------------------------------------------------- delivery accounting
def resource_summary(resources):
    """Worker CPU (fraction of one core, per incarnation, summed) and peak RSS from LiveSupervisor.resources."""
    by = {}
    for t, pid, cpu, rss in resources:
        by.setdefault(pid, []).append((t, cpu, rss))
    cpu = sum(v[-1][1] - v[0][1] for v in by.values())
    span = sum(v[-1][0] - v[0][0] for v in by.values())
    return {"worker_cpu_mean_fraction": cpu / span if span > 0 else None,
            "worker_rss_max_mb": max((r for v in by.values() for _, _, r in v), default=0) / 2**20,
            "samples": len(resources)}


def read_committed(out_dir):
    """(committed records keyed by (cycle, seq), started-not-done windows, corrupt line count)."""
    led_p, obs_p = os.path.join(out_dir, "worker_ledger.jsonl"), os.path.join(out_dir, "live_observations.jsonl")
    led = [json.loads(x) for x in open(led_p, encoding="utf-8") if x.strip()] if os.path.exists(led_p) else []
    done = {(r["cycle"], r["window"]) for r in led if r["event"] == "DONE"}
    started = {(r["cycle"], r["window"]) for r in led if r["event"] == "START"}
    recs, corrupt, uncommitted = {}, 0, 0
    if os.path.exists(obs_p):
        for ln in open(obs_p, encoding="utf-8"):
            try:
                r = json.loads(ln)
            except ValueError:
                corrupt += 1
                continue
            if (r["cycle"], r["window"]) in done:
                recs[(r["cycle"], r["seq"])] = r
            else:
                uncommitted += 1
    return recs, started - done, corrupt, uncommitted, led


def account(schedule, spool_log, evicted, unspooled, undelivered, out_dir, executed):
    """schedule: [(cycle, seq, window, rx)]; executed: set of (cycle, seq) the engine ran.
    Returns per-slot delivery status (exactly one each) and counts."""
    recs, interrupted, corrupt, uncommitted, led = read_committed(out_dir)
    sp = {(r.get("cycle", 0), r["window"]): r for r in spool_log}
    ev = {(c, w) for c, w in evicted}
    un = {(c, w) for c, w in unspooled}
    ud = set(undelivered)
    status = {}
    for c, seq, w, rx in schedule:
        key = (c, w)
        if (c, seq) not in executed:
            st = "NOT_EXECUTED"
        elif (c, seq) in recs:
            st = "OBSERVED"
        elif key in ev:
            st = "EVICTED_BEFORE_SPOOL"
        elif key in un:
            st = "NOT_SPOOLED_AT_SHUTDOWN"
        elif key in sp and sp[key]["status"] != "OFFERED":
            st = sp[key]["status"]
        elif key in interrupted:
            st = "INTERRUPTED_WORKER_CRASH"
        elif key in ud:
            st = "UNDELIVERED_AT_SHUTDOWN"
        else:
            st = "UNACCOUNTED"                                  # must not happen; reported, never hidden
        status[(c, seq)] = {"cycle": c, "seq": seq, "window": w, "rx": rx, "status": st}
    counts = {}
    for v in status.values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    measured = sum(1 for k, r in recs.items() if r["measurement"] is not None)
    return status, {"delivery_counts": counts, "scheduled": len(schedule), "observed": counts.get("OBSERVED", 0),
                    "observed_with_measurement": measured, "corrupt_lines_skipped": corrupt,
                    "uncommitted_records_skipped": uncommitted, "accounting_complete": "UNACCOUNTED" not in counts,
                    "observation_loss_slots": len(schedule) - counts.get("OBSERVED", 0) - counts.get("NOT_EXECUTED", 0)}
