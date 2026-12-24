"""Phase 009H: explicit versioned supervisor / acquisition entries (no function swapping or name rebinding).
NO RECEIVER IS OPENED: mock and simulated sources only; the hardware backend class is never constructed here except
where noted (its constructor opens nothing)."""
import ast
import difflib
import hashlib
import importlib.util
import inspect
import json
import os
import textwrap

import pytest

from deltabox.sweep.v5 import acquisition as A1
from deltabox.sweep.v5 import acquisition_v2 as A2
from deltabox.sweep.v5 import gain_policy as GP
from deltabox.sweep.v5 import journal as JN
from deltabox.sweep.v5 import rtl_source as RS1
from deltabox.sweep.v5 import rtl_source_v2 as RS2
from deltabox.sweep.v5 import supervisor as S1
from deltabox.sweep.v5 import supervisor_v2 as S2

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN = os.path.join(ROOT, "results", "processed", "phase7_task009h_corrected_hw_path", "part2_supervisor",
                   "make_explicit_v2_entries.py")
GAINS = {"USB-HUBA-P1": 37, "USB-HUBA-OUTER-P2": 87}
E2E = dict(content="noise:17", allow_system_drive=True, reserve_override=64 * 2**20, preflight_test_bytes=0, seg_s=2.0,
           quiet=True)
MOCK = dict(E2E, source="mock-rtlsdr", expected_gains=GAINS, gain_policy=dict(GP.DEFAULT))


def _gen():
    spec = importlib.util.spec_from_file_location("gen009h", GEN)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------------------------------------------------------------------------------------------- copies are exact
def test_v2_entries_equal_their_rederivation_from_the_pinned_sources():
    g = _gen()
    for name, text in g.render().items():
        assert open(os.path.join(ROOT, "src", "deltabox", "sweep", "v5", name), encoding="utf-8").read() == text, name


@pytest.mark.parametrize("v1,v2,repl", [(S1.run_session, S2.run_session, "SUP_REPL"), (A1.main, A2.main, "ACQ_REPL")])
def test_v2_copies_differ_from_v1_only_in_marked_lines(v1, v2, repl):
    a = textwrap.dedent(inspect.getsource(v1)).splitlines()
    b = textwrap.dedent(inspect.getsource(v2)).splitlines()
    removed = [x[2:] for x in difflib.ndiff(a, b) if x.startswith("- ")]
    added = [x[2:] for x in difflib.ndiff(a, b) if x.startswith("+ ")]
    anchors = [ln for old, _ in getattr(_gen(), repl) for ln in old.splitlines()]
    assert removed and all(r in anchors for r in removed)                      # only the declared v1 lines changed
    assert added
    inside = False
    for x in difflib.ndiff(a, b):                                                # positional walk over the v2 side
        if x.startswith(("- ", "? ")):
            continue
        ln = x[2:]
        if "# ---- v2 begin" in ln:
            inside = True
        if x.startswith("+ "):
            assert inside or ln.rstrip().endswith("# v2"), ln                    # every new line is marked
        if "# ---- v2 end" in ln:
            inside = False


def test_no_module_attribute_is_rebound_by_v2_code():
    for mod in (S2, A2, RS2, GP):
        tree = ast.parse(inspect.getsource(mod))
        imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                    for a in n.names}
        for n in ast.walk(tree):
            if isinstance(n, (ast.Assign, ast.AugAssign)):
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
                        assert t.value.id not in imported, f"{mod.__name__}: assigns {t.value.id}.{t.attr}"
    assert S1.acquisition is A1 and RS1.RtlBackend.__module__ == RS1.__name__ and RS1.MockBackend.__module__ == RS1.__name__


def test_pinned_files_are_unchanged():
    P = json.load(open(os.path.join(ROOT, "results", "processed", "phase7_task009a_v5_safety_audit_stage_a",
                                    "part8_protocol", "HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02.json"), encoding="utf-8"))
    from deltabox.sweep.v5 import hw_run as HW1
    assert HW1._pins_ok(P, ROOT) == []


# ---------------------------------------------------------------------------------------------- fail closed
@pytest.mark.parametrize("kw,exc,match", [
    (dict(source="usb-magic"), ValueError, "unsupported source"),
    (dict(source="rtlsdr", content="noise:1", expected_gains=GAINS, gain_policy=GP.DEFAULT), ValueError, "no content spec"),
    (dict(source="rtlsdr", content=None, gain_policy=GP.DEFAULT), ValueError, "predeclared gain"),
    (dict(source="rtlsdr", content=None, expected_gains=GAINS), GP.GainPolicyError, "unknown gain policy"),
    (dict(source="rtlsdr", content=None, expected_gains=GAINS, gain_policy=GP.DEFAULT, mock_gains=GAINS), ValueError, "mock_gains"),
    (dict(source="mock-rtlsdr", content=None, expected_gains=GAINS, gain_policy=GP.DEFAULT), ValueError, "noise:"),
    (dict(source="mock-rtlsdr", expected_gains={"USB-HUBA-P1": 37}, gain_policy=GP.DEFAULT), ValueError, "every registered role"),
    (dict(source="mock-rtlsdr", expected_gains=GAINS, gain_policy=dict(GP.DEFAULT, tolerance_steps=1)), GP.GainPolicyError, "tolerance"),
    (dict(source="sim", expected_gains=GAINS), ValueError, "takes no gains"),
    (dict(source="mock-rtlsdr", expected_gains=GAINS, gain_policy=GP.DEFAULT, sim_discard_verified=True), ValueError, "simulation-discard"),
])
def test_unsupported_configurations_fail_closed_before_anything_exists(tmp_path, kw, exc, match):
    args = dict(E2E, **kw)
    with pytest.raises(exc, match=match):
        S2.run_session(str(tmp_path), 1, **args)
    assert os.listdir(str(tmp_path)) == []                                       # no session, no shared memory


def test_misconfiguration_does_not_consume_the_one_attempt(tmp_path):
    p = tmp_path / "proto.json"
    p.write_text(json.dumps({"schema": "deltabox.sweep.protocol/v5", "status": "FROZEN (test)", "runs": [{"id": "A1"}]}))
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    rec = tmp_path / "auth.json"
    rec.write_text(json.dumps({"protocol_sha256": h, "authorised_by_operator": True, "runs": ["A1"]}))
    auth = {"protocol": str(p), "sha256": h, "record": str(rec), "run": "A1"}
    with pytest.raises(ValueError):
        S2.run_session(str(tmp_path / "vol"), 1, source="rtlsdr", content="noise:1", expected_gains=GAINS,
                       gain_policy=GP.DEFAULT, hardware_authorisation=auth, allow_system_drive=True)
    assert not os.path.exists(str(rec) + ".used.A1")                              # the attempt is still unused
    assert RS1.check_authorisation(auth)["runs"]                                  # ... and still available


@pytest.mark.parametrize("kind,cfg,exc", [
    ("usb-magic", {}, ValueError),
    ("mock-rtlsdr", {"expected_gains": GAINS}, GP.GainPolicyError),
    ("rtlsdr", {"expected_gains": GAINS, "gain_policy": dict(GP.DEFAULT, diagnostic_adaptive_pick=True)}, GP.GainPolicyError),
    ("sim", {"gain_policy": GP.DEFAULT}, ValueError),
])
def test_backend_selection_is_an_explicit_table(kind, cfg, exc):
    with pytest.raises(exc):
        A2.make_backend(kind, cfg, None, 1_024_000, {})
    assert A2.make_backend("sim", {}, None, 1_024_000, {}) is None
    assert set(A2.BACKENDS) == {"mock-rtlsdr", "rtlsdr"}
    assert A2.BACKENDS["rtlsdr"] is RS2.RtlBackendFixedGain and A2.BACKENDS["mock-rtlsdr"] is RS2.MockBackendFixedGain


def test_hardware_backend_refuses_a_content_spec_before_construction():
    with pytest.raises(ValueError, match="content spec"):
        A2.make_backend("rtlsdr", {"expected_gains": GAINS, "gain_policy": GP.DEFAULT}, object(), 1_024_000, {})


# ---------------------------------------------------------------------------------------------- startup, failure, cleanup
def _events(sdir):
    js, _ = JN.read_journal(os.path.join(sdir, "journal_supervisor.jsonl"))
    return [e["event"] for e in js]


def test_mock_session_through_v2_records_the_explicit_entries(tmp_path):
    s = S2.run_session(str(tmp_path), 1, label="t_v2", **MOCK)
    assert s["state"] == "PRIMARY_SEALED" and s["fail"] is None and s["outcome"] == {"acquisition": 0, "recorder": 0,
                                                                                        "monitor": "DRAIN_ACK"}
    cfg = json.load(open(os.path.join(s["session_dir"], "config.json")))
    assert cfg["supervisor"] == S2.VERSION_V2 and cfg["acquisition_entry"] == A2.ENTRY and cfg["gain_policy"] == GP.DEFAULT
    a0 = json.load(open(os.path.join(s["session_dir"], "acquisition_start.json")))
    assert a0["gain_policy"]["version"] == GP.VERSION and a0["gains_tenth_db"] == GAINS
    assert S2.finalize_and_verify(s["session_dir"])["verified"]


def test_gain_gate_failure_at_startup_streams_nothing_and_cleans_up(tmp_path):
    s = S2.run_session(str(tmp_path), 1, label="t_gatefail", **dict(MOCK, mock_gains={"USB-HUBA-P1": 77,
                                                                                       "USB-HUBA-OUTER-P2": 87}))
    d = s["session_dir"]
    assert s["fail"] == "FAIL_ACQUISITION_DIED" and s["outcome"]["recorder"] == 0
    assert not os.path.exists(os.path.join(d, "acquisition_start.json"))          # receivers never declared open
    assert s["status"]["w_bytes_0"] == 0 and s["status"]["w_bytes_1"] == 0          # nothing streamed
    ev = _events(d)
    assert "ACQUISITION_DIED" in ev and "SESSION_END" in ev and "RECORDER_DONE" in ev


def test_receiver_lost_through_v2_is_explicit_and_recorded(tmp_path):
    s = S2.run_session(str(tmp_path), 3, label="t_lost2", mock_end_at={1: 6.0}, **MOCK)
    assert s["fail"] == "FAIL_RECEIVER_LOST" and s["status"]["stream_ended_unexpectedly_1"] == 1
    for r in range(2):
        assert s["status"][f"rec_bytes_{r}"] == s["status"][f"w_bytes_{r}"]
    assert S2.finalize_and_verify(s["session_dir"])["verified"]


def test_receiver_stall_through_v2_trips_the_watchdog(tmp_path):
    s = S2.run_session(str(tmp_path), 3, label="t_stall2", mock_stall_at=(5.0, 3.0), **MOCK)
    assert s["fail"] == "FAIL_RECEIVER_STALLED" and s["status"]["stall_watchdog_s_max"] > 1.0


def test_monitor_failure_near_shutdown_through_v2(tmp_path):
    s = S2.run_session(str(tmp_path), 1, label="t_mon2", faults={"monitor_crash_at_window": 56}, **MOCK)
    assert s["monitor_restarts"] == 1 and s["outcome"]["monitor"] == "DRAIN_ACK" and s["fail"] is None
    assert _events(s["session_dir"]).count("MONITOR_DIED") == 1


def test_simulated_source_stays_isolated(tmp_path):
    s = S2.run_session(str(tmp_path), 1, label="t_sim2", **E2E)
    d = s["session_dir"]
    cfg = json.load(open(os.path.join(d, "config.json")))
    assert s["fail"] is None and cfg["source"] == "SIMULATED (no receiver)" and cfg["gain_policy"] is None
    assert not os.path.exists(os.path.join(d, "acquisition_start.json")) and not cfg["receivers_opened"]
