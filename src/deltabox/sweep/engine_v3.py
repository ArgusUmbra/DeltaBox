"""Hybrid sweep engine v3 (Phase 008S): the v2 engine, unchanged, plus a completed-window event for a monitoring
spool.  SOFTWARE ONLY so far: not run on hardware.

run_engine_v3 is run_engine_v2 with exactly one addition: after the last slot of each executed window it calls
on_window_complete(k, window, worker, window_slots, t_window_end).  The scheduling, retune commands, retry rule,
abort limits and slot records are the v2 code (tests/unit/test_engine_v3.py compares the two functions' syntax
trees).  With on_window_complete=None the behaviour is exactly v2.

WindowEvents.offer is the hook used with a spool: it builds a small descriptor (window, receiver, slots, the
driver-layer snapshot) and appends it to a bounded deque.  It never blocks, never does I/O and never waits for a
consumer; when the deque is full the OLDEST descriptor is evicted and its window recorded in `evicted` (explicit
loss accounting, bounded by the planned window count)."""
import collections
import math
import time

from .engine_v2 import (ABORT_CONSECUTIVE, ABORT_TOTAL_FRACTION, ABORT_TOTAL_MIN, TunerWorkerV2,  # noqa: F401
                        _sleep_until, finalize_slots)

VERSION = "engine_v3/1"


class WindowEvents:
    """Bounded, non-blocking completed-window buffer between the engine thread and the spool thread."""

    def __init__(self, maxlen=64, clock=time.perf_counter):
        self.q = collections.deque()
        self.maxlen, self.clock = int(maxlen), clock
        self.offered, self.evicted, self.hook_s = 0, [], []
        self.closed = False

    def offer(self, k, w, wk, wslots, t_end):
        t0 = self.clock()
        hist = [dict(h) for h in wk.history if h["window"] == k]
        res = wk.result.get(k)
        d = {"window": k, "rx": wk.rx, "center_hz": w.center_hz, "t_window_end": t_end, "t_offer": t0,
             "slots": [{"seq": s["seq"], "pass": s["pass"], "pos_index": s["pos_index"], "freq_hz": s["freq_hz"],
                        "offset_hz": s["offset_hz"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in wslots],
             "driver": {"status": res["status"] if res else None, "attempts": res.get("attempts") if res else None,
                        "ready_at": wk.ready_at.get(k), "history": hist}}
        self.push(d)
        self.hook_s.append(self.clock() - t0)         # bounded by the planned window count

    def push(self, d):
        """Append one descriptor; never blocks.  Full: the oldest is evicted and recorded (cycle, window)."""
        if len(self.q) >= self.maxlen:
            try:
                old = self.q.popleft()
                self.evicted.append((old.get("cycle", 0), old["window"]))
            except IndexError:                        # the consumer took it meanwhile
                pass
        self.q.append(d)
        self.offered += 1

    def pop(self):
        try:
            return self.q.popleft()
        except IndexError:
            return None

    def stats(self):
        h = sorted(self.hook_s)
        return {"offered": self.offered, "evicted_windows": list(self.evicted), "maxlen": self.maxlen,
                "hook_ms_max": 1e3 * h[-1] if h else None, "hook_ms_median": 1e3 * h[len(h) // 2] if h else None}


def run_engine_v3(workers, windows, dwell_s, pass_info=None, start_delay_s=1.0, clock=time.perf_counter,
                  abort_consecutive=ABORT_CONSECUTIVE, abort_total_fraction=ABORT_TOTAL_FRACTION,
                  abort_total_min=ABORT_TOTAL_MIN, initial_timeout_s=10.0, on_window_complete=None):
    """run_engine_v2 unchanged, plus on_window_complete(k, window, worker, window_slots, t_window_end) after the
    last slot of each executed window (an O(1), non-blocking hook; None = exactly v2)."""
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
        if on_window_complete is not None:
            on_window_complete(k, w, wk, slots[-len(w.positions):], t_cursor)
    sleep_until(t_cursor)
    for wk in workers:                                    # let outstanding attempts finish before reporting
        wk.idle.wait(2.0)
    finalize_slots(slots, workers, R)
    return {"T0": T0, "t_end": t_cursor, "slots": slots, "aborted": abort, "failed_windows_known_live": failed,
            "planned_windows": n_w, "planned_slots": sum(len(w.positions) for w in windows),
            "abort_limits": {"consecutive": abort_consecutive, "total": abort_total}}
