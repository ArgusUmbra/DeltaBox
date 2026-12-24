"""Phase 008U: bounded live-monitoring path (spool_v4, live_monitor_v4, loss_bounded, hybrid_v4, replay_v4) and the
acquisition-path contention simulation - deterministic tests on SIMULATED receivers, synthetic timelines and
read-only replays of recorded runs.  No hardware."""
import glob
import hashlib
import json
import os
import stat
import time

import numpy as np
import pytest

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import contention_sim as CS
from deltabox.sweep import engine_v3 as E3
from deltabox.sweep import hybrid_v2 as H
from deltabox.sweep import hybrid_v3 as H3
from deltabox.sweep import hybrid_v4 as H4
from deltabox.sweep import live_monitor as LM
from deltabox.sweep import loss_bounded as LB
from deltabox.sweep import reconcile_v3 as RC
from deltabox.sweep import replay_v3 as RP
from deltabox.sweep import replay_v4 as RP4
from deltabox.sweep import sim
from deltabox.sweep import spool_v3 as SP
from deltabox.sweep import spool_v4 as SP4

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
RATE = 1_024_000
D1 = "20261103_000001_hybrid_v2_50ms_100k_1024000"
D2 = "20261103_000002_hybrid_v2_25ms_100k_1024000"
L2 = "20261103_000003_hybrid_v3_25ms_100k_1024000"
needs = lambda r: pytest.mark.skipif(not os.path.isdir(os.path.join(RAW_ROOT, r)), reason="RAW not present")
FINAL = {"OBSERVED", "NOT_EXECUTED", "EVICTED_BEFORE_SPOOL", "NOT_SPOOLED_AT_SHUTDOWN", "SPOOL_DATA_UNAVAILABLE",
         "SPOOL_BUDGET_EXCEEDED", "SPOOL_WRITE_FAILED", "REFUSED_QUEUE_FULL", "DROPPED_WORKER_DOWN",
         "INTERRUPTED_WORKER_CRASH", "UNDELIVERED_AT_SHUTDOWN"}


def _tree(d):
    return {os.path.relpath(os.path.join(a, f), d): hashlib.sha256(open(os.path.join(a, f), "rb").read()).hexdigest()
            for a, _, fs in os.walk(d) for f in fs}


def _timeline(n, steps=(), seed=0, jitter_ms=0.3, late=()):
    """Synthetic callback timeline: 8 ms callbacks, host jitter, upstream loss steps [(index, ms)], delivery delays
    that catch up [(index, ms)]."""
    rng = np.random.default_rng(seed)
    b = (np.arange(n) + 1) * 16384
    t = 100.0 + b / 2 / RATE + rng.exponential(jitter_ms, n) * 1e-3
    for i, ms in steps:
        t[i:] += ms * 1e-3
    for i, ms in late:
        t[i] += ms * 1e-3
    return b.astype(np.int64), t


def _slots_over(t, i_from, i_to, per=7, dwell=0.025):
    out, seq, x = [], 0, t[i_from]
    while x + dwell < t[i_to]:
        out.append({"seq": seq, "t_start": x, "t_end": x + dwell})
        seq += 1
        x += dwell
    return [out[i:i + per] for i in range(0, len(out), per)]


# ======================================================================== loss_bounded: same steps as attribution_v2
@pytest.mark.parametrize("case", ["clean", "steps", "clustered", "edges", "short", "delays"])
def test_fast_localise_steps_is_identical_to_attribution_v2(case):
    n = {"short": 33, "edges": 300}.get(case, 3000)
    steps = {"steps": [(400, 0.8), (1200, 3.2), (2500, 0.25)], "clustered": [(1000, 0.5), (1008, 0.6), (1020, 2.0), (1030, 0.4)],
             "edges": [(17, 1.0), (283, 1.0)]}.get(case, [])
    late = [(500, 20.0), (1500, 60.0)] if case == "delays" else []
    for seed in range(4):
        b, t = _timeline(n, steps, seed, late=late)
        assert LB.localise_steps_fast(b, t, RATE) == AV.localise_steps(b, t, RATE)


def test_fast_localise_steps_is_identical_on_every_recorded_timeline():
    fs = sorted(glob.glob(os.path.join(RAW_ROOT, "*", "timeline_*.npz")))
    if not fs:
        pytest.skip("no recorded timelines")
    for f in fs:
        z = np.load(f)
        assert LB.localise_steps_fast(z["cb_bytes"], z["cb_time"], RATE) == AV.localise_steps(z["cb_bytes"], z["cb_time"], RATE), f


def _bounded_vs_full(b, t, slots, back=SP4.SLICE_BACK_CALLBACKS):
    t_need = max(s["t_start"] for s in slots) + SP4.LOOKAHEAD_S
    n = int(np.searchsorted(t, t_need, "left")) + 1
    bb, tt = b[:n], t[:n]
    full = LB.slot_flags(AV.localise_steps(bb, tt, RATE), slots)
    j = int(np.searchsorted(tt, min(s["t_start"] for s in slots) - SP4.TM_WINDOW_S, "left"))
    i0 = max(0, j - back)
    flags, cert, _, _ = LB.bounded_steps(bb[i0:], tt[i0:], RATE, i0, slots)
    return full, flags, cert


@pytest.mark.parametrize("seed", range(3))
def test_bounded_steps_equal_whole_timeline_steps_at_every_window(seed):
    b, t = _timeline(6000, [(700, 0.4), (1500, 2.5), (1508, 0.9), (3100, 0.21), (4400, 6.0), (5200, 0.3)], seed,
                     late=[(2000, 30.0), (3900, 80.0)])
    certified = 0
    for slots in _slots_over(t, 50, 5800):
        full, flags, cert = _bounded_vs_full(b, t, slots)
        for s in slots:
            if cert[s["seq"]]:
                assert flags[s["seq"]] == full[s["seq"]]
                certified += 1
    assert certified > 0.99 * sum(len(x) for x in _slots_over(t, 50, 5800))


def test_bounded_steps_withhold_certification_when_a_cluster_reaches_the_slice_start():
    # a dense run of candidate steps every 10 callbacks from before the slice start into the slots
    b, t = _timeline(3000, [(i, 0.5 + 0.01 * (i % 7)) for i in range(900, 1400, 10)], 1)
    slots = _slots_over(t, 1300, 1400)[0]
    full, flags, cert = _bounded_vs_full(b, t, slots, back=200)
    assert not all(cert.values())
    for s in slots:
        if cert[s["seq"]]:
            assert flags[s["seq"]] == full[s["seq"]]


def test_slice_ranges_equal_whole_timeline_ranges():
    b, t = _timeline(5000, [(1000, 1.0)], 2)
    for slots in _slots_over(t, 100, 4800)[::5]:
        n = int(np.searchsorted(t, max(s["t_start"] for s in slots) + SP4.LOOKAHEAD_S)) + 1
        full = SP.slot_ranges(b[:n], t[:n], RATE, slots)
        j = int(np.searchsorted(t[:n], min(s["t_start"] for s in slots) - SP4.TM_WINDOW_S))
        i0 = max(0, j - SP4.SLICE_BACK_CALLBACKS)
        assert SP.slot_ranges(b[i0:n], t[i0:n], RATE, slots) == full


# ======================================================================== bounded sweep-process work
class _Arr:
    def __init__(self, b, t):
        self.cb_bytes, self.cb_time, self.n_cb, self.bytes = b, t, len(t), int(b[-1])
        self.iq = np.zeros(int(b[-1]), np.uint8)


def test_spool_v4_slice_length_does_not_grow_with_the_recording():
    lens = []
    for n in (2000, 50_000, 450_000):                                 # 16 s, 6.7 min, 1 h of callbacks
        b, t = _timeline(n, seed=3)
        v = SP4.ArrayStreamView4(_Arr(b, t))
        t_from = float(t[-100]) - SP4.TM_WINDOW_S
        i0, bb, tt = v.slice_from(t_from, SP4.SLICE_BACK_CALLBACKS)
        lens.append(len(tt))
        assert i0 == int(np.searchsorted(t, t_from)) - SP4.SLICE_BACK_CALLBACKS and tt[-1] == t[-1] and bb[0] == b[i0]
        assert v.last_time() == float(t[-1])
    assert max(lens) - min(lens) <= 1 and max(lens) < SP4.SLICE_BACK_CALLBACKS + 200


def test_window_events_v4_descriptor_equals_v3_descriptor():
    class W:
        rx = "S0"
        history = [{"window": k, "attempt": a, "rc": 0} for k in range(0, 12, 2) for a in range(2)]
        result = {k: {"status": "OK", "attempts": 2} for k in range(0, 12, 2)}
        ready_at = {k: 1.0 + k for k in range(0, 12, 2)}

    class Win:
        center_hz = 90e6
    sl = [{"seq": i, "pass": 0, "pos_index": i, "freq_hz": 90e6 + i, "offset_hz": i, "t_start": i, "t_end": i + 1}
          for i in range(7)]
    for k in (0, 4, 10):
        a, b = E3.WindowEvents(), SP4.WindowEventsV4()
        b.cycle = 3
        a.offer(k, Win(), W(), sl, 9.0)
        b.offer(k, Win(), W(), sl, 9.0)
        da, db = a.pop(), b.pop()
        assert db.pop("cycle") == 3
        da.pop("t_offer"), db.pop("t_offer")
        assert da == db


# ======================================================================== hybrid v4 on simulated receivers
def _v4(tmp_path, faults=None, dwell=0.025, start="88.0", stop="90.6", max_attempts=2, drop=None, max_seconds=30.0,
        monitor=True, ref_post=None, **mon):
    plan, seq, wins = H.plan_sweep(start, stop, "100", "bounce", 2)
    lib = sim.SimLib(faults=faults or {})
    devs = [sim.SimDev(lib, 0), sim.SimDev(lib, 1)]
    m = {"out_dir": str(tmp_path / "live"), "spool_dir": str(tmp_path / "spool"), **mon} if monitor else None
    if m:
        m = H4.prepare_monitor(m, RATE)
    sts = [sim.SimStream(d, seed=i, drop=(drop or {}).get(i), max_seconds=max_seconds) for i, d in enumerate(devs)]
    for s in sts:
        s.start()
    art = H4.run_core_v4(lib, devs, sts, ["S0", "S1"], wins, seq, dwell, sim.SimLog(lib), rate=RATE, monitor=m,
                         max_attempts=max_attempts, start_delay_s=0.3, anchor_period_s=0.5)
    run, att = str(tmp_path / "run"), str(tmp_path / "attr")
    H4.write_run_v4(run, art, RATE, dwell, ["S0", "S1"], {"S0": 0, "S1": 0}, {"setup_id": "SIM-TEST"})
    AV.analyse(run, att, {"reference_post": ref_post} if ref_post else None)
    return art, run, att, wins


def _delivery(tmp_path, art, wins):
    dl = [json.loads(x) for x in open(str(tmp_path / "live" / "slot_delivery.jsonl"))]
    planned = sum(len(w.positions) for w in wins)
    assert len(dl) == planned and len({(d["cycle"], d["seq"]) for d in dl}) == planned
    assert {d["status"] for d in dl} <= FINAL
    m = art["v3"]["monitor"]
    assert m["accounting_complete"] and sum(m["delivery_counts"].values()) == planned
    return dl, m


def _primary_ok(run):
    meta = json.load(open(os.path.join(run, "run_v2.json")))
    assert meta["schema"] == H.SCHEMA and meta["engine_version"] == H4.VERSION and meta["setup"]["setup_id"] == "SIM-TEST"
    assert meta["monitoring_path"]["spool"] == SP4.VERSION
    assert {"iq_S0.u8", "iq_S1.u8", "slots_v2.jsonl", "windows.json", "timeline_S0.npz"} <= set(os.listdir(run))
    assert not any(n.startswith(("spool", "live")) for n in os.listdir(run))


def test_v4_reuses_the_v3_engine_and_primary_writer():
    import inspect
    src = inspect.getsource(H4.run_core_v4)
    assert "E3.run_engine_v3(" in src and "H.write_run" not in src
    assert "H3.write_run_v3(" in inspect.getsource(H4.write_run_v4)
    import ast
    names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(ast.parse(inspect.getsource(SP4)))
             if isinstance(n, (ast.Attribute, ast.Name))}
    assert not names & {"localise_steps", "provisional_loss", "localise_steps_fast", "bounded_steps", "TimeModel"}


@pytest.mark.parametrize("dwell", [0.050, 0.025])
def test_v4_normal_monitoring_observes_every_slot_and_reconciles_exactly(tmp_path, dwell):
    art, run, att, wins = _v4(tmp_path, dwell=dwell)
    dl, m = _delivery(tmp_path, art, wins)
    assert all(d["status"] == "OBSERVED" for d in dl) and m["restarts"] == 0
    _primary_ok(run)
    live = [json.loads(x) for x in open(str(tmp_path / "live" / "live_observations.jsonl"))]
    assert all(r["verified"] is False and r["baseline_eligible"] is False and r["provisional"] for r in live)
    assert all(r["provisional_loss_certified"] for r in live) and m["loss_uncertified_slots"] == 0
    assert m["worker_resources"]["samples"] >= 2                   # self-reported by the worker
    before = _tree(str(tmp_path / "live"))
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    assert _tree(str(tmp_path / "live")) == before
    assert s["spool_equals_primary"] == s["spool_windows_checked"] == len(wins)
    assert s["range_mismatches"] == 0 and s["live_minus_final_channel_db_max_abs"] in (0.0, None)
    assert s["outcomes"].get("CONSISTENT_VERIFIED", 0) > 0 and s["baseline_eligible"] == 0
    assert m["events"]["hook_ms_max"] < 1.0
    assert m["spool"]["slice_len_max"] < SP4.SLICE_BACK_CALLBACKS + 200


def test_v4_monitoring_off_is_the_v2_path(tmp_path):
    art, run, att, wins = _v4(tmp_path, monitor=False)
    assert art["v3"]["monitoring"] is False and "monitor" not in art["v3"]
    _primary_ok(run)


def test_v4_failed_retune_and_degraded_receiver(tmp_path):
    art, run, att, wins = _v4(tmp_path, faults={(0, 1): "rc_fail", (1, 2): "deaf"}, max_attempts=1,
                              ref_post={"S0": {"healthy": True}, "S1": {"healthy": False}})
    dl, m = _delivery(tmp_path, art, wins)
    live = {r["seq"]: r for r in map(json.loads, open(str(tmp_path / "live" / "live_observations.jsonl")))}
    w2 = [r for r in live.values() if r["window"] == 2]
    assert w2 and all(r["quality_live"] == "LIVE_RETUNE_FAILED" and r["measurement"] is None for r in w2)
    assert any(r["quality_live"] == "LIVE_RECEIVER_FLOOR" for r in live.values())
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    assert all(r["outcome"] != "CONSISTENT_VERIFIED" or r["final"]["verified"] for r in recs)


def test_v4_sample_discontinuity_is_flagged_live_and_agrees_with_attribution(tmp_path):
    art, run, att, wins = _v4(tmp_path, drop={0: [(1.2, 3000)], 1: [(2.0, 900)]})
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    live = LM.read_committed(str(tmp_path / "live"))[0]
    flagged = [r for r in recs if r["final"]["discontinuity"]]
    # a final-flagged slot is never measured live: certified -> LIVE_SAMPLE_LOSS; tie-ambiguous -> withheld
    assert flagged and all(r["live"]["quality_live"] in ("LIVE_SAMPLE_LOSS", "LIVE_LOSS_UNCERTIFIED") for r in flagged)
    unc = [k for k, r in live.items() if not r["provisional_loss_certified"]]
    assert {live[k]["loss_detection"]["certification"] for k in unc} <= {"TIE_AMBIGUOUS"}
    assert all(r["checks"]["loss_flag_agrees"] for r in recs if live[(0, r["seq"])]["provisional_loss_certified"])


def test_v4_queue_overflow_never_blocks_the_sweep(tmp_path):
    art, run, att, wins = _v4(tmp_path, queue_maxsize=1, delay_s=0.4)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("REFUSED_QUEUE_FULL", 0) > 0
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"]
    _primary_ok(run)


def test_v4_slow_storage_evicts_and_accounts(tmp_path):
    art, run, att, wins = _v4(tmp_path, deque_maxlen=1, io_delay_s=0.4)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("EVICTED_BEFORE_SPOOL", 0) > 0 and m["events"]["evicted_windows"]
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"]


def test_v4_worker_crash_is_restarted_and_the_lost_window_accounted(tmp_path):
    art, run, att, wins = _v4(tmp_path, crash_mode="before_write", crash_after=3, max_restarts=2)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["restarts"] == 1 and any(e["event"] == "worker_died" for e in m["worker_events"])
    assert len({d["window"] for d in dl if d["status"] == "INTERRUPTED_WORKER_CRASH"}) == 1
    led = [json.loads(x) for x in open(str(tmp_path / "live" / "worker_ledger.jsonl"))]
    assert [r["incarnation"] for r in led if r["event"] == "WORKER_START"] == [1, 2]
    assert any(r["event"] == "WORKER_STOP" for r in led)


def test_v4_worker_down_drops_are_accounted_and_the_sweep_completes(tmp_path):
    art, run, att, wins = _v4(tmp_path, crash_mode="before_write", crash_after=1, max_restarts=0)
    dl, m = _delivery(tmp_path, art, wins)
    c = m["delivery_counts"]
    assert c.get("DROPPED_WORKER_DOWN", 0) > 0 and c.get("INTERRUPTED_WORKER_CRASH", 0) > 0
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"]
    _primary_ok(run)


def test_v4_interrupted_output_write_leaves_no_committed_partial_window(tmp_path):
    art, run, att, wins = _v4(tmp_path, crash_mode="mid_write", crash_after=2, max_restarts=1)
    dl, m = _delivery(tmp_path, art, wins)
    lost = {d["window"] for d in dl if d["status"] == "INTERRUPTED_WORKER_CRASH"}
    assert len(lost) == 1
    recs, _, corrupt, uncommitted, _ = LM.read_committed(str(tmp_path / "live"))
    assert not any(r["window"] in lost for r in recs.values()) and corrupt + uncommitted >= 1


def test_v4_mismatched_and_missing_spool_files_void_the_live_measurement(tmp_path):
    def damage(k, p):
        if k == 2:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            with open(p, "r+b") as f:
                f.write(b"\x00" * 64)
        elif k == 3:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            os.remove(p)
    art, run, att, wins = _v4(tmp_path, corrupt_hook=damage)
    live = [json.loads(x) for x in open(str(tmp_path / "live" / "live_observations.jsonl"))]
    assert {r["quality_live"] for r in live if r["window"] == 2} == {"LIVE_SPOOL_MISMATCH"}
    assert {r["quality_live"] for r in live if r["window"] == 3} == {"LIVE_SPOOL_MISSING"}
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    assert all(r["outcome"] == "LIVE_SPOOL_MISMATCH" for r in recs if r["window"] in (2, 3))


def test_v4_capture_ending_early_reports_spool_data_unavailable(tmp_path):
    art, run, att, wins = _v4(tmp_path, max_seconds=1.2)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("SPOOL_DATA_UNAVAILABLE", 0) > 0 and m["observed"] < m["scheduled"]


def test_v4_requires_an_explicit_setup_identity(tmp_path):
    with pytest.raises(ValueError):
        H4.write_run_v4(str(tmp_path / "r"), {"v3": {}}, RATE, 0.025, ["S0"], {}, {})


# ======================================================================== long-run contention simulation
def test_long_recording_contention_v3_grows_v4_bounded(tmp_path):
    """The 008T mechanism in simulation: with 120 s of earlier recording, spool_v3's per-window provisional-loss
    work in the sweep process is large; spool_v4's sweep-process work is not, and its slice stays bounded."""
    src = (np.arange(2**20) % 251).astype(np.uint8)
    cal = CS.calibrate()
    r3 = CS.run_session("v3", str(tmp_path / "v3"), src, preroll_s=120, calib=cal)
    r4 = CS.run_session("v4", str(tmp_path / "v4"), src, preroll_s=120, calib=cal)
    p3 = r3["spool_v3_work"]["provisional"]
    assert p3["n_max"] > 15_000 and p3["ms_max"] > 30
    assert r4["monitor"]["spool"]["slice_len_max"] < SP4.SLICE_BACK_CALLBACKS + 200
    assert r4["spool_v4_work_ms"]["median"] < 0.25 * p3["ms_sum"] / p3["calls"]
    assert r4["monitor"]["accounting_complete"] and r4["monitor"]["delivery_counts"] == {"OBSERVED": 402}
    assert r4["monitor"]["loss_uncertified_slots"] == 0


def test_callback_stream_records_gil_delays_in_its_timeline(tmp_path):
    """CallbackStream timestamps on callback entry: a thread holding the GIL shows up as a callback gap (the
    simulation property 008S SimStream lacked)."""
    st = CS.CallbackStream((np.arange(2**20) % 251).astype(np.uint8), max_seconds=3)
    st.start()
    time.sleep(0.5)
    end = time.perf_counter() + 0.06
    while time.perf_counter() < end:                              # holds the GIL except at switch intervals
        sum(range(1000))
    time.sleep(0.5)
    st.stop()
    t = st.cb_time[:st.n_cb]
    assert np.diff(t).max() > 0.012 and st.lost_transfers == 0


# ======================================================================== recorded-run replays (read-only)
@needs(D1)
@needs(D2)
@pytest.mark.parametrize("run", [D1, D2])
def test_v4_recorded_run_replay_reconciles_exactly_with_spectral_obs(tmp_path, run):
    raw = os.path.join(RAW_ROOT, run)
    before = _tree(raw)
    s = RP4.run_replay4(raw, str(tmp_path / "rp"))
    assert s["accounting_complete"] and s["delivery_counts"] == {"OBSERVED": 402}
    assert set(s["loss_certification_counts"]) <= {"EXACT", "TIE_AMBIGUOUS"} and s["loss_uncertified_slots"] <= 8
    r, recs = RC.reconcile(raw, os.path.join(PROCESSED_ROOT, run), str(tmp_path / "rp" / "live"),
                           str(tmp_path / "rp" / "spool"), str(tmp_path / "rec"), setup_id="DBX-DESK-02")
    assert r["spool_equals_primary"] == r["spool_windows_checked"] == 57
    assert r["range_mismatches"] == 0 and r["loss_flag_disagreements"] <= s["loss_uncertified_slots"]
    assert r["live_minus_final_channel_db_max_abs"] == 0.0
    # every final MEASURED_VERIFIED slot is CONSISTENT_VERIFIED live, except tie-ambiguous withheld ones
    assert r["final_quality_counts"]["MEASURED_VERIFIED"] - s["loss_uncertified_slots"] <= r["outcomes"]["CONSISTENT_VERIFIED"]
    assert r["outcomes"]["CONSISTENT_VERIFIED"] <= r["final_quality_counts"]["MEASURED_VERIFIED"] == r["baseline_eligible"]
    assert _tree(raw) == before


@needs(L2)
def test_v4_replay_of_008t_l2_matches_the_008t_live_records(tmp_path):
    raw = os.path.join(RAW_ROOT, L2)
    live3 = os.path.join(PROCESSED_ROOT, "phase6_task008t_live_monitor_test", "runs", "monitor_L2_25ms_on", "live")
    s = RP4.run_replay4(raw, str(tmp_path / "rp"))
    assert s["delivery_counts"] == {"OBSERVED": 402}
    a, _, _, _, _ = LM.read_committed(live3)
    b, _, _, _, _ = LM.read_committed(str(tmp_path / "rp" / "live"))
    assert set(a) == set(b)
    keys = ("requested_hz", "center_hz", "offset_hz", "readback_hz", "driver_status", "state_live", "quality_live",
            "sample_range", "provisional_loss_ms", "spool_integrity", "adc", "measurement")
    for k in a:
        assert {x: a[k][x] for x in keys} == {x: b[k][x] for x in keys}, k
