"""Write-once BES snapshot store and append-only, hash-chained registry.

results/processed/bes/<bes_id>/   bes_snapshot.json  rem_records.jsonl  BES_REPORT.md  SHA256SUMS.txt  (read-only)
results/processed/bes/registry.jsonl   one line per event (CREATED / REPRODUCED), each carrying the SHA-256 of the
                                       previous line; nothing is ever edited or removed.
There is no update or delete operation.  A changed environment yields a new snapshot with a new id.
"""
import datetime as dt
import json
import os
import stat

from . import canon

FILES = ("bes_snapshot.json", "rem_records.jsonl", "BES_REPORT.md")


class Immutable(Exception):
    pass


def _sha_file(p):
    with open(p, "rb") as f:
        return canon.sha_bytes(f.read())


def registry_path(root):
    return os.path.join(root, "registry.jsonl")


def read_registry(root):
    p = registry_path(root)
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def verify_registry(root):
    lines, prev, probs = [], None, []
    p = registry_path(root)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            lines = [l.rstrip("\n") for l in f if l.strip()]
    for i, l in enumerate(lines):
        e = json.loads(l)
        if e.get("prev_line_sha256") != prev:
            probs.append(f"registry line {i + 1}: hash chain broken")
        prev = canon.sha_bytes(l.encode())
    return {"lines": len(lines), "ok": not probs, "problems": probs}


def _append_registry(root, event):
    chk = verify_registry(root)
    if not chk["ok"]:
        raise Immutable("registry hash chain broken; refusing to append: " + "; ".join(chk["problems"]))
    p = registry_path(root)
    prev = None
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            lines = [l.rstrip("\n") for l in f if l.strip()]
        prev = canon.sha_bytes(lines[-1].encode()) if lines else None
    line = canon.dumps(dict(event, prev_line_sha256=prev))
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
    return canon.sha_bytes(line.encode())


def write(root, bes_id, snapshot_bytes, rem_bytes, report_text, registry_event):
    """Create <root>/<bes_id>/ exclusively.  If it exists with identical content the scan is recorded as REPRODUCED
    and nothing is rewritten; if it exists with different content the write is refused."""
    os.makedirs(root, exist_ok=True)
    d = os.path.join(root, bes_id)
    payload = {"bes_snapshot.json": snapshot_bytes, "rem_records.jsonl": rem_bytes,
               "BES_REPORT.md": report_text.encode("utf-8")}
    if os.path.exists(d):
        same = all(os.path.exists(os.path.join(d, n)) and _sha_file(os.path.join(d, n)) == canon.sha_bytes(b)
                   for n, b in payload.items())
        if not same:
            raise Immutable(f"{bes_id} exists with different content; BES snapshots are never rewritten")
        _append_registry(root, dict(registry_event, event="REPRODUCED", bes_id=bes_id))
        return d, "REPRODUCED"
    os.makedirs(d, exist_ok=False)
    sums = []
    for n, b in payload.items():
        p = os.path.join(d, n)
        with open(p, "xb") as f:
            f.write(b)
        sums.append(f"{canon.sha_bytes(b)}  {n}")
    with open(os.path.join(d, "SHA256SUMS.txt"), "x", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(sums) + "\n")
    for n in list(payload) + ["SHA256SUMS.txt"]:
        os.chmod(os.path.join(d, n), stat.S_IREAD)
    _append_registry(root, dict(registry_event, event="CREATED", bes_id=bes_id))
    return d, "CREATED"


def load(root, bes_id):
    """Snapshot as a deep read-only mapping."""
    with open(os.path.join(root, bes_id, "bes_snapshot.json"), encoding="utf-8") as f:
        return canon.freeze(json.load(f))


def verify(root, bes_id):
    """Recompute file hashes, the content address, read-only flags and the registry chain."""
    d = os.path.join(root, bes_id)
    probs = []
    sums = {}
    with open(os.path.join(d, "SHA256SUMS.txt"), encoding="utf-8") as f:
        for l in f:
            if l.strip():
                h, n = l.strip().split("  ", 1)
                sums[n] = h
    for n in FILES:
        p = os.path.join(d, n)
        if not os.path.exists(p):
            probs.append(f"{n} missing")
            continue
        if _sha_file(p) != sums.get(n):
            probs.append(f"{n} SHA-256 differs from SHA256SUMS.txt")
        if os.stat(p).st_mode & stat.S_IWRITE:
            probs.append(f"{n} is writable (expected read-only)")
    with open(os.path.join(d, "bes_snapshot.json"), encoding="utf-8") as f:
        snap = json.load(f)
    body = {k: v for k, v in snap.items() if k != "bes_id"}
    if not bes_id.endswith(canon.sha(body)[:12]) or snap.get("bes_id") != bes_id:
        probs.append("content address does not match the snapshot content")
    with open(os.path.join(d, "rem_records.jsonl"), "rb") as f:
        if canon.sha_bytes(f.read()) != snap.get("rem_records_sha256"):
            probs.append("rem_records.jsonl differs from the hash recorded in the snapshot")
    reg = verify_registry(root)
    if not reg["ok"]:
        probs += reg["problems"]
    created = [e for e in read_registry(root) if e.get("bes_id") == bes_id and e.get("event") == "CREATED"]
    if not created:
        probs.append("bes_id not in registry")
    elif any(e.get("snapshot_sha256") != canon.sha(snap) for e in created):
        probs.append("registry entry does not match the snapshot it names")
    return {"bes_id": bes_id, "ok": not probs, "problems": probs,
            "verified_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
