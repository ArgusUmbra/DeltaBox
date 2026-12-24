"""Run one run of a frozen v5 hardware protocol (Phase 009A).  Every setting comes from the protocol file; nothing is
typed by the operator except the paths.

    python -m deltabox.sweep.v5.hw_run --protocol P --sha256 H --record AUTH.json --run A1 --volume <qualified root>
    python -m deltabox.sweep.v5.hw_run --protocol P --sha256 H --run A1 --volume <folder> --dry-run-mock

Order (hardware): protocol sha256 -> every source pin (raw sha256, LF-normalised sha256 or git blob of the LF
content must match) -> recording-volume rules and the qualification report named in the run -> operator
authorisation (rtl_source.check_authorisation: frozen protocol + operator record + this run, marked attempted) ->
the session (supervisor.run_session with source "rtlsdr" and the run's settings) -> finalize_and_verify ->
reconcile_stream.  --dry-run-mock runs the identical sequence on rtl_source.MockBackend with the protocol's
predeclared gains, needs no authorisation, opens no receiver, and labels every output DRY_RUN."""
import argparse
import hashlib
import json
import os
import subprocess
import sys

from . import reconcile_stream as RS
from . import removable as RM
from . import supervisor as SUP


class PinError(Exception):
    pass


def _pins_ok(protocol, root):
    bad = []
    for rel, v in protocol["source_pins"].items():
        p = os.path.join(root, rel)
        if not os.path.isfile(p):
            bad.append((rel, "missing"))
            continue
        b = open(p, "rb").read()
        lf = b.replace(b"\r\n", b"\n")
        blob = hashlib.sha1(b"blob %d\0" % len(lf) + lf).hexdigest()
        if not (hashlib.sha256(b).hexdigest() == v["sha256"] or hashlib.sha256(lf).hexdigest() == v["sha256_lf"]
                or blob == v["git_blob_lf"]):
            bad.append((rel, "hash"))
    return bad


def run(protocol_path, sha256, run_id, volume, record=None, dry_run_mock=False, repo_root=None, out_note=None):
    root = repo_root or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    raw = open(protocol_path, "rb").read()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise PinError("protocol sha256 mismatch")
    P = json.loads(raw)
    bad = _pins_ok(P, root)
    if bad:
        raise PinError(f"source pins do not match: {bad[:5]}")
    spec = next((r for r in P["runs"] if r["id"] == run_id), None)
    if spec is None:
        raise PinError(f"run {run_id} not in the protocol")
    S = dict(P["settings"], **spec.get("settings", {}))
    if not dry_run_mock:
        check_volume(volume, record)
    folder = RM.session_folder(volume)
    auth = None if dry_run_mock else {"protocol": protocol_path, "sha256": sha256, "record": record, "run": run_id}
    kw = dict(label=f"{'DRYRUN_' if dry_run_mock else ''}{P['protocol_id']}_{run_id}", content=S.get("mock_content", "noise:1"),
              rate=S["rate"], dwell=S["dwell_s"], seg_s=S["segment_s"], spool_mode=S["spool_mode"],
              spool_cap_bytes=S["spool_cap_bytes"], reserve_override=S["reserve_bytes"], preflight_test_bytes=0,
              faults=spec.get("faults") or {}, expected_gains=P["hardware"]["expected_gains_tenth_db"],
              stream_stall_s=S["stream_stall_s"], quiet=True, allow_system_drive=dry_run_mock,
              source="mock-rtlsdr" if dry_run_mock else "rtlsdr", hardware_authorisation=auth,
              fallback_dir=os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "DeltaBox",
                                        "v5_sessions_index"),
              mock_gains=P["hardware"]["expected_gains_tenth_db"] if dry_run_mock else None)
    s = SUP.run_session(folder, spec["cycles"], **kw)
    v = SUP.finalize_and_verify(s["session_dir"])
    r = RS.reconcile_stream(s["session_dir"], os.path.join(s["session_dir"], "reconcile_stream"))
    note = {"protocol_id": P["protocol_id"], "protocol_sha256": sha256, "run": run_id, "dry_run_mock": dry_run_mock,
            "session_dir": s["session_dir"], "state": s["state"], "fail": s["fail"], "verified": v["verified"],
            "integrity": r["verdict_integrity"], "git_head": _git_head(root)}
    with open(os.path.join(s["session_dir"], "hw_run.json"), "x", encoding="utf-8") as f:
        json.dump(note, f, indent=1)
    return note


def check_volume(volume, record, provider=None):
    """Hardware runs: the operator record names {"qualification": {"report": path, "sha256": hex, "volume_serial": s}};
    the report must match its sha256 and say QUALIFIED for that serial, and the volume must currently be a
    compatible recording drive (removable.discover) with that serial."""
    rec = json.load(open(record, encoding="utf-8"))
    q = rec.get("qualification") or {}
    if not q.get("report") or not os.path.isfile(q["report"]):
        raise PinError("no drive qualification report in the authorisation record")
    if hashlib.sha256(open(q["report"], "rb").read()).hexdigest() != q.get("sha256"):
        raise PinError("qualification report sha256 mismatch")
    rep = json.load(open(q["report"], encoding="utf-8"))
    if rep.get("verdict") != "QUALIFIED":
        raise PinError(f"drive not QUALIFIED ({rep.get('verdict')})")
    letter = os.path.splitdrive(os.path.abspath(volume))[0].upper()
    vols = [v for v in RM.discover(provider) if v["letter"] == letter]
    if not vols or not vols[0]["compatible"]:
        raise PinError(f"{volume} is not a compatible recording drive: {vols[0]['reasons'] if vols else 'not found'}")
    if vols[0]["serial"] != q.get("volume_serial") or rep.get("volume_serial", q.get("volume_serial")) != q.get("volume_serial"):
        raise PinError("recording drive serial differs from the qualified drive")
    return vols[0]


def _git_head(root):
    try:
        return subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    except Exception:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--protocol", required=True)
    ap.add_argument("--sha256", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--volume", required=True)
    ap.add_argument("--record", default=None)
    ap.add_argument("--dry-run-mock", action="store_true")
    a = ap.parse_args(argv)
    print(json.dumps(run(a.protocol, a.sha256, a.run, a.volume, a.record, a.dry_run_mock), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
