"""Post-run reconciliation of live monitoring with the primary recording (Phase 008S; schema
deltabox.sweep.reconciled_obs/1).  Offline and read-only on every input.

Inputs: the primary v2-form run directory and its attribution_v2 output (the frequency-attribution checks), the
live monitoring directory (live_observations.jsonl, worker_ledger.jsonl, slot_delivery.jsonl) and the spool
directory (spool_log.jsonl, spool files).  Steps:
  1 spectral_obs v1 on the primary recording -> the FINAL record of every scheduled slot (the only source of a
    verified observation); written unchanged into OUT_DIR/spectral_obs_v1
  2 every spool file: re-hashed (unchanged since the spool wrote it?) and compared with the same byte span of the
    primary iq_<rx>.u8 (spool = primary?)
  3 per slot: the committed live record (only windows with a ledger DONE), its delivery status, and checks against
    the final record: sample range equal, provisional vs final sample-loss flag, live vs final channel power
  4 outcome per slot (exactly one):
      CONSISTENT_VERIFIED      live measured; final MEASURED_VERIFIED; spool = primary; same sample range
      LIVE_UNCERTAIN           live measured; final MEASURED_UNVERIFIED or DC_CONTAMINATED
      LIVE_INCORRECT           live measured; final has no valid measurement (contradicted, failed, loss, ...)
      LIVE_WITHHELD            live not measured; final not measured either
      LIVE_WITHHELD_FINAL_VALID live not measured (e.g. provisional loss flag) but final measured
      LIVE_SPOOL_MISMATCH      the spool copy differs from the primary recording (live measurement void)
      LIVE_MISSING             no committed live record (dropped, interrupted, evicted, ...; delivery status kept)
  baseline_eligible comes ONLY from the final record: MEASURED_VERIFIED with a complete configuration key.  Live
  records and historical verdicts are never rewritten; OUT_DIR must be new.
Usage: python -m deltabox.sweep.reconcile_v3 RUN_DIR ATT_DIR LIVE_DIR SPOOL_DIR OUT_DIR [--cycle C --sample-shift N]
       [--wrapper-record JSON] [--setup-id ID]"""
import argparse
import hashlib
import json
import os

import numpy as np

from . import live_monitor as LM
from . import spectral_obs as SO

SCHEMA = "deltabox.sweep.reconciled_obs/1"
VERSION = "reconcile_v3/1"
LIVE_MEASURED = ("LIVE_MEASURED", "LIVE_DC")


def _tree(d):
    return {os.path.relpath(os.path.join(a, f), d): SO.sha_file(os.path.join(a, f)) for a, _, fs in os.walk(d) for f in fs}


def outcome(live, final, spool_ok, range_ok):
    if live is None:
        return "LIVE_MISSING"
    if live["quality_live"] in ("LIVE_SPOOL_MISMATCH", "LIVE_SPOOL_MISSING") or spool_ok is False:
        return "LIVE_SPOOL_MISMATCH"
    lm, fq = live["quality_live"] in LIVE_MEASURED, final["quality"]
    if lm:
        if fq == "MEASURED_VERIFIED" and range_ok:
            return "CONSISTENT_VERIFIED"
        if fq in ("MEASURED_UNVERIFIED", "DC_CONTAMINATED") or (fq == "MEASURED_VERIFIED" and not range_ok):
            return "LIVE_UNCERTAIN"
        return "LIVE_INCORRECT"
    return "LIVE_WITHHELD_FINAL_VALID" if final["measurement"] is not None else "LIVE_WITHHELD"


def reconcile(run_dir, att_dir, live_dir, spool_dir, out_dir, cycle=0, sample_shift=0, wrapper_record=None,
              setup_id=None):
    if os.path.exists(out_dir):
        raise SO.IncompatibleInput(f"output directory exists: {out_dir}")
    before = {"live": _tree(live_dir), "spool": _tree(spool_dir)}
    s_final, final = SO.process(run_dir, att_dir, os.path.join(out_dir, "spectral_obs_v1"), wrapper_record, setup_id)
    meta = json.load(open(os.path.join(run_dir, "run_v2.json"), encoding="utf-8"))
    iq = {r: np.memmap(os.path.join(run_dir, f"iq_{r}.u8"), np.uint8, "r") for r in meta["roles"]}
    committed, interrupted, corrupt, uncommitted, _ = LM.read_committed(live_dir)
    dpath = os.path.join(live_dir, "slot_delivery.jsonl")
    delivery = {(d["cycle"], d["seq"]): d["status"] for d in map(json.loads, open(dpath, encoding="utf-8"))} \
        if os.path.exists(dpath) else {}
    spool = {}
    for row in map(json.loads, open(os.path.join(spool_dir, "spool_log.jsonl"), encoding="utf-8")):
        if row.get("cycle", 0) != cycle or "spool_file" not in row:
            continue
        p = os.path.join(spool_dir, row["spool_file"])
        b0 = row["byte_offset"] - 2 * sample_shift
        prim = np.asarray(iq[row["rx"]][b0:b0 + row["bytes"]]) if b0 >= 0 else np.zeros(0, np.uint8)
        file_sha = SO.sha_file(p) if os.path.exists(p) else None
        spool[row["window"]] = {"file_unchanged": file_sha == row["sha256"],
                                "equals_primary": file_sha is not None and len(prim) == row["bytes"]
                                and hashlib.sha256(prim.tobytes()).hexdigest() == file_sha}
    recs, counts = [], {}
    for f in final:
        q = f["seq"]
        live = committed.get((cycle, q))
        sp = spool.get(f["window"])
        spool_ok = None if sp is None else (sp["file_unchanged"] and sp["equals_primary"])
        fr = (f["timing"]["sample_start"], f["timing"]["sample_end"]) if f.get("executed") else None
        lr = tuple(x - sample_shift for x in live["sample_range"]) if live and live.get("sample_range") else None
        range_ok = lr is not None and fr is not None and lr == tuple(fr)
        oc = outcome(live, f, spool_ok, range_ok)
        lm = live["measurement"] if live else None
        fm = f["measurement"]
        rec = {"schema": SCHEMA, "version": VERSION, "cycle": cycle, "seq": q, "window": f["window"],
               "rx": f.get("rx"), "requested_hz": f["requested_hz"],
               "delivery_status": delivery.get((cycle, q), "NO_DELIVERY_RECORD"),
               "live": None if live is None else {k: live[k] for k in ("state_live", "quality_live", "sample_range",
                                                                        "provisional_loss_ms", "spool_integrity")},
               "final": {"quality": f["quality"], "frequency_state": f["frequency"]["state"],
                         "verified": f["frequency"]["verified"], "sample_range": list(fr) if fr else None,
                         "discontinuity": (f.get("sample_loss") or {}).get("discontinuity"),
                         "channel_dbfs": fm["channel_dbfs"]["value"] if fm else None},
               "checks": {"spool_equals_primary": spool_ok, "sample_range_equal": range_ok if live else None,
                          "range_diff_samples": (None if lr is None or fr is None else [lr[0] - fr[0], lr[1] - fr[1]]),
                          "loss_flag_agrees": (None if live is None or not f.get("executed")
                                               else bool(live["provisional_loss_ms"]) == bool((f.get("sample_loss") or {}).get("discontinuity"))),
                          "live_minus_final_channel_db": (lm["channel_dbfs"]["value"] - fm["channel_dbfs"]["value"]
                                                          if lm and fm else None)},
               "outcome": oc,
               "baseline_eligible": f["quality"] == "MEASURED_VERIFIED" and bool(f.get("config_key_complete"))}
        counts[oc] = counts.get(oc, 0) + 1
        recs.append(rec)
    if {"live": _tree(live_dir), "spool": _tree(spool_dir)} != before:
        raise SO.IncompatibleInput("live or spool directory changed during reconciliation")
    with open(os.path.join(out_dir, "reconciled_obs_v1.jsonl"), "x", encoding="utf-8") as fo:
        fo.writelines(SO.canonical(r) + "\n" for r in recs)
    dm = [abs(r["checks"]["live_minus_final_channel_db"]) for r in recs if r["checks"]["live_minus_final_channel_db"] is not None]
    summary = {"schema": SCHEMA, "version": VERSION, "processor_sha256": SO.sha_file(os.path.abspath(__file__)),
               "cycle": cycle, "sample_shift": sample_shift, "records": len(recs), "outcomes": counts,
               "baseline_eligible": sum(r["baseline_eligible"] for r in recs),
               "final_quality_counts": s_final["quality_counts"], "spool_windows_checked": len(spool),
               "spool_equals_primary": sum(1 for v in spool.values() if v["file_unchanged"] and v["equals_primary"]),
               "range_mismatches": sum(1 for r in recs if r["checks"]["sample_range_equal"] is False),
               "loss_flag_disagreements": sum(1 for r in recs if r["checks"]["loss_flag_agrees"] is False),
               "live_minus_final_channel_db_max_abs": max(dm) if dm else None,
               "live_corrupt_lines": corrupt, "live_uncommitted_records": uncommitted,
               "inputs_unchanged": True, "final_chain_head": s_final["chain_head_sha256"]}
    with open(os.path.join(out_dir, "reconciliation_summary.json"), "x", encoding="utf-8") as fo:
        json.dump(summary, fo, indent=1, sort_keys=True)
    return summary, recs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for a in ("run_dir", "att_dir", "live_dir", "spool_dir", "out_dir"):
        ap.add_argument(a)
    ap.add_argument("--cycle", type=int, default=0)
    ap.add_argument("--sample-shift", type=int, default=0)
    ap.add_argument("--wrapper-record")
    ap.add_argument("--setup-id")
    a = ap.parse_args(argv)
    s, _ = reconcile(a.run_dir, a.att_dir, a.live_dir, a.spool_dir, a.out_dir, a.cycle, a.sample_shift,
                     a.wrapper_record, a.setup_id)
    print(json.dumps(s, indent=1))


if __name__ == "__main__":
    main()
