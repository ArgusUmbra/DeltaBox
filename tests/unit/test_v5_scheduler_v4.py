"""Phase 009T: scheduler_v4 (candidate B thread priority, candidate A fallback) and the generated acquisition_v4 /
supervisor_v4 entries.  NO RECEIVER IS OPENED: mock sessions only."""
import ast
import importlib.util
import json
import os
import threading

import psutil
import pytest

from deltabox.sweep.v5 import acquisition_v4 as A4
from deltabox.sweep.v5 import gain_policy as GP
from deltabox.sweep.v5 import reconcile_stream_v2 as RS2
from deltabox.sweep.v5 import scheduler_v3 as SCH3
from deltabox.sweep.v5 import scheduler_v4 as SCH4
from deltabox.sweep.v5 import supervisor_v4 as S4

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN4 = os.path.join(ROOT, "results", "processed", "phase7_task009t_windows_fallback_android", "part1_windows_b",
                    "make_v4_entries.py")
V5 = os.path.join(ROOT, "src", "deltabox", "sweep", "v5")
GAINS = {"USB-HUBA-P1": 37, "USB-HUBA-OUTER-P2": 87}


def _gen4():
    spec = importlib.util.spec_from_file_location("gen009t", GEN4)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _in_thread(fn):
    out = {}

    def run():
        try:
            out["r"] = fn()
        except BaseException as e:                       # noqa: BLE001 - re-raised in the test thread
            out["e"] = e
    th = threading.Thread(target=run)
    th.start()
    th.join(10)
    if "e" in out:
        raise out["e"]
    return out["r"]


def test_v4_entries_equal_their_rederivation():
    for name, txt in _gen4().texts().items():
        assert open(os.path.join(V5, name), encoding="utf-8").read() == txt, name


@pytest.mark.parametrize("a,b", [("acquisition_v3.py", "acquisition_v4.py"), ("supervisor_v3.py", "supervisor_v4.py")])
def test_v4_differs_from_v3_only_in_marked_lines(a, b):
    ta, tb = (ast.parse(open(os.path.join(V5, n), encoding="utf-8").read()) for n in (a, b))
    la, lb = (open(os.path.join(V5, n), encoding="utf-8").read().splitlines() for n in (a, b))
    body = lambda lines, t: lines[t.body[0].end_lineno:]           # skip the module docstring
    import difflib
    for line in difflib.ndiff(body(la, ta), body(lb, tb)):
        if line[:2] in ("- ", "+ ") and line[2:].strip():
            assert line.rstrip().endswith("# v3") if line[0] == "-" else "# v4" in line, line


def test_wait_is_the_unchanged_scheduler_v3_wait():
    assert SCH4.wait_until is SCH3.wait_until and SCH4.WAIT == SCH3.VERSION and A4._sleep_until is SCH3.wait_until
    assert A4.SCHEDULER == SCH4.VERSION == "scheduler_v4/1" and SCH4.DEFAULT == "above_normal"


def test_candidate_b_applies_reads_back_and_restores_on_the_calling_thread_only():
    me = psutil.Process()
    cls0 = me.nice()
    main_before = SCH4._K32().get()

    def work():
        a = SCH4.apply("above_normal")
        mid = SCH4._K32().get()
        r = SCH4.restore()
        return a, mid, r, SCH4._K32().get(), SCH4.restore()
    a, mid, r, after, again = _in_thread(work)
    assert (a["before"], a["applied"], mid, r["restored"], after) == (0, 1, 1, 0, 0) and again is None
    assert SCH4._K32().get() == main_before and me.nice() == cls0            # other threads and the class untouched


def test_candidate_a_fallback_changes_nothing():
    a, r = _in_thread(lambda: (SCH4.apply("normal"), SCH4.restore()))
    assert (a["before"], a["applied"], r["restored"]) == (0, 0, 0)


def test_invalid_mode_double_apply_and_api_failure_fail_closed(monkeypatch):
    with pytest.raises(ValueError):
        _in_thread(lambda: SCH4.apply("realtime"))

    def twice():
        SCH4.apply("normal")
        try:
            SCH4.apply("normal")
        finally:
            SCH4.restore()
    with pytest.raises(RuntimeError, match="already applied"):
        _in_thread(twice)

    def failing_set(self, prio):
        raise OSError(5, "SetThreadPriority failed (injected)")
    monkeypatch.setattr(SCH4._K32, "set", failing_set)
    with pytest.raises(OSError, match="injected"):
        _in_thread(lambda: SCH4.apply("above_normal"))
    assert _in_thread(SCH4.restore) is None                                  # no half-applied state left


def test_no_process_class_or_realtime_levels():
    src = open(os.path.join(V5, "scheduler_v4.py"), encoding="utf-8").read()
    assert "SetPriorityClass" not in src and "REALTIME_PRIORITY_CLASS" not in src and set(SCH4.MODES.values()) == {0, 1}


def test_acquisition_v4_restores_in_finally_and_around_the_slot_loop():
    tree = ast.parse(open(os.path.join(V5, "acquisition_v4.py"), encoding="utf-8").read())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    outer = next(n for n in main.body if isinstance(n, ast.Try))
    calls = lambda nodes: [ast.unparse(c) for n in nodes for c in ast.walk(n) if isinstance(c, ast.Call)]
    assert any(c == "SCH.restore()" for c in calls(outer.finalbody))
    body = calls(outer.body)
    assert any("SCH.apply(" in c for c in body) and any(c == "SCH.restore()" for c in body)


def _session(tmp_path, cycles, **kw):
    s = S4.run_session(str(tmp_path / "vol"), cycles, label="T009T", content="noise:1", seg_s=2.0, allow_system_drive=True,
                       reserve_override=64 * 2**20, preflight_test_bytes=0, source="mock-rtlsdr", expected_gains=dict(GAINS),
                       gain_policy=dict(GP.DEFAULT), lateness_abort_ms=10.0, quiet=True,
                       fallback_dir=str(tmp_path / "index"), **kw)
    sdir = s["session_dir"]
    v = S4.finalize_and_verify(sdir)
    r = RS2.reconcile(sdir, os.path.join(sdir, "reconcile_v2"), None)
    rd = lambda n: json.load(open(os.path.join(sdir, n), encoding="utf-8"))
    return s, v, r, rd


def _cpu_record(verdict=None):
    import sys
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import cpu_headroom as CH
    r = CH.measure(2.0, 1.5)                                                  # a real, short, read-only measurement
    return dict(r, verdict=verdict) if verdict else r


@pytest.mark.parametrize("mode,applied,verdict", [(None, 1, None), ("normal", 0, "BLOCKED")])
def test_v4_mock_session_records_priority_and_reconciles(tmp_path, mode, applied, verdict):
    rec = _cpu_record(verdict)
    s, v, r, rd = _session(tmp_path, 2, scheduler_priority=mode, cpu_readiness=rec)
    cfg = rd("config.json")
    assert cfg["scheduler"] == "scheduler_v4/1" and cfg["acquisition_entry"] == A4.ENTRY
    assert cfg["scheduler_priority"] == (mode or "above_normal") and cfg["supervisor"] == "supervisor_v4/1"
    adv = cfg["cpu_readiness_advisory"]                                       # recorded with its measurements ...
    assert adv["advisory_only"] and adv["verdict"] == rec["verdict"] and adv["headroom_cores"] == rec["headroom_cores"]
    assert "probe" in adv and "significant_processes" in adv                  # ... and a BLOCKED one is not enforced
    a, e = rd("scheduler_priority_start.json"), rd("scheduler_priority_end.json")
    assert (a["before"], a["applied"], e["restored"]) == (0, applied, 0) and a["mode"] == (mode or "above_normal")
    assert s["state"] == "PRIMARY_SEALED" and s["fail"] is None and v["verified"] and r["verdict"] == "INTEGRITY_OK"


def test_v4_lateness_fail_safe_still_stops_and_priority_is_restored(tmp_path):
    s, v, r, rd = _session(tmp_path, 3, faults={"slot_delay_ms": {"500": 12.0}})
    summ = rd("summary.json")
    assert s["fail"] == "FAIL_ENGINE_ABORT" and summ["status"]["abort_code"] == 3 and summ["slots"] < 3 * 402
    assert v["verified"]                                                      # the recording is sealed and read back
    a, e = rd("scheduler_priority_start.json"), rd("scheduler_priority_end.json")
    assert (a["applied"], e["restored"]) == (1, 0)


@pytest.mark.parametrize("bad", [{"verdict": "OK"}, "READY", {"headroom_cores": 3}])
def test_invalid_cpu_readiness_record_is_refused(bad):
    with pytest.raises(ValueError, match="cpu_readiness"):
        S4._advisory(bad)


def test_v4_hardware_preconditions_still_fail_closed(tmp_path):
    with pytest.raises(ValueError):
        S4.run_session(str(tmp_path), 1, source="rtlsdr", content="noise:1", expected_gains=GAINS, gain_policy=GP.DEFAULT)
    assert not os.listdir(str(tmp_path))
