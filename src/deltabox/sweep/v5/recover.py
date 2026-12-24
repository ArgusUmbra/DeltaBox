"""Crash recovery of a v5 session directory (read-only on sealed files; never deletes, never pads).

  - every SEGMENT_SEALED / SLOTS_SEALED / WINDOWS_SEALED file in journal_recorder.jsonl is re-hashed against its entry
  - every NAME.partial left by a crash or a write error is hashed as it is; IQ partials are checked against their
    timeline partial (the last consistent callback is min(timeline records, whole transfers of IQ)); the file is
    renamed NAME.recovered (contents unchanged) and listed with status TRUNCATED_AT_CRASH
  - writes recovery_manifest.json (mode "x")
Usage: python -m deltabox.sweep.v5.recover SESSION_DIR"""
import hashlib
import json
import os
import sys

from . import shm as SH
from .journal import read_journal


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def recover(sdir, buf_len=16384):
    pdir = os.path.join(sdir, "primary")
    jr, torn = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    sealed, bad = 0, []
    for e in jr:
        items = []
        if e["event"] == "SEGMENT_SEALED":
            items = [(e["iq"]["file"], e["iq"]["sha256"]), (e["tl"]["file"], e["tl"]["sha256"])]
        elif e["event"] in ("SLOTS_SEALED", "WINDOWS_SEALED"):
            items = [(e["file"], e["sha256"])]
        for f, h in items:
            p = os.path.join(pdir, f)
            if not os.path.exists(p):
                if not any(x["event"] == "SEGMENT_DISCARDED_SIM_VERIFIED" and x.get("file") == f for x in jr):
                    bad.append({"file": f, "problem": "MISSING"})
                continue
            sealed += 1
            if _sha(p) != h:
                bad.append({"file": f, "problem": "HASH_MISMATCH"})
    partial = []
    for f in sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []:
        if not f.endswith(".partial"):
            continue
        p = os.path.join(pdir, f)
        rec = {"file": f, "bytes": os.path.getsize(p), "sha256": _sha(p), "status": "TRUNCATED_AT_CRASH"}
        if f.startswith("iq_"):
            tl = os.path.join(pdir, "tl_" + f[3:].replace(".u8.partial", ".bin.partial"))
            n_tl = os.path.getsize(tl) // SH.TL_DTYPE.itemsize if os.path.exists(tl) else 0
            rec["whole_transfers"] = rec["bytes"] // buf_len
            rec["timeline_records"] = n_tl
            rec["consistent_callbacks"] = min(n_tl, rec["bytes"] // buf_len)
            rec["trailing_partial_transfer_bytes"] = rec["bytes"] % buf_len
        newp = p[:-len(".partial")] + ".recovered"
        os.replace(p, newp)
        rec["renamed_to"] = os.path.basename(newp)
        partial.append(rec)
    sealed_end = any(e["event"] == "PRIMARY_SEALED" for e in jr)
    out = {"session": os.path.basename(sdir), "journal_entries": len(jr), "journal_torn_lines": torn,
           "sealed_files_verified": sealed, "sealed_file_problems": bad, "partial_files": partial,
           "primary_sealed_entry": sealed_end,
           "status": "CLEAN" if sealed_end and not partial and not bad else ("RECOVERED" if not bad else "DAMAGED")}
    with open(os.path.join(sdir, "recovery_manifest.json"), "x", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    return out


if __name__ == "__main__":
    print(json.dumps(recover(sys.argv[1]), indent=1))
