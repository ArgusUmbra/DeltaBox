"""Streaming reconciliation v2 (Phases 009G/009H): the integrity checks follow the recording's provenance.

reconcile_stream (v1, unchanged) compares primary bytes with the deterministic content whenever config.json names
a synthetic content spec - which the v1 hardware runner wrote for real recordings too (009F).  v2:
  1 provenance.classify() decides HARDWARE or SYNTHETIC from the acquisition records; unknown or inconsistent
    metadata is an explicit failure (verdict PROVENANCE_ERROR), never a silent default
  2 SYNTHETIC: reconcile_stream with the content comparison (as v1)
  3 HARDWARE: reconcile_stream with the content comparison OFF (there is no reference content for real IQ), plus
    real-recording integrity checks, every one of which must hold:
      H_segments       every journalled IQ / timeline file present and re-read with its journal SHA-256 (v1 pass)
      H_reassembly     contiguous from byte 0; recorded == acquired bytes per receiver; no unrecorded range
      H_timeline       every declared receiver: as many callback records as PRIMARY_SEALED journalled callbacks,
                       the last ending exactly at its recorded byte count, monotonic times, positive byte steps
      H_sealed         PRIMARY_SEALED journalled and its totals equal the files
      H_readback       VERIFIED.json (stop-time read-back) verified
      H_manifest       every file listed in the session manifest.json re-hashed equal (files written after the
                       manifest - VERIFIED.json, hw_run.json, provenance.json, reconcile outputs - are not in it)
      H_no_sim_paths   no simulation-discarded or recovered segment
A recording file that is missing or unreadable during reassembly is an explicit INTEGRITY_FAILED (error recorded;
read-back and manifest checks still evaluated), never an unhandled exception.
Read-only on the session; writes OUT_DIR/{reconciled_obs.jsonl, reconcile_summary.json, reconcile_v2.json}.
Usage: python -m deltabox.sweep.v5.reconcile_stream_v2 SESSION_DIR OUT_DIR"""
import hashlib
import json
import os
import sys

import numpy as np

from . import provenance as PV
from . import reconcile_stream as RS1
from . import shm as SH
from .journal import read_journal

VERSION = "reconcile_stream/2"


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def record_checks(sdir):
    """The checks that need no reassembly: stop-time read-back record and session manifest re-hash."""
    ck = {}
    ver = os.path.join(sdir, "VERIFIED.json")
    ck["H_readback"] = os.path.exists(ver) and json.load(open(ver, encoding="utf-8")).get("verified") is True
    man = os.path.join(sdir, "manifest.json")
    bad = []
    if os.path.exists(man):
        for rel, v in json.load(open(man, encoding="utf-8"))["files"].items():
            p = os.path.join(sdir, rel)
            if not os.path.isfile(p) or os.path.getsize(p) != v["bytes"] or _sha(p) != v["sha256"]:
                bad.append(rel)
    ck["H_manifest"] = os.path.exists(man) and not bad
    return ck, bad


def hardware_checks(sdir, rs):
    pdir = os.path.join(sdir, "primary")
    jr, _ = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    seg = rs["segments"]
    n_rx = int(json.load(open(os.path.join(sdir, "config.json"), encoding="utf-8"))["layout"]["n_rx"])
    rxs = [str(r) for r in range(n_rx)]                  # every receiver the session declares, not only those found
    re = rs["reassembly"]
    ck = {"H_segments": not seg["hash_mismatch"] and not seg["missing"] and seg["files_checked"] > 0,
          "H_reassembly": sorted(re) == rxs and all(v["contiguous"] and v["all_acquired_bytes_recorded"] for v in re.values())
                          and not rs["not_recorded"],
          "H_no_sim_paths": seg["discarded_regenerated_ok"] == 0 and not seg["discarded_regenerated_bad"]
                            and seg["recovered_segments"] == 0}
    sealed = next((e for e in reversed(jr) if e["event"] == "PRIMARY_SEALED"), None)
    tl_ok = sealed is not None
    for rx in rxs:
        parts = [np.fromfile(os.path.join(pdir, f), SH.TL_DTYPE) for f in sorted(os.listdir(pdir))
                 if f.startswith(f"tl_r{rx}_s") and f.endswith(".bin")]
        tl = np.concatenate(parts) if parts else np.zeros(0, SH.TL_DTYPE)
        tl_ok &= (rx in re and len(tl) > 0 and int(tl["bytes"][-1]) == re[rx]["bytes"] and bool(np.all(np.diff(tl["t"]) > 0))
                  and bool(np.all(np.diff(tl["bytes"]) > 0))
                  and sealed is not None and len(tl) == int((sealed["totals"].get(rx) or {}).get("callbacks", -1)))
    ck["H_timeline"] = bool(tl_ok)
    ck["H_sealed"] = sealed is not None and sorted(sealed["totals"]) == rxs and all(
        rx in re and int(sealed["totals"][rx]["bytes"]) == re[rx]["bytes"] for rx in rxs)
    rc, bad = record_checks(sdir)
    ck.update(rc)
    return ck, bad


def eligibility_split(obs_path, rs):
    """Frequency verification and measurement eligibility are reported SEPARATELY (never merged): a slot can be
    frequency-verified (driver readback + window attribution) and still not measurement-eligible (e.g. a loss
    certification withheld), and the reverse is impossible by construction - counted here, not assumed."""
    fv, el, status, cross = {}, {}, {}, {}
    for line in open(obs_path, encoding="utf-8"):
        o = json.loads(line)
        a, b = bool(o.get("frequency_verified")), bool(o.get("baseline_eligible"))
        fv[a] = fv.get(a, 0) + 1
        el[b] = el.get(b, 0) + 1
        status[o.get("status")] = status.get(o.get("status"), 0) + 1
        key = f"frequency_verified={a}, measurement_eligible={b}"
        cross[key] = cross.get(key, 0) + 1
    return {"frequency_verification": {"verified_slots": fv.get(True, 0), "not_verified_slots": fv.get(False, 0),
                                       "attribution_checks": rs["frequency_attribution"]},
            "measurement_eligibility": {"eligible_slots": el.get(True, 0), "not_eligible_slots": el.get(False, 0),
                                        "statuses": status},
            "frequency_vs_eligibility": cross,
            "eligible_without_frequency_verification": cross.get("frequency_verified=False, measurement_eligible=True", 0)}


def reconcile(sdir, out_dir, registered_roles=None):
    os.makedirs(out_dir, exist_ok=True)
    try:
        prov = PV.classify(sdir, registered_roles)
    except PV.ProvenanceError as e:
        res = {"version": VERSION, "session": os.path.basename(sdir), "verdict": "PROVENANCE_ERROR", "error": str(e),
               "verdict_integrity": False}
        with open(os.path.join(out_dir, "reconcile_v2.json"), "x", encoding="utf-8", newline="\n") as f:
            json.dump(res, f, indent=1)
        return res
    hw = prov["recording_type"] == "HARDWARE"
    try:
        rs = RS1.reconcile_stream(sdir, out_dir, verify_bytes=not hw)
    except (OSError, ValueError, KeyError) as e:      # a missing or unreadable recording file: explicit failure
        rc, bad = record_checks(sdir)
        res = {"version": VERSION, "session": os.path.basename(sdir), "provenance": prov, "verdict": "INTEGRITY_FAILED",
               "verdict_integrity": False, "error": f"session could not be reassembled: {e!r}",
               "manifest_mismatch_files": bad}
        if hw:
            res["hardware_integrity_checks"] = dict(
                {k: False for k in ("H_segments", "H_reassembly", "H_no_sim_paths", "H_timeline", "H_sealed")}, **rc)
        else:
            res["record_checks"] = rc
        with open(os.path.join(out_dir, "reconcile_v2.json"), "x", encoding="utf-8", newline="\n") as f:
            json.dump(res, f, indent=1, default=str)
        return res
    res = {"version": VERSION, "session": os.path.basename(sdir), "provenance": prov,
           "content_comparison": "not applicable (real hardware recording)" if hw else rs["segments"]["bytes_equal_content"],
           "accounting": rs["accounting"], "mismatches": rs["mismatches"], "availability": rs["availability"]}
    res.update(eligibility_split(os.path.join(out_dir, "reconciled_obs.jsonl"), rs))
    if hw:
        ck, bad = hardware_checks(sdir, rs)
        res["hardware_integrity_checks"] = ck
        res["manifest_mismatch_files"] = bad
        res["verdict_integrity"] = all(ck.values()) and res["eligible_without_frequency_verification"] == 0
    else:
        res["verdict_integrity"] = bool(rs["verdict_integrity"]) and rs["segments"]["bytes_equal_content"] is not False \
            and res["eligible_without_frequency_verification"] == 0
    res["verdict"] = "INTEGRITY_OK" if res["verdict_integrity"] else "INTEGRITY_FAILED"
    with open(os.path.join(out_dir, "reconcile_v2.json"), "x", encoding="utf-8", newline="\n") as f:
        json.dump(res, f, indent=1, default=str)
    return res


if __name__ == "__main__":
    r = reconcile(sys.argv[1], sys.argv[2])
    print(json.dumps({k: r.get(k) for k in ("verdict", "provenance", "content_comparison", "hardware_integrity_checks",
                                            "accounting", "mismatches")}, indent=1, default=str))
