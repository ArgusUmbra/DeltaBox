"""RESEARCH ONLY (Phase 5 Task 005A): drivers for the synchronisation diagnostic benchmark and the validation of the
experimental reliability improvements (research/syncrel.py).  Outputs go to results/processed/phase5_task005a/<stamp>/;
RAW recordings are only read (verified against their manifests by syncdiag.load_run).  Every output carries LABEL.

  python -m deltabox.research.sync005a_eval bench    [OUT]
  python -m deltabox.research.sync005a_eval validate [OUT]
"""
import datetime as dt
import json
import os
import sys
from multiprocessing import Pool

import numpy as np

from . import syncdiag as SD

LABEL = "RESEARCH - Phase 5 Task 005A; not accepted evidence; frozen 003B/003C rules unchanged"


def _j(o):
    if isinstance(o, dict):
        return {str(k): _j(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_j(v) for v in o]
    if isinstance(o, np.ndarray):
        return _j(o.tolist())
    if isinstance(o, (np.floating,)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, float) and not np.isfinite(o):
        return None
    return o


def out_dir(sub=None):
    from ..provenance.runs import PROCESSED
    d = os.path.join(PROCESSED, "phase5_task005a", sub or dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(d, exist_ok=True)
    return d


def _bench_one(label):
    run = SD.load_run(label)
    f = SD.block_features(run)
    m = SD.run_metrics(run, f)
    return label, m, f


def run_bench(out, labels=None, procs=4):
    labels = labels or list(SD.RUNS)
    os.makedirs(os.path.join(out, "features"), exist_ok=True)
    res = {"label": LABEL, "version": SD.VERSION, "runs": {}}
    feats = {}
    with Pool(procs) as pool:
        for label, m, f in pool.imap_unordered(_bench_one, labels):
            res["runs"][label] = m
            feats[label] = f
            SD.save_features(os.path.join(out, "features", f"{label}.csv"), f)
            print("bench", label, m["valid_fraction"], m["cpi_003b_accepted"], flush=True)
    res["explain_all"] = SD.explain(feats)
    res["explain_content_only"] = SD.explain(feats, cols=("ref_dev_khz", "ref_bw_khz", "ref_carrier_db"))
    res["explain_level_only"] = SD.explain(feats, cols=("ref_dbfs", "surv_dbfs", "surv_clip"))
    json.dump(_j(res), open(os.path.join(out, "bench.json"), "w"), indent=1)
    return res


if __name__ == "__main__":
    cmd = sys.argv[1]
    o = sys.argv[2] if len(sys.argv) > 2 else out_dir()
    if cmd == "bench":
        run_bench(o)
    elif cmd == "validate":
        from . import syncrel_eval
        syncrel_eval.main(o)
