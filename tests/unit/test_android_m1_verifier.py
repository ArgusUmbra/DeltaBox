"""Android M1: the Windows-side session verifier on synthetic sessions (no device, no receiver)."""
import hashlib
import importlib.util
import json
import os

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
spec = importlib.util.spec_from_file_location("verify_m1", os.path.join(ROOT, "scripts", "verify_android_m1_session.py"))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)

REC = 4000


def _session(d, **over):
    os.makedirs(d)
    files, rx = {}, {}
    for role, seed in (("RX-A", 1), ("RX-B", 2)):
        name = f"rx_{role[-1]}.iq.u8"
        data = bytes((i * 7 + seed) % 256 for i in range(REC))
        open(os.path.join(d, name), "wb").write(data)
        sha = hashlib.sha256(data).hexdigest()
        files[name] = {"sha256": sha, "bytes": REC}
        rx[role] = {"stats": {"drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0, "max_callback_gap_ns": 17_000_000,
                              "state_name": "STOPPED"},
                    "derived": {"delivered_over_expected": 0.9996},
                    "recording": {"file": name, "bytes": REC, "complete": True, "verified": True, "sha256": sha},
                    "stopped": True, "closed": True}
    m = {"schema": V.SCHEMA, "run_id": os.path.basename(d), "simulated": True, "config": {"record_bytes": REC},
         "receivers": rx, "files": files, "status": "COMPLETE", "incomplete_reasons": [], "limits_of_evidence": ["x"]}
    for k, f in over.items():
        f(m)
    json.dump(m, open(os.path.join(d, "manifest.json"), "w", encoding="utf-8"))
    return d


def test_complete_session_passes(tmp_path):
    r = V.verify(_session(str(tmp_path / "S")))
    assert r["verdict"] == "PASS" and r["problems"] == [] and set(r["files"].values()) == {"OK"}


def test_a_changed_byte_fails_the_independent_rehash(tmp_path):
    d = _session(str(tmp_path / "S"))
    with open(os.path.join(d, "rx_A.iq.u8"), "r+b") as f:
        f.seek(100)
        f.write(b"\xff")
    r = V.verify(d)
    assert r["verdict"] == "FAIL" and r["files"]["rx_A.iq.u8"] == "HASH"
    assert r["criteria"]["RX-A"]["recording_verified_here"] is False


def test_unfinished_session_is_incomplete(tmp_path):
    d = tmp_path / "S"
    d.mkdir()
    (d / "session_open.json").write_text("{}")
    assert V.verify(str(d))["verdict"] == "INCOMPLETE"


@pytest.mark.parametrize("edit,criterion", [
    (lambda m: m["receivers"]["RX-B"]["stats"].update(drop_chunks=1), "no_ring_drops"),
    (lambda m: m["receivers"]["RX-A"]["stats"].update(xfer_lost=2), "no_usb_transfer_loss"),
    (lambda m: m["receivers"]["RX-A"]["stats"].update(max_callback_gap_ns=31_000_000), "max_callback_gap_le_30ms"),
    (lambda m: m["receivers"]["RX-B"]["derived"].update(delivered_over_expected=0.99), "delivered_over_expected_ge_0.999"),
    (lambda m: m["receivers"]["RX-A"].update(closed=False), "clean_stop"),
])
def test_each_criterion_fails_on_its_own(tmp_path, edit, criterion):
    r = V.verify(_session(str(tmp_path / "S"), e=edit))
    assert r["verdict"] == "FAIL"
    failed = [c for cs in r["criteria"].values() for c, ok in cs.items() if not ok]
    assert failed == [criterion]


def test_incomplete_status_and_missing_file_fail(tmp_path):
    d = _session(str(tmp_path / "S"), e=lambda m: m.update(status="INCOMPLETE", incomplete_reasons=["RX-A ended LOST"]))
    os.remove(os.path.join(d, "rx_B.iq.u8"))
    r = V.verify(d)
    assert r["verdict"] == "FAIL" and r["files"]["rx_B.iq.u8"] == "MISSING"
    assert any("INCOMPLETE" in p for p in r["problems"])


def test_second_session_is_required_to_pass(tmp_path):
    a = _session(str(tmp_path / "S1"))
    b = str(tmp_path / "S2")
    os.makedirs(b)
    out = tmp_path / "r.json"
    assert V.main([a, "--second", b, "--out", str(out)]) == 1
    assert json.loads(out.read_text())["second_session"]["verdict"] == "INCOMPLETE"
