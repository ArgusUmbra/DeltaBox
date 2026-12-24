"""Phase 008Q: streaming-simulation prototype (deltabox.sweep.obs_stream) on SIMULATED v2 runs - bounded queue,
nonblocking producer, explicit delivery accounting, worker crash/restart/shutdown.  Spawns worker processes; no
hardware."""
import json
import os

import numpy as np
import pytest

from deltabox.sweep import obs_stream as OS
from deltabox.sweep import spectral_obs as SO
from test_spectral_obs import _sim_run, _tone, RATE

STATUSES = {"OBSERVED", "DROPPED_QUEUE_FULL", "DROPPED_WORKER_DOWN", "INTERRUPTED_WORKER_CRASH", "UNDELIVERED_AT_SHUTDOWN"}


def _jl(p):
    return [json.loads(x) for x in open(p, encoding="utf-8")]


def _accounting(out, s):
    dl = _jl(os.path.join(out, "slot_delivery.jsonl"))
    assert len(dl) == s["slots_total"] and {d["status"] for d in dl} <= STATUSES      # nothing UNACCOUNTED
    assert sum(s["delivery_counts"].values()) == s["slots_total"] and s["duplicate_records"] == 0
    return dl


def test_fast_measure_equals_the_reference_definition():
    for amp, off, seed in ((30.0, 200_000, 1), (5.0, -100_000, 2), (0.0, 0, 3)):
        raw = _tone(amp, off, noise=2.0, seed=seed)
        a, b = SO.measure(raw, off, RATE, seed), OS.measure_fast(raw, off, RATE, seed)
        assert a["channel_dbfs"]["value"] == b["channel_dbfs"]["value"]
        assert a["floor_dbfs_hz"]["value"] == b["floor_dbfs_hz"]["value"]
        assert a["occupancy"] == b["occupancy"] and a["peak_over_floor_db"] == b["peak_over_floor_db"]
        for k in ("channel_dbfs", "floor_dbfs_hz"):            # same resamples, reordered arithmetic
            assert abs(a[k]["ci68_halfwidth_db"] - b[k]["ci68_halfwidth_db"]) < 1e-9
    assert OS.measure_fast(raw[:1000], 0, RATE, 1) is None


@pytest.fixture(scope="module")
def faulty_run(tmp_path_factory):
    """One simulated run with a failed retune (window 2) - shared by the streaming tests."""
    return _sim_run(tmp_path_factory.mktemp("sim"), faults={(0, 1): "rc_fail"}, max_attempts=1)


def test_stream_observes_every_slot_and_matches_offline_processing(faulty_run, tmp_path):
    run, att = faulty_run
    s = OS.Supervisor(run, att, str(tmp_path / "st"), measure="fast", speed=2.0).run()
    dl = _accounting(str(tmp_path / "st"), s)
    assert all(d["status"] == "OBSERVED" for d in dl) and s["restarts"] == 0
    _, ref = SO.process(run, att, str(tmp_path / "off"))
    recs = {r["seq"]: r for r in _jl(str(tmp_path / "st" / "observations.jsonl"))}
    assert set(recs) == {r["seq"] for r in ref}
    for o in ref:
        r = recs[o["seq"]]
        assert r["quality"] == o["quality"] and r["frequency"]["verified"] == o["frequency"]["verified"]
        assert r["frequency"]["requested_hz"] == o["requested_hz"]                 # requested kept apart from verified
        if o["measurement"]:
            assert r["measurement"]["channel_dbfs"]["value"] == o["measurement"]["channel_dbfs"]["value"]
        else:
            assert r["measurement"] is None
        assert r["baseline_eligible"] is False                 # simulated run: no complete configuration key
    w2 = [r for r in recs.values() if r["window"] == 2]
    assert w2 and all(r["quality"] == "RETUNE_FAILED" and r["measurement"] is None for r in w2)


def test_baseline_gate_admits_only_verified_measurements_of_a_complete_key(faulty_run):
    run, att = faulty_run
    B = OS.build_messages(run, att)
    iq = {r: np.memmap(os.path.join(run, f"iq_{r}.u8"), np.uint8, "r") for r in ("S0", "S1")}
    seen = set()
    for m in B["messages"]:
        m = dict(m, config_key_complete=True)                  # as if setup id and identities were recorded
        for sl in m["slots"]:
            r = OS.slot_record(m, sl, iq, B["rate"], OS.measure_fast, 0)
            seen.add(r["quality"])
            assert r["baseline_eligible"] == (r["quality"] == "MEASURED_VERIFIED")
    assert {"MEASURED_VERIFIED", "RETUNE_FAILED", "DC_CONTAMINATED"} <= seen


def test_measured_but_unconfirmed_slot_is_never_baseline_eligible():
    # a valid, measurable slot whose frequency is only driver-confirmed: measured, labelled, never eligible - even
    # with a complete configuration key
    raw = _tone(30.0, 100_000, n=60_000, noise=2.0)
    ev = {"seq": 3, "rx": "A", "frequency_state": "UNCONFIRMED", "slot_rf_status": "RF_UNCONFIRMED",
          "rf_sample_start": 0, "rf_sample_end": 51_200, "receiver_health": "SIGNAL", "discontinuity": False,
          "audio_valid": True, "offset_hz": 100_000, "readback_hz": 90_400_000, "attributed_hz": 90_500_000}
    msg = {"window": 0, "window_record": {}, "gain_tenth_db": 37, "config_key": "k", "config_key_complete": True}
    r = OS.slot_record(msg, {"seq": 3, "requested_hz": 90_500_000, "event": ev}, {"A": raw}, RATE, OS.measure_fast, 0)
    assert r["quality"] == "MEASURED_UNVERIFIED" and r["measurement"] is not None
    assert r["frequency"]["verified"] is False and r["baseline_eligible"] is False
    r2 = OS.slot_record(msg, {"seq": 3, "requested_hz": 90_500_000,
                              "event": dict(ev, frequency_state="CONFIRMED", slot_rf_status="RF_CONFIRMED")},
                        {"A": raw}, RATE, OS.measure_fast, 0)
    assert r2["quality"] == "MEASURED_VERIFIED" and r2["baseline_eligible"] is True        # the gate itself works


def test_slow_consumer_never_blocks_the_producer_and_every_drop_is_logged(faulty_run, tmp_path):
    run, att = faulty_run
    out = str(tmp_path / "slow")
    s = OS.Supervisor(run, att, out, measure="fast", maxsize=2, delay_s=0.4, speed=1.0).run()
    dl = _accounting(out, s)
    assert s["delivery_counts"].get("DROPPED_QUEUE_FULL", 0) > 0
    assert s["producer_lateness_ms"]["max"] < 50                # the producer kept its schedule
    plog = _jl(os.path.join(out, "producer_log.jsonl"))
    dropped = [p for p in plog if p["status"] == "DROPPED_QUEUE_FULL"]
    assert dropped and all(sl["frequency_state"] is not None or sl["rx"] is None for p in dropped for sl in p["slots"])
    assert s["delayed_records"] >= 0 and s["queue_depth_max"] <= 2


def test_worker_crash_is_recorded_restarted_and_reconciled(faulty_run, tmp_path):
    run, att = faulty_run
    out = str(tmp_path / "crash")
    s = OS.Supervisor(run, att, out, measure="fast", crash_after=3, max_restarts=1, speed=1.0).run()
    dl = _accounting(out, s)
    assert s["restarts"] == 1 and any(e["event"] == "worker_died" for e in s["worker_events"])
    interrupted = {d["window"] for d in dl if d["status"] == "INTERRUPTED_WORKER_CRASH"}
    assert len(interrupted) == 1                                # exactly the window in hand at the crash
    assert s["delivery_counts"]["OBSERVED"] > 0
    led = _jl(os.path.join(out, "worker_ledger.jsonl"))
    assert [r["incarnation"] for r in led if r["event"] == "WORKER_START"] == [1, 2]
    assert any(r["event"] == "WORKER_STOP" for r in led)        # clean shutdown of the restarted worker


def test_spent_restart_limit_logs_worker_down_drops(faulty_run, tmp_path):
    run, att = faulty_run
    out = str(tmp_path / "down")
    s = OS.Supervisor(run, att, out, measure="fast", crash_after=2, max_restarts=0, speed=1.0,
                      shutdown_timeout_s=3.0).run()
    _accounting(out, s)
    c = s["delivery_counts"]
    assert c.get("INTERRUPTED_WORKER_CRASH", 0) > 0
    assert c.get("DROPPED_WORKER_DOWN", 0) + c.get("UNDELIVERED_AT_SHUTDOWN", 0) > 0
    assert any(e["event"] == "restart_limit_reached" for e in s["worker_events"])


def test_existing_output_is_refused(faulty_run, tmp_path):
    run, att = faulty_run
    os.makedirs(str(tmp_path / "x"))
    with pytest.raises(SO.IncompatibleInput):
        OS.Supervisor(run, att, str(tmp_path / "x"))
