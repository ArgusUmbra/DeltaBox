"""Phases 009G/009H: recording provenance, provenance-driven reconciliation (reconcile_stream_v2), the fixed predeclared
gain policy (gain_policy/2) and the hw_run_v2 / supervisor_v2 / acquisition_v2 / evaluate_stage_a_v2 chain.
NO RECEIVER IS OPENED: sessions run on rtl_source MockLib through the fixed-gain mock backend.  "Hardware-shaped"
fixtures are COPIES of a mock session whose records are rewritten as a hardware session would carry them (and whose
manifest entries for those records are recomputed); their IQ is synthetic, which is exactly what a hardware-mode
reconciliation must not compare against.  The real 009F A1 recording is used read-only when present."""
import hashlib
import json
import os
import shutil
import stat

import numpy as np
import pytest

from deltabox.sweep.v5 import evaluate_stage_a_v2 as EV
from deltabox.sweep.v5 import gain_policy as GP
from deltabox.sweep.v5 import hw_run as HW1
from deltabox.sweep.v5 import hw_run_v2 as HW2
from deltabox.sweep.v5 import provenance as PV
from deltabox.sweep.v5 import reconcile_stream_v2 as R2
from deltabox.sweep.v5 import rtl_source as RS1
from deltabox.sweep.v5 import rtl_source_v2 as RS2
from deltabox.sweep.v5 import supervisor as SUP1
from deltabox.sweep.v5 import supervisor_v2 as SUP2
from deltabox.sweep import sim
from deltabox.sweep.v5.source_sim import Content

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FROZEN = os.path.join(ROOT, "results", "processed", "phase7_task009a_v5_safety_audit_stage_a", "part8_protocol",
                      "HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02.json")
FROZEN_SHA = "34ce3ac62e2ef87d5e819ef44ffe6f0c176926d68b56947515202d5557597f53"
A1 = r"X:\DeltaBox\sessions\2026-11-05\v5_20261105T000001Z_HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02_A1"
RECEIVERS = {"USB-HUBA-P1": "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(1)",
             "USB-HUBA-OUTER-P2": "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(4)"}
GAINS = {"USB-HUBA-P1": 37, "USB-HUBA-OUTER-P2": 87}
TABLE = [0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280, 297, 328, 338, 364, 372, 386, 402,
         421, 434, 439, 445, 480, 496]
HEALTHY = {f: {"rms": 20.0, "clip_frac": 0.0} for f in GP.PROBE_HZ}
OKRUN = dict(preflight_s=1.0)


def _sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def _tree(d):
    return {os.path.relpath(os.path.join(a, f), d): _sha(os.path.join(a, f)) for a, _, fs in os.walk(d) for f in fs}


def _protocol(tmp, runs=None, **over):
    F = json.load(open(FROZEN, encoding="utf-8"))
    P = {"schema": "deltabox.sweep.protocol/v5", "protocol_id": "TEST_V2", "status": "TEST (not frozen)",
         "runner": HW2.RUNNER, "dependencies": dict(HW2.DEPENDENCIES),
         "hardware": {"receivers": RECEIVERS, "driver": F["hardware"]["driver"],
                      "gain_policy": {"policy": dict(GP.DEFAULT), "predeclared_tenth_db": dict(GAINS)}},
         "settings": dict(F["settings"], segment_s=2.0, reserve_bytes=64 * 2**20),
         "runs": runs or [{"id": "A1", "cycles": 1}], "criteria": F["criteria"], "source_pins": {}}
    P.update(over)
    p = os.path.join(str(tmp), f"proto_{len(os.listdir(str(tmp)))}.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(P, f)
    return p, _sha(p)


@pytest.fixture(scope="module")
def dry(tmp_path_factory):
    """One hw_run_v2 dry run (mock receivers), shared read-only by the tests below (each test works on copies)."""
    t = tmp_path_factory.mktemp("g9_dry")
    p, h = _protocol(t)
    note = HW2.run(p, h, "A1", str(t / "vol"), dry_run_mock=True)
    return {"protocol": p, "sha": h, "note": note, "sdir": note["session_dir"], "tmp": t}


def _copy(src, dst):
    shutil.copytree(src, dst)
    for a, _, fs in os.walk(dst):
        for f in fs:
            os.chmod(os.path.join(a, f), stat.S_IREAD | stat.S_IWRITE)
    for sub in ("reconcile_v2", "reconcile_stream"):
        if os.path.isdir(os.path.join(dst, sub)):
            shutil.rmtree(os.path.join(dst, sub))
    return dst


def _edit(d, rel, fn, manifest=True):
    p = os.path.join(d, rel)
    x = json.load(open(p, encoding="utf-8"))
    fn(x)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(x, f, indent=1)
    if manifest:
        mp = os.path.join(d, "manifest.json")
        m = json.load(open(mp, encoding="utf-8"))
        if rel in m["files"]:
            m["files"][rel] = {"bytes": os.path.getsize(p), "sha256": _sha(p)}
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(m, f, indent=1)


def _hardware_shaped(src, dst):
    """A copy of a mock session carrying the records a hw_run_v2 hardware session carries."""
    d = _copy(src, dst)
    _edit(d, "config.json", lambda c: c.update(source="rtlsdr", receivers_opened=True, content=None))
    _edit(d, "acquisition_start.json", lambda a: a.update(
        backend="rtlsdr", driver={"sha256": PV.REGISTERED_DRIVER_SHA256},
        roles={r: {"index": i, "port_path": p} for i, (r, p) in enumerate(RECEIVERS.items())},
        ownership={r: {"claimed": [False]} for r in RECEIVERS}))
    rec = HW2.provenance_record({"protocol_id": "TEST_V2", "settings": {}}, "0" * 64, "A1", True)
    _edit(d, "provenance.json", lambda v: (v.clear(), v.update(rec)), manifest=False)
    return d


# ---------------------------------------------------------------------------------------------- hardware vs synthetic
def test_dry_run_is_synthetic_and_content_checked(dry):
    pv = json.load(open(os.path.join(dry["sdir"], "provenance.json")))
    assert pv["recording_type"] == "SYNTHETIC" and pv["content_spec"] == "noise:1"
    r = json.load(open(os.path.join(dry["sdir"], "reconcile_v2", "reconcile_v2.json")))
    assert r["verdict"] == "INTEGRITY_OK" and r["provenance"]["recording_type"] == "SYNTHETIC"
    assert r["content_comparison"] is True                          # synthetic fixtures ARE compared with content
    assert "hardware_integrity_checks" not in r


def test_hardware_shaped_session_is_hardware_and_not_content_compared(dry, tmp_path):
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    c = PV.classify(d, RECEIVERS)
    assert c["recording_type"] == "HARDWARE" and c["content_spec"] is None and c["provenance_file"]
    r = R2.reconcile(d, str(tmp_path / "out"), RECEIVERS)
    assert r["verdict"] == "INTEGRITY_OK", r.get("hardware_integrity_checks")
    assert r["content_comparison"] == "not applicable (real hardware recording)"
    assert all(r["hardware_integrity_checks"].values()) and len(r["hardware_integrity_checks"]) == 7


def test_v1_reconcile_on_hardware_shaped_session_reproduces_the_009f_defect(dry, tmp_path):
    from deltabox.sweep.v5 import reconcile_stream as RS
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    _edit(d, "config.json", lambda c: c.update(content="noise:7"))   # what hw_run v1 wrote for hardware
    r = RS.reconcile_stream(d, str(tmp_path / "v1"))                # v1 trusts the content field
    assert r["segments"]["bytes_equal_content"] is False             # recorded bytes vs synthetic content
    with pytest.raises(PV.ProvenanceError, match="content spec"):    # v2 refuses the contradiction
        PV.classify(d, RECEIVERS)


# ---------------------------------------------------------------------------------------------- unexpected metadata
BAD = {
    "unknown_source": [("config.json", lambda c: c.update(source="usb-magic"))],
    "rtlsdr_source_mock_backend": [("acquisition_start.json", lambda a: a.update(backend="mock-rtlsdr"))],
    "hardware_without_driver_sha": [("acquisition_start.json", lambda a: a.update(driver={"sha256": "0" * 64}))],
    "hardware_roles_moved": [("acquisition_start.json", lambda a: a["roles"]["USB-HUBA-P1"].update(port_path="X"))],
    "hardware_without_ownership": [("acquisition_start.json", lambda a: a.update(ownership={}))],
    "hardware_receivers_not_opened": [("config.json", lambda c: c.update(receivers_opened=False))],
    "provenance_says_synthetic": [("provenance.json", lambda v: v.update(recording_type="SYNTHETIC"))],
    "provenance_claims_content": [("provenance.json", lambda v: v.update(content_spec="noise:1"))],
    "hardware_config_with_content": [("config.json", lambda c: c.update(content="noise:1"))],
    "hardware_v1_acquisition_entry": [("config.json", lambda c: c.update(acquisition_entry="deltabox.sweep.v5.acquisition.main"))],
    "hardware_unknown_supervisor": [("config.json", lambda c: c.update(supervisor="supervisor/1"))],
    "provenance_other_entry": [("provenance.json", lambda v: v.update(acquisition_entry="x.main"))],
    "hardware_no_gain_policy_record": [("acquisition_start.json", lambda a: a.pop("gain_policy"))],
    "provenance_without_protocol": [("provenance.json", lambda v: v.update(protocol_sha256=None))],
    "provenance_unknown_schema": [("provenance.json", lambda v: v.update(schema="x/0"))],
    "simulated_source_with_backend": [("config.json", lambda c: c.update(source="SIMULATED (no receiver)"))],
    "hardware_no_provenance_no_legacy": [("provenance.json", None)],
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_unknown_or_inconsistent_metadata_is_an_explicit_failure(dry, tmp_path, case):
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    for rel, fn in BAD[case]:
        if fn is None:
            os.remove(os.path.join(d, rel))
        else:
            _edit(d, rel, fn)
    with pytest.raises(PV.ProvenanceError):
        PV.classify(d, RECEIVERS)
    r = R2.reconcile(d, str(tmp_path / "out"), RECEIVERS)
    assert r["verdict"] == "PROVENANCE_ERROR" and r["verdict_integrity"] is False and r["error"]
    assert not os.path.exists(os.path.join(str(tmp_path / "out"), "reconcile_summary.json"))   # nothing silently scored


SYN_BAD = {
    "synthetic_with_driver_record": ("acquisition_start.json", lambda a: a.update(driver={"sha256": PV.REGISTERED_DRIVER_SHA256})),
    "synthetic_receivers_opened": ("config.json", lambda c: c.update(receivers_opened=True)),
    "synthetic_non_synthetic_content": ("config.json", lambda c: c.update(content="real")),
    "synthetic_provenance_says_hardware": ("provenance.json", lambda v: v.update(recording_type="HARDWARE")),
    "synthetic_provenance_other_content": ("provenance.json", lambda v: v.update(content_spec="noise:2")),
    "mock_source_without_backend": ("acquisition_start.json", lambda a: a.update(backend="rtlsdr")),
}


@pytest.mark.parametrize("case", sorted(SYN_BAD))
def test_inconsistent_synthetic_metadata_is_an_explicit_failure(dry, tmp_path, case):
    d = _copy(dry["sdir"], str(tmp_path / "syn"))
    _edit(d, *SYN_BAD[case])
    with pytest.raises(PV.ProvenanceError):
        PV.classify(d)


def test_missing_config_is_an_explicit_failure(dry, tmp_path):
    d = _copy(dry["sdir"], str(tmp_path / "syn"))
    os.remove(os.path.join(d, "config.json"))
    assert R2.reconcile(d, str(tmp_path / "out"))["verdict"] == "PROVENANCE_ERROR"


def test_legacy_v1_hardware_pattern_is_recognised_and_reported(dry, tmp_path):
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    os.remove(os.path.join(d, "provenance.json"))
    _edit(d, "config.json", lambda c: c.update(content="noise:1"))
    with open(os.path.join(d, "hw_run.json"), "w") as f:
        json.dump({"dry_run_mock": False, "protocol_sha256": FROZEN_SHA}, f)
    c = PV.classify(d, RECEIVERS)
    assert c["recording_type"] == "HARDWARE" and c["notes"] and c["notes"][0].startswith("LEGACY hw_run v1")
    _edit(d, "config.json", lambda c: c.update(content="noise:7"))                 # not the v1 pattern
    with pytest.raises(PV.ProvenanceError):
        PV.classify(d, RECEIVERS)


# ---------------------------------------------------------------------------------------------- missing / damaged files
def _flip(p, at):
    with open(p, "r+b") as f:
        f.seek(at)
        b = f.read(1)
        f.seek(at)
        f.write(bytes([b[0] ^ 0x5A]))


DAMAGE = {
    "iq_byte_flipped": (lambda d: _flip(os.path.join(d, "primary", "iq_r0_s00000.u8"), 123457), {"H_segments", "H_manifest"}),
    "iq_truncated": (lambda d: open(os.path.join(d, "primary", "iq_r1_s00000.u8"), "r+b").truncate(1 << 20),
                     {"H_segments", "H_manifest"}),
    "iq_missing": (lambda d: os.remove(os.path.join(d, "primary", "iq_r1_s00000.u8")), {"H_segments", "H_manifest"}),
    "timeline_missing": (lambda d: os.remove(os.path.join(d, "primary", "tl_r1_s00000.bin")),
                         {"H_segments", "H_timeline", "H_manifest"}),
    "timeline_damaged": (lambda d: _flip(os.path.join(d, "primary", "tl_r0_s00000.bin"), 40), {"H_segments", "H_manifest"}),
    "readback_record_missing": (lambda d: os.remove(os.path.join(d, "VERIFIED.json")), {"H_readback"}),
    "manifest_missing": (lambda d: os.remove(os.path.join(d, "manifest.json")), {"H_manifest"}),
    "metadata_changed_after_manifest": (lambda d: _edit(d, "summary.json", lambda s: s.update(elapsed_s=0), manifest=False),
                                        {"H_manifest"}),
}


@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_damaged_or_missing_hardware_files_fail_integrity(dry, tmp_path, case):
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    fn, expect = DAMAGE[case]
    fn(d)
    r = R2.reconcile(d, str(tmp_path / "out"), RECEIVERS)
    assert r["verdict"] == "INTEGRITY_FAILED" and r["verdict_integrity"] is False
    failed = {k for k, v in r["hardware_integrity_checks"].items() if not v}
    assert expect <= failed, failed


def test_damaged_synthetic_iq_fails_the_content_comparison(dry, tmp_path):
    d = _copy(dry["sdir"], str(tmp_path / "syn"))
    _flip(os.path.join(d, "primary", "iq_r0_s00000.u8"), 99991)
    r = R2.reconcile(d, str(tmp_path / "out"))
    assert r["verdict"] == "INTEGRITY_FAILED"


# ---------------------------------------------------------------------------------------------- preservation
def test_reconciliation_does_not_modify_the_session(dry, tmp_path):
    d = _hardware_shaped(dry["sdir"], str(tmp_path / "hw"))
    before = _tree(d)
    R2.reconcile(d, str(tmp_path / "out"), RECEIVERS)
    assert _tree(d) == before
    with pytest.raises(FileExistsError):                                            # outputs are never overwritten
        R2.reconcile(d, str(tmp_path / "out"), RECEIVERS)


@pytest.mark.skipif(not os.path.isdir(A1), reason="009F A1 recording not connected")
def test_009f_a1_real_recording_is_hardware_and_integrity_ok_read_only(tmp_path):
    before = _tree(A1)
    r = R2.reconcile(A1, str(tmp_path / "out"), RECEIVERS)
    assert _tree(A1) == before                                                      # original evidence untouched
    assert r["verdict"] == "INTEGRITY_OK" and r["provenance"]["recording_type"] == "HARDWARE"
    assert r["provenance"]["notes"][0].startswith("LEGACY hw_run v1")
    assert r["accounting"]["statuses"] == {"CONSISTENT_VERIFIED": 402} and sum(r["mismatches"].values()) == 0


# ---------------------------------------------------------------------------------------------- gain policy
def test_gain_policy_gate_and_evaluator_agree_for_every_table_pair():
    for exp in (37, 87):
        for a in TABLE:
            d = GP.decide("USB-HUBA-P1", a, TABLE, {"USB-HUBA-P1": exp}, HEALTHY, applied_after=a, **OKRUN)
            rec = {"gain_policy": {"version": GP.VERSION, "policy": GP.DEFAULT,
                                   "roles": {"USB-HUBA-P1": {"applied": a, "applied_after": a, "preflight_s": 1.0,
                                                             "table": TABLE, "safety_scan": HEALTHY}}}}
            e = GP.evaluate(rec, {"USB-HUBA-P1": exp})
            try:
                GP.gate("USB-HUBA-P1", a, TABLE, {"USB-HUBA-P1": exp}, HEALTHY, applied_after=a, **OKRUN)
                g = True
            except GP.GainPolicyError:
                g = False
            assert d["ok"] == g == e["ok"] == (a == exp)


def test_009f_inconsistency_documented_v1_gate_accepts_what_the_policy_refuses():
    RS1.check_gain("USB-HUBA-P1", 77, TABLE, {"USB-HUBA-P1": 37}, 1, RuntimeError)   # v1: one step allowed
    assert not GP.decide("USB-HUBA-P1", 77, TABLE, {"USB-HUBA-P1": 37}, HEALTHY, applied_after=77, **OKRUN)["ok"]


@pytest.mark.parametrize("scan,why", [
    ({f: dict(v) for f, v in HEALTHY.items()} | {100_000_000: {"rms": 30.5, "clip_frac": 0.0}}, "safety limits"),
    ({f: dict(v) for f, v in HEALTHY.items()} | {89_000_000: {"rms": 5.0, "clip_frac": 2e-4}}, "safety limits"),
    ({f: v for f, v in HEALTHY.items() if f != 98_000_000}, "missing probes"),
    ({}, "missing probes"),
])
def test_gain_safety_scan_failures(scan, why):
    d = GP.decide("USB-HUBA-P1", 37, TABLE, GAINS, scan, applied_after=37, **OKRUN)
    assert not d["ok"] and any(why in x for x in d["reasons"])


@pytest.mark.parametrize("after,secs,why", [(77, 1.0, "after the preflight"), (None, 1.0, "after the preflight"),
                                             (37, 6.0, "preflight duration"), (37, None, "preflight duration")])
def test_gain_changed_during_preflight_or_unbounded_preflight_fails(after, secs, why):
    d = GP.decide("USB-HUBA-P1", 37, TABLE, GAINS, HEALTHY, applied_after=after, preflight_s=secs)
    assert not d["ok"] and any(why in x for x in d["reasons"])


def test_gain_policy_definition_is_strict():
    for bad in (None, {}, dict(GP.DEFAULT, tolerance_steps=1), dict(GP.DEFAULT, version="gain_policy/1"),
                dict(GP.DEFAULT, probe_hz=[98_000_000]), dict(GP.DEFAULT, diagnostic_adaptive_pick=True),
                dict(GP.DEFAULT, preflight_max_s_per_receiver=0), dict(GP.DEFAULT, preflight_max_s_per_receiver=30),
                dict(GP.DEFAULT, record_advisory_pick=True)):
        with pytest.raises(GP.GainPolicyError):
            GP.validate_policy(bad)
    assert not GP.decide("USB-HUBA-P1", 37, TABLE, {}, HEALTHY, applied_after=37, **OKRUN)["ok"]   # no predeclared gain
    assert GP.preflight_rf_bytes() == 8 * 524288                                     # the bounded preflight RF reads
    assert not GP.evaluate({}, GAINS)["ok"]                                          # no record -> fails


def test_fixed_gain_mock_backend_runs_the_shared_gain_step_and_refuses_before_streaming():
    c = Content("noise:3", 16384, 8 * 2**20)
    ok = RS2.MockBackendFixedGain(c, expected_gains=GAINS)
    info = ok.open()
    for r, v in info["gain_policy"]["roles"].items():
        assert v["decision"]["ok"] and v["applied"] == v["applied_after"] == GAINS[r]
        assert set(v["safety_scan"]) == set(GP.PROBE_HZ) and abs(v["safety_scan"][100_000_000]["rms"] - 10.0) < 0.5
    assert ok.lib.calls["read_sync"] == 2 * 2 * len(GP.PROBE_HZ)                      # bounded: 2 reads per probe
    ok.close()
    cases = [(dict(gains={"USB-HUBA-P1": 77, "USB-HUBA-OUTER-P2": 87}), "applied gain 77"),
             (dict(levels={100_000_000: 31.0}), "safety limits"),
             (dict(levels={89_000_000: 200.0}), "safety limits"),
             (dict(gain_faults={0: {"after_reads": 3, "to": 77}}), "after the preflight")]
    for kw, why in cases:
        b = RS2.MockBackendFixedGain(c, expected_gains=GAINS, **kw)
        with pytest.raises(RuntimeError, match=why):
            b.open()
        assert b.devs == [] and b.lib.calls["read_async"] == 0                       # nothing open, nothing streamed


def test_gain_mismatch_stops_a_dry_session_before_streaming(tmp_path):
    kw = dict(content="noise:5", allow_system_drive=True, reserve_override=64 * 2**20, preflight_test_bytes=0, seg_s=2.0,
              quiet=True, source="mock-rtlsdr", expected_gains=GAINS, gain_policy=dict(GP.DEFAULT),
              mock_gains={"USB-HUBA-P1": 77, "USB-HUBA-OUTER-P2": 87})
    s = SUP2.run_session(str(tmp_path), 1, label="t_gain", **kw)
    assert s["fail"] == "FAIL_ACQUISITION_DIED" and not os.path.exists(os.path.join(s["session_dir"], "acquisition_start.json"))
    assert SUP1.acquisition.__name__ == "deltabox.sweep.v5.acquisition"              # nothing rebound


# ---------------------------------------------------------------------------------------------- runners
def test_supervisor_v2_hardware_preconditions(tmp_path):
    with pytest.raises(ValueError, match="predeclared gain"):
        SUP2.run_session(str(tmp_path), 1, source="rtlsdr", content=None, gain_policy=GP.DEFAULT)
    with pytest.raises(ValueError, match="no content spec"):
        SUP2.run_session(str(tmp_path), 1, source="rtlsdr", content="noise:1", expected_gains=GAINS, gain_policy=GP.DEFAULT)
    with pytest.raises(RS1.HardwareNotAuthorised):                                   # v1 authorisation still applies
        SUP2.run_session(str(tmp_path), 1, source="rtlsdr", content=None, expected_gains=GAINS, gain_policy=GP.DEFAULT,
                         allow_system_drive=True)
    assert not os.listdir(str(tmp_path))


def test_hw_run_v2_refuses_the_frozen_v1_protocol_and_v1_refuses_a_v2_protocol(tmp_path):
    before = _sha(FROZEN)
    with pytest.raises(HW2.PinError, match="runner"):
        HW2.run(FROZEN, FROZEN_SHA, "A1", str(tmp_path / "vol"), dry_run_mock=True)
    assert _sha(FROZEN) == before
    p, h = _protocol(tmp_path)
    with pytest.raises(KeyError):                                                    # before any session or marker
        HW1.run(p, h, "A1", str(tmp_path / "vol"), dry_run_mock=True)
    assert not os.path.exists(str(tmp_path / "vol" / "DeltaBox"))


@pytest.mark.parametrize("change,match", [
    (lambda P: P.update(runner="deltabox.sweep.v5.hw_run"), "runner"),
    (lambda P: P["dependencies"].update(acquisition_entry="deltabox.sweep.v5.acquisition.main"), "dependencies"),
    (lambda P: P.pop("dependencies"), "dependencies"),
    (lambda P: P["hardware"].update(expected_gains_tenth_db=GAINS), "v1 expected_gains"),
    (lambda P: P["hardware"]["gain_policy"]["policy"].update(tolerance_steps=1), "tolerance_steps"),
    (lambda P: P["hardware"]["gain_policy"]["policy"].update(diagnostic_adaptive_pick=True), "adaptive"),
    (lambda P: P["hardware"]["gain_policy"]["predeclared_tenth_db"].pop("USB-HUBA-P1"), "exactly the registered roles"),
    (lambda P: P.update(source_pins={"src/missing.py": {"sha256": "0", "sha256_lf": "0", "git_blob_lf": "0"}}), "pins"),
])
def test_hw_run_v2_protocol_validation(tmp_path, change, match):
    p, _ = _protocol(tmp_path)
    P = json.load(open(p))
    change(P)
    open(p, "w").write(json.dumps(P))
    with pytest.raises(HW2.PinError, match=match):
        HW2.load_protocol(p, _sha(p), ROOT)


# ---------------------------------------------------------------------------------------------- evaluation, bounded behaviour
def test_evaluator_v2_dry_run(dry, tmp_path):
    out = str(tmp_path / "eval.json")
    r = EV.main(dry["protocol"], out, [dry["sdir"]])["runs"][0]
    ck = r["checks"]
    for k in ("G_gain_policy", "I_provenance", "I_reconcile_integrity", "U_stream_rc_zero", "U_no_lost_or_refused_transfers",
              "U_stall_watchdog", "U_callback_gap_max", "S_ordered_shutdown", "S_worker_failures_as_expected",
              "X_ring_fill", "I_all_acquired_recorded", "T_slots_executed"):
        assert ck[k] is True, (k, r["values"].get(k))
    assert r["verdict"].startswith("DRY_RUN_") and r["values"]["D_lateness"]["window_first"]["n"] == 57


def test_evaluator_v2_scores_a_gain_record_mismatch_as_setup(dry, tmp_path):
    d = _copy(dry["sdir"], str(tmp_path / "s"))
    shutil.copytree(os.path.join(dry["sdir"], "reconcile_v2"), os.path.join(d, "reconcile_v2"))
    _edit(d, "acquisition_start.json", lambda a: a["gain_policy"]["roles"]["USB-HUBA-P1"].update(applied=77))
    r = EV.run_eval(json.load(open(dry["protocol"])), d)
    assert r["checks"]["G_gain_policy"] is False and r["verdict"] == "DRY_RUN_INCONCLUSIVE_SETUP"


def test_evaluator_v2_provenance_error_is_a_failure_not_a_skip(dry, tmp_path):
    d = _copy(dry["sdir"], str(tmp_path / "s"))
    _edit(d, "config.json", lambda c: c.update(source="usb-magic"))
    R2.reconcile(d, os.path.join(d, "reconcile_v2"))
    r = EV.run_eval(json.load(open(dry["protocol"])), d)
    assert r["checks"]["I_provenance"] is False and r["checks"]["I_reconcile_integrity"] is False
    assert r["verdict"] == "DRY_RUN_NO-GO"


def test_lateness_diagnostics_are_deterministic():
    slots = [{"lateness_ms": x, "window_first": j == 0, "window": w, "t_sched": 10.0 + 0.025 * (7 * w + j)}
             for w in range(4) for j, x in enumerate([2.0, 0.3, 0.4, 0.3, 1.6, 0.2, 0.3])]
    wins = {w: {"ready_at": 10.0 + 0.025 * 7 * w + 0.01 + 0.030} for w in range(4)}
    d = EV.lateness_diagnostics(slots, wins, [np.array([10.0 + 0.025 * 4 + 0.0005])])
    assert d["n_gt_1_5ms"] == 8 and d["window_first"] == {"n": 4, "n_gt_1_5ms": 4, "p99": pytest.approx(2.0)}
    assert d["callback_near_wake"]["n"] == 1 and d["callback_near_wake"]["n_gt_1_5ms"] == 1


def test_monitor_failure_and_shutdown_validated_under_v2(tmp_path):
    p, h = _protocol(tmp_path, runs=[{"id": "A3", "cycles": 1, "faults": {"monitor_crash_at_window": 40},
                                      "expected_monitor_restarts": 1}])
    n = HW2.run(p, h, "A3", str(tmp_path / "vol"), dry_run_mock=True)
    r = EV.run_eval(json.load(open(p)), n["session_dir"])
    ck = r["checks"]
    assert ck["M_restarts"] is True and ck["S_worker_failures_as_expected"] is True and ck["M_drain_ack"] is True
    assert ck["S_ordered_shutdown"] is True and ck["I_reconcile_integrity"] is True
