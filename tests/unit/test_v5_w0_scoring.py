"""Phase 009I: the W0 startup-conditioning cycle and scored-cycle timing rules (evaluate_stage_a_v2/3, hw_run_v2/3).
NO RECEIVER IS OPENED.  Pure-logic tests use synthetic slot tables; mock-session tests inject deterministic late
wakes (acquisition_v2 dry-run fault slot_delay_ms) and assert only what host jitter cannot undo: an injected
exceedance must be detected, and W0 is never counted as a scored failure."""
import hashlib
import json
import os

import pytest

from deltabox.sweep.v5 import acquisition_v2 as A2
from deltabox.sweep.v5 import evaluate_stage_a_v2 as EV
from deltabox.sweep.v5 import gain_policy as GP
from deltabox.sweep.v5 import hw_run_v2 as HW2
from deltabox.sweep.v5 import provenance as PV
from deltabox.sweep.v5 import supervisor_v2 as S2

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FROZEN = os.path.join(ROOT, "results", "processed", "phase7_task009a_v5_safety_audit_stage_a", "part8_protocol",
                      "HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02.json")
GAINS = {"USB-HUBA-P1": 37, "USB-HUBA-OUTER-P2": 87}


# ---------------------------------------------------------------------------------------------- pure scoring logic
def _table(tmp, lat_by_cycle, n_cycles):
    slots, wins, obs = [], {}, []
    t = 100.0
    for c in range(n_cycles):
        for j in range(402):
            x = lat_by_cycle.get(c, {}).get(j, 0.4)
            slots.append({"cycle": c, "lateness_ms": x, "t_start": t, "t_end": t + 0.025, "t_sched": t,
                          "window": c * 57 + j // 7, "window_first": j % 7 == 0})
            obs.append({"cycle": c, "frequency_verified": True, "baseline_eligible": True, "loss_full_ms": []})
            t += 0.025
        for w in range(57):
            wins[c * 57 + w] = {"cycle": c, "driver_status": 0, "attempts": 1, "ready_at": t}
    p = os.path.join(str(tmp), f"obs_{len(os.listdir(str(tmp)))}.jsonl")
    with open(p, "w") as f:
        f.writelines(json.dumps(o) + "\n" for o in obs)
    return slots, wins, p


def _late(n, ms=3.0):
    return {j: ms for j in range(0, 400, 400 // n)[:n]}


@pytest.mark.parametrize("late,cond,exceed,cls", [
    ({0: _late(8)}, [0], [], "NONE"),                                        # startup only: W0 not scored
    ({0: _late(8)}, [], [0], "ISOLATED"),                                    # the same without W0: scored
    ({0: _late(8), 1: _late(8)}, [0], [1], "ISOLATED"),                      # continuing into the first scored cycle
    ({4: _late(8)}, [0], [4], "ISOLATED"),                                   # later isolated
    ({3: _late(8), 5: _late(8)}, [0], [3, 5], "INTERMITTENT"),
    ({4: _late(6), 5: _late(8), 6: _late(12)}, [0], [4, 5, 6], "PROGRESSIVE_OR_PERSISTENT"),
])
def test_scored_cycles_and_patterns(tmp_path, late, cond, exceed, cls):
    s, w, o = _table(tmp_path, late, 7)
    r = EV.per_cycle(s, w, [], o, 7, 1.5, cond)
    assert r["pattern"]["exceeding_cycles"] == exceed and r["pattern"]["class"] == cls
    assert r["scored_cycles"] == [c for c in range(7) if c not in cond]
    assert [c["role"] for c in r["cycles"]][0] == ("W0_CONDITIONING" if cond else "SCORED")
    if 0 in late:
        assert r["cycles"][0]["exceeds_p99_limit"] is True                   # W0's own p99 is still computed


def test_one_bad_scored_cycle_cannot_hide_in_the_aggregate(tmp_path):
    s, w, o = _table(tmp_path, {5: _late(6)}, 7)
    import numpy as np
    agg = float(np.percentile([x["lateness_ms"] for x in s if x["cycle"] != 0], 99))
    assert agg <= 1.5                                                        # 6 of 2412 scored slots: aggregate passes
    r = EV.per_cycle(s, w, [], o, 7, 1.5, [0])
    assert r["pattern"]["exceeding_cycles"] == [5]                           # ... the cycle does not


# ---------------------------------------------------------------------------------------------- protocol validation
def _protocol(tmp, runs, **over):
    F = json.load(open(FROZEN, encoding="utf-8"))
    P = {"schema": "deltabox.sweep.protocol/v5", "protocol_id": "TEST_W0", "status": "TEST", "runner": HW2.RUNNER,
         "dependencies": dict(HW2.DEPENDENCIES),
         "hardware": {"receivers": F["hardware"]["receivers"], "driver": F["hardware"]["driver"],
                      "gain_policy": {"policy": dict(GP.DEFAULT), "predeclared_tenth_db": dict(GAINS)}},
         "settings": dict(F["settings"], segment_s=2.0, reserve_bytes=64 * 2**20), "runs": runs,
         "criteria": {k: v for k, v in F["criteria"].items() if k != "gain_max_abs_diff_tenth_db"}, "source_pins": {}}
    P.update(over)
    p = os.path.join(str(tmp), f"proto_{len(os.listdir(str(tmp)))}.json")
    with open(p, "w") as f:
        json.dump(P, f)
    return p, hashlib.sha256(open(p, "rb").read()).hexdigest()


@pytest.mark.parametrize("run,match", [
    ({"id": "A1", "cycles": 7, "conditioning_cycles": [1]}, "conditioning_cycles"),
    ({"id": "A1", "cycles": 7, "conditioning_cycles": [0, 1]}, "conditioning_cycles"),
    ({"id": "A1", "cycles": 1, "conditioning_cycles": [0]}, "conditioning_cycles"),
    ({"id": "A1", "cycles": 7, "dry_run_faults": {"drops": {}}}, "dry-run faults"),
])
def test_conditioning_and_fault_declarations_are_validated(tmp_path, run, match):
    p, h = _protocol(tmp_path, [run])
    with pytest.raises(HW2.PinError, match=match):
        HW2.load_protocol(p, h, ROOT)


@pytest.mark.parametrize("run", [
    {"id": "A1", "cycles": 7, "conditioning_cycles": [0], "faults": {"slot_delay_ms": {"5": 3.0}}},
    {"id": "A1", "cycles": 7, "conditioning_cycles": [0], "dry_run_faults": {"mock_stall_at": [4.0, 0.06]}},
])
def test_test_faults_are_refused_for_hardware_before_any_step(tmp_path, run):
    p, h = _protocol(tmp_path, [run])
    with pytest.raises(HW2.PinError, match="refused for hardware"):
        HW2.run(p, h, "A1", str(tmp_path / "vol"), record=None, dry_run_mock=False)
    assert not os.path.exists(str(tmp_path / "vol"))


def test_hardware_fault_filter_in_supervisor_and_backend(tmp_path):
    with pytest.raises(ValueError, match="refused for hardware"):
        S2.run_session(str(tmp_path), 1, source="rtlsdr", content=None, expected_gains=GAINS, gain_policy=GP.DEFAULT,
                       faults={"slot_delay_ms": {"1": 2.0}})
    with pytest.raises(ValueError, match="refused for hardware"):
        A2.make_backend("rtlsdr", {"expected_gains": GAINS, "gain_policy": GP.DEFAULT,
                                   "faults": {"acq_kill_at_window": 3}}, None, 1_024_000, {})
    assert A2.HARDWARE_FAULTS == {"monitor_crash_at_window"} and not os.listdir(str(tmp_path))
    assert PV.V2_ENTRIES == {"supervisor": S2.VERSION_V2, "acquisition_entry": A2.ENTRY}


# ---------------------------------------------------------------------------------------------- mock sessions
def _run(tmp, faults):
    p, h = _protocol(tmp, [{"id": "A1", "cycles": 3, "conditioning_cycles": [0], "faults": faults}])
    n = HW2.run(p, h, "A1", str(tmp / "vol"), dry_run_mock=True)
    return EV.run_eval(json.load(open(p)), n["session_dir"])


def test_mock_w0_transient_is_flagged_not_scored(tmp_path):
    r = _run(tmp_path, {"slot_delay_ms": {str(j): 3.0 for j in range(5, 400, 40)}})
    v = r["values"]
    assert v["W0"]["p99_above_limit_FLAG"] is True and v["W0"]["slots_gt_1_5ms"] >= 10
    assert 0 not in v["cycle_pattern"]["exceeding_cycles"] and v["per_cycle"][0]["role"] == "W0_CONDITIONING"
    assert r["checks"]["W_conditioning_lateness_max"] is True and r["W0_severe_failure"] is False


def test_mock_scored_failure_is_detected_even_with_w0(tmp_path):
    r = _run(tmp_path, {"slot_delay_ms": {str(402 * 2 + j): 3.0 for j in range(5, 400, 50)}})
    assert 2 in r["values"]["cycle_pattern"]["exceeding_cycles"] and r["checks"]["T_cycle_lateness_p99"] is False
    assert r["verdict"] == "DRY_RUN_NO-GO"


def test_mock_severe_w0_failure_stops(tmp_path):
    r = _run(tmp_path, {"slot_delay_ms": {"60": 12.0}})
    assert r["checks"]["W_conditioning_lateness_max"] is False and r["checks"]["T_lateness_max"] is False
    assert r["W0_severe_failure"] is True and r["verdict"] == "DRY_RUN_NO-GO"
