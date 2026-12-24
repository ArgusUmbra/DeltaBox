"""Phase 3 Task 002F: software validation on REPLAYED hardware data (no receivers needed).

  writer_replay   replays an immutable recording buffer by buffer (exact lengths from its buffer table) through
                  the real AsyncStream callback into a RingRecorder whose sink only counts: the streamed SHA-256,
                  byte count and buffer table must equal the RAM-path file and its manifest.  No disk, bounded RAM.
  monitor_soak    a 10-minute DATA-duration soak of the live pipeline (LiveSync, 20 ms publications as fast as
                  possible) built from `loops` back-to-back replays of a 60 s recording.  Each replay starts at a
                  later absolute index after an explicit monitoring gap, so the pipeline must report the gap,
                  re-acquire and track again ten times; loop 0 must reproduce the original live rows exactly.
                  Memory (RSS, tracemalloc), processing time, events and per-loop results are sampled at bounded
                  intervals.  Replayed data, not a continuous 10-minute recording: oscillator behaviour over time
                  is NOT tested here.
Raw IQ is only read (memmap).  Outputs go to results/processed/phase3_task002f/.
"""
import ctypes as C
import json
import os
import time

import numpy as np

from ..capture import dualfile as DF
from ..dsp.live import LiveSync
from ..streaming.recorder import RingRecorder
from ..streaming.stream import AsyncStream

OUT = "phase3_task002f"


class _Lib:
    def rtlsdr_get_sample_rate(self, h):
        return self.rate

    def rtlsdr_cancel_async(self, h):
        self.cancels += 1


class _Dev:
    def __init__(self, rate):
        self.lib, self.h = _Lib(), None
        self.lib.rate, self.lib.cancels = rate, 0


class _CountSink:
    def __init__(self, path):
        self.n = 0

    def write(self, mv):
        self.n += len(mv)
        return len(mv)

    def flush(self):
        pass

    def fileno(self):
        return None

    def close(self):
        pass


def writer_replay(run_dir, ring_s=30.0):
    meta, st = DF.load_capture(run_dir)
    man = json.load(open(os.path.join(run_dir, "manifest.json")))
    out = {}
    real_fsync = os.fsync
    os.fsync = lambda fd: None if fd is None else real_fsync(fd)
    try:
        for lb in ("ref", "surv"):
            m, raw, rows = st[lb]["meta"], st[lb]["iq"], st[lb]["buffers"]
            rate, buf_len = m["sample_rate"], m["buf_len"]
            sink = {}

            def opener(p, sink=sink):
                sink["f"] = _CountSink(p)
                return sink["f"]
            rec = RingRecorder(os.devnull, int(ring_s * rate * 2), buf_len, opener=opener).start()   # counting sink
            s = AsyncStream(_Dev(rate), max_seconds=len(raw) / 2 / rate + 2, buf_len=buf_len, recorder=rec)
            t0 = time.perf_counter()
            for r in rows:
                chunk = np.ascontiguousarray(raw[r["byte_start"]:r["byte_end"]])
                while rec.backlog() > rec.cap // 2:
                    time.sleep(0.001)
                s._callback(chunk.ctypes.data_as(C.POINTER(C.c_ubyte)), len(chunk), None)
            rec._closing.set()
            rec._thread.join(60)
            info = dict(rec.stats(), finalized=None, file=None)
            b, _ = s.timeline()
            out[lb] = {"buffers": len(rows), "bytes_file": int(len(raw)), "bytes_streamed": info["bytes_written"],
                       "sha256_manifest": man["files"][f"iq_{lb}.u8"]["sha256"],
                       "sha256_streamed": info["sha256_streamed"],
                       "identical": info["sha256_streamed"] == man["files"][f"iq_{lb}.u8"]["sha256"]
                       and info["bytes_written"] == len(raw) == sink["f"].n,
                       "buffer_table_identical": [int(x) for x in b] == [r["byte_end"] for r in rows],
                       "max_backlog_bytes": info["max_backlog_bytes"], "overflow": info["overflow"],
                       "callback_max_ms": s.cb_max_s * 1e3, "wall_s": time.perf_counter() - t0}
    finally:
        os.fsync = real_fsync
    return out


class _LoopSource:
    """RingReader-like source: `loops` replays of a recording, each at absolute index k*L (raw samples) per stream,
    separated by explicit gaps; 20 ms publications; per-stream stop limits as the live run's pre-cancel stops."""

    def __init__(self, raw, stop_raw, loops, L, rate, publish_s=0.02):
        self.raw, self.stop, self.loops, self.L = raw, stop_raw, loops, L
        self.step = int(publish_s * rate)
        self.k = 0
        self.done = False

    def read(self):
        out = {}
        a, b = self.k * self.step, (self.k + 1) * self.step          # this publication, in sequence raw samples
        for lb, x in self.raw.items():
            items, n = [], self.stop[lb]
            for lp in range(a // self.L, min((b - 1) // self.L, self.loops - 1) + 1):
                base = lp * self.L
                lo, hi = max(a, base) - base, min(b, base + self.L) - base
                if lo < n:
                    items.append(("data", x[2 * lo:2 * min(hi, n)]))
                if lp < self.loops - 1 and lo <= n < hi:             # end of this replay: explicit gap to the next
                    items.append(("gap", base + n, base + self.L))
            out[lb] = items
        self.k += 1
        self.done = b >= self.loops * self.L
        return out

    def consumed(self, n):
        pass


def monitor_soak(run_dir, loops=10, sample_every_s=10.0):
    import psutil
    import tracemalloc
    cap = json.load(open(os.path.join(run_dir, "capture.json")))
    live = json.load(open(os.path.join(run_dir, "live_sync.json")))
    cfg = live["config"]
    rate = cfg["rate"]
    _, st = DF.load_capture(run_dir)
    raw = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    stop = {lb: b // 2 for lb, b in cap["live_monitor"]["pre_cancel_stop_bytes"].items()}
    L = -(-int(max(stop.values()) + rate) // 4096) * 4096               # loop period (raw samples), > recording
    fs = rate // 2
    per_loop = [{"rows": 0, "valid": 0, "steps": [], "first_valid_s": None, "pred_abs": []}
                for _ in range(loops)]
    loop0 = []

    def sink(row):
        lp = int(row["t_s"] * fs // (L // 2))
        pl = per_loop[min(lp, loops - 1)]
        pl["rows"] += 1
        if row["valid"]:
            pl["valid"] += 1
            if pl["first_valid_s"] is None:
                pl["first_valid_s"] = row["t_s"] - lp * L / rate
            if len(pl["pred_abs"]) < 5000:
                pl["pred_abs"].append(row["pred_abs"])
        if lp == 0:
            loop0.append({k: row[k] for k in ("k", "p", "D_hat", "cfo_hat", "D_meas", "Phi_meas", "pred_abs",
                                              "status", "state", "valid")})
    ls = LiveSync(rate, cfg["offset_hz"], block_s=cfg["block_s"], hist_s=cfg["hist_s"],
                  max_backlog_s=cfg.get("max_backlog_s", 1.0), buffer_s=cfg.get("buffer_s", 4.0), row_sink=sink)
    src = _LoopSource(raw, stop, loops, L, rate)
    proc = psutil.Process()
    tracemalloc.start()
    samples, t0, next_s = [], time.perf_counter(), 0.0
    cpu0 = proc.cpu_times()
    while not src.done:
        ls.poll_source(src)
        data_s = src.k * src.step / rate
        if data_s >= next_s:
            cur, peak = tracemalloc.get_traced_memory()
            samples.append({"data_s": data_s, "wall_s": time.perf_counter() - t0, "rss_mb": proc.memory_info().rss / 2**20,
                            "traced_mb": cur / 2**20, "traced_peak_mb": peak / 2**20, "blocks": ls.cs.n_rows,
                            "events": len(ls.cs.events), "chanbuf_len": {lb: len(ls.ch[lb].buf.arr) for lb in ls.ch}})
            next_s += sample_every_s
    while ls.can_advance() and ls._step_all():
        pass
    cpu1 = proc.cpu_times()
    tracemalloc.stop()
    for e in ls.cs.events:
        if e["type"] == "step":
            lp = min(int(e["t_first"] * fs // (L // 2)), loops - 1)
            per_loop[lp]["steps"].append({"t_in_loop": e["t_first"] - lp * L / rate, "size": e["size"],
                                          "via": e["via"], "class": e["classification"]})
    # loop 0 vs the original live rows (same data, same algorithm, same publication size)
    from .live_monitor import load_rows
    orig = load_rows(os.path.join(run_dir, live.get("rows_file", "live_sync_rows.jsonl")))
    keys = ("D_hat", "cfo_hat", "D_meas", "Phi_meas", "pred_abs")
    by_k = {r["k"]: r for r in loop0}
    diffs = {k: max((abs(r[k] - by_k[r["k"]][k]) for r in orig if r["k"] in by_k), default=None) for k in keys}
    state_mism = sum(1 for r in orig if r["k"] in by_k and (r["state"] != by_k[r["k"]]["state"]))
    for pl in per_loop:
        v = pl.pop("pred_abs")
        pl["pred_abs_median"] = float(np.median(v)) if v else None
    ev = ls.cs.events
    res = {"run_dir": os.path.basename(run_dir), "loops": loops, "loop_period_s": L / rate,
           "data_s": src.k * src.step / rate, "wall_s": time.perf_counter() - t0,
           "cpu_s": (cpu1.user - cpu0.user) + (cpu1.system - cpu0.system),
           "summary": ls.summary(), "per_loop": per_loop,
           "loop0_vs_original_live": {"original_rows": len(orig), "loop0_rows": len(loop0),
                                      "matched": sum(r["k"] in by_k for r in orig), "max_abs_diff": diffs,
                                      "state_mismatches": state_mism},
           "gaps": [e for e in ev if e["type"] == "monitor_data_gap"],
           "invalid_intervals": [e for e in ev if e["type"] == "invalid_interval"],
           "tracker_history_len": len(ls.cs.trk.D) if ls.cs.trk else None, "memory_samples": samples,
           "note": "replayed 60 s recording x loops with explicit monitoring gaps; NOT a continuous 10-min signal"}
    rss = [s_["rss_mb"] for s_ in samples]
    tm = [s_["traced_mb"] for s_ in samples]
    half = len(samples) // 2
    res["memory"] = {"rss_mb_first": rss[0], "rss_mb_max": max(rss), "rss_mb_last": rss[-1],
                     "rss_growth_second_half_mb": max(rss[half:]) - min(rss[half:]) if half else None,
                     "traced_mb_max": max(tm), "traced_growth_second_half_mb": max(tm[half:]) - min(tm[half:]) if half else None}
    return res


def main(run_id="20261018_000007_dual_capture_60s_1024000", loops=10):
    from ..provenance.runs import PROCESSED, RAW
    d = os.path.join(RAW, run_id)
    out = os.path.join(PROCESSED, OUT)
    os.makedirs(out, exist_ok=True)
    wr = writer_replay(d)
    print(json.dumps(wr, indent=1))
    with open(os.path.join(out, "sw_writer_replay.json"), "w") as f:
        json.dump({"run_id": run_id, "streams": wr}, f, indent=1)
    sk = monitor_soak(d, loops)
    with open(os.path.join(out, "sw_monitor_soak_10min.json"), "w") as f:
        json.dump(sk, f, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    print(json.dumps({k: sk[k] for k in ("data_s", "wall_s", "cpu_s", "memory", "loop0_vs_original_live",
                                         "tracker_history_len")}, indent=1, default=str))
    print(json.dumps(sk["summary"], indent=1, default=str))
    for i, pl in enumerate(sk["per_loop"]):
        print(i, pl["rows"], pl["valid"], round(pl["first_valid_s"] or -1, 3), pl["pred_abs_median"],
              [(round(s["t_in_loop"], 3), round(s["size"], 2), s["via"]) for s in pl["steps"]])


if __name__ == "__main__":
    import sys
    main(*sys.argv[1:2])
