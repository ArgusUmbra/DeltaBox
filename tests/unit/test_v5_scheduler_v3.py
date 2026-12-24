"""Phase 009K: scheduler_v3 (yielding final wait) and the generated v3 entries (acquisition_v3, supervisor_v3,
hw_run_v3).  NO RECEIVER IS OPENED: mock dry runs only."""
import ast
import difflib
import hashlib
import importlib.util
import inspect
import json
import os
import random
import textwrap
import time

import pytest

from deltabox.sweep.v5 import acquisition_v2 as A2
from deltabox.sweep.v5 import acquisition_v3 as A3
from deltabox.sweep.v5 import evaluate_stage_a_v2 as EV
from deltabox.sweep.v5 import gain_policy as GP
from deltabox.sweep.v5 import hw_run_v2 as HW2
from deltabox.sweep.v5 import hw_run_v3 as HW3
from deltabox.sweep.v5 import provenance as PV
from deltabox.sweep.v5 import scheduler_v3 as SCH
from deltabox.sweep.v5 import supervisor_v2 as S2
from deltabox.sweep.v5 import supervisor_v3 as S3

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN3 = os.path.join(ROOT, "results", "processed", "phase7_task009k_scheduler", "part3_impl", "make_v3_entries.py")
FROZEN = os.path.join(ROOT, "results", "processed", "phase7_task009a_v5_safety_audit_stage_a", "part8_protocol",
                      "HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02.json")
GAINS = {"USB-HUBA-P1": 37, "USB-HUBA-OUTER-P2": 87}


def _gen3():
    spec = importlib.util.spec_from_file_location("gen009k", GEN3)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------------------------------------------------------------------------------------------- the wait itself
def test_wait_until_never_returns_early_and_is_bounded():
    rng = random.Random(9)
    for _ in range(200):
        t = time.perf_counter() + rng.uniform(-0.002, 0.006)
        SCH.wait_until(t)
        now = time.perf_counter()
        assert now >= t and now - t < 0.050                                       # never early; bounded


def test_wait_until_coarse_sleep_then_only_yields():
    calls, now = [], [100.0]

    def clock():
        return now[0]

    def sleep(s):
        calls.append(s)
        now[0] += s if s > 0 else 0.0001                                           # a yield costs a little time
    SCH.wait_until(100.010, clock, sleep)
    assert calls[0] == pytest.approx(0.010 - SCH.FINAL_S) and all(c == 0 for c in calls[1:])
    assert now[0] >= 100.010
    calls.clear()
    now[0] = 100.0
    SCH.wait_until(100.001, clock, sleep)                                           # less than FINAL_S: no coarse sleep
    assert calls and all(c == 0 for c in calls)
    calls.clear()
    SCH.wait_until(99.0, clock, sleep)                                              # already past: returns at once
    assert calls == []


# ---------------------------------------------------------------------------------------------- generated entries
def test_v3_entries_equal_their_rederivation():
    for name, text in _gen3().render().items():
        assert open(os.path.join(ROOT, "src", "deltabox", "sweep", "v5", name), encoding="utf-8").read() == text, name


@pytest.mark.parametrize("a,b", [(A2, A3), (S2, S3), (HW2, HW3)])
def test_v3_differs_from_v2_only_in_marked_lines(a, b):
    x = inspect.getsource(a).splitlines()
    y = inspect.getsource(b).splitlines()
    added = [d[2:] for d in difflib.ndiff(x, y) if d.startswith("+ ")]
    assert added
    doc_end = next(i for i, ln in enumerate(y) if ln.rstrip().endswith('"""') and i > 0)
    for d in difflib.ndiff(x, y):
        if d.startswith("+ "):
            ln = d[2:]
            assert ln.rstrip().endswith("# v3") or y.index(ln) <= doc_end, ln       # docstring or marked


def test_scheduler_binding_is_explicit_and_nothing_is_rebound():
    assert A3._sleep_until is SCH.wait_until and A2._sleep_until.__module__ == "deltabox.sweep.v5.acquisition"
    for mod in (A3, S3, HW3, SCH):
        tree = ast.parse(inspect.getsource(mod))
        imported = {n.asname or n.name for x in ast.walk(tree) if isinstance(x, (ast.Import, ast.ImportFrom)) for n in x.names}
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
                        assert t.value.id not in imported, f"{mod.__name__}: {t.value.id}.{t.attr}"
    assert S3.A2 is A3 and HW3.SUP2 is S3 and HW3.DEPENDENCIES["scheduler"] == SCH.VERSION


def test_provenance_accepts_exact_pairs_only():
    assert PV.V3_ENTRIES == {"supervisor": S3.VERSION_V2, "acquisition_entry": A3.ENTRY}
    assert PV.V2_ENTRIES == {"supervisor": S2.VERSION_V2, "acquisition_entry": A2.ENTRY}
    PV._entries(dict(PV.V3_ENTRIES), dict(PV.V3_ENTRIES))
    with pytest.raises(PV.ProvenanceError, match="unknown"):
        PV._entries({"supervisor": S3.VERSION_V2, "acquisition_entry": A2.ENTRY}, {})
    with pytest.raises(PV.ProvenanceError, match="differ"):
        PV._entries(dict(PV.V3_ENTRIES), dict(PV.V2_ENTRIES))


# ---------------------------------------------------------------------------------------------- protocol / runs
def _protocol(tmp, runs, la=10.0, runner=HW3):
    F = json.load(open(FROZEN, encoding="utf-8"))
    st = dict(F["settings"], segment_s=2.0, reserve_bytes=64 * 2**20)
    if la is not None:
        st["lateness_abort_ms"] = la
    P = {"schema": "deltabox.sweep.protocol/v5", "protocol_id": "TEST_V3", "status": "TEST", "runner": runner.RUNNER,
         "dependencies": dict(runner.DEPENDENCIES),
         "hardware": {"receivers": F["hardware"]["receivers"], "driver": F["hardware"]["driver"],
                      "gain_policy": {"policy": dict(GP.DEFAULT), "predeclared_tenth_db": dict(GAINS)}},
         "settings": st, "runs": runs,
         "criteria": {k: v for k, v in F["criteria"].items() if k != "gain_max_abs_diff_tenth_db"}, "source_pins": {}}
    p = os.path.join(str(tmp), f"proto_{len(os.listdir(str(tmp)))}.json")
    with open(p, "w") as f:
        json.dump(P, f)
    return p, hashlib.sha256(open(p, "rb").read()).hexdigest()


@pytest.mark.parametrize("la", [None, 0, -1, 10.5, True, "10"])
def test_v3_protocol_must_declare_a_valid_lateness_abort(tmp_path, la):
    p, h = _protocol(tmp_path, [{"id": "A1", "cycles": 2, "conditioning_cycles": [0]}], la=la)
    with pytest.raises(HW3.PinError, match="lateness_abort_ms"):
        HW3.load_protocol(p, h, ROOT)


def test_runners_refuse_each_others_protocols(tmp_path):
    p, h = _protocol(tmp_path, [{"id": "A1", "cycles": 2}], runner=HW2)
    with pytest.raises(HW3.PinError):
        HW3.load_protocol(p, h, ROOT)
    p, h = _protocol(tmp_path, [{"id": "A1", "cycles": 2}], runner=HW3)
    with pytest.raises(HW2.PinError):
        HW2.load_protocol(p, h, ROOT)


def test_v3_mock_session_records_scheduler_and_reconciles(tmp_path):
    p, h = _protocol(tmp_path, [{"id": "A1", "cycles": 2, "conditioning_cycles": [0]}])
    n = HW3.run(p, h, "A1", str(tmp_path / "vol"), dry_run_mock=True)
    cfg = json.load(open(os.path.join(n["session_dir"], "config.json")))
    assert cfg["scheduler"] == SCH.VERSION and cfg["acquisition_entry"] == A3.ENTRY and cfg["lateness_abort_ms"] == 10.0
    assert n["state"] == "PRIMARY_SEALED" and n["fail"] is None and n["reconcile_verdict"] == "INTEGRITY_OK"
    r = EV.run_eval(json.load(open(p)), n["session_dir"])
    assert r["checks"]["I_provenance"] is True and r["checks"]["G_gain_policy"] is True


def test_lateness_fail_safe_stops_at_the_window_boundary(tmp_path):
    p, h = _protocol(tmp_path, [{"id": "A1", "cycles": 3, "conditioning_cycles": [0],
                                 "faults": {"slot_delay_ms": {"500": 12.0}}}])
    n = HW3.run(p, h, "A1", str(tmp_path / "vol"), dry_run_mock=True)
    s = json.load(open(os.path.join(n["session_dir"], "summary.json")))
    assert n["fail"] == "FAIL_ENGINE_ABORT" and s["status"]["abort_code"] == 3
    w = int(s["status"]["end_windows"])
    assert w * 7 >= 500 // 7 * 7 and s["slots"] < 3 * 402                          # stopped early, at a window end
    assert int(s["status"]["end_slots"]) % 1 == 0 and n["verified"]                   # recording sealed and read back
    r = EV.run_eval(json.load(open(p)), n["session_dir"])
    assert r["verdict"] == "DRY_RUN_NO-GO" and "T_lateness_max" in r["failed_checks"]


def test_v3_hardware_preconditions_still_fail_closed(tmp_path):
    with pytest.raises(ValueError):
        S3.run_session(str(tmp_path), 1, source="rtlsdr", content="noise:1", expected_gains=GAINS, gain_policy=GP.DEFAULT)
    with pytest.raises(ValueError, match="refused for hardware"):
        S3.run_session(str(tmp_path), 1, source="rtlsdr", content=None, expected_gains=GAINS, gain_policy=GP.DEFAULT,
                       faults={"slot_delay_ms": {"1": 2.0}})
    assert not os.listdir(str(tmp_path))
