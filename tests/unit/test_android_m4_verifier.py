"""M4 analysis layer: the independent verifier on the Kotlin-written BES and VPR fixtures (exported by the Android unit
tests with DELTABOX_FIXTURE_OUT), tampering, a wrong baseline, and the ported rules on synthetic inputs."""
import hashlib
import importlib.util
import json
import math
import os
import shutil

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
spec = importlib.util.spec_from_file_location("verify_m4", os.path.join(ROOT, "scripts", "verify_android_m4_session.py"))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)
FX = os.path.join(ROOT, "android", ".build-guard", "fixture_m21")
BES, INV = os.path.join(FX, "FIXTURE_M4_BES"), os.path.join(FX, "FIXTURE_M4_INV")
need = pytest.mark.skipif(not (os.path.isdir(BES) and os.path.isdir(INV)), reason="Kotlin M4 fixtures not exported (DELTABOX_FIXTURE_OUT)")
# the failed 010N hardware BES (historical evidence, FAIL), used read-only as a negative regression fixture
FAILED_BES = os.path.join(PROCESSED_ROOT, "phase8_task010n_m4_first_hw", "transfer", "20261110_000003_android_m4_bes")
need_failed = pytest.mark.skipif(not os.path.isfile(os.path.join(FAILED_BES, "seal.json")), reason="010N failed BES evidence not present")


@pytest.fixture
def acquisition_pass(monkeypatch):
    """for the positive-path tests only: the JVM fixtures cannot meet the hardware timing criteria, so their (recomputed)
    dual-sweep verdict is replaced by PASS; every other layer is still computed from the fixture evidence"""
    orig = V.D.verify
    monkeypatch.setattr(V.D, "verify", lambda d, *a, **k: dict(orig(d, *a, **k), verdict="PASS"))


def reseal(d):
    covers = {f: {"bytes": os.path.getsize(os.path.join(d, f)), "sha256": hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()}
              for f in sorted(os.listdir(d)) if f != "seal.json"}
    with open(os.path.join(d, "seal.json"), "w") as f:
        json.dump({"schema": "deltabox.android.session_seal/1", "covers": covers, "excludes": ["seal.json"]}, f)


def edit_lines(d, name, fn):
    p = os.path.join(d, name)
    rows = [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()]
    fn(rows)
    with open(p, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


def test_the_m4_definition_is_registered_with_the_m3_acquisition_criteria():
    d = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "m4_ds1_protocol_definition.json"), encoding="utf-8"))
    m3 = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "m3_ds1_protocol_definition.json"), encoding="utf-8"))
    assert hashlib.sha256(V.D.canonical(d).encode()).hexdigest() == V.M4_SHA
    assert V.D.REGISTERED_SHA[V.M4_SHA] == "M4-DS1" and V.D.REGISTRY["M4-DS1"] == V.D.REGISTRY["M3-DS1"]
    assert d["criteria"] == m3["criteria"] and d["overlap_rule"] == m3["overlap_rule"]
    assert d["analysis"]["vpr_rules"]["z_threshold"] == 4.0 and d["analysis"]["delta_index"].startswith("DISABLED")


@need
def test_kotlin_bes_and_vpr_sessions_recompute_exactly(tmp_path):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(BES, b); shutil.copytree(INV, i)
    rb = V.verify(b)
    assert rb["analysis_verdict"] == "PASS", rb["problems"]
    assert rb["info"]["blocks_checked_against_raw_iq"] > 0
    ri = V.verify(i, b)
    assert ri["analysis_verdict"] == "PASS", ri["problems"]
    assert ri["info"]["vpr_outcomes"]["POSITIVE"] >= 1 and ri["analysis_checks"]["baseline_reference_and_seal"]
    # a simulated BES, whose JVM timing fails the acquisition criteria, is never an eligible baseline
    for r in (rb, ri):
        assert r["verdict"] == "FAIL"
        assert "simulated session" in r["baseline_assessment"]["eligibility"]["reasons"]
        assert r["baseline_assessment"]["acquisition_validity"]["dual_verdict"] == "FAIL"


@need
@pytest.mark.parametrize("target,edit,check", [
    ("I", lambda d: edit_lines(d, "vpr_results.jsonl", lambda r: r[0].update(outcome="NEGATIVE" if r[0]["outcome"] != "NEGATIVE" else "POSITIVE")),
     "vpr_recomputed_matches"),
    ("I", lambda d: edit_lines(d, "dce_events.jsonl", lambda r: r[1]["evidence"][0].update(sha256="0" * 64)), "detector_events_consistent_with_evidence"),
    ("I", lambda d: edit_lines(d, "delta_candidates.jsonl", lambda r: r[0]["delta_index"].update(score=0.9)), "dce_candidates_recomputed"),
    ("I", lambda d: edit_lines(d, "vad_slots.jsonl", lambda r: r[2].update({"class": "VOICE_LIKE"})), "vad_recomputed_from_recorded_audio"),
    ("B", lambda d: edit_lines(d, "blocks_A.jsonl", lambda r: [x.update(power_dbfs=x["power_dbfs"] + 0.5) for x in r]),
     "block_power_recomputed_from_raw_iq"),
    ("B", lambda d: edit_lines(d, "audio_index.jsonl", lambda r: r.pop(5)), "audio_index_contiguous_and_complete"),
])
def test_tampered_analysis_evidence_fails_the_named_check(tmp_path, target, edit, check):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(BES, b); shutil.copytree(INV, i)
    d = i if target == "I" else b
    edit(d)
    reseal(d)
    r = V.verify(d, b if target == "I" else None)
    assert r["verdict"] == "FAIL" and r["analysis_checks"][check] is False, (check, r["problems"])


@need
def test_a_changed_baseline_is_not_the_referenced_one(tmp_path):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(BES, b); shutil.copytree(INV, i)
    m = json.load(open(os.path.join(b, "bes_baseline.json"), encoding="utf-8"))
    m["frequencies"][0]["class"] = "QUIET"
    open(os.path.join(b, "bes_baseline.json"), "w", encoding="utf-8").write(V.D.canonical(m))
    reseal(b)
    assert V.verify(b)["analysis_checks"]["baseline_recomputed_matches"] is False
    assert V.verify(i, b)["analysis_checks"]["baseline_reference_and_seal"] is False


def test_ported_vad_classifies_synthetic_vowels_noise_and_tones():
    rate = 32000
    t = np.arange(int(0.13 * rate)) / rate
    vowel = sum((math.exp(-((h * 140 - 700) ** 2) / (2 * 120 ** 2)) + 0.05) * np.sin(2 * np.pi * h * 140 * t) for h in range(1, 28))
    vowel = (0.3 * vowel / np.abs(vowel).max()).astype(np.float32)
    f = V.vad_features(vowel, rate)
    assert V.vad_class(f, rate) == "VOICE_LIKE" and abs(f["f0_median_hz"] - 140) < 7
    rng = np.random.default_rng(3)
    assert V.vad_class(V.vad_features((0.1 * rng.standard_normal(4160)).astype(np.float32), rate), rate) == "NOT_VOICE_LIKE"
    assert V.vad_class(V.vad_features((0.3 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32), rate), rate) != "VOICE_LIKE"
    assert V.vad_class(V.vad_features(np.zeros(1000, np.float32), rate), rate) == "TOO_SHORT"


def test_ported_bes_and_vpr_rules_on_synthetic_measures():
    def ms(level, sigma, cof, seed, off=0.0):
        rng = np.random.default_rng(seed)
        return [{"slot": k, "hz": 88_300_000, "blocks": 9, "power": level + off + sigma * rng.standard_normal(), "floor": -60.0 + off,
                 "center": -60.0 + off + cof, "cof": cof} for k in range(1, 10)]
    a, b = ms(-45.0, 0.3, 0.5, 1), ms(-45.0, 0.3, 0.5, 2, -6.0)
    ab = {88_300_000: [x["power"] - y["power"] for x, y in zip(a, b)]}
    per, counts, _ = V.build_baseline([88_300_000], {"RX-A": a, "RX-B": b}, ab)
    assert per[0]["class"] == "QUIET" and abs(per[0]["ab_diff_db"]["median"] - 6.0) < 0.6
    base = {"frequencies": per}
    def run(pa, pb, vad="NOT_VOICE_LIKE"):
        mm = {"RX-A": [{"slot": 100, "hz": 88_300_000, "power": pa}], "RX-B": [{"slot": 100, "hz": 88_300_000, "power": pb}]}
        d = [{"slot": 100, "planned_hz": 88_300_000, "shared_valid": True, "power_diff_db": pa - pb}]
        return V.vpr(d, mm, {100: vad}, base, [])[0]
    assert run(-45.0, -51.0)["outcome"] == "NEGATIVE"                 # the learned offset
    assert run(-37.0, -51.0)["outcome"] == "POSITIVE"                 # +8 dB at RX-A only: differential
    r = run(-37.0, -43.0)
    assert r["outcome"] == "NEGATIVE" and r["common_mode"]             # +8 dB at both: common mode
    assert run(-45.0, -51.0, "VOICE_LIKE")["outcome"] == "POSITIVE"   # voice on a quiet channel
    assert run(-45.0, -51.0, "UNCERTAIN")["outcome"] == "INCONCLUSIVE"


# ------------------------------------------------------------------ 010O: the M4.1 baseline policy
def test_the_m41_baseline_policy_is_declared_pinned_and_matches_the_app():
    d = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "m4_1_baseline_policy.json"), encoding="utf-8"))
    assert d == V.POLICY and V.POLICY_SHA == "6dc1b4ef0531100308880a6f8447bf7c6902912283de56318e7edef939bb3d9a"
    assert d["id"] == "M4.1-BASELINE/1" and d["declared"].startswith("Phase 010O, prospective")
    kt = os.path.join(ROOT, "android", "app", "src", "main", "kotlin", "org", "deltabox", "android", "m4")
    assert "const val MAX_INSUFFICIENT_FRACTION = 0.05" in open(os.path.join(kt, "Baselines.kt"), encoding="utf-8").read()
    assert '"max_age_hours" to 24.0' in open(os.path.join(kt, "Bes.kt"), encoding="utf-8").read()
    m4 = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "m4_ds1_protocol_definition.json"), encoding="utf-8"))
    assert m4["analysis"]["bes_rules"]["max_age_hours"] == d["max_age_hours"]    # the same 24 h, now a refusal


@need_failed
def test_the_failed_010n_bes_is_intact_but_never_an_eligible_baseline():
    r = V.verify(FAILED_BES)
    a = r["baseline_assessment"]
    assert r["analysis_verdict"] == "PASS"                                   # the analysis was derived correctly ...
    assert a["evidence_integrity"]["pass"] is True                           # ... from intact, sealed evidence ...
    assert a["acquisition_validity"]["pass"] is False and a["acquisition_validity"]["dual_verdict"] == "FAIL"
    assert a["acquisition_validity"]["app_status_claimed"] == "COMPLETE"      # the app's own claim is not used
    assert a["frequency_coverage"]["pass"] is False and a["frequency_coverage"]["insufficient"] == 100
    assert a["eligibility"]["pass"] is False and r["verdict"] == "FAIL"        # ... and it is still not a baseline
    assert a["baseline_sha256"] == "502d8abcde2b7a6b82a44a7160e5326b2425890fae3a833d6ba1c0dc77bbd1e4"


@need
@need_failed
def test_an_investigation_against_the_failed_bes_is_rejected():
    r = V.verify(INV, FAILED_BES)
    assert r["verdict"] == "FAIL"
    assert any("referenced baseline not eligible" in p for p in r["problems"])
    assert any("referenced baseline incompatible" in p for p in r["problems"])
    assert r["baseline_assessment"]["baseline_reference_and_seal"] is False


@need
def test_an_investigation_without_a_baseline_is_not_accepted(tmp_path):
    i = str(tmp_path / "I"); shutil.copytree(INV, i)
    r = V.verify(i)
    assert r["verdict"] == "FAIL" and any("no baseline assessed" in p for p in r["problems"])


@need
def test_eligible_compatible_baseline_passes_and_expired_or_mismatched_ones_fail(tmp_path, acquisition_pass):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(BES, b); shutil.copytree(INV, i)
    ok = V.verify(i, b, allow_simulated_baseline=True)
    assert ok["verdict"] == "PASS", ok["problems"]
    assert ok["baseline_assessment"]["eligibility"]["pass"] and ok["baseline_assessment"]["compatibility"]["pass"]
    assert V.verify(i, b)["verdict"] == "FAIL"                                # simulated: only with the explicit test switch

    def manifest_edit(fn):
        p = os.path.join(i, "manifest.json")
        m = json.load(open(p, encoding="utf-8")); fn(m)
        open(p, "w", encoding="utf-8").write(json.dumps(m)); reseal(i)
    from datetime import datetime, timedelta
    started = json.load(open(os.path.join(i, "manifest.json"), encoding="utf-8"))["started"]
    t = datetime.fromisoformat(started.replace("Z", "+00:00"))
    manifest_edit(lambda m: m.update(started=(t + timedelta(hours=25)).isoformat()))
    r = V.verify(i, b, allow_simulated_baseline=True)
    assert r["verdict"] == "FAIL" and any("exceeds 24 h" in x for x in r["baseline_assessment"]["compatibility"]["reasons"])
    manifest_edit(lambda m: m.update(started=(t - timedelta(hours=1)).isoformat()))
    r = V.verify(i, b, allow_simulated_baseline=True)
    assert any("after the investigation started" in x for x in r["baseline_assessment"]["compatibility"]["reasons"])
    manifest_edit(lambda m: m.update(started=started))
    for key, val in (("setup_label", "roof-antenna"), ("gain_tenth_db_rx_b", 197), ("sample_rate", 2_048_000), ("sweep_sha256", "0" * 64)):
        manifest_edit(lambda m: m["analysis"]["fingerprint"].update({key: val}))
        r = V.verify(i, b, allow_simulated_baseline=True)
        assert r["verdict"] == "FAIL" and any(x.startswith(key + ":") for x in r["baseline_assessment"]["compatibility"]["reasons"]), key
        manifest_edit(lambda m: m["analysis"]["fingerprint"].update({key: json.load(open(os.path.join(b, "bes_baseline.json"), encoding="utf-8"))["fingerprint"][key]}))
    assert V.verify(i, b, allow_simulated_baseline=True)["verdict"] == "PASS"


def test_partial_coverage_and_insufficient_frequencies():
    assert V.coverage_layer({"INSUFFICIENT": 5}, 100, [1, 2, 3, 4, 5])["pass"] is True
    c = V.coverage_layer({"INSUFFICIENT": 6}, 100, [])
    assert c["pass"] is False and c["reason"] == "6/100 frequencies INSUFFICIENT (allowed 5%)"
    assert V.coverage_layer({}, 0, [])["pass"] is False
    # an INSUFFICIENT frequency is never scored, even with a large differential change
    base = {"frequencies": [{"hz": 88_300_000, "class": "INSUFFICIENT", "receivers": {}, "ab_diff_db": {"n": 2, "median": 0.0, "spread": 0.1}}]}
    mm = {"RX-A": [{"slot": 7, "hz": 88_300_000, "power": -30.0}], "RX-B": [{"slot": 7, "hz": 88_300_000, "power": -50.0}]}
    d = [{"slot": 7, "planned_hz": 88_300_000, "shared_valid": True, "power_diff_db": 20.0}]
    r = V.vpr(d, mm, {7: "VOICE_LIKE"}, base, [])[0]
    assert r["outcome"] == "INCONCLUSIVE" and r["baseline_class"] == "INSUFFICIENT"


def test_phase4f3_continuous_termination_and_chunked_vad_parity():
    """Kotlin/Python parity for Phase 4F.3 continuous termination eligibility and chunked VAD aggregation."""
    # 1. Chunked VAD aggregation with short TOO_SHORT remainder matches Kotlin VprCalibration.vadHistory
    channels = [88_100_000, 88_300_000]
    rows = [
        {"slot": 0, "window_index": 0, "class": "VOICE_LIKE"},      # slot 0 excluded
        {"slot": 1, "window_index": 0, "class": "VOICE_LIKE"},
        {"slot": 1, "window_index": 1, "class": "TOO_SHORT"},       # short remainder must not overwrite or add visit
        {"slot": 2, "window_index": 0, "class": "SILENT"},
        {"slot": 2, "window_index": 1, "class": "UNCERTAIN"},       # UNCERTAIN beats SILENT
        {"slot": 2, "window_index": 2, "class": "NOT_VOICE_LIKE"},  # UNCERTAIN beats NOT_VOICE_LIKE
        {"slot": 3, "window_index": 0, "class": "TOO_SHORT"},       # only TOO_SHORT -> not counted as analysed
    ]
    hist = V.CAL.vad_history(rows, channels, set())
    assert hist[88_300_000] == {"analysed": 1, "VOICE_LIKE": 1, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 0, "SILENT": 0}
    assert hist[88_100_000] == {"analysed": 1, "VOICE_LIKE": 0, "UNCERTAIN": 1, "NOT_VOICE_LIKE": 0, "SILENT": 0}

    # 2. Continuous BES eligibility parity with BaselineGateV4.kt
    base_checks = {
        "baseline_recomputed_matches": True, "baseline_fingerprint_is_the_session": True,
        "baseline_source_files_are_sealed": True, "baseline_hash_matches_manifest": True,
    }
    acq_ok = {"verdict": "PASS", "verifier": "test", "checks": {
        "seal_covers_every_file": True, "seal_hashes_match": True, "required_files_present": True,
    }}
    seal = {"bes_baseline.json": {"sha256": "a" * 64}}
    per = [{"hz": 88_100_000, "class": "QUIET"}]
    counts = {"QUIET": 1, "INSUFFICIENT": 0}
    base_m = {
        "run_id": "CONT_OK", "simulated": False,
        "protocol": {"id": "M4-BES2", "definition_sha256": V.M4_BES2_SHA},
        "analysis": {"purpose": "BASELINE"},
        "bes_acquisition": {"duration_mode": "CONTINUOUS", "termination_kind": "CONTINUOUS_OPERATOR_STOP"},
        "dual": {"slots_issued": 600, "slots_analysed": 600},
        "sweep": {"RX-A": {"slots_cancelled": 0}, "RX-B": {"slots_cancelled": 1}},
    }
    ok = V.assess_baseline(base_m, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert ok["eligibility"]["pass"] is True, ok["eligibility"]["reasons"]

    # Non-intentional termination fails closed
    bad_tk = dict(base_m, bes_acquisition={"duration_mode": "CONTINUOUS", "termination_kind": "RESOURCE_LIMIT_STOP"})
    r_tk = V.assess_baseline(bad_tk, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_tk["eligibility"]["pass"] is False and any("termination_kind" in x for x in r_tk["eligibility"]["reasons"])

    # Missing slots_issued fails closed
    bad_si = dict(base_m, dual={"slots_issued": None, "slots_analysed": 600})
    r_si = V.assess_baseline(bad_si, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_si["eligibility"]["pass"] is False and any("slots_issued" in x for x in r_si["eligibility"]["reasons"])

    # slots_analysed != slots_issued fails closed
    bad_sa = dict(base_m, dual={"slots_issued": 600, "slots_analysed": 590})
    r_sa = V.assess_baseline(bad_sa, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_sa["eligibility"]["pass"] is False and any("slots_analysed" in x for x in r_sa["eligibility"]["reasons"])

    zero = dict(segments=0, samples=0, duration_ns=0)
    for role in ("RX-A", "RX-B"):
        audio_counts = {"RX-A": zero, "RX-B": zero}
        audio_counts[role] = dict(zero, segments=1)
        lost = dict(base_m, loss_accounting={"audio_history_expiration": audio_counts})
        result = V.assess_baseline(lost, acq_ok, base_checks, counts, per, seal, "a" * 64)
        assert not result["eligibility"]["pass"]
        assert any(f"{role}: audio history" in s for s in result["eligibility"]["reasons"])

    # Excessive slots_cancelled (> 1) fails closed
    bad_cc = dict(base_m, sweep={"RX-A": {"slots_cancelled": 2}, "RX-B": {"slots_cancelled": 0}})
    r_cc = V.assess_baseline(bad_cc, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_cc["eligibility"]["pass"] is False and any("slots_cancelled" in x for x in r_cc["eligibility"]["reasons"])

    # Phase 4F.3 Option B: explicit per_second telemetry overflow fails closed; clean v2 passes
    clean_v2 = dict(base_m, receivers={
        "RX-A": {"delivery_timing": {"schema": "deltabox.delivery_timing/2", "per_second_overflow": {"overflow": False, "capacity": 7500, "max_second_index": 7200, "callbacks": 0, "late": 0}}},
        "RX-B": {"delivery_timing": {"schema": "deltabox.delivery_timing/2", "per_second_overflow": {"overflow": False, "capacity": 7500, "max_second_index": 7200, "callbacks": 0, "late": 0}}},
    })
    r_v2_ok = V.assess_baseline(clean_v2, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_v2_ok["eligibility"]["pass"] is True, r_v2_ok["eligibility"]["reasons"]

    bad_ov = dict(base_m, receivers={
        "RX-A": {"delivery_timing": {"schema": "deltabox.delivery_timing/2", "per_second_overflow": {"overflow": True, "capacity": 7500, "max_second_index": 7505, "callbacks": 12, "late": 1}}},
        "RX-B": {"delivery_timing": {"schema": "deltabox.delivery_timing/2", "per_second_overflow": {"overflow": False, "capacity": 7500, "max_second_index": 7200, "callbacks": 0, "late": 0}}},
    })
    r_ov = V.assess_baseline(bad_ov, acq_ok, base_checks, counts, per, seal, "a" * 64)
    assert r_ov["eligibility"]["pass"] is False and any("per_second delivery telemetry overflowed" in x for x in r_ov["eligibility"]["reasons"])
