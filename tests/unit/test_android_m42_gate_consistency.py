"""010Q: the app's baseline gate (DualAcceptance, Kotlin) and the independent dual-sweep verifier grade every acceptance
criterion identically.  The Kotlin unit tests export a simulated M4 BES session and, for it and for single-field
variants of its manifest, the criteria the app computed (DELTABOX_FIXTURE_OUT/m42_gate_cases.json); here the verifier
grades the same variants of the same session from disk."""
import hashlib
import importlib.util
import json
import os
import shutil

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
spec = importlib.util.spec_from_file_location("verify_dual", os.path.join(ROOT, "scripts", "verify_android_dual_sweep_session.py"))
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)
FX = os.path.join(ROOT, "android", ".build-guard", "fixture_m21")
CASES = os.path.join(FX, "m42_gate_cases.json")
need = pytest.mark.skipif(not os.path.isfile(CASES), reason="Kotlin gate cases not exported (DELTABOX_FIXTURE_OUT)")


def reseal(d):
    covers = {f: {"bytes": os.path.getsize(os.path.join(d, f)), "sha256": hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()}
              for f in sorted(os.listdir(d)) if f != "seal.json"}
    with open(os.path.join(d, "seal.json"), "w") as f:
        json.dump({"schema": "deltabox.android.session_seal/1", "covers": covers, "excludes": ["seal.json"]}, f)


def load():
    c = json.load(open(CASES, encoding="utf-8"))
    src = os.path.join(FX, c["session"])
    assert hashlib.sha256(open(os.path.join(src, "manifest.json"), "rb").read()).hexdigest() == c["manifest_sha256"]
    return c, src


@need
def test_the_exported_cases_cover_every_single_field_variant():
    c, _ = load()
    assert c["acceptance"] == "deltabox.dual_acceptance/1" and len(c["cases"]) == 17
    paths = {tuple(x["path"]) for x in c["cases"]}
    assert ("receivers", "RX-B", "stats", "max_callback_gap_ns") in paths and ("aborted",) in paths


@need
def test_app_and_verifier_grade_every_criterion_identically(tmp_path):
    c, src = load()
    for i, case in enumerate(c["cases"]):
        d = str(tmp_path / f"case{i}")
        shutil.copytree(src, d)
        if case["path"]:
            p = os.path.join(d, "manifest.json")
            m = json.load(open(p, encoding="utf-8"))
            o = m
            for k in case["path"][:-1]:
                o = o[k]
            o[case["path"][-1]] = case["value"]
            open(p, "w", encoding="utf-8").write(json.dumps(m))
            reseal(d)
        r = D.verify(d)
        assert r["criteria"] == case["app_criteria"], (case["path"], case["value"],
            {g: {k: (v, case["app_criteria"].get(g, {}).get(k)) for k, v in cs.items() if case["app_criteria"].get(g, {}).get(k) != v}
             for g, cs in r["criteria"].items()})


@need
def test_the_010p_gap_and_the_limit_itself(tmp_path):
    c, _ = load()
    by = {(tuple(x["path"]), x["value"]): x["app_criteria"] for x in c["cases"]}
    gap = ("receivers", "RX-B", "stats", "max_callback_gap_ns")
    assert by[(gap, 32217977)]["RX-B"]["max_callback_gap_le_30ms"] is False
    assert by[(gap, 30000001)]["RX-B"]["max_callback_gap_le_30ms"] is False
    assert by[(gap, 30000000)]["RX-B"]["max_callback_gap_le_30ms"] is True
    assert by[(("aborted",), True)]["session"]["not_aborted"] is False
    assert not any(by[(("aborted",), True)]["synchronisation"].values())


def test_the_registered_thresholds_are_unchanged():
    # the M3-DS1 / M4-DS1 registry the verifier grades with (and the app reads from the same hashed definition)
    u = D.REGISTRY["M3-DS1"]["unchanged"]
    assert u["max_callback_gap_ms"] == 30.0 and u["min_delivered_ratio"] == 0.999 and u["max_lateness_ms_p99"] == 20.0
    assert D.REGISTRY["M4-DS1"] is D.REGISTRY["M3-DS1"]
    p = D.REGISTRY["M3-DS1"]["proposed"]
    assert (p["max_request_skew_ms_p99"], p["max_completion_skew_ms_p99"], p["min_shared_slot_fraction"], p["min_median_overlap_ms"],
            p["max_missed_slots"], p["max_failed_retunes"]) == (5.0, 15.0, 0.9, 80.0, 0, 0)


@need
def test_the_new_diagnostic_sections_change_no_verdict(tmp_path):
    """010Q manifests carry receivers.<role>.delivery_timing and environment: diagnostics the verifiers ignore"""
    c, src = load()
    base = D.verify(src)
    d = str(tmp_path / "diag")
    shutil.copytree(src, d)
    p = os.path.join(d, "manifest.json")
    m = json.load(open(p, encoding="utf-8"))
    for r in ("RX-A", "RX-B"):
        m["receivers"][r]["delivery_timing"] = {"late_total": 1, "largest": [{"t_ns": 1, "gap_ms": 32.218}]}
    m["environment"] = {"thermal_status_at_start": 0, "samples": []}
    open(p, "w", encoding="utf-8").write(json.dumps(m))
    reseal(d)
    r = D.verify(d)
    assert r["criteria"] == base["criteria"] and r["checks"] == base["checks"] and r["problems"] == base["problems"]
