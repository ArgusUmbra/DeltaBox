"""Phase 008S: hybrid sweep engine v3, window spool, live monitoring worker, post-run reconciliation and clock
anchors - deterministic tests on SIMULATED receivers (sweep/sim.py) and read-only replays of the 008M D1/D2
recordings.  No hardware."""
import ast
import hashlib
import inspect
import json
import os
import stat
import textwrap
import time

import numpy as np
import pytest

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import clock_anchor as CA
from deltabox.sweep import engine_v2 as E2
from deltabox.sweep import engine_v3 as E3
from deltabox.sweep import hybrid_v2 as H
from deltabox.sweep import hybrid_v3 as H3
from deltabox.sweep import live_monitor as LM
from deltabox.sweep import reconcile_v3 as RC
from deltabox.sweep import replay_v3 as RP
from deltabox.sweep import sim

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
RATE = 1_024_000
D1 = "20261103_000001_hybrid_v2_50ms_100k_1024000"
D2 = "20261103_000002_hybrid_v2_25ms_100k_1024000"
needs = lambda r: pytest.mark.skipif(not os.path.isdir(os.path.join(RAW_ROOT, r)), reason="RAW not present")
FINAL = {"OBSERVED", "NOT_EXECUTED", "EVICTED_BEFORE_SPOOL", "NOT_SPOOLED_AT_SHUTDOWN", "SPOOL_DATA_UNAVAILABLE",
         "SPOOL_BUDGET_EXCEEDED", "SPOOL_WRITE_FAILED", "REFUSED_QUEUE_FULL", "DROPPED_WORKER_DOWN",
         "INTERRUPTED_WORKER_CRASH", "UNDELIVERED_AT_SHUTDOWN"}


# ======================================================================== engine v3 is v2 plus one hook
def _strip(fn, drop_hook):
    t = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    t.name = "F"
    t.body = t.body[1:]                                          # docstring
    t.args.kwonlyargs, t.args.kw_defaults = [], []
    if drop_hook:
        t.args.args = [a for a in t.args.args if a.arg != "on_window_complete"]
        t.args.defaults = t.args.defaults[:-1]
        for node in ast.walk(t):
            for f in ("body", "orelse"):
                b = getattr(node, f, None)
                if isinstance(b, list):
                    setattr(node, f, [s for s in b if not (isinstance(s, ast.If) and "on_window_complete" in ast.dump(s.test))])
    return ast.dump(t)


def test_engine_v3_loop_is_the_v2_loop_plus_only_the_window_hook():
    assert _strip(E3.run_engine_v3, True) == _strip(E2.run_engine_v2, False)
    assert E3.TunerWorkerV2 is E2.TunerWorkerV2 and E3.finalize_slots is E2.finalize_slots


def test_window_events_never_block_and_account_every_eviction():
    ev = E3.WindowEvents(maxlen=3)
    for k in range(7):
        ev.push({"window": k, "cycle": 0})
    assert ev.offered == 7 and ev.evicted == [(0, 0), (0, 1), (0, 2), (0, 3)]
    assert [ev.pop()["window"] for _ in range(3)] == [4, 5, 6] and ev.pop() is None


# ======================================================================== clock anchors
def test_clock_anchor_uncertainty_and_discontinuity():
    perf = iter(np.arange(0, 100, 0.0005)).__next__
    wall = {"t": 1_800_000_000_000_000_000}

    def wall_ns():
        wall["t"] += 500_000
        return wall["t"]
    a = [CA.take(perf, wall_ns) for _ in range(3)]
    assert all(x["half_width_s"] == pytest.approx(0.00025) for x in a)
    r = CA.utc_of((a[0]["perf_mid"] + a[1]["perf_mid"]) / 2, a)
    assert r["status"] == "ANCHORED" and r["uncertainty_s"] < 0.001
    wall["t"] += 3_000_000_000                                    # a 3 s clock step between anchors 2 and 3
    a.append(CA.take(perf, wall_ns))
    s = CA.assess(a)
    assert len(s["discontinuities"]) == 1 and s["discontinuities"][0]["offset_jump_s"] == pytest.approx(3.0, abs=0.01)
    assert CA.utc_of((a[2]["perf_mid"] + a[3]["perf_mid"]) / 2, a)["status"] == "CLOCK_DISCONTINUITY"
    assert CA.utc_of(a[-1]["perf_mid"] + 10, a)["status"] == "EXTRAPOLATED"
    assert CA.utc_of(1.0, [])["status"] == "NO_ANCHORS"


# ======================================================================== simulated v3 runs
def _tree(d):
    return {os.path.relpath(os.path.join(a, f), d): hashlib.sha256(open(os.path.join(a, f), "rb").read()).hexdigest()
            for a, _, fs in os.walk(d) for f in fs}


def _v3(tmp_path, faults=None, dwell=0.025, start="88.0", stop="90.6", max_attempts=2, drop=None, max_seconds=30.0,
        monitor=True, ref_post=None, **mon):
    plan, seq, wins = H.plan_sweep(start, stop, "100", "bounce", 2)
    lib = sim.SimLib(faults=faults or {})
    devs = [sim.SimDev(lib, 0), sim.SimDev(lib, 1)]
    m = {"out_dir": str(tmp_path / "live"), "spool_dir": str(tmp_path / "spool"), **mon} if monitor else None
    if m:
        m = H3.prepare_monitor(m, RATE)                           # as main(): the worker starts before the streams
    sts = [sim.SimStream(d, seed=i, drop=(drop or {}).get(i), max_seconds=max_seconds) for i, d in enumerate(devs)]
    for s in sts:
        s.start()
    art = H3.run_core_v3(lib, devs, sts, ["S0", "S1"], wins, seq, dwell, sim.SimLog(lib), rate=RATE, monitor=m,
                         max_attempts=max_attempts, start_delay_s=0.3, anchor_period_s=0.5)
    run, att = str(tmp_path / "run"), str(tmp_path / "attr")
    H3.write_run_v3(run, art, RATE, dwell, ["S0", "S1"], {"S0": 0, "S1": 0}, {"setup_id": "SIM-TEST"})
    AV.analyse(run, att, {"reference_post": ref_post} if ref_post else None)
    return art, run, att, wins


def _delivery(tmp_path, art, wins):
    dl = [json.loads(x) for x in open(str(tmp_path / "live" / "slot_delivery.jsonl"))]
    planned = sum(len(w.positions) for w in wins)
    assert len(dl) == planned and len({(d["cycle"], d["seq"]) for d in dl}) == planned
    assert {d["status"] for d in dl} <= FINAL                     # exactly one final state each, none UNACCOUNTED
    m = art["v3"]["monitor"]
    assert m["accounting_complete"] and sum(m["delivery_counts"].values()) == planned
    return dl, m


def _primary_ok(art, run, tmp_path):
    # the primary recording is complete and in v2 form whatever the monitor did
    meta = json.load(open(os.path.join(run, "run_v2.json")))
    assert meta["schema"] == H.SCHEMA and meta["engine_version"] == H3.VERSION and meta["setup"]["setup_id"] == "SIM-TEST"
    assert {"iq_S0.u8", "iq_S1.u8", "slots_v2.jsonl", "windows.json", "timeline_S0.npz"} <= set(os.listdir(run))
    assert not any(n.startswith(("spool", "live")) for n in os.listdir(run))


@pytest.mark.parametrize("dwell", [0.050, 0.025])
def test_normal_monitoring_observes_every_slot_and_reconciles_exactly(tmp_path, dwell):
    art, run, att, wins = _v3(tmp_path, dwell=dwell)
    dl, m = _delivery(tmp_path, art, wins)
    assert all(d["status"] == "OBSERVED" for d in dl) and m["restarts"] == 0
    _primary_ok(art, run, tmp_path)
    live = [json.loads(x) for x in open(str(tmp_path / "live" / "live_observations.jsonl"))]
    assert all(r["verified"] is False and r["baseline_eligible"] is False and r["provisional"] for r in live)
    before = _tree(str(tmp_path / "live"))
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    assert _tree(str(tmp_path / "live")) == before                # live records are never rewritten
    assert s["spool_equals_primary"] == s["spool_windows_checked"] == len(wins)
    assert s["range_mismatches"] == 0 and s["live_minus_final_channel_db_max_abs"] in (0.0, None)
    assert s["outcomes"].get("CONSISTENT_VERIFIED", 0) > 0
    assert s["baseline_eligible"] == 0                            # simulated run: configuration key incomplete
    assert all(r["outcome"] != "CONSISTENT_VERIFIED" or r["final"]["quality"] == "MEASURED_VERIFIED" for r in recs)
    assert m["events"]["hook_ms_max"] < 1.0                       # the engine-side cost of monitoring


def test_monitoring_off_is_the_v2_path_with_anchors_and_setup(tmp_path):
    art, run, att, wins = _v3(tmp_path, monitor=False)
    assert art["v3"]["monitoring"] is False and "monitor" not in art["v3"]
    _primary_ok(art, run, tmp_path)
    assert not os.path.exists(str(tmp_path / "live")) and not os.path.exists(str(tmp_path / "spool"))
    assert len(art["v3"]["clock_anchors"]) >= 4 and art["v3"]["clock_assessment"]["discontinuities"] == []


def test_failed_retune_and_degraded_receiver_stay_provisional_and_reconcile_as_not_verified(tmp_path):
    art, run, att, wins = _v3(tmp_path, faults={(0, 1): "rc_fail", (1, 2): "deaf"}, max_attempts=1,
                              ref_post={"S0": {"healthy": True}, "S1": {"healthy": False}})
    dl, m = _delivery(tmp_path, art, wins)
    live = {r["seq"]: r for r in map(json.loads, open(str(tmp_path / "live" / "live_observations.jsonl")))}
    w2 = [r for r in live.values() if r["window"] == 2]
    assert w2 and all(r["quality_live"] == "LIVE_RETUNE_FAILED" and r["measurement"] is None for r in w2)
    assert any(r["quality_live"] == "LIVE_RECEIVER_FLOOR" for r in live.values())
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    for r in recs:
        if r["window"] == 2:
            assert r["final"]["quality"] == "RETUNE_FAILED" and not r["baseline_eligible"]
        assert r["outcome"] != "CONSISTENT_VERIFIED" or r["final"]["verified"]


def test_unconfirmed_frequency_is_measured_live_but_reconciles_as_uncertain(tmp_path):
    art, run, att, wins = _v3(tmp_path, start="91.2", stop="93.8")     # no simulated stations: RF inconclusive
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    unc = [r for r in recs if r["final"]["frequency_state"] == "UNCONFIRMED"]
    assert unc and all(r["outcome"] in ("LIVE_UNCERTAIN", "LIVE_WITHHELD", "LIVE_WITHHELD_FINAL_VALID")
                       and not r["final"]["verified"] and not r["baseline_eligible"] for r in unc)


def test_sample_discontinuity_is_flagged_live_and_agrees_with_attribution(tmp_path):
    art, run, att, wins = _v3(tmp_path, drop={0: [(1.2, 3000)]})
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    flagged = [r for r in recs if r["final"]["discontinuity"]]
    assert flagged and all(r["live"]["quality_live"] == "LIVE_SAMPLE_LOSS" for r in flagged)
    assert s["loss_flag_disagreements"] == 0


def test_queue_overflow_and_slow_consumer_are_logged_and_never_block_the_sweep(tmp_path):
    art, run, att, wins = _v3(tmp_path, queue_maxsize=1, delay_s=0.4)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("REFUSED_QUEUE_FULL", 0) > 0
    lat = [s["lateness_ms"] for s in art["result"]["slots"]]
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"] and max(lat) < 15
    _primary_ok(art, run, tmp_path)


def test_descriptor_eviction_when_the_spool_falls_behind(tmp_path):
    art, run, att, wins = _v3(tmp_path, deque_maxlen=1, corrupt_hook=lambda k, p: time.sleep(0.4))
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("EVICTED_BEFORE_SPOOL", 0) > 0 and m["events"]["evicted_windows"]
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"]


def test_worker_crash_is_restarted_and_the_lost_window_accounted(tmp_path):
    art, run, att, wins = _v3(tmp_path, crash_mode="before_write", crash_after=3, max_restarts=2)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["restarts"] == 1 and any(e["event"] == "worker_died" for e in m["worker_events"])
    assert len({d["window"] for d in dl if d["status"] == "INTERRUPTED_WORKER_CRASH"}) == 1
    led = [json.loads(x) for x in open(str(tmp_path / "live" / "worker_ledger.jsonl"))]
    assert [r["incarnation"] for r in led if r["event"] == "WORKER_START"] == [1, 2]
    assert any(r["event"] == "WORKER_STOP" for r in led)          # orderly shutdown of the restarted worker


def test_worker_remaining_unavailable_drops_are_accounted_and_the_sweep_completes(tmp_path):
    art, run, att, wins = _v3(tmp_path, crash_mode="before_write", crash_after=1, max_restarts=0)
    dl, m = _delivery(tmp_path, art, wins)
    c = m["delivery_counts"]
    assert c.get("DROPPED_WORKER_DOWN", 0) > 0 and c.get("INTERRUPTED_WORKER_CRASH", 0) > 0
    assert any(e["event"] == "restart_limit_reached" for e in m["worker_events"])
    assert len(art["result"]["slots"]) == art["result"]["planned_slots"]
    _primary_ok(art, run, tmp_path)


def test_interrupted_output_write_leaves_no_committed_partial_window(tmp_path):
    art, run, att, wins = _v3(tmp_path, crash_mode="mid_write", crash_after=2, max_restarts=1)
    dl, m = _delivery(tmp_path, art, wins)
    lost = {d["window"] for d in dl if d["status"] == "INTERRUPTED_WORKER_CRASH"}
    assert len(lost) == 1
    recs, _, corrupt, uncommitted, _ = LM.read_committed(str(tmp_path / "live"))
    assert not any(r["window"] in lost for r in recs.values())    # partial records never count as observed
    assert corrupt + uncommitted >= 1


def test_mismatched_and_missing_spool_files_void_the_live_measurement(tmp_path):
    def damage(k, p):
        if k == 2:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            with open(p, "r+b") as f:
                f.write(b"\x00" * 64)
        elif k == 3:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            os.remove(p)
    art, run, att, wins = _v3(tmp_path, corrupt_hook=damage)
    live = [json.loads(x) for x in open(str(tmp_path / "live" / "live_observations.jsonl"))]
    assert {r["quality_live"] for r in live if r["window"] == 2} == {"LIVE_SPOOL_MISMATCH"}
    assert {r["quality_live"] for r in live if r["window"] == 3} == {"LIVE_SPOOL_MISSING"}
    assert all(r["measurement"] is None for r in live if r["window"] in (2, 3))
    s, recs = RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))
    assert all(r["outcome"] == "LIVE_SPOOL_MISMATCH" for r in recs if r["window"] in (2, 3))
    assert s["spool_equals_primary"] == len(wins) - 2


def test_capture_ending_early_reports_spool_data_unavailable(tmp_path):
    art, run, att, wins = _v3(tmp_path, max_seconds=1.2)
    dl, m = _delivery(tmp_path, art, wins)
    assert m["delivery_counts"].get("SPOOL_DATA_UNAVAILABLE", 0) > 0
    assert m["observed"] < m["scheduled"]                         # availability reported apart from completeness


def test_reconciliation_refuses_existing_output(tmp_path):
    art, run, att, wins = _v3(tmp_path)
    os.makedirs(str(tmp_path / "rec"))
    with pytest.raises(Exception):
        RC.reconcile(run, att, str(tmp_path / "live"), str(tmp_path / "spool"), str(tmp_path / "rec"))


def test_v3_requires_an_explicit_setup_identity(tmp_path):
    with pytest.raises(ValueError):
        H3.write_run_v3(str(tmp_path / "r"), {"v3": {}}, RATE, 0.025, ["S0"], {}, {})


# ======================================================================== D1 / D2 replays (read-only)
@needs(D1)
@needs(D2)
@pytest.mark.parametrize("run", [D1, D2])
def test_recorded_run_replay_reconciles_exactly_with_spectral_obs(tmp_path, run):
    raw = os.path.join(RAW_ROOT, run)
    before = _tree(raw)
    s = RP.run_replay(raw, str(tmp_path / "rp"))
    assert s["accounting_complete"] and s["delivery_counts"] == {"OBSERVED": 402}
    r, recs = RC.reconcile(raw, os.path.join(PROCESSED_ROOT, run), str(tmp_path / "rp" / "live"),
                           str(tmp_path / "rp" / "spool"), str(tmp_path / "rec"), setup_id="DBX-DESK-02")
    assert r["spool_equals_primary"] == r["spool_windows_checked"] == 57
    assert r["range_mismatches"] == 0 and r["loss_flag_disagreements"] == 0
    assert r["live_minus_final_channel_db_max_abs"] == 0.0
    assert r["outcomes"]["CONSISTENT_VERIFIED"] == r["final_quality_counts"]["MEASURED_VERIFIED"] == r["baseline_eligible"]
    assert _tree(raw) == before
