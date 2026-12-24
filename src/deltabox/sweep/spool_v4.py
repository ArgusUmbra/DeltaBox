"""Bounded window spool for the hybrid sweep v4 monitoring path (Phase 008U).  SOFTWARE ONLY so far.

Phase 008T (L2, hardware) showed spool_v3 delaying sweep slots and USB callbacks: for every window its thread ran
attribution_v2.localise_steps (a Python loop) over the WHOLE callback timeline inside the sweep process, about
6.8 us per callback, so per-window work grew with the recording (9 ms at the end of a 10 s run; 3 s at 1 h).
spool_v4 keeps the spool_v3 contract (same descriptor in, same spool file, same sha256, same sample ranges, same
statuses, same spool_log fields read by reconcile_v3) and bounds every step in the sweep process:
  1 coverage wait: O(1) read of the stream's last callback time (spool_v3 copied the whole timeline every 5 ms)
  2 timeline SLICE: binary search, then a copy of at most the callbacks from SLICE_BACK_CALLBACKS before the
    window's first slot to the current end (spool_v3: the whole timeline)
  3 slot sample ranges: spool_v3.slot_ranges on the slice.  TimeModel.local(t) only uses callbacks within
    +-window_s of t, all inside the slice, so the ranges are identical (tested)
  4 no sample-loss computation here: the slice travels in the worker message and the worker (a separate process)
    computes provisional loss with loss_bounded.bounded_steps (identical to localise_steps where certified)
  5 byte copy, sha256, 'xb' write, put_nowait: as spool_v3 (bounded by the window's byte span)
Per-step wall times are logged per window (cost_ms) so the sweep-process work is measured, not assumed.
WindowEventsV4 is engine_v3.WindowEvents with the descriptor's history lookup bounded (it scans the worker's
append-only history from the end instead of filtering all of it) and an explicit cycle number."""
import bisect
import hashlib
import json
import os
import queue
import stat
import threading
import time

import numpy as np

from . import engine_v3 as E3
from . import spool_v3 as SP

VERSION = "spool_v4/1"
LOOKAHEAD_S = SP.LOOKAHEAD_S
DATA_TIMEOUT_S = SP.DATA_TIMEOUT_S
TM_WINDOW_S = 0.25                       # dsp.settle.TimeModel default window, used by spool_v3.slot_ranges
SLICE_BACK_CALLBACKS = 512               # about 4 s at 16384-byte callbacks: room for loss_bounded certification


# ---------------------------------------------------------------------------------------------- stream views
class ArrayStreamView4:
    """streaming.AsyncStream (and replay or simulated streams with the same preallocated arrays)."""

    def __init__(self, st):
        self.st = st
        self.stopped = False

    def last_time(self):
        n = int(self.st.n_cb)
        return float(self.st.cb_time[n - 1]) if n else None

    def slice_from(self, t_from, back):
        """(i0, cb_bytes, cb_time) for callbacks [max(0, first index with time >= t_from - back callbacks), n)."""
        n = int(self.st.n_cb)
        j = int(np.searchsorted(self.st.cb_time[:n], t_from, "left"))
        i0 = max(0, j - back)
        return i0, np.array(self.st.cb_bytes[i0:n], np.int64), np.array(self.st.cb_time[i0:n], float)

    def read(self, b0, b1):
        if b0 < 0 or b1 > int(self.st.bytes):
            return None
        return np.array(self.st.iq[b0:b1])


class SimStreamView4:
    """sweep.sim.SimStream: lists appended in order."""

    def __init__(self, st):
        self.st = st
        self.stopped = False
        self._read = SP.SimStreamView(st).read

    def last_time(self):
        n = min(len(self.st.cb_time), len(self.st.cb_bytes))
        return float(self.st.cb_time[n - 1]) if n else None

    def slice_from(self, t_from, back):
        n = min(len(self.st.cb_time), len(self.st.cb_bytes))
        j = bisect.bisect_left(self.st.cb_time, t_from, 0, n)
        i0 = max(0, j - back)
        return i0, np.array(self.st.cb_bytes[i0:n], np.int64), np.array(self.st.cb_time[i0:n], float)

    def read(self, b0, b1):
        return self._read(b0, b1)


def view_for(st):
    return SimStreamView4(st) if hasattr(st, "chunks") else ArrayStreamView4(st)


# ---------------------------------------------------------------------------------------------- engine hook
class WindowEventsV4(E3.WindowEvents):
    """engine_v3.WindowEvents with a bounded history lookup and a cycle number (set by the caller per sweep)."""

    def __init__(self, maxlen=64, clock=time.perf_counter):
        super().__init__(maxlen, clock)
        self.cycle = 0

    def offer(self, k, w, wk, wslots, t_end):
        t0 = self.clock()
        h, i, hist = wk.history, len(wk.history) - 1, []
        while i >= 0 and h[i]["window"] >= k:            # history is append-only, in window order per receiver
            if h[i]["window"] == k:
                hist.append(dict(h[i]))
            i -= 1
        hist.reverse()
        res = wk.result.get(k)
        d = {"cycle": self.cycle, "window": k, "rx": wk.rx, "center_hz": w.center_hz, "t_window_end": t_end, "t_offer": t0,
             "slots": [{"seq": s["seq"], "pass": s["pass"], "pos_index": s["pos_index"], "freq_hz": s["freq_hz"],
                        "offset_hz": s["offset_hz"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in wslots],
             "driver": {"status": res["status"] if res else None, "attempts": res.get("attempts") if res else None,
                        "ready_at": wk.ready_at.get(k), "history": hist}}
        self.push(d)
        self.hook_s.append(self.clock() - t0)


# ---------------------------------------------------------------------------------------------- spool thread
class Spooler4(threading.Thread):
    def __init__(self, events, views, rate, spool_dir, q=None, worker_available=None, budget_bytes=200_000_000,
                 lookahead_s=LOOKAHEAD_S, data_timeout_s=DATA_TIMEOUT_S, clock=time.perf_counter,
                 corrupt_hook=None, io_delay_s=0.0, back_callbacks=SLICE_BACK_CALLBACKS):
        super().__init__(daemon=True)
        self.events, self.views, self.rate, self.spool_dir, self.q = events, views, rate, spool_dir, q
        self.worker_available = worker_available or (lambda: True)
        self.budget_bytes, self.lookahead_s, self.data_timeout_s, self.clock = budget_bytes, lookahead_s, data_timeout_s, clock
        self.corrupt_hook = corrupt_hook                      # tests only: damage a spool file after it is written
        self.io_delay_s = io_delay_s                          # simulation only: slow storage (sleep per write)
        self.back = back_callbacks
        self.log, self.spooled_bytes, self.busy_s = [], 0, 0.0
        self._closing, self._abandoned, self._lock = threading.Event(), threading.Event(), threading.Lock()
        self._current, self.in_flight_at_close = None, None
        os.makedirs(spool_dir, exist_ok=False)
        self._logf = open(os.path.join(spool_dir, "spool_log.jsonl"), "x", encoding="utf-8")

    def close(self, timeout=10.0):
        """Ask the thread to finish the descriptors already queued, then stop; returns those left unprocessed.
        A descriptor still being processed when the timeout expires is abandoned: it is returned with the others
        (NOT_SPOOLED_AT_SHUTDOWN in the accounting) and never offered or logged afterwards (spool_v3 left such a
        descriptor in neither the log nor the returned list: UNACCOUNTED, seen in 008U slow-storage simulation)."""
        self._closing.set()
        self.join(timeout)
        left = []
        with self._lock:
            if self.is_alive():
                self._abandoned.set()
                if self._current is not None:
                    left.append(self._current)
                    self.in_flight_at_close = [self._current.get("cycle", 0), self._current["window"]]
            self._logf.close()
        while True:
            d = self.events.pop()
            if d is None:
                break
            left.append(d)
        return left

    def run(self):
        t_thread = time.thread_time()
        while not self._abandoned.is_set():
            with self._lock:                                  # a popped descriptor is always visible to close()
                d = self.events.pop()
                self._current = d
            if d is None:
                if self._closing.is_set():
                    break
                time.sleep(0.005)
                continue
            self._one(d)
        self.busy_s = time.thread_time() - t_thread

    def _wait_cover(self, view, t_need):
        t_lim = self.clock() + self.data_timeout_s
        while True:
            t = view.last_time()
            if (t is not None and t >= t_need) or view.stopped or self.clock() > t_lim:
                return
            time.sleep(0.005)

    def _one(self, d):
        rx, k, c = d["rx"], d["window"], d.get("cycle", 0)
        view = self.views[rx]
        slots = d["slots"]
        cost = {}
        row = {"cycle": c, "window": k, "rx": rx, "slots": [s["seq"] for s in slots], "t_spool_start": self.clock()}
        t_need = max(s["t_start"] for s in slots) + self.lookahead_s
        self._wait_cover(view, t_need)
        p0 = time.perf_counter()
        t_first = min(s["t_start"] for s in slots)
        i0, b, t = view.slice_from(t_first - TM_WINDOW_S, self.back)
        p1 = time.perf_counter()
        ranges = SP.slot_ranges(b, t, self.rate, slots) if len(t) >= 4 else {s["seq"]: None for s in slots}
        p2 = time.perf_counter()
        cost.update(slice_ms=1e3 * (p1 - p0), ranges_ms=1e3 * (p2 - p1))
        good = [r for r in ranges.values() if r is not None]
        row.update(ranges={str(q): r for q, r in ranges.items()}, timeline_end=float(t[-1]) if len(t) else None,
                   timeline_slice={"i0": i0, "n": len(t)})
        if not good:
            return self._finish(row, "SPOOL_DATA_UNAVAILABLE", cost)
        n0, n1 = min(r[0] for r in good), max(r[1] for r in good)
        data = view.read(2 * n0, 2 * n1)
        p3 = time.perf_counter()
        cost["read_ms"] = 1e3 * (p3 - p2)
        if data is None:
            return self._finish(row, "SPOOL_DATA_UNAVAILABLE", cost)
        if self.spooled_bytes + len(data) > self.budget_bytes:
            return self._finish(row, "SPOOL_BUDGET_EXCEEDED", cost)
        path = os.path.join(self.spool_dir, rx, f"c{c}_w{k:03d}.u8")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "xb") as f:
                f.write(data.tobytes())
                if self.io_delay_s:
                    time.sleep(self.io_delay_s)
            os.chmod(path, stat.S_IREAD)
        except OSError as e:
            row["error"] = str(e)
            return self._finish(row, "SPOOL_WRITE_FAILED", cost)
        p4 = time.perf_counter()
        self.spooled_bytes += len(data)
        sha = hashlib.sha256(data.tobytes()).hexdigest()
        p5 = time.perf_counter()
        cost.update(write_ms=1e3 * (p4 - p3), sha256_ms=1e3 * (p5 - p4))
        row.update(spool_file=os.path.relpath(path, self.spool_dir).replace("\\", "/"), byte_offset=2 * n0,
                   bytes=len(data), sha256=sha)
        if self.corrupt_hook:
            self.corrupt_hook(k, path)
        if not self.worker_available():
            return self._finish(row, "DROPPED_WORKER_DOWN", cost)
        msg = {"cycle": c, "descriptor": d, "spool_path": path, "sha256": sha, "byte_offset": 2 * n0,
               "ranges": ranges, "timeline": {"i0": i0, "cb_bytes": b, "cb_time": t}, "t_offer": self.clock()}
        return self._finish(row, "OFFERED", cost, msg, p5)

    def _finish(self, row, status, cost, msg=None, p5=None):
        """Offer (when status is OFFERED) and log, atomically with respect to close(): once abandoned, nothing."""
        with self._lock:
            if self._abandoned.is_set():
                return
            if msg is not None:
                try:
                    if self.q is None:
                        raise queue.Full
                    self.q.put_nowait(msg)
                except queue.Full:
                    status = "REFUSED_QUEUE_FULL"
                cost["offer_ms"] = 1e3 * (time.perf_counter() - p5)
            self._log(row, status, cost)
            self._current = None

    def _log(self, row, status, cost):
        row["status"] = status
        row["t_spool_end"] = self.clock()
        row["cost_ms"] = cost
        self.log.append(row)
        self._logf.write(json.dumps(row) + "\n")
        self._logf.flush()

    def stats(self):
        c = {}
        for r in self.log:
            c[r["status"]] = c.get(r["status"], 0) + 1
        work = [sum(r["cost_ms"].values()) for r in self.log]
        return {"version": VERSION, "status_counts": c, "spooled_bytes": self.spooled_bytes,
                "budget_bytes": self.budget_bytes, "spool_thread_cpu_s": self.busy_s,
                "spool_latency_s_max": max((r["t_spool_end"] - r["t_spool_start"] for r in self.log), default=None),
                "work_ms_per_window_max": max(work, default=None),
                "work_ms_per_window_median": float(np.median(work)) if work else None,
                "slice_len_max": max((r["timeline_slice"]["n"] for r in self.log if "timeline_slice" in r), default=None)}
