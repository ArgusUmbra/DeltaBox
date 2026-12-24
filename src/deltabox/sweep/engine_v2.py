"""Hybrid sweep engine v2 (Phase 008J): verified retunes, bounded retries, explicit per-window driver state.

Separate from the frozen engine (sweep/engine.py, used by the frozen cli_hybrid), which is not modified, patched
or redirected.  The schedule is the frozen design: windows alternate between receivers (window k ->
workers[k % R]); the receiver that is not playing is commanded to its next window as soon as it finishes its
current one (advance scheduling); slots keep the plan's timing ("record": nothing is held, skipped or reordered).

What v2 adds:
  * every retune attempt is checked (return code, readback, driver messages: tuning.driver_outcome) and kept in
    an append-only attempt history with requested and reported frequency and timing;
  * a receiver is READY for a window only after a driver-OK attempt, at return + settle margin;
  * a retry starts only if a full worst-case retune plus settling still fits before the window's first slot
    (tuning.attempt_allowed); at most tuning.MAX_ATTEMPTS attempts per window;
  * a window whose retune did not succeed is RETUNE_FAILED at the driver layer; after such a failure the
    receiver's tuning is UNKNOWN (an interrupted i2c write leaves the tuner in an undefined state), and it is
    simply commanded again at its next window (recovery action logged);
  * abort when failures exceed predefined limits (consecutive failed windows, total failed windows, or both
    receivers failed on their latest window).
The driver layer never claims the RF frequency; RF attribution is done afterwards from the samples
(attribution_v2.py)."""
import math
import queue
import threading
import time

from . import tuning as TU

ABORT_CONSECUTIVE = 3          # consecutive failed windows (any receivers)
ABORT_TOTAL_FRACTION = 0.10    # failed windows over the planned window count
ABORT_TOTAL_MIN = 3


class TunerWorkerV2(threading.Thread):
    """Executes window retunes for one receiver, in order, on its own thread."""

    def __init__(self, name, dev, log, log_lock, settle_s=TU.SETTLE_S, api_budget_s=TU.API_BUDGET_S,
                 max_attempts=TU.MAX_ATTEMPTS, clock=time.perf_counter):
        super().__init__(daemon=True, name=f"rx2-{name}")
        self.rx, self.dev, self.log, self.log_lock = name, dev, log, log_lock
        self.settle_s, self.api_budget_s, self.max_attempts, self.clock = settle_s, api_budget_s, max_attempts, clock
        self.q = queue.Queue()
        self.history = []             # one row per attempt (append-only)
        self.result = {}              # window -> {"status": OK|FAILED, ...}
        self.ready_at = {}            # window -> host time ready (driver-OK windows only)
        self.tuning_known = True      # False after a failed window until the next driver-OK retune
        self.idle = threading.Event()
        self.idle.set()
        self.done = threading.Event()

    def command(self, window_index, center_hz, deadline):
        self.idle.clear()
        self.q.put((window_index, center_hz, deadline))

    def run(self):
        lib, h = self.dev.lib, self.dev.h
        while True:
            item = self.q.get()
            if item is None:
                break
            k, fc, deadline = item
            i, ok, reason = 0, False, None
            while True:
                now = self.clock()
                if not TU.attempt_allowed(now, deadline, i, self.max_attempts, self.api_budget_s, self.settle_s):
                    reason = "attempt limit reached" if i >= self.max_attempts else "deadline budget exhausted"
                    break
                t0 = self.clock()
                rc = lib.rtlsdr_set_center_freq(h, fc)
                t1 = self.clock()
                with self.log_lock:
                    msgs = self.log.drain()
                rb = lib.rtlsdr_get_center_freq(h)
                out = TU.driver_outcome(rc, fc, rb, msgs)
                self.history.append({"rx": self.rx, "window": k, "attempt": i, "requested_hz": fc, "rc": rc,
                                     "readback_hz": rb, "driver_msgs": msgs, "outcome": out, "t_start": t0,
                                     "t_end": t1, "api_ms": (t1 - t0) * 1e3, "deadline": deadline,
                                     "ready_if_ok": t1 + self.settle_s,
                                     "late": (t1 + self.settle_s) > deadline})
                i += 1
                if out in TU.DRIVER_OK:
                    ok = True
                    break
            if ok:
                self.ready_at[k] = self.history[-1]["t_end"] + self.settle_s
                self.result[k] = {"status": "OK", "attempts": i, "ready_at": self.ready_at[k],
                                  "recovered_after_failure": not self.tuning_known or i > 1}
                self.tuning_known = True
            else:
                self.result[k] = {"status": "FAILED", "attempts": i, "reason": reason,
                                  "last_outcome": self.history[-1]["outcome"] if i else None,
                                  "recovery_action": "receiver tuning UNKNOWN; commanded again at its next window"}
                self.tuning_known = False
            if self.q.empty():
                self.idle.set()
        self.done.set()


def run_engine_v2(workers, windows, dwell_s, pass_info=None, start_delay_s=1.0, clock=time.perf_counter,
                  abort_consecutive=ABORT_CONSECUTIVE, abort_total_fraction=ABORT_TOTAL_FRACTION,
                  abort_total_min=ABORT_TOTAL_MIN, initial_timeout_s=10.0):
    """Drive the slot timeline (policy 'record').  Returns slots, T0, t_end, abort information."""
    R = len(workers)
    n_w = len(windows)
    abort_total = max(abort_total_min, math.ceil(abort_total_fraction * n_w))
    sleep_until = lambda t: _sleep_until(t, clock)
    t_init = clock()
    for k in range(min(R, n_w)):
        workers[k].command(k, windows[k].center_hz, t_init + initial_timeout_s)
    while any(k not in workers[k].result for k in range(min(R, n_w))):
        if clock() - t_init > initial_timeout_s + 1:
            raise TimeoutError("initial tuning did not complete")
        time.sleep(0.001)
    ready0 = [workers[k].ready_at.get(k, clock()) for k in range(min(R, n_w))]
    T0 = max(clock(), max(ready0)) + start_delay_s
    t_cursor = T0
    slots, failed, consecutive, abort = [], [], 0, None
    seq_global = 0
    for k, w in enumerate(windows):
        wk = workers[k % R]
        sleep_until(t_cursor)
        res = wk.result.get(k)
        known_failed = res is not None and res["status"] == "FAILED"
        if known_failed:
            failed.append(k)
            consecutive += 1
        elif res is not None:
            consecutive = 0
        latest = [wr.result.get(max([j for j in wr.result], default=-1)) for wr in workers]
        if consecutive >= abort_consecutive:
            abort = {"at_window": k, "reason": f"{consecutive} consecutive failed windows"}
        elif len(failed) >= abort_total:
            abort = {"at_window": k, "reason": f"{len(failed)} failed windows (limit {abort_total})"}
        elif R >= 2 and all(x is not None and x["status"] == "FAILED" for x in latest):
            abort = {"at_window": k, "reason": "both receivers failed their latest window"}
        if abort:
            break
        if R >= 2 and k + 1 < n_w and k + 1 >= R:
            deadline = t_cursor + len(w.positions) * dwell_s          # first slot of window k+1
            workers[(k + 1) % R].command(k + 1, windows[k + 1].center_hz, deadline)
        for j, f in enumerate(w.positions):
            t_s, t_e = t_cursor, t_cursor + dwell_s
            sleep_until(t_s)
            pi = pass_info[seq_global] if pass_info else (0, seq_global)
            slots.append({"seq": seq_global, "pass": pi[0], "pos_index": pi[1], "freq_hz": f, "window": k,
                          "rx": wk.rx, "center_hz": w.center_hz, "offset_hz": f - w.center_hz,
                          "t_scheduled": T0 + seq_global * dwell_s, "t_start": t_s, "t_end": t_e,
                          "window_first": j == 0, "lateness_ms": (clock() - t_s) * 1e3})
            seq_global += 1
            t_cursor = t_e
    sleep_until(t_cursor)
    for wk in workers:                                    # let outstanding attempts finish before reporting
        wk.idle.wait(2.0)
    finalize_slots(slots, workers, R)
    return {"T0": T0, "t_end": t_cursor, "slots": slots, "aborted": abort, "failed_windows_known_live": failed,
            "planned_windows": n_w, "planned_slots": sum(len(w.positions) for w in windows),
            "abort_limits": {"consecutive": abort_consecutive, "total": abort_total}}


def finalize_slots(slots, workers, R):
    """Driver-layer facts per slot, from the completed attempt histories (no RF claim)."""
    by_rx = {w.rx: w for w in workers}
    for s in slots:
        w = by_rx[s["rx"]]
        res = w.result.get(s["window"], {"status": "NEVER_COMMANDED"})
        ra = w.ready_at.get(s["window"])
        s["driver_status"] = res["status"]
        s["attempts"] = res.get("attempts", 0)
        s["ready_at"] = ra
        s["driver_ready"] = res["status"] == "OK" and ra is not None and ra <= s["t_start"]
        s["deadline_missed"] = s["window_first"] and not s["driver_ready"]
        last = [h for h in w.history if h["window"] == s["window"]]
        s["readback_hz"] = last[-1]["readback_hz"] if last else None


def _sleep_until(t, clock):
    while True:
        d = t - clock()
        if d <= 0:
            return
        time.sleep(min(d, 0.0005) if d < 0.002 else d - 0.0015)
