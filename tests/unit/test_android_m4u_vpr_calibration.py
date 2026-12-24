"""010U: the VPR calibration layer (deltabox.vpr_calibration/1, and /2 from 4F.4A-M1).

- **Kotlin-recorded layer:** the exported Kotlin investigation fixture's calibrated slots and groups are recomputed
  exactly by the verifier.
- **Tampering:** a changed calibrated record fails the named check.
- **Reference implementation:** synthetic controls (scripts/m4_vpr_calibration.py).
- **Historical evidence:** the first hardware VPR control (010T) keeps its verdict, and its offline replay explains all 11
  vpr_rules/1 positives.
"""
import hashlib
import importlib.util
import json
import math
import os
import random
import shutil

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()


def _load(name, f):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


V = _load("verify_m4_u", "verify_android_m4_session.py")
C = _load("m4_vpr_calibration_u", "m4_vpr_calibration.py")
FX = os.path.join(ROOT, "android", ".build-guard", "fixture_m21")
BES, INV = os.path.join(FX, "FIXTURE_M4_BES"), os.path.join(FX, "FIXTURE_M4_INV")
# 4F.4A-M1: fixtures recorded by the version 2 layer, exported beside (never over) the version 1 fixtures above
FX2 = os.path.join(ROOT, "android", ".build-guard", "p4f4a_m1_39", "fixtures")
need2 = pytest.mark.skipif(not os.path.isfile(os.path.join(FX2, "FIXTURE_M4X_INV", "vpr_calibrated.jsonl")),
                           reason="Kotlin 4F.4A-M1 fixtures not exported (DELTABOX_FIXTURE_OUT)")
need = pytest.mark.skipif(not os.path.isfile(os.path.join(INV, "vpr_calibrated.jsonl")),
                          reason="Kotlin M4 fixtures with the calibration layer not exported (DELTABOX_FIXTURE_OUT)")
P = os.path.join(PROCESSED_ROOT)
T010 = os.path.join(P, "phase8_task010t_vpr_first", "20261111_000001_android_m4_inv")
R010 = os.path.join(P, "phase8_task010r_m42_bes_hw", "transfer", "20261110_000008_android_m4_bes")
need_hw = pytest.mark.skipif(not (os.path.isfile(os.path.join(T010, "seal.json")) and os.path.isfile(os.path.join(R010, "seal.json"))),
                             reason="010T/010R hardware evidence not present")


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


# ------------------------------------------------------------------ Kotlin-recorded layer
@pytest.mark.parametrize("fx,version", [pytest.param(FX, C.VERSION_1, marks=need), pytest.param(FX2, C.VERSION, marks=need2)])
def test_kotlin_recorded_calibration_is_recomputed_exactly(tmp_path, fx, version):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(os.path.join(fx, "FIXTURE_M4_BES"), b); shutil.copytree(os.path.join(fx, "FIXTURE_M4_INV"), i)
    r = V.verify(i, b)
    assert r["analysis_verdict"] == "PASS", r["problems"]
    assert r["analysis_checks"]["vpr_calibration_recomputed_matches"] is True
    assert r["analysis_checks"]["vpr_calibration_audio_history_authentic"] is True
    assert r["info"]["vpr_calibration"]["source"] == "recorded and recomputed"
    m = json.load(open(os.path.join(i, "manifest.json"), encoding="utf-8"))
    cal = m["analysis"]["vpr_calibration"]
    assert cal["version"] == version and cal["rules"] == C.RULES_BY_VERSION[version]          # the Kotlin rules are the reference's, verbatim
    assert m["analysis"]["vpr"]["rules"] == "deltabox.vpr_rules/1"          # the protocol-defined layer is unchanged
    assert m["analysis"]["dce"]["delta_index"] == "DISABLED"
    seal = json.load(open(os.path.join(i, "seal.json"), encoding="utf-8"))["covers"]
    assert "vpr_calibrated.jsonl" in seal and "vpr_groups.jsonl" in seal


@need
@pytest.mark.parametrize("edit", [
    lambda d: edit_lines(d, "vpr_calibrated.jsonl", lambda r: r[3].update(classification="RF_DIFFERENTIAL_LOCAL")),
    lambda d: edit_lines(d, "vpr_calibrated.jsonl", lambda r: r[5].update(outcome="POSITIVE")),
    lambda d: edit_lines(d, "vpr_calibrated.jsonl", lambda r: r.pop()),
])
def test_a_tampered_calibrated_record_fails(tmp_path, edit):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(BES, b); shutil.copytree(INV, i)
    edit(i)
    reseal(i)
    r = V.verify(i, b)
    assert r["analysis_checks"]["vpr_calibration_recomputed_matches"] is False and r["verdict"] == "FAIL"


# ------------------------------------------------------------------ reference implementation, synthetic controls
CH = [88_100_000 + k * 200_000 for k in range(100)]
QUIET = {10, 20, 30, 45, 56, 62, 80}


def _session(cycles, seed, sigma=0.25):
    rnd = random.Random(seed)
    a, b, vad = {}, {}, {}
    for c in range(cycles):
        for i, hz in enumerate(CH):
            s = c * 100 + i
            if s == 0:
                continue
            lvl = -40.0 if i in QUIET else -26.0 - i % 7
            co = 0.5 if i in QUIET else 12.0 + i % 5
            a[s] = {"slot": s, "hz": hz, "power": lvl + rnd.gauss(0, sigma), "floor": -75.0, "cof": co + rnd.gauss(0, sigma)}
            b[s] = {"slot": s, "hz": hz, "power": lvl + 2 + rnd.gauss(0, sigma), "floor": -75.0, "cof": co + 0.5 + rnd.gauss(0, sigma)}
            vad[s] = "NOT_VOICE_LIKE" if i in QUIET else "UNCERTAIN"
    return a, b, vad


def _dual(a, b):
    return [{"slot": s, "planned_hz": a[s]["hz"], "shared_valid": True, "invalid_reason": None, "power_diff_db": a[s]["power"] - b[s]["power"]}
            for s in sorted(a)]


def _baseline():
    a, b, _ = _session(9, 1)
    ab = {}
    for d in _dual(a, b):
        ab.setdefault(d["planned_hz"], []).append(d["power_diff_db"])
    per, counts, floors = V.build_baseline(CH, {"RX-A": list(a.values()), "RX-B": list(b.values())}, ab)
    return {"frequencies": per, "class_counts": counts}


BASE = _baseline()
CLEAN = {hz: {"analysed": 9, "VOICE_LIKE": 0, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 9, "SILENT": 0} for hz in CH}


def _run(a, b, vad, hist=CLEAN):
    return C.calibrate(_dual(a, b), {"RX-A": a, "RX-B": b}, vad, BASE, [], CH, 1_024_000, hist)


def _emit(a, i0, x, passes=None):
    hz0 = CH[i0]
    for s, m in a.items():
        p = s // 100
        if (passes is None or p in passes) and abs(m["hz"] - hz0) < 512_000:
            p0 = a.get(p * 100 + i0, m)["power"]
            new = 10 * math.log10(10 ** (m["power"] / 10) + 10 ** (p0 / 10) * (10 ** (x / 10) - 1))
            if m["hz"] == hz0:
                m["cof"] += new - m["power"]
            m["power"] = new


def test_noise_only_sessions_have_no_calibrated_positive():
    for seed in range(100, 110):
        a, b, vad = _session(3, seed)
        assert _run(a, b, vad)[2]["outcomes"]["POSITIVE"] == 0


def test_a_persistent_narrow_emission_is_detected_high_and_a_single_visit_low():
    a, b, vad = _session(3, 7); _emit(a, 30, 8.0)
    sl = [x for x in _run(a, b, vad)[0] if x["hz"] == CH[30]]
    assert [x["classification"] for x in sl] == ["RF_DIFFERENTIAL_LOCAL"] * 3 and {x["confidence"] for x in sl} == {"HIGH"}
    a, b, vad = _session(3, 8); _emit(a, 45, 10.0, {1})
    sl = [x for x in _run(a, b, vad)[0] if x["hz"] == CH[45]]
    assert [x["outcome"] for x in sl] == ["NEGATIVE", "POSITIVE", "NEGATIVE"] and sl[1]["confidence"] == "LOW"


def test_band_wide_and_common_mode_changes_are_not_positive():
    a, b, vad = _session(3, 9)
    for m in b.values():
        if CH.index(m["hz"]) in range(40, 61):
            m["power"] -= 5.0
    sl, g, sm = _run(a, b, vad)
    assert sm["outcomes"]["POSITIVE"] == 0 and sm["groups_by_type"]["BAND_WIDE"] >= 1
    assert sm["explained_candidates"] > 10


def test_speech_history_and_rf_support():
    def speech(hist, rise=0.0):
        a, b, vad = _session(3, 12)
        for p in range(3):
            vad[p * 100 + 10] = "VOICE_LIKE"
            a[p * 100 + 10]["cof"] += rise
        return [x for x in _run(a, b, vad, hist)[0] if x["hz"] == CH[10]]
    voiced = dict(CLEAN); voiced[CH[10]] = {"analysed": 9, "VOICE_LIKE": 0, "UNCERTAIN": 3, "NOT_VOICE_LIKE": 6, "SILENT": 0}
    assert {x["classification"] for x in speech(CLEAN)} == {"SPEECH_ON_QUIET_CHANNEL"}
    assert {x["classification"] for x in speech(voiced)} == {"SPEECH_LIKE_CONTENT_IN_BASELINE"}
    assert {x["classification"] for x in speech(None)} == {"SPEECH_HISTORY_UNAVAILABLE"}
    assert {x["classification"] for x in speech(voiced, 8.0)} == {"SPEECH_WITH_RF_SUPPORT"}


def test_upper_factor_and_footprint():
    assert abs(C.upper_factor(9) - 3.06) < 0.01 and C.upper_factor(1) is None
    assert C.footprint(CH, 1_024_000) == (5, 200_000)


# ------------------------------------------------------------------ historical hardware evidence (read-only)
@need_hw
def test_010t_verdict_is_unchanged_and_its_offline_replay_explains_every_v1_positive():
    r = V.verify(T010, R010)
    assert r["verdict"] == "PASS" and r["analysis_verdict"] == "PASS"
    assert "vpr_calibration_recomputed_matches" not in r["analysis_checks"]   # the session predates the layer
    assert r["info"]["vpr_outcomes"]["POSITIVE"] == 11                       # the recorded vpr_rules/1 result stands
    cal = r["info"]["vpr_calibration"]
    assert cal["source"].startswith("offline replay only") and cal["audio_history"] == "authenticated by the baseline model"
    assert cal["outcomes"] == {"POSITIVE": 0, "NEGATIVE": 284, "INCONCLUSIVE": 15}
    assert cal["explained_candidates"] == 11


# ------------------------------------------------------------------ 4F.4A-M1: acquisition-excluded baseline visits
def _excl(slots, **kw):
    return {"acquisition_exclusions": {"schema": "deltabox.bes_acquisition_exclusions/1", "excluded_slot_count": len(slots),
                                       "excluded_slots": {str(s): ["RX-B: late_callback_second_1 (> 30.0 ms)"] for s in slots}, **kw}}


def test_excluded_visits_are_removed_from_history_hand_written_counts():
    rows = [{"slot": s, "class": c} for s, c in [(0, "VOICE_LIKE"), (1, "SILENT"), (1, "VOICE_LIKE"), (2, "SILENT"), (3, "NOT_VOICE_LIKE"),
                                                 (4, "UNCERTAIN"), (5, "SILENT"), (7, "SILENT"), (9, "SILENT")]]
    two = [88_100_000, 88_300_000]
    assert C.vad_history(rows, two, set())[88_300_000] == {"analysed": 5, "VOICE_LIKE": 1, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 1, "SILENT": 3}
    ex = C.excluded_slots(_excl([1, 4]))
    h = C.vad_history(rows, two, ex)
    assert h[88_300_000] == {"analysed": 4, "VOICE_LIKE": 0, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 1, "SILENT": 3}
    assert h[88_100_000] == {"analysed": 1, "VOICE_LIKE": 0, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 0, "SILENT": 1}
    assert C.exclusion_summary(rows, ex) == {"model_excluded_slots": 2, "analysed_visits_removed": 2}


def test_malformed_exclusions_are_refused_and_absent_ones_mean_none():
    assert C.excluded_slots(None) == C.excluded_slots({}) == C.excluded_slots(_excl([])) == set()
    ok = _excl([1])["acquisition_exclusions"]
    for bad in (3, None, {}, {**ok, "schema": "x"}, {**ok, "excluded_slot_count": 2}, {**ok, "excluded_slots": {"one": ["r"]}},
                {**ok, "excluded_slots": {"1": []}}, {**ok, "excluded_slots": {"-1": ["r"]}},
                {**ok, "excluded_slot_count": 2, "excluded_slots": {"1": ["r"], "01": ["r"]}}):
        assert C.excluded_slots({"acquisition_exclusions": bad}) is None, bad
    assert C.excluded_slots({"coverage_summary": {"excluded_slots_total": 6}}) is None


def test_version_2_changes_no_rule_of_version_1():
    assert {k: v for k, v in C.RULES.items() if k not in ("version", "speech_history_exclusions")} == \
        {k: v for k, v in C.RULES_1.items() if k != "version"}


@pytest.fixture
def excluded_pair(tmp_path):
    b, i = str(tmp_path / "B"), str(tmp_path / "I")
    shutil.copytree(os.path.join(FX2, "FIXTURE_M4X_BES"), b); shutil.copytree(os.path.join(FX2, "FIXTURE_M4X_INV"), i)
    reseal(b)
    return b, i


@need2
def test_kotlin_recorded_history_exclusions_are_recomputed(excluded_pair):
    b, i = excluded_pair
    r = V.verify(i, b)
    for k in ("vpr_calibration_recomputed_matches", "vpr_calibration_audio_history_authentic", "vpr_calibration_history_exclusions_match",
              "baseline_reference_and_seal"):
        assert r["analysis_checks"][k] is True, (k, r["problems"])
    cal = json.load(open(os.path.join(i, "manifest.json"), encoding="utf-8"))["analysis"]["vpr_calibration"]
    assert cal["audio_history_exclusions"]["model_excluded_slots"] == 3 and cal["audio_history_exclusions"]["analysed_visits_removed"] >= 1


@need2
@pytest.mark.parametrize("edit", [
    lambda c: c.update(version="deltabox.vpr_calibration/9"),
    lambda c: c.update(audio_history_exclusions={"model_excluded_slots": 0, "analysed_visits_removed": 0}),
    lambda c: c["rules"].update(z_threshold=3.0),
])
def test_a_misstated_version_exclusion_or_rule_fails(excluded_pair, edit):
    b, i = excluded_pair
    p = os.path.join(i, "manifest.json")
    m = json.load(open(p, encoding="utf-8")); edit(m["analysis"]["vpr_calibration"])
    json.dump(m, open(p, "w", encoding="utf-8"))
    reseal(i)
    r = V.verify(i, b)
    assert r["analysis_checks"]["vpr_calibration_history_exclusions_match"] is False and r["verdict"] == "FAIL"


@need2
def test_history_that_ignores_exclusions_is_detected(excluded_pair):
    """the original defect, reintroduced into a recorded version 2 result"""
    b, i = excluded_pair
    model = json.load(open(os.path.join(b, "bes_baseline.json"), encoding="utf-8"))
    ch = [f["hz"] for f in model["frequencies"]]
    old = C.vad_history([json.loads(x) for x in open(os.path.join(b, "vad_slots.jsonl"), encoding="utf-8") if x.strip()], ch, set())
    edit_lines(i, "vpr_calibrated.jsonl", lambda rs: [r.update(audio_history=old[r["hz"]]) for r in rs if r.get("audio_history")])
    reseal(i)
    assert V.verify(i, b)["analysis_checks"]["vpr_calibration_history_exclusions_match"] is False
