"""Live CAB tap (Phase 008F): the smallest connection between a running dual capture and the CAB side process.

The frozen live monitor (analysis/live_monitor.py, its own process) already appends one JSON row per 50 ms sync
block to <run>/live_sync_rows.jsonl and flushes about once a second.  The tap FOLLOWS THAT FILE READ-ONLY from a
separate process: the acquisition and the monitor are not modified, do not know the tap exists and never wait for it.
The tap opens no receiver, imports no receiver code and tunes nothing.

Every 40 consecutive blocks (one 2 s window, the 003B CPI length) become one Observation:
  * block_range = the monitor's block indices k; sample_range = the rows' channel-sample index p (first p, last p plus
    one block); stream_time_s = the rows' t_s (first - half block, last + half block); the first and last row's raw
    k / p / t_s are kept verbatim in sync["rows"] (acquisition timestamps preserved);
  * sync = statistics of those rows only (valid fraction by the frozen cpi.block_ok rule, medians of D_hat, cfo_hat,
    pred_abs and p2f_db, and the monitor's own per-block processing time proc_ms);
  * metrics = {} and quality.assessable = False: the frozen 003B chain is NOT run live, so no REM metric exists and
    nothing is scored.  Live windows are UNASSESSABLE by construction - the pilot makes no anomaly claim.
Offers go through cab.process.ProcessChannel (bounded, non-blocking, drop-accounted).
"""
import json
import os

import numpy as np

from ..dsp import cpi as P
from . import interface as C

BLOCKS_PER_WINDOW = 40                    # 2 s at 50 ms blocks (003B CPI length)
LIVE_REASON = "live pilot: frozen 003B quality not computed (sync-level observation only)"


class RowsTail:
    """Incremental, read-only reader of a growing JSON-lines file.  Keeps the incomplete last line until it is
    finished; never seeks backwards; never writes."""

    def __init__(self, path):
        self.path, self.offset, self.partial, self.bad_lines, self.f = path, 0, b"", 0, None

    def poll(self):
        if self.f is None:
            if not os.path.exists(self.path):
                return []
            self.f = open(self.path, "rb")
        self.f.seek(self.offset)
        data = self.f.read()
        if not data:
            return []
        self.offset += len(data)
        buf = self.partial + data
        lines = buf.split(b"\n")
        self.partial = lines.pop()                     # b"" when the data ended on a newline
        out = []
        for l in lines:
            if not l.strip():
                continue
            try:
                out.append(json.loads(l))
            except ValueError:
                self.bad_lines += 1
        return out

    def close(self):
        if self.f is not None:
            self.f.close()
            self.f = None


class WindowBuilder:
    """Groups rows into fixed 40-block windows aligned at k = 0, 40, 80, ...  A window is emitted once a row beyond
    it has arrived (or at flush); missing blocks are counted, never invented."""

    def __init__(self, run_id, bes_id, baseline_version, block_s=0.05, nblk=BLOCKS_PER_WINDOW, source="live"):
        self.run_id, self.bes_id, self.version, self.source = run_id, bes_id, baseline_version, source
        self.block_s, self.nblk = block_s, nblk
        self.rows, self.seq, self.max_k = {}, 0, -1

    def add(self, rows):
        out = []
        for r in rows:
            k = int(r["k"])
            self.rows[k] = r
            self.max_k = max(self.max_k, k)
        while self.rows:
            w0 = (min(self.rows) // self.nblk) * self.nblk
            if self.max_k < w0 + self.nblk:            # window not complete yet
                break
            out.append(self._emit(w0))
        return out

    def flush(self):
        out = []
        while self.rows:
            out.append(self._emit((min(self.rows) // self.nblk) * self.nblk))
        return out

    def _emit(self, w0):
        ks = range(w0, w0 + self.nblk)
        blk = [self.rows.pop(k, None) for k in ks]
        present = [r for r in blk if r is not None]
        ok = [P.block_ok(r) for r in blk]

        def med(key):
            v = [float(r[key]) for r in present if isinstance(r.get(key), (int, float))]
            return round(float(np.median(v)), 6) if v else None

        first, last = present[0], present[-1]
        half = self.block_s / 2
        sync = {"valid_fraction": round(float(np.mean(ok)), 4), "blocks_missing": self.nblk - len(present),
                "D_hat_median": med("D_hat"), "cfo_hat_median_hz": med("cfo_hat"), "pred_abs_median": med("pred_abs"),
                "p2f_db_median": med("p2f_db"), "monitor_proc_ms_median": med("proc_ms"),
                "monitor_proc_ms_max": max((float(r["proc_ms"]) for r in present if "proc_ms" in r), default=None),
                "rows": {"first": {k: first.get(k) for k in ("k", "p", "t_s")},
                         "last": {k: last.get(k) for k in ("k", "p", "t_s")}}}
        dk = int(last["k"]) - int(first["k"])                  # samples per block from the rows themselves
        bs = int(round((float(last["p"]) - float(first["p"])) / dk)) if dk > 0 else 0
        obs = C.Observation(seq=self.seq, source=self.source, run_id=self.run_id,
                            sample_range=(int(first["p"]), int(last["p"]) + max(bs, 0)),
                            block_range=(w0, w0 + self.nblk - 1),
                            stream_time_s=(round(float(first["t_s"]) - half, 6), round(float(last["t_s"]) + half, 6)),
                            sync=sync, metrics={}, quality={"assessable": False, "reasons": [LIVE_REASON]},
                            bes_id=self.bes_id, baseline_version=self.version)
        self.seq += 1
        return obs
