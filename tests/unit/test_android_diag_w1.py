"""Phase 010W DIAG-W1: the isolated diagnostic protocol in the dual-sweep verifier (registration by hash, explicit frequency
sequence, declared variant and operator mapping) without any change to how M3-DS1 / M4-DS1 sessions are verified."""
import hashlib
import importlib.util
import json
import os
import shutil

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", file))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


V = _load("verify_dual_for_diag", "verify_android_dual_sweep_session.py")
RH = _load("rh_for_diag", "verify_android_receiver_health.py")
DEF = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "diag_w1_protocol_definition.json"), encoding="utf-8"))
FX = os.path.join(ROOT, "android", ".build-guard", "fixture_m21")
DIAG_FIXTURE, M3_FIXTURE = os.path.join(FX, "FIXTURE_DIAG_W1"), os.path.join(FX, "FIXTURE_M3")


def test_definition_is_registered_by_its_canonical_hash_with_the_m3_criteria():
    sha = hashlib.sha256(V.canonical(DEF).encode()).hexdigest()
    assert sha == V.REGISTERED_DEFINITION_SHA256["DIAG-W1"] == "5b3dc4043e697520c924b331ad91f0a4521d17eb4df87660827769e31e099adc"
    assert V.REGISTERED_SHA[sha] == "DIAG-W1" and V.REGISTRY["DIAG-W1"] is V.REGISTRY["M3-DS1"]
    # the M3 / M4 registrations are untouched
    assert V.REGISTERED_DEFINITION_SHA256["M3-DS1"].startswith("7731c5d2") and V.REGISTERED_DEFINITION_SHA256["M4-DS1"].startswith("b386b888")
    assert DEF["protocol"] == "DIAG-W1" and DEF["session_schema"] == V.SCHEMA
    a = DEF["acquisition"]
    assert (a["sample_rate"], a["gain_tenth_db"], a["agc"], a["dwell_ms"], a["settle_ms"]) == (1_024_000, 37, False, 200, 10)


def test_variants_are_the_planned_sequences():
    v = DEF["variants"]
    mhz = {k: [round(f / 1e6, 1) for f in x["sequence_hz"]] for k, x in v.items()}
    assert mhz == {"W1-A": [89.9, 90.1, 90.3, 90.5, 90.7, 90.9], "W1-B": [90.9, 90.7, 90.5, 90.3, 90.1, 89.9],
                   "W1-C": [88.1, 90.5, 107.9, 90.5, 90.3, 90.5], "W1-D": [90.3, 90.7, 90.3, 91.1, 90.3, 90.1],
                   "W1-T": [89.9, 90.1, 90.3, 90.5, 90.7, 90.9]}
    assert {k: x["stream_ms"] for k, x in v.items()} == {"W1-A": 120000, "W1-B": 120000, "W1-C": 120000, "W1-D": 120000, "W1-T": 300000}
    seq = v["W1-A"]["sequence_hz"]
    slots = 120000 // 200
    trans = sum(1 for k in range(1, slots) if seq[k % 6] == 90_500_000 and seq[(k - 1) % 6] == 90_300_000)
    assert trans == 100


@pytest.mark.skipif(not os.path.isdir(DIAG_FIXTURE), reason="Kotlin DIAG-W1 fixture not exported (DELTABOX_FIXTURE_OUT)")
def test_kotlin_written_diag_session_follows_its_sequence_and_names_the_test_scale_differences(tmp_path):
    d = str(tmp_path / "FIXTURE_DIAG_W1")
    shutil.copytree(DIAG_FIXTURE, d)
    r = V.verify(d)
    assert r["protocol"] == "DIAG-W1"
    c = r["checks"]
    assert c["protocol_registered"] and c["dual_plan_hash_and_table"] and c["diag_operator_mapping_declared"]
    assert all(r2 for r2 in (c.get(k) for k in c if k.startswith("follows_plan")))
    # a JVM fixture runs test-scale timing and a 3 s stream: both are named, never passed silently
    assert c["overlap_rule_is_the_protocol_rule"] is False
    assert c["diag_variant_matches_protocol"] is False
    assert "check failed: diag_variant_matches_protocol" in r["problems"] and r["verdict"] == "FAIL"
    # the receiver-health report reads it (tuner_state present, unobserved in the fake receivers)
    h = RH.assess(d)
    assert h["verdict"] in ("NO_FLAGS", "TRANSIENT_FAULTS", "PERSISTENT_FAULT")
    rows = [json.loads(x) for x in open(os.path.join(d, "timeline_B.jsonl"), encoding="utf-8") if x.strip()]
    assert all(x["tuner_state"]["schema"] == "deltabox.tuner_state/1" for x in rows[1:])
    assert RH.decode_tuner_state(rows[1]["tuner_state"]) == {"schema": "deltabox.tuner_state/1", "vco_current_retry_writes": 0}


@pytest.mark.skipif(not os.path.isdir(M3_FIXTURE), reason="Kotlin M3 fixture not exported (DELTABOX_FIXTURE_OUT)")
def test_an_m3_session_never_honours_a_sequence(tmp_path):
    d = str(tmp_path / "FIXTURE_M3")
    shutil.copytree(M3_FIXTURE, d)
    before = V.verify(d)
    assert "diag_variant_matches_protocol" not in before["checks"]          # M3 output keeps its keys
    p = os.path.join(d, "dual_sweep_plan.json")
    plan = json.load(open(p, encoding="utf-8"))
    claimed = plan.pop("sha256_of_canonical_plan")
    plan["sequence_hz"] = [plan["sweep"]["channels_hz"][1], plan["sweep"]["channels_hz"][0]]
    plan["sha256_of_canonical_plan"] = claimed
    with open(p, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=1)
    seal = json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))
    raw = open(p, "rb").read()
    seal["covers"]["dual_sweep_plan.json"] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    with open(os.path.join(d, "seal.json"), "w", encoding="utf-8") as f:
        json.dump(seal, f, indent=1)
    r = V.verify(d)
    assert r["checks"]["dual_plan_hash_and_table"] is False and r["verdict"] == "FAIL"
