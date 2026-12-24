"""Android M2: the Windows-side session verifier on synthetic sealed sessions (no device, no receiver)."""
import hashlib
import importlib.util
import json
import os

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
spec = importlib.util.spec_from_file_location("verify_m2", os.path.join(ROOT, "scripts", "verify_android_m2_session.py"))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)

CH = [88_100_000 + 200_000 * i for i in range(100)]
REC = 4096


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _write(d, name, data):
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


def _session(d, edit=None, n_slots=599, n_obs=600):
    os.makedirs(d)
    plan = {"schema": "deltabox.android.sweep_plan/1", "start_hz": CH[0], "stop_hz": CH[-1], "step_hz": 200_000, "dwell_ms": 100,
            "settle_ms": 10, "order": "ascending, cyclic", "channel_count": 100, "channels_hz": CH}
    psha = _sha(V.canonical(plan).encode())
    files = {}
    _write(d, "sweep_plan.json", V.canonical(dict(plan, sha256_of_canonical_plan=psha)).encode())
    slots = []
    for k in range(n_slots + 1):
        hz = CH[k % 100]
        slots.append({"slot": k, "cycle": k // 100, "planned_hz": hz, "requested_hz": hz, "rc": 0, "readback_hz": hz,
                      "status": "INITIAL" if k == 0 else "OK", "attributed_hz": hz, "accepted_at_request": k * 204_800,
                      "plan_sha256": psha})
    obs = [{"index": i, "from_accepted": i * 204_800, "to_accepted": (i + 1) * 204_800, "complete": True} for i in range(n_obs)]
    m = {"schema": V.SCHEMA, "run_id": os.path.basename(d), "simulated": True, "status": "COMPLETE", "aborted": False,
         "identity_assessment": {"serial_status": "DUPLICATE"},
         "config": {"sweep_plan_sha256": psha, "monitor_window_samples": 102_400},
         "sweep": {"plan_sha256": psha, "slots_requested": n_slots, "slots_failed": 0, "retune_ms_p99": 6.0,
                   "request_lateness_ms_p99": 2.0, "valid_attributed_bytes": 60_000_000},
         "audio": {"input_chunks_dropped": 0, "samples_produced": 1_920_000, "samples_written": 1_900_000},
         "monitor": {"observations": n_obs, "incomplete_windows": 0, "input_chunks_dropped": 0},
         "receivers": {}, "files": {}}
    for role, seed in (("RX-A", 1), ("RX-B", 2)):
        data = bytes((i * 13 + seed) % 256 for i in range(REC))
        name = f"rx_{role[-1]}.iq.u8"
        _write(d, name, data)
        m["files"][name] = {"sha256": _sha(data), "bytes": REC}
        m["receivers"][role] = {
            "stats": {"drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0, "max_callback_gap_ns": 21_000_000,
                      "state_name": "STOPPED", "bytes_accepted": 122_880_000},
            "derived": {"delivered_over_expected": 0.99998, "callback_span_s_phone_clock": 60.0},
            "recording": {"file": name, "complete": True, "verified": True, "sha256": _sha(data)},
            "stopped": True, "closed": True}
    if edit:
        edit(m, slots, obs)
    _write(d, "sweep_timeline.jsonl", "".join(json.dumps(s) + "\n" for s in slots).encode())
    _write(d, "rxb_observations.jsonl", "".join(json.dumps(o) + "\n" for o in obs).encode())
    _write(d, "manifest.json", json.dumps(m).encode())
    covers = {f: {"bytes": os.path.getsize(os.path.join(d, f)), "sha256": _sha(open(os.path.join(d, f), "rb").read())}
              for f in sorted(os.listdir(d))}
    _write(d, "seal.json", json.dumps({"schema": "deltabox.android.session_seal/1", "covers": covers, "excludes": ["seal.json"]}).encode())
    return d


def test_complete_session_passes(tmp_path):
    r = V.verify(_session(str(tmp_path / "S")))
    assert r["verdict"] == "PASS", r["problems"]
    assert all(r["checks"].values())


def test_changed_recording_breaks_the_seal(tmp_path):
    d = _session(str(tmp_path / "S"))
    with open(os.path.join(d, "rx_B.iq.u8"), "r+b") as f:
        f.seek(7)
        f.write(b"\x00")
    r = V.verify(d)
    assert r["verdict"] == "FAIL" and not r["checks"]["seal_hashes_match"]


def test_unsealed_extra_file_fails(tmp_path):
    d = _session(str(tmp_path / "S"))
    _write(d, "notes.txt", b"added later")
    r = V.verify(d)
    assert r["verdict"] == "FAIL" and not r["checks"]["seal_covers_every_file"]


def test_missing_seal_is_incomplete(tmp_path):
    d = _session(str(tmp_path / "S"))
    os.remove(os.path.join(d, "seal.json"))
    assert V.verify(d)["verdict"] == "INCOMPLETE"


@pytest.mark.parametrize("edit,check", [
    (lambda m, s, o: s[5].update(requested_hz=99_000_000), "timeline_follows_plan_without_substitution"),
    (lambda m, s, o: s[7].update(status="RETUNE_FAILED", rc=-5), "timeline_follows_plan_without_substitution"),
    (lambda m, s, o: s[3].update(planned_hz=CH[4], requested_hz=CH[4], readback_hz=CH[4], attributed_hz=CH[4]),
     "timeline_follows_plan_without_substitution"),
    (lambda m, s, o: o[10].update(from_accepted=1), "observations_continuous"),
    (lambda m, s, o: m["config"].update(sweep_plan_sha256="0" * 64), "plan_hash_reproduced"),
])
def test_evidence_inconsistencies_fail(tmp_path, edit, check):
    r = V.verify(_session(str(tmp_path / "S"), edit=edit))
    assert r["verdict"] == "FAIL" and not r["checks"][check]


def test_failed_retune_with_no_attribution_is_consistent_but_fails_the_criterion(tmp_path):
    def e(m, s, o):
        s[7].update(status="RETUNE_FAILED", rc=-5, attributed_hz=None, readback_hz=CH[6])
        m["sweep"]["slots_failed"] = 1
    r = V.verify(_session(str(tmp_path / "S"), edit=e))
    assert r["checks"]["timeline_follows_plan_without_substitution"]
    assert r["verdict"] == "FAIL" and r["criteria"]["sweep"]["no_failed_retunes"] is False


@pytest.mark.parametrize("edit,group,crit", [
    (lambda m, s, o: m["receivers"]["RX-A"]["stats"].update(max_callback_gap_ns=31_000_000), "RX-A", "max_callback_gap_le_30ms"),
    (lambda m, s, o: m["monitor"].update(input_chunks_dropped=2), "rx_b_monitor", "no_monitor_input_loss"),
    (lambda m, s, o: m["audio"].update(samples_written=1_000_000), "audio", "written_ge_90pct_of_produced"),
    (lambda m, s, o: m["sweep"].update(retune_ms_p99=31.0), "sweep", "retune_ms_p99_le_30"),
])
def test_each_criterion_is_enforced(tmp_path, edit, group, crit):
    r = V.verify(_session(str(tmp_path / "S"), edit=edit))
    assert r["verdict"] == "FAIL" and r["criteria"][group][crit] is False
