"""v5 continuous-session foundation (Phase 008Y): storage rules, segment sink, journal, deterministic content,
shared-memory rings, and three short end-to-end simulated sessions (monitor death in the last window; recorder
backpressure; injected disk full).  SIMULATION ONLY: no receiver is opened."""
import errno
import json
import os
import uuid

import numpy as np
import pytest

from deltabox.sweep.v5 import journal as JN
from deltabox.sweep.v5 import reconcile as RC
from deltabox.sweep.v5 import recover as RV
from deltabox.sweep.v5 import shm as SH
from deltabox.sweep.v5 import storage as STO
from deltabox.sweep.v5 import supervisor as SUP
from deltabox.sweep.v5.source_sim import Content

E2E = dict(content="noise:7", allow_system_drive=True, reserve_override=64 * 2**20, preflight_test_bytes=4 * 2**20,
           seg_s=2.0, quiet=True)


# ---------------------------------------------------------------------------------------------- storage rules
def test_destination_required_and_backup_refused(tmp_path):
    with pytest.raises(STO.StorageError):
        STO.validate_destination("")
    with pytest.raises(STO.StorageError):
        STO.validate_destination(r"X:\Backup\DeltaBox\live", allow_system_drive=True)
    with pytest.raises(STO.StorageError):
        STO.validate_destination(r"X:\Backup", allow_system_drive=True)
    assert STO.validate_destination(r"X:\BackupOther\x", backup_roots=(r"X:\Backup",))["drive"] == "X:"


def test_system_drive_refused_unless_allowed(tmp_path):
    p = os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "dbx_v5_never_created")
    with pytest.raises(STO.StorageError):
        STO.validate_destination(p)
    assert STO.validate_destination(p, allow_system_drive=True)["system_drive"]


def test_preflight_space_and_reserve(tmp_path):
    ok = STO.preflight(str(tmp_path), 1024, 1e6, reserve_override=0, test_bytes=2**20)
    assert ok["ok"] and ok["throughput"]["bytes"] == 2**20
    assert not [f for f in os.listdir(tmp_path)]                      # the test file was removed
    bad = STO.preflight(str(tmp_path), 10**18, 1e6, reserve_override=0, test_bytes=0)
    assert not bad["space_ok"] and not bad["ok"]


def test_segment_sink_seal_and_enospc(tmp_path):
    s = STO.SegmentSink(str(tmp_path / "a.u8"))
    s.write(np.arange(1000, dtype=np.uint8))
    r = s.seal()
    assert not os.path.exists(str(tmp_path / "a.u8.partial"))
    assert r["bytes"] == 1000 and r["sha256"] == RC._sha(str(tmp_path / "a.u8"))
    assert not os.access(str(tmp_path / "a.u8"), os.W_OK)
    budget = {"enospc_after": 1500}
    t = STO.SegmentSink(str(tmp_path / "b.u8"), budget=budget)
    t.write(np.zeros(1000, np.uint8))
    with pytest.raises(OSError) as e:
        t.write(np.zeros(1000, np.uint8))
    assert e.value.errno == errno.ENOSPC
    a = t.abandon()
    assert a["bytes"] == 1500 and os.path.getsize(a["partial"]) == 1500


def test_journal_skips_torn_line(tmp_path):
    j = JN.Journal(str(tmp_path / "j.jsonl"), "t")
    j.write("A", x=1)
    j.write("B", x=2)
    j.close()
    with open(tmp_path / "j.jsonl", "a") as f:
        f.write('{"event": "C", "x"')
    ents, torn = JN.read_journal(str(tmp_path / "j.jsonl"))
    assert [e["event"] for e in ents] == ["A", "B"] and torn == 1


# ---------------------------------------------------------------------------------------------- content, rings
def test_content_is_deterministic_and_span_matches_chunks(tmp_path):
    src = tmp_path / "src.u8"
    np.random.default_rng(3).integers(0, 256, 5 * 16384, dtype=np.uint8).tofile(src)
    for spec in ("noise:5", f"tiled:{src}"):
        c = Content(spec, tile_bytes=4 * 16384)
        stream = np.concatenate([c.chunk(1, k) for k in range(12)])
        assert np.array_equal(Content(spec, tile_bytes=4 * 16384).chunk(1, 3), c.chunk(1, 3))
        for b0, b1 in ((0, 16384), (100, 70000), (16383, 16385), (5 * 16384 + 7, 11 * 16384)):
            assert np.array_equal(c.span(1, b0, b1), stream[b0:b1])


def test_ring_reads_detect_overwrite():
    L = SH.Layout(f"dbx5t_{uuid.uuid4().hex[:8]}", n_rx=1, iq_ring_bytes=4 * 16384, tl_ring=8, slot_ring=16,
                  win_ring=8, create=True)
    try:
        for k in range(6):                                            # 6 transfers into a 4-transfer ring
            i = (k * 16384) % L.iq_cap
            L.iq[0][i:i + 16384] = k
            L.set("w_bytes_0", (k + 1) * 16384)
        assert L.iq_read(0, 0, 16384) is None                         # overwritten
        assert np.all(L.iq_read(0, 5 * 16384, 6 * 16384) == 5)
        got = L.iq_read(0, 3 * 16384 - 10, 4 * 16384 + 10)
        assert got is not None and np.all(got[:10] == 2) and np.all(got[-10:] == 4)
        assert L.iq_read(0, 5 * 16384, 7 * 16384) is None             # beyond what was written
    finally:
        L.close(unlink=True)


# ---------------------------------------------------------------------------------------------- end to end
def test_e2e_monitor_death_in_last_window_is_detected_and_drained(tmp_path):
    s = SUP.run_session(str(tmp_path), 1, label="t_lastwin", spool_mode="extract",
                        faults={"monitor_crash_at_window": 56}, **E2E)
    assert s["state"] == "PRIMARY_SEALED" and s["fail"] is None
    assert s["outcome"]["monitor"] == "DRAIN_ACK" and s["monitor_restarts"] == 1
    assert [e["event"] for e in s["monitor_events"]] == ["monitor_started", "monitor_died", "monitor_started"]
    r = RC.reconcile(s["session_dir"])
    assert r["verdict_integrity"] and r["segments"]["bytes_equal_content"]
    assert r["accounting"]["complete"] and r["accounting"]["statuses"] == {"CONSISTENT_VERIFIED": 402}
    assert r["mismatches"] == {"range": 0, "bytes": 0, "measurement": 0, "loss_certified": 0}
    fa = r["frequency_attribution"]
    assert fa["slots"] == 402 and all(fa[k] == 0 for k in ("window_center_mismatch", "freq_mismatch", "offset_mismatch",
                                                           "pass_pos_mismatch", "rx_assignment_mismatch",
                                                           "readback_mismatch_ok_windows", "seq_gaps",
                                                           "timing_discontinuities"))
    led = [json.loads(x) for x in open(os.path.join(s["session_dir"], "live", "ledger.jsonl"))]
    summ = [e for e in led if e["event"] == "SPOOL_SUMMARY"][-1]                   # the last incarnation's
    assert summ["left"] == 0 and summ["reclaim_mismatch"] == 0
    assert sum(1 for e in led if e["event"] == "SPOOL_RECLAIMED") == 57               # every window, both incarnations
    assert os.listdir(os.path.join(s["session_dir"], "spool")) == []                 # nothing orphaned after the restart


def test_e2e_recorder_backpressure_stops_without_loss(tmp_path):
    s = SUP.run_session(str(tmp_path), 2, label="t_bp", iq_ring_bytes=4 * 2**20,
                        faults={"recorder_write_mbps": 1.0}, **E2E)
    assert s["fail"] == "FAIL_RECORDER_BACKPRESSURE"
    st = s["status"]
    for r in range(2):
        assert st[f"rec_bytes_{r}"] == st[f"w_bytes_{r}"]           # every accepted byte was recorded
        assert st[f"fill_max_{r}"] <= SH.HIGH_WATER + 1e-9
    r = RC.reconcile(s["session_dir"])
    assert r["verdict_integrity"] and r["segments"]["bytes_equal_content"]
    assert all(v["all_acquired_bytes_recorded"] for v in r["reassembly"].values())
    assert r["accounting"]["complete"] and r["mismatches"]["bytes"] == 0


def test_e2e_disk_full_is_explicit_and_recoverable(tmp_path):
    s = SUP.run_session(str(tmp_path), 2, label="t_full", faults={"enospc_after_bytes": 30_000_000}, **E2E)
    assert s["fail"] == "FAIL_DISK_FULL"
    jr, _ = JN.read_journal(os.path.join(s["session_dir"], "journal_recorder.jsonl"))
    ev = [e["event"] for e in jr]
    assert "WRITE_ERROR" in ev and "PRIMARY_INCOMPLETE" in ev and "PRIMARY_NOT_RECORDED" in ev
    rv = RV.recover(s["session_dir"])
    assert rv["status"] == "RECOVERED" and rv["partial_files"] and not rv["sealed_file_problems"]
    assert not [f for f in os.listdir(os.path.join(s["session_dir"], "primary")) if f.endswith(".partial")]
