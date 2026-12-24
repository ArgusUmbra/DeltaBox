"""Bounded passive-radar input from verified Phase 3 dual recordings (Task 003A).  Raw IQ is only read (memmap).

RecordingSource returns channel samples [a, b) of one stream by ABSOLUTE channel index, computed from the raw bytes
exactly as the live monitor channelised them (align.extract_stream with the fixed live DC 127.4, digital mixer phase
from the absolute raw index, same FIR): the slice is read with WARM extra outputs in front that are discarded, so
filter warm-up never reaches the caller.  Channel sample c <-> raw sample 2c of the same stream.
open_run() checks the manifest SHA-256 of the sync rows / events and (unless verify_iq=False, used only by unit
tests on temporary files) of both IQ files before anything is processed - integrity checking is never skipped
silently: the result records what was verified.
"""
import json
import os

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp.live import DC
from .live_monitor import load_rows

WARM = 64


class RecordingSource:
    def __init__(self, raw, rate, offset_hz):
        self.raw, self.rate, self.offset = raw, rate, offset_hz
        self.n = len(raw) // 2 // A.CH_DECIM            # whole channel samples available

    def get(self, a, b):
        if a < WARM or b > self.n or a > b:
            raise IndexError(f"recording read [{a},{b}) outside usable [{WARM},{self.n})")
        y, _ = A.extract_stream(self.raw, A.CH_DECIM * (a - WARM), A.CH_DECIM * b, self.rate, self.offset, dc=DC)
        return y[WARM:WARM + (b - a)]


def open_run(run_dir, verify_iq=True):
    man = json.load(open(os.path.join(run_dir, "manifest.json")))
    checked = {}
    names = ["live_sync_rows.jsonl", "live_sync.json"] + (["iq_ref.u8", "iq_surv.u8"] if verify_iq else [])
    for fn in names:
        rec = man["files"].get(fn)
        if rec is None:
            raise ValueError(f"{fn} not in manifest")
        ok = DF.sha256_file(os.path.join(run_dir, fn)) == rec["sha256"]
        checked[fn] = ok
        if not ok:
            raise ValueError(f"manifest SHA-256 mismatch for {fn}: analysis stopped")
    meta, st = DF.load_capture(run_dir)
    live = json.load(open(os.path.join(run_dir, "live_sync.json")))
    cfg = live["config"]
    rows = load_rows(os.path.join(run_dir, "live_sync_rows.jsonl"))
    s0 = meta["streams"][0]
    src = {lb: RecordingSource(st[lb]["iq"], cfg["rate"], cfg["offset_hz"]) for lb in ("ref", "surv")}
    return {"run_id": meta["run_id"], "dir": run_dir, "meta": meta, "cfg": cfg, "rows": rows,
            "events": live["events"], "src": src, "fs": cfg["rate"] // A.CH_DECIM,
            "N": int(round(cfg["block_s"] * cfg["rate"] / A.CH_DECIM)),
            "verified": checked, "iq_verified": verify_iq,
            "settings": {"rate": cfg["rate"], "center_hz": s0["center_freq_hz"], "station_hz": s0["station_hz"],
                         "offset_hz": cfg["offset_hz"],
                         "gain_tenth_db": {s["label"]: s["configured"]["gain_tenth_db"] for s in meta["streams"]},
                         "roles": {s["label"]: s["role"] for s in meta["streams"]},
                         "started_wall": meta.get("started_wall")}}


def provenance(run, c):
    """Absolute sample-index / time provenance of a CPI built from a recording."""
    fs = run["fs"]
    return {"run_id": run["run_id"], "surv_channel_index": [c["n0"], c["n0"] + c["N"]],
            "surv_raw_index": [A.CH_DECIM * c["n0"], A.CH_DECIM * (c["n0"] + c["N"])],
            "ref_channel_index_approx": [c["n0"] + c["D_first"], c["n0"] + c["N"] + c["D_last"]],
            "stream_time_s": [c["n0"] / fs, (c["n0"] + c["N"]) / fs], "blocks": [c["k0"], c["k0"] + c["nblk"] - 1],
            "sync_mode": c["mode"], "started_wall": run["settings"]["started_wall"]}
