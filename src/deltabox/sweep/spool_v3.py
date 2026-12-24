"""Window spool for the hybrid sweep v3 (Phase 008S): turns completed-window descriptors (engine_v3.WindowEvents)
into immutable per-window IQ copies and offers them to a monitoring worker.  SOFTWARE ONLY so far.

Runs as ONE daemon thread in the sweep process and is never on the timing path: the engine only appends
descriptors (O(1)); this thread does all waiting, computation and file I/O.  Per descriptor:
  1 wait until the receiver's callback timeline extends LOOKAHEAD_S past the window (or the stream has stopped, or
    DATA_TIMEOUT_S passed) - the same data the post-run attribution will use for these slots
  2 slot sample ranges with the attribution rule (dsp.settle.TimeModel.local at the slot start, round((t - t0) rate))
  3 provisional sample-loss flags with attribution_v2.localise_steps on the timeline so far, flagged with the
    attribution's own slot rule (DISC_MARGIN_S); final flags come only from the post-run attribution
  4 copy the window's byte span from the live stream buffer (never past the bytes already delivered) into
    spool/<rx>/c<cycle>_w<window>.u8, opened 'xb', set read-only, sha256 recorded; total spool bytes bounded by budget_bytes
  5 offer {descriptor, spool file, sha256, byte offset, slot ranges, provisional loss} with put_nowait to the
    bounded worker queue; a refusal is logged with every slot identity
Every descriptor ends in exactly one spool status: OFFERED, REFUSED_QUEUE_FULL, DROPPED_WORKER_DOWN,
SPOOL_DATA_UNAVAILABLE, SPOOL_BUDGET_EXCEEDED, SPOOL_WRITE_FAILED.  Descriptors still unprocessed when the spool is
closed are NOT_SPOOLED_AT_SHUTDOWN (reported by the caller from WindowEvents)."""
import hashlib
import json
import os
import queue
import stat
import threading
import time

import numpy as np

from ..dsp.settle import TimeModel
from . import attribution_v2 as AV

VERSION = "spool_v3/1"
LOOKAHEAD_S = 0.55            # TimeModel.local uses +-0.25 s; localise_steps persistence uses about 64 callbacks
DATA_TIMEOUT_S = 3.0


# ---------------------------------------------------------------------------------------------- stream views
class ArrayStreamView:
    """streaming.AsyncStream (and replay streams): preallocated .iq, .bytes, .n_cb, .cb_bytes, .cb_time."""

    def __init__(self, st):
        self.st = st
        self.stopped = False

    def timeline(self):
        n = int(self.st.n_cb)
        return np.array(self.st.cb_bytes[:n]), np.array(self.st.cb_time[:n])

    def read(self, b0, b1):
        if b0 < 0 or b1 > int(self.st.bytes):
            return None
        return np.array(self.st.iq[b0:b1])


class SimStreamView:
    """sweep.sim.SimStream: fixed-size chunks appended in order."""

    def __init__(self, st):
        self.st = st
        self.stopped = False

    def timeline(self):
        n = min(len(self.st.cb_time), len(self.st.cb_bytes))
        return np.array(self.st.cb_bytes[:n], np.int64), np.array(self.st.cb_time[:n], float)

    def read(self, b0, b1):
        L = self.st.buf_len
        if b0 < 0 or b1 > self.st.bytes or b1 <= b0:
            return None
        i0, i1 = b0 // L, (b1 - 1) // L
        cat = np.concatenate(self.st.chunks[i0:i1 + 1])
        return cat[b0 - i0 * L:b1 - i0 * L].copy()


def view_for(st):
    return SimStreamView(st) if hasattr(st, "chunks") else ArrayStreamView(st)


# ---------------------------------------------------------------------------------------------- ranges and loss
def slot_ranges(cb_bytes, cb_time, rate, slots):
    tm = TimeModel(np.asarray(cb_bytes, float), np.asarray(cb_time, float), rate)
    out = {}
    for s in slots:
        loc = tm.local(s["t_start"])
        out[s["seq"]] = None if loc is None else (int(round((s["t_start"] - loc[0]) * rate)),
                                                   int(round((s["t_end"] - loc[0]) * rate)))
    return out


def provisional_loss(cb_bytes, cb_time, rate, slots):
    steps = AV.localise_steps(cb_bytes, cb_time, rate)
    return {s["seq"]: [d["ms"] for d in steps if s["t_start"] - AV.DISC_MARGIN_S <= d["t_host_after"]
                       and d["t_host_before"] <= s["t_end"] + AV.DISC_MARGIN_S] for s in slots}


# ---------------------------------------------------------------------------------------------- spool thread
class Spooler(threading.Thread):
    def __init__(self, events, views, rate, spool_dir, q=None, worker_available=None, budget_bytes=200_000_000,
                 lookahead_s=LOOKAHEAD_S, data_timeout_s=DATA_TIMEOUT_S, clock=time.perf_counter,
                 corrupt_hook=None):
        super().__init__(daemon=True)
        self.events, self.views, self.rate, self.spool_dir, self.q = events, views, rate, spool_dir, q
        self.worker_available = worker_available or (lambda: True)
        self.budget_bytes, self.lookahead_s, self.data_timeout_s, self.clock = budget_bytes, lookahead_s, data_timeout_s, clock
        self.corrupt_hook = corrupt_hook                      # tests only: damage a spool file after it is written
        self.log, self.spooled_bytes, self.busy_s = [], 0, 0.0
        self._closing = threading.Event()
        os.makedirs(spool_dir, exist_ok=False)
        self._logf = open(os.path.join(spool_dir, "spool_log.jsonl"), "x", encoding="utf-8")

    def close(self, timeout=10.0):
        """Ask the thread to finish the descriptors already queued, then stop; returns those left unprocessed."""
        self._closing.set()
        self.join(timeout)
        left = []
        while True:
            d = self.events.pop()
            if d is None:
                break
            left.append(d)
        self._logf.close()
        return left

    def run(self):
        t_thread = time.thread_time()
        while True:
            d = self.events.pop()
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
            b, t = view.timeline()
            if (len(t) and t[-1] >= t_need) or view.stopped or self.clock() > t_lim:
                return b, t
            time.sleep(0.005)

    def _one(self, d):
        rx, k = d["rx"], d["window"]
        view = self.views[rx]
        slots = d["slots"]
        row = {"cycle": d.get("cycle", 0), "window": k, "rx": rx, "slots": [s["seq"] for s in slots],
               "t_spool_start": self.clock()}
        t_need = max(s["t_start"] for s in slots) + self.lookahead_s
        b, t = self._wait_cover(view, t_need)
        ranges = slot_ranges(b, t, self.rate, slots) if len(t) >= 4 else {s["seq"]: None for s in slots}
        loss = provisional_loss(b, t, self.rate, slots)
        good = [r for r in ranges.values() if r is not None]
        row.update(ranges={str(q): r for q, r in ranges.items()}, provisional_loss_ms={str(q): v for q, v in loss.items()},
                   timeline_end=float(t[-1]) if len(t) else None)
        if not good:
            return self._finish(row, "SPOOL_DATA_UNAVAILABLE", d)
        n0, n1 = min(r[0] for r in good), max(r[1] for r in good)
        data = view.read(2 * n0, 2 * n1)
        if data is None:
            return self._finish(row, "SPOOL_DATA_UNAVAILABLE", d)
        if self.spooled_bytes + len(data) > self.budget_bytes:
            return self._finish(row, "SPOOL_BUDGET_EXCEEDED", d)
        path = os.path.join(self.spool_dir, rx, f"c{d.get('cycle', 0)}_w{k:03d}.u8")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "xb") as f:
                f.write(data.tobytes())
            os.chmod(path, stat.S_IREAD)
        except OSError as e:
            row["error"] = str(e)
            return self._finish(row, "SPOOL_WRITE_FAILED", d)
        self.spooled_bytes += len(data)
        row.update(spool_file=os.path.relpath(path, self.spool_dir).replace("\\", "/"), byte_offset=2 * n0,
                   bytes=len(data), sha256=hashlib.sha256(data.tobytes()).hexdigest())
        if self.corrupt_hook:
            self.corrupt_hook(k, path)
        if not self.worker_available():
            return self._finish(row, "DROPPED_WORKER_DOWN", d)
        msg = {"cycle": d.get("cycle", 0), "descriptor": d, "spool_path": path, "sha256": row["sha256"], "byte_offset": 2 * n0,
               "ranges": ranges, "provisional_loss_ms": loss, "t_offer": self.clock()}
        if self.q is None:
            return self._finish(row, "REFUSED_QUEUE_FULL", d)
        try:
            self.q.put_nowait(msg)
        except queue.Full:
            return self._finish(row, "REFUSED_QUEUE_FULL", d)
        return self._finish(row, "OFFERED", d)

    def _finish(self, row, status, d):
        row["status"] = status
        row["t_spool_end"] = self.clock()
        self.log.append(row)
        self._logf.write(json.dumps(row) + "\n")
        self._logf.flush()

    def stats(self):
        c = {}
        for r in self.log:
            c[r["status"]] = c.get(r["status"], 0) + 1
        return {"version": VERSION, "status_counts": c, "spooled_bytes": self.spooled_bytes,
                "budget_bytes": self.budget_bytes, "spool_thread_cpu_s": self.busy_s,
                "spool_latency_s_max": max((r["t_spool_end"] - r["t_spool_start"] for r in self.log), default=None)}
