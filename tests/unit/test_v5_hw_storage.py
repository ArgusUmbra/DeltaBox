"""v5 hardware readiness and removable storage (Phase 008Z).  NO RECEIVER IS OPENED: the hardware stream path runs
on rtl_source.MockLib; the real RtlBackend is only checked to be refused without a frozen authorisation."""
import json
import os
import threading
import time

import numpy as np
import pytest

from deltabox.sweep import loss_bounded as LB
from deltabox.sweep.v5 import app as APP
from deltabox.sweep.v5 import reconcile_stream as RS
from deltabox.sweep.v5 import recover as RV
from deltabox.sweep.v5 import removable as RM
from deltabox.sweep.v5 import rtl_source as RT
from deltabox.sweep.v5 import shm as SH
from deltabox.sweep.v5 import storage as STO
from deltabox.sweep.v5 import supervisor as SUP
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()

E2E = dict(content="noise:11", allow_system_drive=True, reserve_override=64 * 2**20, preflight_test_bytes=0,
           seg_s=2.0, quiet=True)


# ---------------------------------------------------------------------------------------------- hardware refusal
def test_hardware_source_refused_without_frozen_authorisation(tmp_path):
    with pytest.raises(RT.HardwareNotAuthorised):
        SUP.run_session(str(tmp_path), 1, source="rtlsdr", **E2E)
    p = tmp_path / "draft.json"
    p.write_text(json.dumps({"schema": "deltabox.sweep.protocol/v5", "status": "DRAFT"}))
    import hashlib
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": str(p), "sha256": h})              # not FROZEN
    with pytest.raises(RT.HardwareNotAuthorised):
        RT.check_authorisation({"protocol": str(p), "sha256": "0" * 64})       # wrong hash
    assert not os.listdir(tmp_path / ".") or all(not d.startswith("v5_") for d in os.listdir(tmp_path))


def _steps(vals):
    return {round(v, 6) for v in vals}


def _reconcile_problems(r, rows, live, n=402):
    """Property form of the end-to-end reconcile check (011A-M1.2, provisional).  MockLib stamps callbacks with the
    host clock, so host jitter (or an injected stall) puts a step into a receiver's whole timeline; when the live
    bounded loss localisation cannot place it (TIE_AMBIGUOUS) the slots around it are LIVE_UNCERTAIN, never shown
    loss-free.  A step is listed in every slot whose samples it touches, and the ambiguity covers a run of slots around
    it (observed up to 5 slots for one 0.2 ms jitter step), so no fixed count of uncertain slots is a valid bound.
    Allowed: CONSISTENT_VERIFIED, and LIVE_UNCERTAIN only when
      - reason: the live record says LIVE_LOSS_UNCERTIFIED with certification TIE_AMBIGUOUS, the whole-timeline pass
        finds no tie and nothing mismatches;
      - explained: the receiver has a whole-timeline loss step, and every run of uncertain slots (adjacent in the
        receiver's slot order) touches a slot that carries a step, except at most one run per step that falls in no
        slot's samples;
      - loss integrity: a slot where live and the whole timeline list different steps is LIVE_UNCERTAIN, and every
        live step is a whole-timeline step: carried by some slot, or one of the steps that fall in no slot's samples.
    Everything else (incomplete accounting, any mismatch, any other status or reason) is a problem.  Deterministic
    time would need an injectable clock in MockLib / RtlUsbSource (production code); 010X section 9.1."""
    acc, bad = r["accounting"], []
    if not (r["verdict_integrity"] and acc["complete"] and acc["sum"] == acc["executed_slots"] == n == len(rows)):
        bad.append("accounting")
    if any(r["mismatches"].values()) or r["slots_loss_tie_indeterminate"]:
        bad.append("mismatch")
    for row in rows:
        if row["status"] == "CONSISTENT_VERIFIED":
            continue
        lv = live.get((row["seq"], row["rx"])) or {}
        if not (row["status"] == "LIVE_UNCERTAIN" and row.get("live_quality") == "LIVE_LOSS_UNCERTIFIED"
                and (lv.get("loss_detection") or {}).get("certification") == "TIE_AMBIGUOUS"
                and not row["loss_tie_indeterminate"] and row.get("mismatch") == []):
            bad.append(f"slot {row['seq']} rx {row['rx']}: {row['status']}")
    for rx in sorted({row["rx"] for row in rows}):
        rr = sorted((x for x in rows if x["rx"] == rx), key=lambda x: x["seq"])
        prov_of = {x["seq"]: (live.get((x["seq"], rx)) or {}).get("provisional_loss_ms") or [] for x in rr}
        whole = _steps(v for x in rr for v in (x.get("loss_full_ms") or []))
        prov = _steps(v for x in rr for v in prov_of[x["seq"]])
        steps = int((r.get("loss_steps") or {}).get(str(rx), 0))
        gap_steps = max(0, steps - len(whole))
        if len(prov - whole) > gap_steps:
            bad.append(f"rx {rx}: live reports step(s) {sorted(prov - whole)} that the whole timeline has nowhere "
                       f"({gap_steps} step(s) outside every slot)")
        for x in rr:
            if _steps(x.get("loss_full_ms") or []) != _steps(prov_of[x["seq"]]) and x["status"] != "LIVE_UNCERTAIN":
                bad.append(f"rx {rx} slot {x['seq']}: live and whole-timeline steps differ but status is {x['status']}")
        unc = {x["seq"] for x in rr if x["status"] == "LIVE_UNCERTAIN"}
        if not unc:
            continue
        if steps < 1:
            bad.append(f"rx {rx}: uncertainty without a whole-timeline loss step")
            continue
        carry = {x["seq"] for x in rr if x.get("loss_full_ms") or prov_of[x["seq"]]}
        runs, cur = [], []
        for x in rr:
            if x["seq"] in unc or x["seq"] in carry:
                cur.append(x["seq"])
            elif cur:
                runs.append(cur)
                cur = []
        runs += [cur] if cur else []
        lone = [b for b in runs if set(b) & unc and not set(b) & carry]
        if len(lone) > gap_steps:
            bad.append(f"rx {rx}: {len(lone)} uncertain run(s) touch no step ({gap_steps} step(s) outside every slot)")
    return bad


def _read_reconciled(rs_dir, session_dir):
    rows = [json.loads(x) for x in open(os.path.join(rs_dir, "reconciled_obs.jsonl"))]
    live = {}
    for x in open(os.path.join(session_dir, "live", "live_obs.jsonl")):
        rec = json.loads(x)
        live[(rec["seq"], rec["rx"])] = rec
    return rows, live


def _mock_session(tmp_path, label, **kw):
    s = SUP.run_session(str(tmp_path), 1, label=label, source="mock-rtlsdr", spool_mode="extract", **E2E, **kw)
    assert s["state"] == "PRIMARY_SEALED" and s["fail"] is None and s["outcome"]["monitor"] == "DRAIN_ACK"
    d = s["session_dir"]
    v = SUP.finalize_and_verify(d)
    assert v["verified"] and v["files_verified"] == v["files_listed"]
    r = RS.reconcile_stream(d, str(tmp_path / "rs"))
    rows, live = _read_reconciled(str(tmp_path / "rs"), d)
    return d, r, rows, live


def test_mock_hardware_path_end_to_end(tmp_path):
    d, r, rows, live = _mock_session(tmp_path, "t_mock")
    start = json.load(open(os.path.join(d, "acquisition_start.json")))
    end = json.load(open(os.path.join(d, "acquisition_end.json")))
    assert start["backend"] == "mock-rtlsdr" and set(start["roles"]) == set(RT.ROLES)
    assert all(v["healthy"] for v in end["reference_end"].values()) and end["read_async_rc"] == [0, 0]
    assert not json.load(open(os.path.join(d, "config.json")))["receivers_opened"]
    assert _reconcile_problems(r, rows, live) == []
    assert r["availability"]["spool_copy"] == {"SPOOLED_RECLAIMED_VERIFIED": 402}
    assert r["frequency_attribution"]["frequency_verified_slots"] == 402
    row = rows[0]
    for k in ("requested_hz", "readback_hz", "sample_range", "byte0", "utc_start_ns", "utc_uncertainty_s",
              "live_record_sha256", "live_measurement", "spool_copy", "status"):
        assert k in row


def test_mock_hardware_path_reports_an_injected_receiver_stall(tmp_path):
    # a 60 ms USB stall on both receivers (below the 1 s stall watchdog): bytes continue, host time jumps, so each
    # receiver's whole timeline has a loss step; any slot it falls in is flagged with it, live and reconciled alike
    d, r, rows, live = _mock_session(tmp_path, "t_stall_small", mock_stall_at=(4.0, 0.06))
    assert _reconcile_problems(r, rows, live) == []
    assert r["loss_steps"]["0"] >= 1 and r["loss_steps"]["1"] >= 1
    assert r["loss_steps_chunked_crosscheck"] == r["loss_steps"]
    for row in rows:
        if row["loss_full_ms"] and row["status"] == "CONSISTENT_VERIFIED":
            assert live[(row["seq"], row["rx"])]["provisional_loss_ms"] == row["loss_full_ms"]


def test_reconcile_check_rejects_defects_and_accepts_only_tie_ambiguous_uncertainty():
    def case(cert="EXACT", **row_kw):                       # 4 slots; slot 2 (rx 0) carries the variation
        rows = [{"seq": i, "rx": i % 2, "status": "CONSISTENT_VERIFIED", "live_quality": "LIVE_MEASURED",
                 "loss_tie_indeterminate": False, "mismatch": [], "loss_full_ms": []} for i in range(4)]
        rows[2].update(row_kw)
        live = {(x["seq"], x["rx"]): {"loss_detection": {"certification": cert if x["seq"] == 2 else "EXACT"}} for x in rows}
        r = {"verdict_integrity": True, "accounting": {"complete": True, "sum": 4, "executed_slots": 4},
             "mismatches": {"range": 0, "bytes": 0, "measurement": 0, "loss_certified": 0}, "slots_loss_tie_indeterminate": 0,
             "loss_steps": {"0": 1, "1": 0}}
        return r, rows, live

    assert _reconcile_problems(*case(), n=4) == []
    unc = dict(status="LIVE_UNCERTAIN", live_quality="LIVE_LOSS_UNCERTIFIED")
    assert _reconcile_problems(*case("TIE_AMBIGUOUS", **unc), n=4) == []          # the host-timing tie: allowed
    for cert, kw in (("SHORT_SLICE", unc), ("SLICE_BOUNDARY", unc), ("EXACT", unc),
                     ("TIE_AMBIGUOUS", dict(unc, loss_tie_indeterminate=True)), ("TIE_AMBIGUOUS", dict(unc, mismatch=["bytes"])),
                     ("TIE_AMBIGUOUS", dict(unc, live_quality="LIVE_MEASURED")), ("EXACT", dict(status="INCONSISTENT", mismatch=["range"])),
                     ("EXACT", dict(status="MISSING_UNKNOWN")), ("EXACT", dict(status="UNVERIFIABLE_NOT_IN_PRIMARY"))):
        assert _reconcile_problems(*case(cert, **kw), n=4) == [f"slot 2 rx 0: {kw['status']}"], (cert, kw)
    r, rows, live = case()
    r["accounting"]["sum"] = 3
    assert _reconcile_problems(r, rows, live, n=4) == ["accounting"]
    r, rows, live = case()
    r["mismatches"]["loss_certified"] = 1
    assert _reconcile_problems(r, rows, live, n=4) == ["mismatch"]
    # the reason is right, but the uncertainty is unexplained or the loss is not intact
    r, rows, live = case("TIE_AMBIGUOUS", **unc)
    r["loss_steps"]["0"] = 0
    assert _reconcile_problems(r, rows, live, n=4) == ["rx 0: uncertainty without a whole-timeline loss step"]
    r, rows, live = case("TIE_AMBIGUOUS", **dict(unc, loss_full_ms=[0.3]))
    live[(2, 0)]["provisional_loss_ms"] = [0.5]
    assert _reconcile_problems(r, rows, live, n=4) == [
        "rx 0: live reports step(s) [0.5] that the whole timeline has nowhere (0 step(s) outside every slot)"]
    r["loss_steps"]["0"] = 2                                 # a second step that lies in no slot's samples may be it
    assert _reconcile_problems(r, rows, live, n=4) == []
    r, rows, live = case()
    rows[0]["loss_full_ms"] = [0.3]                          # whole-timeline loss in a slot live certified loss-free
    assert _reconcile_problems(r, rows, live, n=4) == [
        "rx 0 slot 0: live and whole-timeline steps differ but status is CONSISTENT_VERIFIED"]


def test_reconcile_check_requires_each_uncertain_run_to_touch_a_step():
    # rx 0 holds slots 0, 2, 4, 6; one whole-timeline step
    rows = [{"seq": i, "rx": i % 2, "status": "CONSISTENT_VERIFIED", "live_quality": "LIVE_MEASURED",
             "loss_tie_indeterminate": False, "mismatch": [], "loss_full_ms": []} for i in range(8)]
    live = {(x["seq"], x["rx"]): {"loss_detection": {"certification": "EXACT"}, "provisional_loss_ms": []} for x in rows}
    r = {"verdict_integrity": True, "accounting": {"complete": True, "sum": 8, "executed_slots": 8},
         "mismatches": {"range": 0, "bytes": 0, "measurement": 0, "loss_certified": 0}, "slots_loss_tie_indeterminate": 0,
         "loss_steps": {"0": 1, "1": 0}}

    def uncertain(*seqs):
        for q in seqs:
            rows[q].update(status="LIVE_UNCERTAIN", live_quality="LIVE_LOSS_UNCERTIFIED")
            live[(q, 0)]["loss_detection"]["certification"] = "TIE_AMBIGUOUS"
    uncertain(0)
    assert _reconcile_problems(r, rows, live, n=8) == []     # a step in no slot's samples explains one run (pytest_010x)
    uncertain(6)                                             # a second, separate run: nothing explains it
    assert _reconcile_problems(r, rows, live, n=8) == ["rx 0: 2 uncertain run(s) touch no step (1 step(s) outside every slot)"]
    rows[2]["loss_full_ms"] = [0.3]                          # the step lies in slot 2, live put it in slot 4 ...
    live[(4, 0)]["provisional_loss_ms"] = [0.3]
    uncertain(2, 4)                                          # ... so slots 0..6 are one uncertain run around it
    assert _reconcile_problems(r, rows, live, n=8) == []
    rows[4].update(status="CONSISTENT_VERIFIED", live_quality="LIVE_MEASURED")
    live[(4, 0)]["provisional_loss_ms"] = []                 # slot 4 certain and loss-free: 0..2 and 6 are separate runs
    assert _reconcile_problems(r, rows, live, n=8) == ["rx 0: 1 uncertain run(s) touch no step (0 step(s) outside every slot)"]


FLAKY_010X = os.path.join(PROCESSED_ROOT,
                          "phase8_task010x_reliability_checkpoint", "v5_flaky_records")


# per recorded run: the exact uncertain slots, the receiver's whole-timeline loss steps, and the loss each slot holds
# (live provisional, whole timeline).  v5load_r2_1: one 0.297 ms jitter step on rx 1; live put it in slot 51, the
# whole-timeline pass in slot 49.  pytest_010x: one step on rx 1 that lies in no slot's samples; neither record has loss.
FLAKY_EXPECTED = {
    "pytest_010x": {"uncertain": {(7, 1): ([], [])}, "loss_steps": {"0": 1, "1": 1}},
    "v5load_r2_1": {"uncertain": {(49, 1): ([], [0.29729999601840973]), (51, 1): ([0.29729999601840973], [])},
                    "loss_steps": {"0": 0, "1": 1}},
}


@pytest.mark.skipif(not os.path.isdir(FLAKY_010X), reason="010X flaky-run records not present")
@pytest.mark.parametrize("run", sorted(FLAKY_EXPECTED))
def test_reconcile_check_on_the_recorded_flaky_runs(run):
    # the two preserved 010X failures: the property check accepts each for exactly its recorded uncertainty, and a
    # changed reason or a live loss the whole timeline lacks is rejected
    d = os.path.join(FLAKY_010X, run)
    r = json.load(open(os.path.join(d, "reconcile_summary.json")))
    rows = [json.loads(x) for x in open(os.path.join(d, "reconciled_obs.jsonl"))]
    live = {(x["seq"], x["rx"]): x for x in (json.loads(y) for y in open(os.path.join(d, "live_obs.jsonl")))}
    unc = [x for x in rows if x["status"] == "LIVE_UNCERTAIN"]
    assert unc and r["accounting"]["statuses"]["CONSISTENT_VERIFIED"] < 402         # the original assertion failed
    exp = FLAKY_EXPECTED[run]
    got = {(x["seq"], x["rx"]): (live[(x["seq"], x["rx"])]["provisional_loss_ms"], x["loss_full_ms"]) for x in unc}
    assert got == exp["uncertain"]
    assert r["loss_steps"] == r["loss_steps_chunked_crosscheck"] == exp["loss_steps"]
    assert _reconcile_problems(r, rows, live) == []
    if run == "v5load_r2_1":                               # live reporting a different loss than the whole timeline
        lv = live[(51, 1)]
        live[(51, 1)] = dict(lv, provisional_loss_ms=[0.5])
        assert _reconcile_problems(r, rows, live) == [
            "rx 1: live reports step(s) [0.5] that the whole timeline has nowhere (0 step(s) outside every slot)"]
        live[(51, 1)] = lv
    k = (unc[0]["seq"], unc[0]["rx"])
    live[k] = dict(live[k], loss_detection=dict(live[k]["loss_detection"], certification="SLICE_BOUNDARY"))
    assert f"slot {k[0]} rx {k[1]}: LIVE_UNCERTAIN" in _reconcile_problems(r, rows, live)


# ---------------------------------------------------------------------------------------------- removable volumes
def _vols(tmp):
    base = {"mounted": True, "read_only": False, "free_bytes": 50 * 2**30, "total_bytes": 64 * 2**30}
    return [dict(base, root=str(tmp), letter=os.environ.get("SystemDrive", "C:").upper(), drive_type="FIXED", bus="Nvme",
                 label="", filesystem="NTFS", serial="SYS00001"),
            dict(base, root=str(tmp / "E"), letter="X:", drive_type="REMOVABLE", bus="Usb", label="BACKUP",
                 filesystem="EXFAT", serial="ARCH0001", archive_present=True),
            dict(base, root=str(tmp / "F"), letter="F:", drive_type="REMOVABLE", bus="Usb", label="STICK",
                 filesystem="FAT32", serial="F0000001"),
            dict(base, root=str(tmp / "G"), letter="G:", drive_type="REMOVABLE", bus="Sd", label="CARD",
                 filesystem="EXFAT", serial="G0000001"),
            dict(base, root=str(tmp / "H"), letter="H:", drive_type="REMOVABLE", bus="Usb", label="OLD",
                 filesystem="FAT", serial="H0000001"),
            dict(base, root=str(tmp / "I"), letter="I:", drive_type="REMOVABLE", bus="Usb", label="LOCKED",
                 filesystem="EXFAT", serial="I0000001", read_only=True),
            dict(base, root="\\\\srv\\x", letter="Z:", drive_type="REMOTE", bus="Unknown", label="", filesystem="NTFS",
                 serial="Z0000001"),
            dict(base, root=str(tmp / "J"), letter="J:", drive_type="FIXED", bus="Sata", label="DATA", filesystem="NTFS",
                 serial="J0000001")]


def test_discovery_classifies_volumes(tmp_path):
    v = {x["letter"]: x for x in RM.discover(lambda: _vols(tmp_path))}
    assert [k for k, x in v.items() if x["compatible"]] == ["F:", "G:"]
    assert "system drive" in v[os.environ.get("SystemDrive", "C:").upper()]["reasons"]
    assert any("evidence archive" in r for r in v["X:"]["reasons"])
    assert v["G:"]["kind"] == "microSD/SD" and v["F:"]["kind"] == "USB removable"
    assert any("filesystem" in r for r in v["H:"]["reasons"]) and "read-only" in v["I:"]["reasons"]
    assert any("internal fixed disk" in r for r in v["J:"]["reasons"])


def test_choose_and_remember(tmp_path):
    vols = RM.discover(lambda: _vols(tmp_path))
    prefs = RM.Preferences(str(tmp_path / "prefs.json"))
    with pytest.raises(LookupError):
        RM.choose(vols, prefs)                                               # two compatible, no chooser
    v, how = RM.choose(vols, prefs, chooser=lambda ok: ok[1])
    assert how == "CHOSEN" and v["letter"] == "G:"
    prefs.remember(v)
    moved = [dict(x, letter="K:") if x["serial"] == "G0000001" else x for x in _vols(tmp_path)]   # letter changed
    v2, how2 = RM.choose(RM.discover(lambda: moved), prefs)
    assert how2 == "PREFERRED" and v2["serial"] == "G0000001"
    only = [x for x in vols if x["letter"] != "G:"]
    assert RM.choose(only, RM.Preferences(str(tmp_path / "none.json")))[1] == "ONLY_ONE"


def test_write_test_judgement(tmp_path):
    class Slow:
        def __init__(self, f, mbps):
            self.f, self.b = f, {"model": {"dev_mbps": mbps}}

        def write(self, d):
            STO.device_wait(self.b, len(d))
            self.f.write(d)
    fast = RM.sustained_write_test(str(tmp_path), seconds=0.5, max_bytes=32 * 2**20)
    assert RM.judge_write_test(fast, 4.5e6, 29.0)["ok"]
    slow = RM.sustained_write_test(str(tmp_path), seconds=1.5, sink_factory=lambda f: Slow(f, 3.0))
    j = RM.judge_write_test(slow, 4.5e6, 29.0)
    assert not j["ok"] and j["verdict"] == "TOO_SLOW" and 2.0 < slow["mb_per_s"] < 3.5
    assert not [f for f in os.listdir(tmp_path) if f.startswith(".dbx_write_test")]


# ---------------------------------------------------------------------------------------------- disconnect, stop
def test_drive_removal_is_explicit_and_noted(tmp_path):
    gone = {"t": None}

    def provider(root):
        return None if gone["t"] and time.perf_counter() > gone["t"] else "VOL00001"
    gone["t"] = time.perf_counter() + 9.0
    fb = tmp_path / "fallback"
    s = SUP.run_session(str(tmp_path / "vol"), 3, label="t_unplug", storage_model={"disconnect_after_s": 8.0},
                        volume_watch={"root": str(tmp_path / "vol"), "serial": "VOL00001", "provider": provider},
                        fallback_dir=str(fb), **E2E)
    assert s["fail"] == "FAIL_STORAGE_LOST"
    note = [json.loads(x) for x in open(fb / f"{s['session_id']}.jsonl")]
    assert note[0]["event"] == "SESSION_START" and any(x["event"] == "SESSION_END" and x["fail"] == "FAIL_STORAGE_LOST"
                                                       for x in note)
    rv = RV.recover(s["session_dir"])
    assert rv["status"] == "RECOVERED" and rv["partial_files"]


def test_stop_file_gives_graceful_stop_and_verified_recording(tmp_path):
    stop = tmp_path / "STOP"
    threading.Timer(7.0, lambda: stop.write_text("x")).start()
    s = SUP.run_session(str(tmp_path / "vol"), 100, label="t_stop", stop_file=str(stop), preflight_cycles=2, **E2E)
    assert s["state"] == "PRIMARY_SEALED" and s["fail"] is None and s["windows"] < 100 * 57
    v = SUP.finalize_and_verify(s["session_dir"])
    assert v["verified"] and v["files_verified"] > 0


def test_storage_model_rate_and_stall():
    b = {"model": {"dev_mbps": 20.0, "stall_every_s": 0.2, "stall_s": 0.15}}
    t0 = time.perf_counter()
    for _ in range(8):
        STO.device_wait(b, 2 * 10**6)                                        # 16 MB at 20 MB/s ~ 0.8 s + stalls
    dt = time.perf_counter() - t0
    assert 0.8 < dt < 2.5


# ---------------------------------------------------------------------------------------------- streaming loss
def test_chunked_steps_match_whole_timeline_up_to_ties():
    # host arrival = ideal transfer time + jitter (not accumulated) + upstream sample loss (later arrival); a
    # random-walk clock (accumulated jitter) gives hundreds of spurious steps, and there the chunked count can differ
    # by one from the whole-array result (008Z report); recorded timelines never showed a count difference
    rng = np.random.default_rng(5)
    n = 30000
    t = 100.0 + np.arange(n) * 0.008 + np.abs(rng.normal(0, 2e-4, n))
    for i, ms in ((5000, 3.0), (12000, 0.6), (20000, 9.0), (29990, 2.0)):
        t[i:] += ms / 1e3
    b = (np.arange(n) + 1) * 16384
    whole = LB.localise_steps_fast(b, t, 1_024_000)
    tl = np.zeros(n, SH.TL_DTYPE)
    tl["bytes"], tl["t"] = b, t
    got = RS.steps_chunked(iter([tl[i:i + 7500] for i in range(0, n, 7500)]), 1_024_000, chunk=4096)
    assert len(got) == len(whole) and sorted(d["ms"] for d in got) == sorted(d["ms"] for d in whole)
    assert max(abs(a["callback_index"] - c["callback_index"]) for a, c in zip(got, whole)) <= 16


# ---------------------------------------------------------------------------------------------- the app
def test_app_start_stop_simulated(tmp_path, capsys):
    vols = [v for v in _vols(tmp_path) if v["letter"] in ("F:", "G:")]
    for v in vols:
        os.makedirs(v["root"], exist_ok=True)
    prefs = RM.Preferences(str(tmp_path / "prefs.json"))
    adv = tmp_path / "adv.json"
    adv.write_text(json.dumps({"seg_s": 2.0, "write_test_s": 0.5, "reserve_mb": 64, "content": "noise:3"}))
    r = APP.cmd_start(True, str(adv), provider=lambda: vols, prefs=prefs, ask=lambda q: "2", minutes=0.2,
                      fallback=str(tmp_path / "fb"), stop_path=str(tmp_path / "ctl" / "STOP"))
    assert r["how"] == "CHOSEN" and r["volume"]["letter"] == "G:" and r["verify"]["verified"]
    assert os.path.normcase(r["summary"]["session_dir"]).startswith(os.path.normcase(os.path.join(vols[1]["root"], "DeltaBox", "sessions")))
    out = capsys.readouterr().out
    assert "Recording saved and verified" in out
    r2 = APP.cmd_start(True, str(adv), provider=lambda: vols, prefs=prefs, ask=lambda q: "1", minutes=0.2,
                       fallback=str(tmp_path / "fb"), stop_path=str(tmp_path / "ctl" / "STOP"))
    assert r2["how"] == "PREFERRED" and r2["volume"]["letter"] == "G:"
    assert APP.cmd_start(False, str(adv), provider=lambda: vols, prefs=prefs) is None       # hardware refused
