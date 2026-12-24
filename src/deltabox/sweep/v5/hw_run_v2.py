"""Run one run of a frozen v5 hardware protocol with the 009G/009H corrections (hw_run.py, pinned, is unchanged).

    python -m deltabox.sweep.v5.hw_run_v2 --protocol P --sha256 H --record AUTH.json --run A1 --volume <qualified root>
    python -m deltabox.sweep.v5.hw_run_v2 --protocol P --sha256 H --run A1 --volume <folder> --dry-run-mock

Differences from hw_run (v1):
  1 protocol: "runner" must be RUNNER and "dependencies" must equal DEPENDENCIES (explicit, versioned supervisor /
    acquisition / gain / reconciliation / evaluator selection); hardware.gain_policy.policy must equal gain_policy.DEFAULT and name a
    predeclared gain per registered role.  Such a protocol has no hardware.expected_gains_tenth_db, so hw_run v1
    fails on it with a KeyError before any authorisation is checked or any marker is created
  2 the session runs through supervisor_v2.run_session, which starts acquisition_v2.main explicitly (fixed
    predeclared gains, gain_policy/2 gate); no module name is rebound anywhere
  3 hardware runs carry NO content spec (config.json content null); dry runs use the protocol's mock_content
  4 provenance.json is written into the session after the session ends
  6 (009I) runs may predeclare conditioning_cycles [0] (W0, excluded from the scored p99 criterion only); test
    faults beyond A2.HARDWARE_FAULTS and dry_run_faults (retune_faults, mock_stall_at, mock_end_at) are accepted
    for --dry-run-mock only and refused for hardware before any volume, authorisation or receiver step
  7 (009I) a run's settings may declare force_stop_after_s: a hard bound on the session (supervisor forced
    shutdown, FAIL_FORCED_SHUTDOWN) so the authorised acquisition time cannot be exceeded
  5 reconciliation is reconcile_stream_v2 (provenance-driven integrity checks), output in SESSION/reconcile_v2/
Pins, volume rules, authorisation (supervisor_v2 -> rtl_source.check_authorisation, after the configuration
checks) and one attempt per run are v1's code, imported."""
import argparse
import hashlib
import json
import os
import sys

from . import acquisition_v2 as A2
from . import gain_policy as GP
from . import hw_run as HW1
from . import provenance as PV
from . import reconcile_stream_v2 as RS2
from . import removable as RM
from . import supervisor_v2 as SUP2
from .evaluate_stage_a_v2 import EVALUATOR_VERSION

VERSION = "hw_run_v2/3"
DRY_RUN_FAULT_KEYS = {"retune_faults", "mock_stall_at", "mock_end_at"}
RUNNER = "deltabox.sweep.v5.hw_run_v2"
PinError = HW1.PinError
DEPENDENCIES = {"runner": VERSION, "supervisor": SUP2.VERSION_V2, "supervisor_entry": "deltabox.sweep.v5.supervisor_v2.run_session",
                "acquisition": A2.VERSION, "acquisition_entry": A2.ENTRY, "gain_policy": GP.VERSION,
                "reconciliation": RS2.VERSION, "provenance_schema": PV.PROVENANCE_SCHEMA, "evaluator": EVALUATOR_VERSION}


def load_protocol(protocol_path, sha256, repo_root):
    raw = open(protocol_path, "rb").read()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise PinError("protocol sha256 mismatch")
    P = json.loads(raw)
    if P.get("runner") != RUNNER:
        raise PinError(f"protocol runner is {P.get('runner')!r}, not {RUNNER}")
    if P.get("dependencies") != DEPENDENCIES:
        raise PinError(f"protocol dependencies {P.get('dependencies')} differ from this runner's {DEPENDENCIES}")
    hwp = P.get("hardware") or {}
    if "expected_gains_tenth_db" in hwp:
        raise PinError("a hw_run_v2 protocol must not carry v1 expected_gains_tenth_db")
    pol = hwp.get("gain_policy") or {}
    try:
        GP.validate_policy(pol.get("policy"))
    except GP.GainPolicyError as e:
        raise PinError(str(e))
    if pol["policy"] != GP.DEFAULT:
        raise PinError("protocol gain policy differs from gain_policy.DEFAULT")
    roles = hwp.get("receivers") or {}
    gains = pol.get("predeclared_tenth_db") or {}
    if not roles or set(gains) != set(roles):
        raise PinError("predeclared gains must name exactly the registered roles")
    for r in P.get("runs") or []:
        cond = r.get("conditioning_cycles", [])
        if cond not in ([], [0]) or r.get("cycles", 0) < len(cond) + 1:
            raise PinError(f"run {r.get('id')}: conditioning_cycles must be [] or [0] followed by scored cycles")
        if set(r.get("dry_run_faults") or {}) - DRY_RUN_FAULT_KEYS:
            raise PinError(f"run {r.get('id')}: unknown dry-run faults")
    bad = HW1._pins_ok(P, repo_root)
    if bad:
        raise PinError(f"source pins do not match: {bad[:5]}")
    return P


def provenance_record(P, sha256, run_id, hardware):
    return {"schema": PV.PROVENANCE_SCHEMA, "recording_type": "HARDWARE" if hardware else "SYNTHETIC",
            "backend": "rtlsdr" if hardware else "mock-rtlsdr",
            "content_spec": None if hardware else P["settings"].get("mock_content", "noise:1"),
            "runner": VERSION, "supervisor": SUP2.VERSION_V2, "acquisition_entry": A2.ENTRY,
            "protocol_id": P["protocol_id"], "protocol_sha256": sha256, "run": run_id, "gain_policy": GP.VERSION}


def run(protocol_path, sha256, run_id, volume, record=None, dry_run_mock=False, repo_root=None):
    root = repo_root or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    P = load_protocol(protocol_path, sha256, root)
    spec = next((r for r in P["runs"] if r["id"] == run_id), None)
    if spec is None:
        raise PinError(f"run {run_id} not in the protocol")
    S = dict(P["settings"], **spec.get("settings", {}))
    faults, dry_faults = spec.get("faults") or {}, spec.get("dry_run_faults") or {}
    if not dry_run_mock and (set(faults) - A2.HARDWARE_FAULTS or dry_faults):
        raise PinError(f"run {run_id}: test faults are refused for hardware runs")
    if not dry_run_mock:
        HW1.check_volume(volume, record)
    folder = RM.session_folder(volume)
    gp = P["hardware"]["gain_policy"]
    auth = None if dry_run_mock else {"protocol": protocol_path, "sha256": sha256, "record": record, "run": run_id}
    kw = dict(label=f"{'DRYRUN_' if dry_run_mock else ''}{P['protocol_id']}_{run_id}",
              content=S.get("mock_content", "noise:1") if dry_run_mock else None,
              rate=S["rate"], dwell=S["dwell_s"], seg_s=S["segment_s"], spool_mode=S["spool_mode"],
              spool_cap_bytes=S["spool_cap_bytes"], reserve_override=S["reserve_bytes"], preflight_test_bytes=0,
              faults=faults, expected_gains=dict(gp["predeclared_tenth_db"]), force_stop_after_s=S.get("force_stop_after_s"),
              gain_policy=dict(gp["policy"]), stream_stall_s=S["stream_stall_s"], quiet=True,
              allow_system_drive=dry_run_mock, source="mock-rtlsdr" if dry_run_mock else "rtlsdr",
              hardware_authorisation=auth,
              fallback_dir=os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "DeltaBox",
                                        "v5_sessions_index"),
              **{k: (tuple(v) if k == "mock_stall_at" else v) for k, v in dry_faults.items()})
    s = SUP2.run_session(folder, spec["cycles"], **kw)
    sdir = s["session_dir"]
    v = SUP2.finalize_and_verify(sdir)
    with open(os.path.join(sdir, "provenance.json"), "x", encoding="utf-8", newline="\n") as f:
        json.dump(provenance_record(P, sha256, run_id, not dry_run_mock), f, indent=1)
    roles = dict(P["hardware"]["receivers"]) if not dry_run_mock else None
    r = RS2.reconcile(sdir, os.path.join(sdir, "reconcile_v2"), roles)
    note = {"runner": VERSION, "protocol_id": P["protocol_id"], "protocol_sha256": sha256, "run": run_id,
            "dry_run_mock": dry_run_mock, "session_dir": sdir, "state": s["state"], "fail": s["fail"],
            "verified": v["verified"], "reconcile_verdict": r["verdict"], "integrity": r["verdict_integrity"],
            "git_head": HW1._git_head(root)}
    with open(os.path.join(sdir, "hw_run_v2.json"), "x", encoding="utf-8", newline="\n") as f:
        json.dump(note, f, indent=1)
    return note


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
