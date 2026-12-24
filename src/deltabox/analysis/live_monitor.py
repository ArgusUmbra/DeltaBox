"""Live synchronisation monitor process with bounded shared-memory ring transport (Phase 3 Tasks 002D/002E).

Isolation: the monitor runs in a SEPARATE PROCESS at below-normal priority (its DSP never holds the acquisition
process's GIL).  The acquisition buffers (AsyncStream.iq) stay PRIVATE to the acquisition process - raw recording
storage is independent of monitoring.  On each ~20 ms publication the parent copies newly delivered bytes into a
small per-stream shared ring (default 2 s).

Ring protocol (single producer, single consumer, per stream; absolute byte indices are kept separately from ring
positions abs % cap):
  producer writes [w, e) only if  e - read_abs <= cap  (never overwrites bytes the consumer has not released);
  otherwise it DROPS the new monitoring data (acquisition is unaffected), and when space returns records the
  dropped range as a gap entry (start, end) before writing again.  Order of stores: gap entry, gap count, data,
  avail.  The consumer loads avail before the gap count (x86 ordering), reads from its committed read pointer,
  processes gaps strictly in order, and publishes read_abs only after the data were consumed.
Control block (int64): per stream s (stride 8 + 2*GAPS): [avail, read, gap_count, dropped_bytes, stop(-1), w, in_gap,
gap_start] + gap table; global tail: [child_state, blocks, skipped_blocks].
The source may be a whole-capture array or (Task 002F) the bounded recorder ring (streaming/recorder.RingRecorder):
bytes are copied from it by absolute index and the copy is discarded as a monitoring drop if the recorder could
have overwritten them meanwhile (intact_from), so stale ring contents never reach the monitor.  Child states: 0 init, 1 running, 2 draining, 3 done, -1 error.
"""
import json
import os
import time
import traceback

import numpy as np

GAPS = 64
STRIDE = 8 + 2 * GAPS
LABELS = ("ref", "surv")
G_STATE, G_BLOCKS, G_SKIPS = 2 * STRIDE, 2 * STRIDE + 1, 2 * STRIDE + 2
CTRL_LEN = 2 * STRIDE + 4


class RingReader:
    """Consumer side (monitor process)."""

    def __init__(self, rings, ctrl):
        self.rings, self.ctrl = rings, ctrl
        self.cap = {lb: len(r) for lb, r in rings.items()}
        self.gi = {lb: 0 for lb in LABELS}

    def read(self):
        out = {}
        for i, lb in enumerate(LABELS):
            c = self.ctrl[i * STRIDE:(i + 1) * STRIDE]
            avail = int(c[0])                 # load avail first, then the gap count (stores were gap-first)
            gcount = int(c[2])
            pos = int(c[1])
            stop = int(c[4])
            items = []
            while True:
                gap = None
                if self.gi[lb] < gcount:
                    j = (self.gi[lb] % GAPS) * 2
                    gap = (int(c[8 + j]), int(c[9 + j]))
                end = min(avail, gap[0]) if gap else avail
                if stop >= 0:
                    end = min(end, stop)
                if end > pos:
                    cap = self.cap[lb]
                    a = pos % cap
                    if a + (end - pos) <= cap:
                        items.append(("data", self.rings[lb][a:a + end - pos]))
                    else:
                        items.append(("data", self.rings[lb][a:cap]))
                        items.append(("data", self.rings[lb][0:end - pos - (cap - a)]))
                    pos = end
                if gap and pos >= gap[0] and (stop < 0 or gap[0] < stop):
                    items.append(("gap", gap[0] // 2, gap[1] // 2))
                    pos = gap[1]
                    self.gi[lb] += 1
                    continue
                break
            out[lb] = items
        return out

    def consumed(self, n_raw):
        for i, lb in enumerate(LABELS):
            self.ctrl[i * STRIDE + 1] = 2 * n_raw[lb]


def monitor_main(cfg, ring_names, ring_bytes, ctrl_name, stop_evt, out_path, rows_path):
    from multiprocessing import shared_memory
    from ..dsp.live import LiveSync
    shms, ctrl_shm, rings, ctrl, rows_f = [], None, {}, None, None
    try:
        try:
            import psutil
            psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        except Exception:
            pass
        for lb in LABELS:
            sh = shared_memory.SharedMemory(name=ring_names[lb])
            shms.append(sh)
            rings[lb] = np.ndarray((ring_bytes,), np.uint8, buffer=sh.buf)
        ctrl_shm = shared_memory.SharedMemory(name=ctrl_name)
        ctrl = np.ndarray((CTRL_LEN,), np.int64, buffer=ctrl_shm.buf)
        rows_f = open(rows_path, "w", buffering=1 << 20)

        def sink(row):
            rows_f.write(json.dumps(row) + "\n")
        ls = LiveSync(cfg["rate"], cfg["offset_hz"], block_s=cfg["block_s"], hist_s=cfg["hist_s"],
                      max_backlog_s=cfg["max_backlog_s"], buffer_s=cfg.get("buffer_s", 4.0), row_sink=sink)
        src = RingReader(rings, ctrl)
        ctrl[G_STATE] = 1
        t_start = time.perf_counter()
        t_stop, timeline, t_flush = None, [], t_start
        while True:
            for i, lb in enumerate(LABELS):
                st = int(ctrl[i * STRIDE + 4])
                ls.stop_raw[lb] = st // 2 if st >= 0 else None
            ls.poll_source(src)
            ctrl[G_BLOCKS] = ls.cs.n_rows
            ctrl[G_SKIPS] = ls.counts["skipped_blocks"]
            now = time.perf_counter()
            if not timeline or now - t_start - timeline[-1][0] >= 0.05:
                timeline.append((now - t_start, int(ctrl[0]) // 2, int(ctrl[STRIDE]) // 2, ls.cs.n_rows,
                                 ls.cs.p if ls.cs.p is not None else -1,
                                 ls.ch["ref"].buf.n, ls.ch["surv"].buf.n))
                if len(timeline) > 20000:
                    timeline = timeline[::2]
            if now - t_flush > 1.0:
                rows_f.flush()
                t_flush = now
            if stop_evt.is_set():
                if t_stop is None:
                    t_stop = now
                    ctrl[G_STATE] = 2
                fed_all = True
                for i, lb in enumerate(LABELS):
                    c = ctrl[i * STRIDE:(i + 1) * STRIDE]
                    lim = min(int(c[0]), int(c[4])) if int(c[4]) >= 0 else int(c[0])
                    if int(c[1]) + 2 * ls.ch[lb].dec < lim:
                        fed_all = False
                if (fed_all and not ls.can_advance()) or now - t_stop > cfg.get("drain_limit_s", 60.0):
                    break
            elif not ls.can_advance():
                time.sleep(0.005)
        rows_f.flush()
        out = {"config": cfg, "summary": ls.summary(), "unfinished_after_drain_limit": bool(ls.can_advance()),
               "drain_s": (time.perf_counter() - t_stop) if t_stop else None,
               "wall_s": time.perf_counter() - t_start, "acquisition": ls.cs.acq, "events": ls.cs.events,
               "timeline": timeline, "rows_file": os.path.basename(rows_path),
               "channel_samples": {lb: ls.ch[lb].buf.n for lb in ls.ch},
               "channelizer_cpu_s": {lb: ls.ch[lb].t for lb in ls.ch},
               "producer": {lb: {"dropped_bytes": int(ctrl[i * STRIDE + 3]), "gap_entries": int(ctrl[i * STRIDE + 2])}
                            for i, lb in enumerate(LABELS)}}
        try:
            import psutil
            p = psutil.Process()
            mi = p.memory_info()
            out["process"] = {"cpu_user_s": p.cpu_times().user, "cpu_system_s": p.cpu_times().system,
                              "rss_mb": mi.rss / 2**20, "peak_wset_mb": getattr(mi, "peak_wset", 0) / 2**20}
        except Exception:
            pass
        with open(out_path, "w") as f:
            json.dump(out, f, default=lambda o: o.item() if hasattr(o, "item") else str(o))
        ctrl[G_STATE] = 3
    except Exception:
        with open(out_path + ".error.txt", "w") as f:
            f.write(traceback.format_exc())
        try:
            ctrl[G_STATE] = -1
        except Exception:
            pass
    finally:
        if rows_f is not None:
            rows_f.close()
        rings.clear()
        ctrl = None                     # noqa: F841
        for sh in shms:
            sh.close()
        if ctrl_shm is not None:
            ctrl_shm.close()


def _drop(c, w, src_bytes):
    if not c[6]:
        c[7] = w
        c[6] = 1
    c[3] += src_bytes - w
    c[5] = src_bytes


def produce(c, ring, src, src_bytes):
    """Producer step for one stream: c = that stream's control slice, ring = its shared ring, src = the private
    acquisition buffer (whole-capture array, or a RingRecorder) with src_bytes delivered.  Never blocks.
    Returns True if bytes were written."""
    w = int(c[5])
    if src_bytes <= w:
        return False
    cap = len(ring)
    unread_from = min(int(c[1]), int(c[0]))      # oldest byte the consumer may still read (nothing if read >= avail)
    fits = (src_bytes - unread_from <= cap) if int(c[1]) < int(c[0]) else (src_bytes - w <= cap)
    rec = None if isinstance(src, np.ndarray) else src
    if not fits or (rec is not None and w < rec.intact_from()):
        _drop(c, w, src_bytes)                   # would overwrite unreleased bytes / source already overwritten
        return False
    pieces = [src[w:src_bytes]] if rec is None else rec.segments(w, src_bytes)
    pos = w
    for piece in pieces:
        n = len(piece)
        a = pos % cap
        if a + n <= cap:
            ring[a:a + n] = piece
        else:
            k = cap - a
            ring[a:cap] = piece[:k]
            ring[0:n - k] = piece[k:]
        pos += n
    if rec is not None and w < rec.intact_from():  # recorder may have overwritten part of the copy: discard it
        _drop(c, w, src_bytes)
        return False
    if c[6]:                                      # space again: record the gap (entry, then count), resume at w
        g = int(c[2])
        j = 8 + (g % GAPS) * 2
        c[j], c[j + 1] = c[7], w
        c[2] = g + 1
        c[6] = 0
    c[0] = src_bytes                              # publish availability last
    c[5] = src_bytes
    return True


def close_gap(c):
    """Record an open drop interval (gap_start, w) as a gap entry without writing data."""
    if c[6]:
        g = int(c[2])
        j = 8 + (g % GAPS) * 2
        c[j], c[j + 1] = c[7], c[5]
        c[2] = g + 1
        c[6] = 0


def new_control():
    c = np.zeros(CTRL_LEN, np.int64)
    for i in range(2):
        c[i * STRIDE + 4] = -1
    return c


class MonitorHandle:
    """Parent side: rings, control block, producer logic, child lifecycle.  publish_stream() never blocks."""

    def __init__(self, cfg, out_path, rows_path=None, ring_s=2.0):
        import multiprocessing as mp
        from multiprocessing import shared_memory
        self.ctx = mp.get_context("spawn")
        rate = cfg["rate"]
        self.ring_bytes = int(ring_s * rate * 2) // 16384 * 16384 + 16384
        self.shm = {lb: shared_memory.SharedMemory(create=True, size=self.ring_bytes) for lb in LABELS}
        self.rings = {lb: np.ndarray((self.ring_bytes,), np.uint8, buffer=self.shm[lb].buf) for lb in LABELS}
        self.ctrl_shm = shared_memory.SharedMemory(create=True, size=8 * CTRL_LEN)
        self.ctrl = np.ndarray((CTRL_LEN,), np.int64, buffer=self.ctrl_shm.buf)
        self.ctrl[:] = 0
        for i in range(2):
            self.ctrl[i * STRIDE + 4] = -1
        self.stop_evt = self.ctx.Event()
        self.out_path = out_path
        self.rows_path = rows_path or os.path.splitext(out_path)[0] + "_rows.jsonl"
        self.cfg = dict(cfg, ring_s=ring_s, ring_bytes=self.ring_bytes)
        self.pub = {"calls": 0, "copy_s": 0.0, "max_copy_ms": 0.0}
        self.proc = self.ctx.Process(target=monitor_main, daemon=True,
                                     args=(self.cfg, {lb: s.name for lb, s in self.shm.items()}, self.ring_bytes,
                                           self.ctrl_shm.name, self.stop_evt, out_path, self.rows_path))

    def start(self, wait_ready_s=30.0):
        self.proc.start()
        t = time.perf_counter() + wait_ready_s
        while self.ctrl[G_STATE] == 0 and time.perf_counter() < t and self.proc.is_alive():
            time.sleep(0.01)
        return int(self.ctrl[G_STATE])

    def blocks(self):
        return int(self.ctrl[G_BLOCKS])

    def skipped(self):
        return int(self.ctrl[G_SKIPS])

    def producer_counts(self):
        return {lb: {"dropped_bytes": int(self.ctrl[i * STRIDE + 3]), "gap_entries": int(self.ctrl[i * STRIDE + 2]),
                     "in_gap": bool(self.ctrl[i * STRIDE + 6])} for i, lb in enumerate(LABELS)}

    def publish_stream(self, lb, src, src_bytes):
        """Offer acquisition bytes [w, src_bytes) of `src` (the private capture buffer or recorder) to the ring."""
        i = LABELS.index(lb)
        t0 = time.perf_counter()
        wrote = produce(self.ctrl[i * STRIDE:(i + 1) * STRIDE], self.rings[lb], src, src_bytes)
        if wrote:
            dt = time.perf_counter() - t0
            self.pub["calls"] += 1
            self.pub["copy_s"] += dt
            self.pub["max_copy_ms"] = max(self.pub["max_copy_ms"], dt * 1e3)

    def set_stop(self, ref_bytes, surv_bytes):
        """Pre-cancel boundary: the monitor never processes data delivered after the stop request.  A drop still
        in progress is closed and recorded as a gap, so every byte the monitor did not receive is accounted for."""
        for i in range(2):
            close_gap(self.ctrl[i * STRIDE:(i + 1) * STRIDE])
        self.ctrl[4] = ref_bytes
        self.ctrl[STRIDE + 4] = surv_bytes

    def stop_bytes(self):
        return {"ref": int(self.ctrl[4]), "surv": int(self.ctrl[STRIDE + 4])}

    def finish(self, timeout_s=120.0):
        self.stop_evt.set()
        self.proc.join(timeout_s)
        alive = self.proc.is_alive()
        if alive:
            self.proc.terminate()
            self.proc.join(5)
        res = None
        if os.path.exists(self.out_path):
            with open(self.out_path) as f:
                res = json.load(f)
        err = None
        if os.path.exists(self.out_path + ".error.txt"):
            with open(self.out_path + ".error.txt") as f:
                err = f.read()
        return {"exitcode": self.proc.exitcode, "timed_out": alive, "state": int(self.ctrl[G_STATE]), "error": err,
                "producer_publish": dict(self.pub),
                "producer_dropped_bytes": {lb: int(self.ctrl[i * STRIDE + 3]) for i, lb in enumerate(LABELS)},
                "producer_gap_entries": {lb: int(self.ctrl[i * STRIDE + 2]) for i, lb in enumerate(LABELS)}}, res

    def close(self):
        self.rings = None
        self.ctrl = None
        for s in list(self.shm.values()) + [self.ctrl_shm]:
            try:
                s.close()
                s.unlink()
            except Exception:
                pass


def load_rows(rows_path):
    with open(rows_path) as f:
        return [json.loads(line) for line in f if line.strip()]
