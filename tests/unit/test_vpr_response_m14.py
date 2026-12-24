"""011A-M1.4: aggregation m1.4/1 (Q1 and contradictions on fragment_class/2) and response_dossier/1.2.  Unit cases are
built from records; the local cases use the sealed D1+D3 VPR read-only."""
import json
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(__file__))
from vpr_response import aggregate_m14 as A, dossier, evidence, occupancy, schemas, select  # noqa: E402

from test_vpr_response_m11 import M1, VPR, local, vpr  # noqa: E402,F401


def _frag(s, valid=4000):
    return {"slot": s, "audio": {"valid_samples": valid}, "rf": {}}


def _occ(cls, shared=None, occupied=("RX-A", "RX-B"), single=False, chars=()):
    return {"class": cls, "shared_rf": shared, "occupied_receivers": list(occupied), "single_receiver": single,
            "rf_occupied": {"BROADCAST_BEARING": True, "RF_OCCUPIED_UNIDENTIFIED": True, "NOISE_ONLY": False}.get(cls),
            "broadcast_characteristics": [{"kind": k, "receiver": "RX-A"} for k in chars],
            "source_identity": {"status": "NOT VERIFIED"}, "shared_rf_record": {"alignment_ok": True, "lag": -1126, "df_hz": 70.0}}


def _run(rows, health=None):
    """rows: [(slot, occupancy record or None, similarity status)]"""
    ev = {"fragments": [_frag(s) for s, _, _ in rows]}
    sim = {"slots": {s: {"status": st, "score": 0.5, "alignment_uncertainty_ms": "+-16 ms", "lag_difference_ms": 1.0} for s, _, st in rows}}
    occ = {"slots": {s: o for s, o, _ in rows if o is not None}}
    hr = {"version": "receiver_health_rules/1", "slots": {str(s): {"slot_class": (health or {}).get(s, "HEALTHY")} for s, _, _ in rows}}
    return A.layers(ev, {"availability": {"Q1": {"answerable": True, "missing": []}}}, sim, hr, occ)


def test_broadcast_like_correspondence_supports_q1_without_claiming_a_source():
    r = _run([(1, _occ("BROADCAST_BEARING", True, chars=("stereo_pilot",)), "SUPPORTED"),
              (2, _occ("BROADCAST_BEARING", True, chars=("neighbour_digital_sideband",)), "SUPPORTED")])
    q = r["questions_m1_4"]["Q1"]
    assert q["status"] == "SUPPORTED" and q["source_verified"] is False and q["aggregation"] == A.VERSION
    assert all(x["source_identity"] == "NOT VERIFIED" for x in r["fragment_evidence_m1_4"].values())
    assert r["contradictions_m1_4"] == []


def test_shared_rf_alone_is_neither_a_contradiction_nor_a_corroborated_response():
    r = _run([(1, _occ("BROADCAST_BEARING", True, chars=("stereo_pilot",)), "SUPPORTED"),
              (2, _occ("RF_OCCUPIED_UNIDENTIFIED", True, occupied=()), "SUPPORTED")])
    q = r["questions_m1_4"]["Q1"]
    assert r["contradictions_m1_4"] == [] and q["correspondence_carried_by_unidentified_rf"] == [2]
    assert q["status"] == "UNKNOWN" and any("RF present but unidentified" in x for x in q["reasons"])
    assert r["fragment_evidence_m1_4"][2]["labels"] == ["shared_rf_only"]
    assert not r["evidence_matrix_m1_4"]["measured_unusualness"]                   # occupancy is not unusualness


def test_noise_only_correspondence_is_a_contradiction_counted_once():
    r = _run([(1, _occ("BROADCAST_BEARING", True, chars=("stereo_pilot",)), "SUPPORTED"),
              (2, _occ("NOISE_ONLY", False, occupied=()), "SUPPORTED"),
              (3, _occ("NOISE_ONLY", False, occupied=()), "NOT SUPPORTED")])
    assert [c["slot"] for c in r["contradictions_m1_4"]] == [2]
    q = r["questions_m1_4"]["Q1"]
    assert q["noise_expectation"] == {"met": [3], "contradicted": [2], "not_evaluable": []}
    em = r["evidence_matrix_m1_4"]
    assert [u["group"] for u in em["measured_unusualness"]] == ["common_content:slot2"]
    assert set(em["common_content_groups"]) == {"common_content:slot1", "common_content:slot2", "common_content:slot3"}


def test_receiver_health_faults_stay_equipment_findings():
    r = _run([(1, _occ("NOISE_ONLY", False, occupied=()), "SUPPORTED"), (2, _occ("BROADCAST_BEARING", True), "SUPPORTED")],
             health={1: "RECEIVER_FAULT"})
    assert r["contradictions_m1_4"] == []                                          # a fault never becomes an anomaly
    q = r["questions_m1_4"]["Q1"]
    assert q["groups"]["excluded_receiver_health"] == [1] and q["status"] == "SUPPORTED"
    assert any("receiver health (equipment)" in x for x in q["reasons"])


def test_missing_evidence_keeps_unknown_and_insufficient_data():
    r = _run([(1, None, "SUPPORTED")])
    assert r["questions_m1_4"]["Q1"]["status"] == "INSUFFICIENT DATA"
    assert r["questions_m1_4"]["Q1"]["groups"]["occupancy_unavailable"] == [1]
    r = _run([(1, _occ("BROADCAST_BEARING", True), "SUPPORTED"), (2, None, "SUPPORTED")])
    assert r["questions_m1_4"]["Q1"]["status"] == "UNKNOWN"
    r = _run([(1, _occ("BROADCAST_BEARING", True), "INSUFFICIENT DATA")])
    assert r["questions_m1_4"]["Q1"]["status"] == "INSUFFICIENT DATA"
    r = _run([(1, _occ("INDETERMINATE"), "SUPPORTED"), (2, _occ("ACQUISITION_INVALID"), "SUPPORTED")])
    q = r["questions_m1_4"]["Q1"]
    assert q["status"] == "INSUFFICIENT DATA" and q["groups"]["indeterminate"] == [1] and q["groups"]["excluded_acquisition"] == [2]


def test_timing_uncertainty_and_differential_labels_are_carried():
    r = _run([(1, _occ("RF_OCCUPIED_UNIDENTIFIED", False, occupied=("RX-A",), single=True), "UNKNOWN")])
    x = r["fragment_evidence_m1_4"][1]
    assert x["labels"] == ["differential (one receiver)"]
    assert x["timing"]["audio_alignment_uncertainty"] == "+-16 ms" and x["timing"]["iq_lag_samples"] == -1126


def test_definitions_are_versioned_without_touching_earlier_ones():
    assert schemas.DEFINITIONS_M1_4_SHA256 not in (schemas.DEFINITIONS_SHA256, schemas.DEFINITIONS_M1_1_SHA256)
    assert "aggregation m1.4/1" in schemas.DEFINITIONS_M1_4 and "response_dossier/1.2" in schemas.DEFINITIONS_M1_4


# ------------------------------------------------------------------------------------------------ local evidence
@pytest.fixture(scope="module")
def vpr_occ():
    if not os.path.isfile(os.path.join(VPR, "seal.json")):
        pytest.skip("D1 + D3 VPR not present")
    s = evidence.Session(VPR)
    return occupancy.run(s)                      # the noise template needs the session's window slots, as in the CLI


@local
def test_quiet_channel_fragments_on_m1_4(vpr, vpr_occ):
    s, v, sim = vpr
    rows = s.audio_index()
    expected = {55: ("INDETERMINATE", "broadcast_like"), 83: ("INDETERMINATE", "broadcast_like"),
                96: ("NOISE_ONLY", "broadcast_like"), 103: ("NOISE_ONLY", "occupied_unidentified")}
    for slot, (cls1, grp) in expected.items():
        r = [x for x in rows if x["slot"] == slot and x["valid"]]
        ev = select.select(s, r[0]["sample_from"], r[-1]["sample_to"], created_by="ANALYST_DEMONSTRATION")
        old = dossier.build(s, ev, v, sim)
        new = dossier.build(s, ev, v, sim, occupancy=vpr_occ)
        assert old["schema"] == "response_dossier/1.1" and "questions_m1_4" not in old          # history reproduces
        assert new["schema"] == "response_dossier/1.2"
        for k in ("questions", "questions_m1_1", "contradictions"):                              # /1 and /1.1 kept
            assert json.dumps(new[k], sort_keys=True, default=str) == json.dumps(old[k], sort_keys=True, default=str), (slot, k)
        assert new["fragment_classes"][slot]["class"] == cls1
        assert new["fragment_evidence_m1_4"][slot]["group"] == grp
        assert new["contradictions_m1_4"] == []                    # M1.1 contradictions at 96 and 103 are explained by RF


def test_every_status_names_its_proposition_and_voice_is_never_established():
    r = _run([(1, _occ("BROADCAST_BEARING", True, chars=("stereo_pilot",)), "SUPPORTED"),
              (2, _occ("RF_OCCUPIED_UNIDENTIFIED", True, occupied=()), "SUPPORTED")])
    st = r["statements_m1_4"]
    assert set(st) == {"receiver_health", "rf_occupancy", "shared_reception", "broadcast_characteristics",
                       "audio_correspondence", "source_identity", "voice_response"}
    assert all(x["label"].startswith(x["proposition"] + ": ") for x in st.values())       # never a bare status
    assert st["source_identity"]["status"] == "NOT VERIFIED" and st["voice_response"]["status"] == "NOT ESTABLISHED"
    assert st["rf_occupancy"]["status"] == "SUPPORTED" and st["shared_reception"]["status"] == "SUPPORTED"
    assert st["broadcast_characteristics"]["status"].startswith("MIXED")                  # slot 2 has none
    f2 = r["fragment_evidence_m1_4"][2]["statements"]
    assert f2["broadcast_characteristics"]["status"] == "NOT SUPPORTED" and f2["shared_reception"]["status"] == "SUPPORTED"
    q1 = r["questions_m1_4"]["Q1"]["label"]
    assert "NOT VERIFIED" in q1 and "NOT ESTABLISHED" in q1
    h = _run([(1, _occ("NOISE_ONLY", False, occupied=()), "SUPPORTED")], health={1: "RECEIVER_FAULT"})
    assert h["fragment_evidence_m1_4"][1]["statements"]["receiver_health"]["status"] == "NOT SUPPORTED"
    u = _run([(1, None, "UNKNOWN")])
    assert u["fragment_evidence_m1_4"][1]["statements"]["rf_occupancy"]["status"] == "INSUFFICIENT DATA"
