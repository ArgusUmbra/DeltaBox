"""Live monitoring worker for the hybrid sweep v4 monitoring path (Phase 008U).  SOFTWARE ONLY so far.

live_monitor (008S) with two changes; record schema (deltabox.sweep.live_obs/1), classification, measurement,
ledger protocol (START / one write / DONE), crash injection, restart policy and delivery accounting are reused
unchanged (live_monitor.live_records, classify_live, read_committed, account):
  1 provisional sample loss is computed HERE, in the worker process, from the bounded timeline slice in each
    spool_v4 message (loss_bounded.bounded_steps; equal to attribution_v2.localise_steps on the whole timeline
    so far for every certified slot).  Each record carries provisional_loss_certified and loss_detection.  An
    uncertified slot gets quality_live LIVE_LOSS_UNCERTIFIED and no measurement (never shown as loss-free);
    loss_detection.certification says why (EXACT, TIE_AMBIGUOUS, SLICE_BOUNDARY, SHORT_SLICE, TOO_MANY).
  2 resource sampling moves out of the sweep process: the worker appends its own RES events (process CPU seconds,
    RSS) to the ledger at most every RES_PERIOD_S, and LiveSupervisorV4's watch thread no longer calls psutil.
    resources_from_ledger() turns them into the tuples live_monitor.resource_summary expects."""
import json
import os
import queue
import time

from . import live_monitor as LM
from . import loss_bounded as LB

VERSION = "live_monitor_v4/1"
RES_PERIOD_S = 0.5


def live_records_v4(msg, rate, cycle=0):
    d = msg["descriptor"]
    tl = msg["timeline"]
    flags, cert, _, diag = LB.bounded_steps(tl["cb_bytes"], tl["cb_time"], rate, tl["i0"], d["slots"])
    recs = LM.live_records({**msg, "provisional_loss_ms": flags}, rate, cycle)
    for r in recs:
        ok = cert[r["seq"]]
        r["provisional_loss_certified"] = ok
        r["loss_detection"] = {"version": LB.VERSION, "slice_i0": diag["i0"], "slice_len": diag["slice_len"],
                               "certification": diag["reason"][r["seq"]]}
        if not ok and r["quality_live"] in ("LIVE_MEASURED", "LIVE_DC", "LIVE_SAMPLE_LOSS"):
            r["quality_live"], r["measurement"] = "LIVE_LOSS_UNCERTIFIED", None
    return recs


def _res(led, incarnation):
    try:
        import psutil
        p = psutil.Process()
        ct, rss = p.cpu_times(), p.memory_info().rss
        led.write(json.dumps({"event": "RES", "incarnation": incarnation, "pid": os.getpid(), "t": time.perf_counter(),
                              "cpu_s": ct.user + ct.system, "rss": rss}) + "\n")
        led.flush()
    except Exception:
        pass


def worker_main_v4(q, out_dir, rate, incarnation, ready, crash_mode=None, crash_after=None, delay_s=0.0):
    try:
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if hasattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS") else 10)
    except Exception:
        pass
    for n in ("worker_ledger.jsonl", "live_observations.jsonl"):
        LM._terminate_partial_line(os.path.join(out_dir, n))
    led = open(os.path.join(out_dir, "worker_ledger.jsonl"), "a", encoding="utf-8")
    obs = open(os.path.join(out_dir, "live_observations.jsonl"), "a", encoding="utf-8")
    led.write(json.dumps({"event": "WORKER_START", "incarnation": incarnation, "pid": os.getpid(), "t": time.perf_counter()}) + "\n")
    led.flush()
    _res(led, incarnation)
    t_res = time.perf_counter()
    ready.set()
    done = 0
    while True:
        try:
            msg = q.get(timeout=RES_PERIOD_S)
        except queue.Empty:
            _res(led, incarnation)
            t_res = time.perf_counter()
            continue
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
        recs = live_records_v4(msg, rate, cycle)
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
        led.write(json.dumps({"event": "DONE", "cycle": cycle, "window": k, "n": len(recs), "t": time.perf_counter(),
                              "work_s": t_done - t_deq}) + "\n")
        led.flush()
        done += 1
        if time.perf_counter() - t_res >= RES_PERIOD_S:
            _res(led, incarnation)
            t_res = time.perf_counter()
    _res(led, incarnation)
    led.write(json.dumps({"event": "WORKER_STOP", "incarnation": incarnation, "t": time.perf_counter()}) + "\n")
    led.close()
    obs.close()


class LiveSupervisorV4(LM.LiveSupervisor):
    """live_monitor.LiveSupervisor running worker_main_v4; its watch thread does no psutil sampling."""

    def _start_worker(self, inject):
        ready = self.ctx.Event()
        self.incarnation += 1
        args = (self.q, self.out_dir, self.rate, self.incarnation, ready) + \
            ((self.crash_mode, self.crash_after, self.delay_s) if inject else (None, None, self.delay_s))
        self.proc = self.ctx.Process(target=worker_main_v4, args=args, daemon=True)
        t0 = time.perf_counter()
        self.proc.start()
        while not ready.wait(0.05):
            if not self.proc.is_alive() or time.perf_counter() - t0 > 60:
                self.events.append({"event": "worker_start_failed", "exitcode": self.proc.exitcode, "t": time.perf_counter()})
                return False
        self.events.append({"event": "worker_started", "incarnation": self.incarnation, "pid": self.proc.pid,
                            "startup_s": time.perf_counter() - t0, "t": time.perf_counter()})
        return True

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
            time.sleep(0.02)


def resources_from_ledger(out_dir):
    """[(t, pid, cpu_s, rss_bytes)] from the worker's own RES events (for live_monitor.resource_summary)."""
    p = os.path.join(out_dir, "worker_ledger.jsonl")
    out = []
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("event") == "RES":
                out.append((r["t"], r["pid"], r["cpu_s"], r["rss"]))
    return out


def worker_work_s(out_dir):
    p = os.path.join(out_dir, "worker_ledger.jsonl")
    out = []
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("event") == "DONE" and "work_s" in r:
                out.append(r["work_s"])
    return out
