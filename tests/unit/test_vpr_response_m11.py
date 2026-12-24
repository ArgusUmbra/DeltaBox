"""011A-M1.1: fragment classes before comparison, Q1 aggregated by class, contradictions, receiver-health exclusion,
evidence-matrix counting, the response_event/1.1 correction, the adjacent-channel test, backward compatibility with the
sealed M1 dossiers and the four preserved quiet-channel regression cases (slots 55, 83, 96, 103 of the D1 + D3 VPR)."""
import json
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(__file__))
from vpr_response import adjacent, classify, dossier, evidence, rxb_audio, schemas, select, similarity, validate_demod  # noqa: E402
import test_vpr_response as T  # noqa: E402


def frag(slot, bes, ca, cb, vad, valid=100):
    return {"slot": slot, "audio": {"valid_samples": valid, "muted_samples": 0, "valid_sample_ranges": [], "muted_sample_ranges": []},
            "rf": {"vpr_calibrated": {"baseline_class": bes, "measurements": {"a_center_over_floor_db": ca, "b_center_over_floor_db": cb}}},
            "vad_rx_a": vad, "receivers": {}}


# ------------------------------------------------------------------------------------------------ classification
@pytest.mark.parametrize("args,expected", [
    (("OCCUPIED", 20, 18, "VOICE_LIKE"), "BROADCAST_BEARING"),
    (("UNCERTAIN", 12, 11, "NOT_VOICE_LIKE"), "BROADCAST_BEARING"),          # strong on both receivers now
    (("QUIET", 1, 0.5, "NOT_VOICE_LIKE"), "NOISE_ONLY"),
    (("QUIET", 0, 0, "SILENT"), "NOISE_ONLY"),
    (("QUIET", 6, 0, "NOT_VOICE_LIKE"), "INDETERMINATE"),                    # energy now on a BES-quiet channel: not hidden
    (("QUIET", 1, 1, "UNCERTAIN"), "INDETERMINATE"),                          # partly voiced audio on an empty channel
    (("OCCUPIED", 1, 2, "NOT_VOICE_LIKE"), "INDETERMINATE"),                  # station absent now
    (("UNCERTAIN", 5, 5, "NOT_VOICE_LIKE"), "INDETERMINATE"),
    ((None, 20, 20, "VOICE_LIKE"), "INDETERMINATE"),                          # missing baseline class
    (("OCCUPIED", None, 20, "VOICE_LIKE"), "INDETERMINATE"),                  # missing measurement
])
def test_fragment_classes_use_existing_thresholds_and_never_similarity(args, expected):
    c = classify.classify(frag(1, *args))
    assert c["class"] == expected and c["reasons"]
    assert classify.OCCUPIED_DB == 10.0 and classify.QUIET_DB == 3.0           # bes_rules/1 values, unchanged


def _sim(statuses):
    return {"version": "test", "slots": {s: {"status": st, "score": {"SUPPORTED": 0.9, "NOT SUPPORTED": 0.05, "UNKNOWN": 0.15}.get(st)}
                                         for s, st in statuses.items()}}


def _layers(frags, statuses, health=None):
    ev = {"fragments": frags, "n_slots": len(frags), "frequencies_hz": []}
    hr = {"version": "receiver_health_rules/1", "slots": {str(s): {"slot_class": c, "RX-A": {"flags": []}, "RX-B": {"flags": []}}
                                                          for s, c in (health or {}).items()}} if health is not None else None
    return dossier.m1_1_layers(ev, {"audio_statement": {"unknown": []}}, _sim(statuses), hr, None)


def test_noise_only_fragment_no_longer_decides_the_broadcast_question():
    fr = [frag(60, "OCCUPIED", 20, 20, "VOICE_LIKE"), frag(61, "OCCUPIED", 22, 21, "UNCERTAIN"), frag(63, "QUIET", 0, 0, "NOT_VOICE_LIKE")]
    L = _layers(fr, {60: "SUPPORTED", 61: "SUPPORTED", 63: "NOT SUPPORTED"})
    q1 = L["questions_m1_1"]["Q1"]
    assert q1["status"] == "SUPPORTED" and q1["noise_expectation"]["met"] == [63]
    assert [x["slot"] for x in q1["noise_only_fragments"]] == [63] and q1["noise_only_fragments"][0]["score"] == 0.05   # kept


def test_matching_audio_on_a_noise_only_fragment_is_a_contradiction():
    fr = [frag(60, "OCCUPIED", 20, 20, "VOICE_LIKE"), frag(96, "QUIET", 0.6, -0.3, "NOT_VOICE_LIKE")]
    L = _layers(fr, {60: "SUPPORTED", 96: "SUPPORTED"})
    assert [c["slot"] for c in L["contradictions"]] == [96] and "investigate" in L["contradictions"][0]["why"]
    assert "CONTRADICTION" in " ".join(L["questions_m1_1"]["Q1"]["reasons"])


def test_indeterminate_fragments_leave_the_event_unresolved():
    fr = [frag(60, "OCCUPIED", 20, 20, "VOICE_LIKE"), frag(62, "UNCERTAIN", 5, 5, "NOT_VOICE_LIKE")]
    q1 = _layers(fr, {60: "SUPPORTED", 62: "SUPPORTED"})["questions_m1_1"]["Q1"]
    assert q1["status"] == "UNKNOWN" and [x["slot"] for x in q1["indeterminate_fragments"]] == [62]
    q1 = _layers([frag(55, "QUIET", -6, -2, "UNCERTAIN")], {55: "SUPPORTED"})["questions_m1_1"]["Q1"]
    assert q1["status"] == "INSUFFICIENT DATA" and "INDETERMINATE" in " ".join(q1["reasons"])


def test_receiver_fault_never_corroborates():
    fr = [frag(60, "OCCUPIED", 20, 20, "VOICE_LIKE"), frag(61, "OCCUPIED", 20, 20, "VOICE_LIKE")]
    L = _layers(fr, {60: "SUPPORTED", 61: "NOT SUPPORTED"}, health={60: "HEALTHY", 61: "RECEIVER_FAULT"})
    q1 = L["questions_m1_1"]["Q1"]
    assert q1["status"] == "SUPPORTED" and [x["slot"] for x in q1["excluded_receiver_health"]] == [61]
    assert L["questions_m1_1"]["Q6"]["status"] == "SUPPORTED"          # the fault is reported as a fault, nothing more


def test_evidence_matrix_counts_one_root_cause_once():
    ev = {"fragments": [frag(4, "OCCUPIED", 20, 20, "VOICE_LIKE"), frag(5, "OCCUPIED", 20, 20, "VOICE_LIKE")], "n_slots": 2, "frequencies_hz": []}
    g = "equipment:RX-B:slot4"
    hr = {"slots": {"4": {"slot_class": "RECEIVER_FAULT", "RX-B": {"flags": [("RECEIVER_FAULT", "DH-1 DEAF_DWELL", g),
                                                                              ("RECEIVER_FAULT", "unexpected divider corroborated", g)]}},
                    "5": {"slot_class": "HEALTHY"}}}
    m = dossier.evidence_matrix(ev, {"audio_statement": {"unknown": []}, "availability": {}, "false_positive_assessments": {}},
                                {"status": "UNKNOWN"}, {"status": "SUPPORTED"}, {4: {}, 5: {}}, hr)
    groups = {x["group"]: x for x in m["evidence_quality"]["root_cause_groups"]}
    assert m["status"] == "UNSCORED" and len([k for k in groups if k.startswith("equipment")]) == 1
    assert len(groups[g]["also_triggers"]) == 1 and "playback:L3/L4" in groups


# ------------------------------------------------------------------------------------------------ schema correction
def test_response_event_1_1_accepts_analyst_demonstration_and_rejects_unknown_values(tmp_path):
    s = evidence.Session(T.build_session(str(tmp_path / "s")))
    ev = select.select(s, 0, 2000, created_by="ANALYST_DEMONSTRATION")
    assert ev["schema"] == "response_event/1.1" and "ANALYST_DEMONSTRATION" in schemas.CREATED_BY
    with pytest.raises(ValueError):
        select.select(s, 0, 2000, created_by="SOMETHING_ELSE")


def test_m1_definitions_are_unchanged_and_m1_1_is_versioned_separately():
    assert schemas.DEFINITIONS_SHA256 == "9f9f637b3d74f276cf0487b01b2d27090ec06399b8b46f5d02663ad3c7724e5e"   # as sealed in M1
    assert "ANALYST_DEMONSTRATION" not in schemas.DEFINITIONS["response_event/1"]["fields"]["created_by"]
    assert "ANALYST_DEMONSTRATION" in schemas.DEFINITIONS_M1_1["response_event/1.1"]["fields"]["created_by"]
    assert schemas.DEFINITIONS_M1_1_SHA256 != schemas.DEFINITIONS_SHA256


# ------------------------------------------------------------------------------------------------ adjacent channel
GEOM = {"RATE": 1_024_000, "SB": 204_800, "EXCL": 32_768, "SLOTS": 24, "IQ_SLOTS": 22, "LEAK_HZ": 120_000}


@pytest.fixture(scope="module")
def leak_session(tmp_path_factory):
    """the app's real geometry (1.024 MS/s, channels 200 kHz apart): slot 8 has an empty centre and an off-grid modulated
    carrier 120 kHz away, inside the transition band of the centre channel filter AND inside the +200 kHz channel's
    passband, so its audio genuinely reaches both.  (A carrier exactly on the +200 kHz grid channel is in the stop band of
    the centre filter: an empty centre then demodulates its own noise, which the test correctly reports as NOT SUPPORTED.)"""
    saved = {k: getattr(T, k) for k in GEOM}
    try:
        for k, v in GEOM.items():
            setattr(T, k, v)
        d = str(tmp_path_factory.mktemp("adj") / "s")
        T.build_session(d, leak={8})
        return evidence.Session(d)
    finally:
        for k, v in saved.items():
            setattr(T, k, v)


def test_adjacent_channel_test_detects_real_leakage_and_not_ordinary_broadcast(leak_session):
    s = leak_session
    a = adjacent.run(s, list(range(GEOM["IQ_SLOTS"])))                        # the declared offsets: +-200, +-400 kHz
    assert a["fragments"][8]["v1_1"]["status"] == "SUPPORTED"                 # centre audio = the off-grid carrier's audio
    broad = [k for k in range(GEOM["IQ_SLOTS"]) if k not in T.QUIET and k != 8]
    assert sum(a["fragments"][k]["v1_1"]["status"] == "SUPPORTED" for k in broad) == 0
    r = a["roles"]["RX-A"]
    assert r["null_best_of_offsets"]["median"] >= r["null"]["median"]          # the best-of-offsets null is the fair one


def test_adjacent_channel_test_needs_iq(leak_session):
    a = adjacent.run(leak_session, [23])                                     # IQ ends after slot 21
    assert a["fragments"][23]["status"] == "INSUFFICIENT DATA"


# ------------------------------------------------------------------------------------------------ local evidence
VPR = os.path.join(PROCESSED_ROOT, "phase8_task010w_rxb_deaf_dwell", "vpr_d1d3", "transfer", "20261112_000006_android_m4_inv")
M1 = os.path.join(PROCESSED_ROOT, "phase9_task011a_m1", "vpr_20261112_000006")
local = pytest.mark.skipif(not (os.path.isfile(os.path.join(VPR, "seal.json")) and os.path.isdir(M1)), reason="D1 + D3 VPR / M1 outputs not present")


@pytest.fixture(scope="module")
def vpr(tmp_path_factory):
    s = evidence.Session(VPR)
    v = validate_demod.validate(s)
    out = str(tmp_path_factory.mktemp("vpr") / "o"); os.makedirs(out)
    rxb_audio.derive(s, v, out)
    return s, v, similarity.compare(s, rxb_audio.load_derived(out))


@local
def test_m1_dossiers_are_reproduced_under_the_m1_1_code(vpr):
    s, v, sim = vpr
    for f in os.listdir(os.path.join(M1, "dossiers")):
        old = json.load(open(os.path.join(M1, "dossiers", f)))
        sel = old["event"]["selection"]
        new = dossier.build(s, select.select(s, sel["sample_from"], sel["sample_to"], created_by="ANALYST_DEMONSTRATION"), v, sim,
                            dossier.health(VPR, os.path.join(os.path.dirname(VPR), "..", "..", "bes_d1d3", "transfer", "20261112_000005_android_m4_bes")))
        assert {k: x["status"] for k, x in new["questions"].items()} == {k: x["status"] for k, x in old["questions"].items()}, f
        assert {k: x["status"] for k, x in new["false_positive_assessments"].items()} == \
               {k: x["status"] for k, x in old["false_positive_assessments"].items()}, f


@local
def test_preserved_quiet_channel_regression_cases(vpr):
    s, v, sim = vpr
    expected = {55: "INDETERMINATE", 83: "INDETERMINATE", 96: "NOISE_ONLY", 103: "NOISE_ONLY"}
    rows = s.audio_index()
    for slot, cls in expected.items():
        r = [x for x in rows if x["slot"] == slot and x["valid"]]
        ev = select.select(s, r[0]["sample_from"], r[-1]["sample_to"], created_by="ANALYST_DEMONSTRATION")
        d = dossier.build(s, ev, v, sim)
        assert d["fragment_classes"][slot]["class"] == cls, slot
        assert d["questions"]["Q1"]["status"] == "SUPPORTED"                  # the m1/1 result is preserved as it was
        assert sim["slots"][slot]["score"] > sim["null"]["p99"]               # the original measurement is kept
        if cls == "NOISE_ONLY":
            assert [c["slot"] for c in d["contradictions"]] == [slot]          # surfaced, never absorbed
        assert d["questions_m1_1"]["Q1"]["status"] == "INSUFFICIENT DATA"      # no broadcast-bearing fragment to decide on


def test_a_strong_station_on_the_neighbouring_grid_channel_does_not_leak_its_audio(tmp_path):
    """documents the demodulator behaviour behind the hardware result: an empty centre channel next to a strong carrier
    exactly 200 kHz away demodulates its own noise (the carrier is in the 31-tap filter's stop band)"""
    geom = dict(GEOM, LEAK_HZ=200_000)
    saved = {k: getattr(T, k) for k in geom}
    try:
        for k, v in geom.items():
            setattr(T, k, v)
        s = evidence.Session(T.build_session(str(tmp_path / "s"), leak={8}))
    finally:
        for k, v in saved.items():
            setattr(T, k, v)
    a = adjacent.run(s, list(range(geom["IQ_SLOTS"])))
    assert a["fragments"][8]["v1_1"]["status"] != "SUPPORTED"
