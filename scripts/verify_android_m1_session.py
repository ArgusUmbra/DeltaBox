"""Windows-side verification of a Delta Box Android M1 session (schema deltabox.android.m1_session/1).

Independently re-reads every file listed in the session manifest (size and SHA-256), checks the recorded status, and
evaluates the M1 criteria proposed in the hardware test protocol.  Read-only: it never writes into the session.

  python scripts/verify_android_m1_session.py <session dir> [--second <session dir>] [--out result.json]

Verdicts: PASS (every criterion met), FAIL (a criterion failed or evidence does not verify), INCOMPLETE (the session
has no manifest: it did not finish).  Matching byte counts are never treated as proof of zero RF sample loss."""
import argparse
import hashlib
import json
import os
import sys

SCHEMA = "deltabox.android.m1_session/1"
MAX_GAP_NS = 30_000_000          # callback interval limit (A5 U-group value), proposed M1 criterion
MIN_DELIVERED_RATIO = 0.999      # delivered / expected (phone clock), proposed M1 criterion


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def verify(d):
    mp = os.path.join(d, "manifest.json")
    if not os.path.isfile(mp):
        return {"verdict": "INCOMPLETE", "session": os.path.basename(d),
                "reason": "no manifest.json: the session did not finish (session_open.json may describe it)"}
    m = json.load(open(mp, encoding="utf-8"))
    if m.get("schema") != SCHEMA:
        return {"verdict": "FAIL", "session": os.path.basename(d), "reason": f"unknown schema {m.get('schema')!r}"}
    files = {}
    for name, v in m.get("files", {}).items():
        p = os.path.join(d, name)
        if os.path.basename(name) != name or not os.path.isfile(p):
            files[name] = "MISSING"
        elif os.path.getsize(p) != v["bytes"]:
            files[name] = "SIZE"
        else:
            files[name] = "OK" if sha256(p) == v["sha256"] else "HASH"
    crit = {}
    rx = m.get("receivers", {})
    for role, r in sorted(rx.items()):
        s, rec, der = r.get("stats") or {}, r.get("recording") or {}, r.get("derived") or {}
        ratio = der.get("delivered_over_expected")
        crit[role] = {
            "delivered_over_expected_ge_0.999": ratio is not None and ratio >= MIN_DELIVERED_RATIO,
            "no_ring_drops": s.get("drop_chunks") == 0,
            "no_usb_transfer_loss": s.get("xfer_lost") == 0 and s.get("submit_failures") == 0,
            "max_callback_gap_le_30ms": s.get("max_callback_gap_ns") is not None and s["max_callback_gap_ns"] <= MAX_GAP_NS,
            "recording_complete": rec.get("complete") is True and rec.get("bytes") == m["config"]["record_bytes"],
            "recording_verified_on_device": rec.get("verified") is True,
            "recording_verified_here": files.get(rec.get("file")) == "OK",
            "clean_stop": r.get("stopped") is True and r.get("closed") is True and s.get("state_name") == "STOPPED",
        }
    problems = [f"{k}: {v}" for k, v in files.items() if v != "OK"]
    problems += [f"{role}: {c}" for role, cs in crit.items() for c, ok in cs.items() if not ok]
    if len(rx) != 2:
        problems.append(f"{len(rx)} receivers in the manifest, expected 2")
    if m.get("status") != "COMPLETE":
        problems.append(f"session status {m.get('status')}: {m.get('incomplete_reasons')}")
    return {"verdict": "PASS" if not problems else "FAIL", "session": m.get("run_id"), "status": m.get("status"),
            "simulated": m.get("simulated"), "files": files, "criteria": crit, "problems": problems,
            "native_build": (m.get("host") or {}).get("native_build"),
            "not_established": m.get("limits_of_evidence", [])}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--second", help="a second session of the same receivers (re-open criterion)")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = verify(a.session)
    if a.second:
        r2 = verify(a.second)
        res["second_session"] = {"session": r2.get("session"), "verdict": r2["verdict"]}
        if r2["verdict"] != "PASS":
            res["problems"] = res.get("problems", []) + ["second session (re-open) did not PASS"]
            res["verdict"] = "FAIL" if res["verdict"] == "PASS" else res["verdict"]
    text = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
