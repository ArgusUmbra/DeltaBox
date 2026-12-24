"""v5 hardware safety audit fixes (Phase 009A).  NO RECEIVER IS OPENED: mocks and simulated sources only."""
import hashlib
import json
import os
import threading
import time

import pytest

from deltabox.sweep import engine_v2 as E2
from deltabox.sweep import sim
from deltabox.sweep.v5 import acquisition as AQ
from deltabox.sweep.v5 import journal as JN
from deltabox.sweep.v5 import removable as RM
from deltabox.sweep.v5 import rtl_source as RT
from deltabox.sweep.v5 import storage as STO
from deltabox.sweep.v5 import supervisor as SUP

E2E = dict(content="noise:13", allow_system_drive=True, reserve_override=64 * 2**20, preflight_test_bytes=0,
           seg_s=2.0, quiet=True)


# ---------------------------------------------------------------------------------------------- authorisation
def _frozen(tmp, runs=("A1",)):
    p = tmp / "proto.json"
    p.write_text(json.dumps({"schema": "deltabox.sweep.protocol/v5", "status": "FROZEN (test)",
                             "runs": [{"id": r} for r in runs]}))
    return str(p), hashlib.sha256(p.read_bytes()).hexdigest()


def test_freezing_is_not_authorising(tmp_path):
    p, h = _frozen(tmp_path)
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": p, "sha256": h})                        # no operator record
    rec = tmp_path / "auth.json"
    rec.write_text(json.dumps({"protocol_sha256": h, "authorised_by_operator": False, "runs": ["A1"]}))
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": p, "sha256": h, "record": str(rec), "run": "A1"})
    rec.write_text(json.dumps({"protocol_sha256": "0" * 64, "authorised_by_operator": True, "runs": ["A1"]}))
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": p, "sha256": h, "record": str(rec), "run": "A1"})
    rec.write_text(json.dumps({"protocol_sha256": h, "authorised_by_operator": True, "runs": ["A1"]}))
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": p, "sha256": h, "record": str(rec), "run": "A2"})  # run not authorised
    assert RT.check_authorisation({"protocol": p, "sha256": h, "record": str(rec), "run": "A1"})["runs"]
    with pytest.raises(RT.HardwareNotAuthorised):                                   # one attempt per run
        RT.check_authorisation({"protocol": p, "sha256": h, "record": str(rec), "run": "A1"})


# ---------------------------------------------------------------------------------------------- retune semantics = v4
def test_tuner_v5_matches_tuner_v2_attempt_for_attempt():
    faults = {(0, 1): "rc_fail", (0, 2): "rc_fail", (0, 5): "readback_wrong", (0, 7): "slow", (0, 9): "rc_fail",
              (0, 10): "rc_fail", (0, 11): "rc_fail"}
    out = {}
    for name, cls in (("v2", E2.TunerWorkerV2), ("v5", AQ.TunerWorkerV5)):
        lib = sim.SimLib(faults=dict(faults), api_s=0.002, slow_s=0.05)
        w = cls(0, sim.SimDev(lib, 0), sim.SimLog(lib), threading.Lock())
        w.start()
        for k in range(8):
            w.command(k, 88_300_000 + 1_000_000 * k, time.perf_counter() + 0.08)
            w.idle.wait(2.0)
            time.sleep(0.01)
        w.q.put(None)
        out[name] = {k: (v["status"], v["attempts"]) for k, v in w.result.items()}
    assert out["v2"] == out["v5"] and any(v[0] == "FAILED" for v in out["v5"].values())


# ---------------------------------------------------------------------------------------------- receiver failures
def test_receiver_stream_ending_unexpectedly_is_receiver_lost(tmp_path):
    s = SUP.run_session(str(tmp_path), 3, label="t_lost", source="mock-rtlsdr", mock_end_at={1: 6.0}, **E2E)
    assert s["fail"] == "FAIL_RECEIVER_LOST"
    assert s["status"]["stream_ended_unexpectedly_1"] == 1 and s["status"]["stream_rc_1"] == -5
    assert s["status"]["stream_ended_unexpectedly_0"] == 0
    for r in range(2):                                                               # nothing acquired was dropped
        assert s["status"][f"rec_bytes_{r}"] == s["status"][f"w_bytes_{r}"]
    assert SUP.finalize_and_verify(s["session_dir"])["verified"]


def test_receiver_stall_trips_the_watchdog(tmp_path):
    s = SUP.run_session(str(tmp_path), 3, label="t_stall", source="mock-rtlsdr", mock_stall_at=(5.0, 3.0), **E2E)
    assert s["fail"] == "FAIL_RECEIVER_STALLED" and s["status"]["stall_watchdog_s_max"] > 1.0
    assert SUP.finalize_and_verify(s["session_dir"])["verified"]


def test_recorder_drain_timeout_is_explicit(tmp_path):
    s = SUP.run_session(str(tmp_path), 1, label="t_drain", storage_model={"stall_every_s": 8.0, "stall_s": 600.0},
                        drain_timeout_s=1.0, recorder_drain_timeout_s=3.0, **E2E)
    assert s["fail"] == "FAIL_RECORDER_DRAIN_TIMEOUT"
    js, _ = JN.read_journal(os.path.join(s["session_dir"], "journal_supervisor.jsonl"))
    ev = [e["event"] for e in js]
    assert "RECORDER_DRAIN_TIMEOUT" in ev and "PRIMARY_NOT_RECORDED" in ev


# ---------------------------------------------------------------------------------------------- drive qualification
def test_qualification_is_confined_and_non_destructive(tmp_path):
    vol = tmp_path / "vol"
    (vol / "DeltaBox" / "sessions").mkdir(parents=True)
    (vol / "holiday.jpg").write_bytes(b"user data" * 1000)
    (vol / "DeltaBox" / "sessions" / "old.u8").write_bytes(b"x" * 4096)
    before = {p: open(p, "rb").read() for p in (vol / "holiday.jpg", vol / "DeltaBox" / "sessions" / "old.u8")}
    # window_s longer than the ~1 s write: the windowed throttling check of whatever device holds tmp_path is not the
    # subject here (009P: with 0.2 s windows one fsync-dominated window on the USB-flash test scratch failed the 0.8 x
    # rule while rate, stalls and read-back were fine); throttling detection is tested deterministically below
    q = RM.qualify_drive(str(vol), test_bytes=48 * 2**20, seg_bytes=16 * 2**20, window_s=60.0)
    assert q["verdict"] in ("QUALIFIED", "QUALIFIED_MARGINAL") and q["readback_exact"]
    assert q["files_created"] == 3 and q["files_left"] == 0 and q["test_dir_removed"] and q["top_level_unchanged"]
    assert {p: open(p, "rb").read() for p in before} == before                       # user files untouched
    assert not (vol / "DeltaBox" / "_qualification").exists() and (vol / "DeltaBox" / "sessions").exists()


def test_qualification_detects_throttling(tmp_path):
    class Throttling:                                   # paced device model: 20 MB/s for the first 12 MiB, then 8 MB/s
        written = 0

        def __init__(self, f):
            self.f = f

        def write(self, d):
            rate = 20e6 if Throttling.written < 12 * 2**20 else 8e6
            Throttling.written += len(d)
            time.sleep(len(d) / rate)
            self.f.write(d)
    q = RM.qualify_drive(str(tmp_path), test_bytes=24 * 2**20, seg_bytes=8 * 2**20, sink_factory=Throttling, window_s=0.2)
    assert q["verdict"] == "NOT_QUALIFIED" and not q["checks"]["throttling"] and q["checks"]["rate_minimum"]
    assert q["window_mb_per_s"]["min"] < 0.8 * q["window_mb_per_s"]["first_third_median"] and q["files_left"] == 0


def test_qualification_refuses_without_space_and_fails_slow_drive(tmp_path):
    r = RM.qualify_drive(str(tmp_path), test_bytes=8 * 2**20, reserve_bytes=10**18)
    assert r["verdict"] == "REFUSED_INSUFFICIENT_SPACE" and r["written"] == 0 and not (tmp_path / "DeltaBox").exists()

    class Slow:
        def __init__(self, f):
            self.f, self.b = f, {"model": {"dev_mbps": 3.0, "stall_every_s": 0.5, "stall_s": 0.2}}

        def write(self, d):
            STO.device_wait(self.b, len(d))
            self.f.write(d)
    q = RM.qualify_drive(str(tmp_path), test_bytes=12 * 2**20, seg_bytes=4 * 2**20, sink_factory=Slow, window_s=0.5)
    assert q["verdict"] == "NOT_QUALIFIED" and not q["checks"]["rate_minimum"] and q["files_left"] == 0
