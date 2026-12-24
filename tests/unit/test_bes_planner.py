"""011A-M1.5 design prototype: bes_plan/1 scan plans, expected coverage and the actual coverage of a sealed session."""
import os
import statistics
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import bes_planner as B  # noqa: E402

BES = os.path.join(PROCESSED_ROOT, "phase8_task010w_rxb_deaf_dwell", "bes_d1d3", "transfer", "20261112_000005_android_m4_bes")


def test_quick_survey_is_the_unchanged_legacy_preset():
    p = B.plan("QUICK_SURVEY")
    assert len(p["slots"]) == 900
    assert all(hz == 88_100_000 + 200_000 * (k % 100) and start == k * 200 and d == 200 for k, hz, start, d, _ in p["slots"])
    e = B.expected(p)
    assert e["grade"] == "VALIDATED" and e["warnings"] == [] and e["coverage"]["fraction"] == 1.0
    assert {x["visits"] for x in e["per_channel"].values()} == {9}
    with pytest.raises(ValueError):
        B.plan("QUICK_SURVEY", dwell_ms=300)                       # the legacy preset cannot be altered


def test_coverage_shortfall_is_warned():
    e = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=20_000, stream_ms=420_000), requested=B.BAND)
    assert e["coverage"]["covered"] == 21 and e["coverage"]["requested"] == 100
    assert any("79 of 100 requested channels get no dwell" in w for w in e["warnings"])


def test_no_artificial_maximum_only_grading():
    e = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=3_600_000))
    assert e["grade"] == "PROVISIONAL" and e["coverage"]["baseline_eligible"] == 100
    e = B.expected(B.plan("DEEP", channels=B.BAND, dwell_ms=60_000, repeats=2))
    assert e["grade"] == "PROVISIONAL" and e["stream_s"] == 12_000


def test_dwell_below_the_measured_retune_exclusion_is_blocked():
    assert B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=100, stream_ms=180_000))["grade"] == "BLOCKED"
    assert B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=150, stream_ms=180_000))["grade"] == "PROVISIONAL"


def test_coverage_first_and_depth_first_revisit_spacing():
    cf = B.expected(B.plan("MANUAL", channels=B.BAND[:10], dwell_ms=200, stream_ms=20_000))["per_channel"]
    df = B.expected(B.plan("MANUAL", channels=B.BAND[:10], dwell_ms=200, stream_ms=20_000, revisit="depth_first"))["per_channel"]
    assert all(x["visits"] == 10 for x in cf.values()) and all(x["visits"] == 10 for x in df.values())
    assert all(x["revisit_gap_ms"]["median"] == 2_000 for x in cf.values())
    assert all(x["revisit_gap_ms"]["median"] == 200 for x in df.values())


def test_hybrid_runs_the_survey_then_the_deep_phase():
    p = B.plan("HYBRID", survey_ms=20_000, deep_channels=[B.BAND[3], B.BAND[7]], deep_dwell_ms=20_000)
    ph = [s[4] for s in p["slots"]]
    assert ph == ["survey"] * 100 + ["deep"] * 2
    assert p["slots"][100][2] == 20_000 and p["slots"][101][2] == 40_000          # contiguous timeline


def test_plan_identity_and_ordering():
    a = B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=60_000)
    assert a["plan_sha256"] == B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=60_000)["plan_sha256"]
    assert a["plan_sha256"] != B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=60_200)["plan_sha256"]
    s1 = B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=20_000, order="shuffled", seed=7)
    assert [x[1] for x in s1["slots"]] == [x[1] for x in B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=20_000,
                                                               order="shuffled", seed=7)["slots"]]
    il = [x[1] for x in B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=20_000, order="interleaved")["slots"]]
    assert sorted(il) == B.BAND and all(abs(a - b) > 200_000 for a, b in zip(il, il[1:]))


@pytest.mark.skipif(not os.path.isfile(os.path.join(BES, "seal.json")), reason="D1 + D3 BES not present")
def test_actual_coverage_of_the_sealed_bes_matches_the_expectation():
    e = B.expected(B.plan("QUICK_SURVEY"))
    a = B.actual(BES)
    for r in ("RX-A", "RX-B"):
        per = a["per_receiver"][r]
        assert {per[hz]["visits"] for hz in B.BAND} == {9}
        usable = statistics.median(per[hz]["usable_ms"] / max(per[hz]["ok"], 1) for hz in B.BAND)
        exp = e["per_channel"][B.BAND[0]]["usable_ms_expected"] / 9
        assert abs(usable - exp) / exp < 0.15, (r, usable, exp)
        assert statistics.median(per[hz]["revisit_gap_ms"]["median"] for hz in B.BAND) == pytest.approx(20_000, abs=50)


VPR = os.path.join(PROCESSED_ROOT, "phase8_task010w_rxb_deaf_dwell", "vpr_d1d3", "transfer", "20261112_000006_android_m4_inv")
KEYS = {"rate": 1_024_000, "gain_a": 37, "gain_b": 37, "fft": 1024, "settle_ms": 10, "dwell_class": "survey"}


def test_seven_minutes_with_twenty_second_dwells():
    e = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=20_000, stream_ms=420_000), requested=B.BAND)
    assert e["grade"] == "PROVISIONAL" and e["slots"] == 21 and e["stream_s"] == 420
    assert e["coverage"]["covered"] == 21 and e["coverage"]["baseline_eligible"] == 0
    got = [x for x in e["per_channel"].values() if x["visits"]]
    assert all(x["usable_ms_expected"] == 20_000 - 74 and x["separated_visits"] == 1 for x in got)
    assert any("dwell 20000 ms is outside" in w for w in e["warnings"]) and any("420 s is outside" in w for w in e["warnings"])


def test_frequency_subset_covers_only_what_was_asked():
    sub = B.BAND[10:20]
    e = B.expected(B.plan("MANUAL", channels=sub, dwell_ms=200, stream_ms=60_000))
    assert e["coverage"] == {"requested": 10, "covered": 10, "fraction": 1.0, "baseline_eligible": 10}
    assert set(e["per_channel"]) == set(sub) and all(x["visits"] == 30 for x in e["per_channel"].values())
    e = B.expected(B.plan("MANUAL", channels=sub, dwell_ms=200, stream_ms=60_000), requested=B.BAND)
    assert e["coverage"]["covered"] == 10 and any("90 of 100 requested channels get no dwell" in w for w in e["warnings"])


def test_multiple_revisits_and_contiguous_dwells_count_once():
    ch = B.BAND[:5]
    cf = B.expected(B.plan("DEEP", channels=ch, dwell_ms=20_000, repeats=3))
    df = B.expected(B.plan("DEEP", channels=ch, dwell_ms=20_000, repeats=3, revisit="depth_first"))
    assert all(x["visits"] == 3 and x["separated_visits"] == 3 for x in cf["per_channel"].values())
    assert all(x["visits"] == 3 and x["separated_visits"] == 1 for x in df["per_channel"].values())
    assert any("count as 5 separated observations (provisional 1 s heuristic), not 15" in w for w in df["warnings"])
    dm = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=420_000, revisit="depth_first"))
    assert dm["coverage"]["baseline_eligible"] == 0                       # 21 back-to-back dwells are one observation
    cm = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=420_000))
    assert cm["coverage"]["baseline_eligible"] == 100


def test_plans_exceeding_available_storage_are_blocked():
    pl = B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=3_600_000)
    ok = B.expected(pl, free_mb=100_000)
    assert ok["grade"] == "PROVISIONAL"
    e = B.expected(pl, free_mb=1_000)
    assert e["grade"] == "BLOCKED" and any("needs 1429 MB free" in w and "1000 MB available" in w for w in e["warnings"])
    assert B.expected(B.plan("QUICK_SURVEY"), free_mb=200)["grade"] == "BLOCKED"           # 122 MB x 2 > 200 MB


def test_duration_and_retune_overhead_accounting():
    e = B.expected(B.plan("QUICK_SURVEY"))
    assert e["accounting"]["scheduled_ms"] == 180_000 and e["accounting"]["retune_excluded_ms_expected"] == 900 * 74
    assert e["accounting"]["usable_fraction_expected"] == pytest.approx(0.63)
    e = B.expected(B.plan("MANUAL", channels=B.BAND[:3], dwell_ms=300, stream_ms=1_000))
    assert e["accounting"]["unused_ms"] == 100 and any("100 ms of the requested duration is unused" in w for w in e["warnings"])


def test_early_stop_reports_a_partial_scan():
    pl = B.plan("QUICK_SURVEY")
    t = B.truncate(pl, 10_100)
    assert t["status"] == "PARTIAL" and t["completed_slots"] == 50 and t["cut_slot"] == {"k": 50, "hz": B.BAND[50], "ran_ms": 100}
    assert len(t["coverage"]["never_visited"]) == 50 and t["coverage"]["baseline_eligible"] == 0
    assert B.truncate(pl, 180_000)["status"] == "COMPLETE"


def test_incompatible_baseline_and_vpr_coverage_is_never_silent():
    vpr = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=60_000))
    quick = B.expected(B.plan("QUICK_SURVEY"))
    assert B.compatibility(quick, vpr, KEYS, KEYS)["verdict"] == "COMPATIBLE"
    deep = B.expected(B.plan("DEEP", channels=B.BAND[:5], dwell_ms=20_000, repeats=6))
    c = B.compatibility(deep, vpr, KEYS, dict(KEYS, dwell_class="survey"))
    assert c["verdict"] == "REFUSED" and c["comparable"] == 5 and c["channels"] == 100
    assert c["per_channel"][B.BAND[50]] == {"status": "NOT COMPARABLE", "reason": "the baseline never observed this channel"}
    half = B.expected(B.plan("MANUAL", channels=B.BAND[:60], dwell_ms=200, stream_ms=180_000))
    assert B.compatibility(half, vpr, KEYS, KEYS)["verdict"] == "PARTIAL"
    g = B.compatibility(quick, vpr, KEYS, dict(KEYS, gain_b=40))
    assert g["verdict"] == "REFUSED" and "gain_b" in g["per_channel"][B.BAND[0]]["reason"]
    dfirst = B.expected(B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=420_000, revisit="depth_first"))
    d = B.compatibility(dfirst, vpr, KEYS, KEYS)                    # 21 contiguous dwells are 1 separated visit
    assert d["verdict"] == "REFUSED" and "1 separated visits" in d["per_channel"][B.BAND[0]]["reason"]


@pytest.mark.skipif(not os.path.isfile(os.path.join(VPR, "seal.json")), reason="D1 + D3 VPR not present")
@pytest.mark.parametrize("which", ["BES", "VPR"])
def test_predictions_match_the_recordings_within_the_stated_tolerances(which):
    d, pl, visits = (BES, B.plan("QUICK_SURVEY"), 9) if which == "BES" else \
        (VPR, B.plan("MANUAL", channels=B.BAND, dwell_ms=200, stream_ms=60_000), 3)
    e, a = B.expected(pl), B.actual(d)
    for r in ("RX-A", "RX-B"):
        per = a["per_receiver"][r]
        assert {per[hz]["visits"] for hz in B.BAND} == {visits}
        assert {per[hz]["separated_visits"] for hz in B.BAND} == {visits}
        usable = statistics.median(per[hz]["usable_ms"] / max(per[hz]["ok"], 1) for hz in B.BAND)
        assert abs(usable - (200 - 74)) / (200 - 74) < 0.15, (r, usable)
    assert abs(a["session_mb"] - e["storage_mb"]) / a["session_mb"] < 0.10, (a["session_mb"], e["storage_mb"])


@pytest.mark.skipif(not os.path.isfile(os.path.join(BES, "seal.json")), reason="D1 + D3 BES not present")
def test_actual_keeps_every_visit_record():
    a = B.actual(BES)
    v = a["per_receiver"]["RX-A"][B.BAND[0]]["visit_records"]
    assert len(v) == 9 and all(x["hz"] == B.BAND[0] and x["t_ack_ns"] for x in v)
    assert [x["slot"] for x in v] == sorted(x["slot"] for x in v)
