"""receiver_health_rules/1 (R1a) and its integration (R1c): rule logic on minimal synthetic sessions (the dual-sweep
verifier and the DH-1/DH-2 verifier are stubbed so each rule is exercised in isolation), and local-evidence checks on
the historical D2 events and the healthy D1 + D3 controls (skipped when the evidence is absent)."""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
spec = importlib.util.spec_from_file_location("receiver_health_rules", os.path.join(ROOT, "scripts", "receiver_health_rules.py"))
RH = importlib.util.module_from_spec(spec); spec.loader.exec_module(RH)

SLOTS = 8
RING = 1_000_000


def _ts(div=4, adj=0, r4=0x27, err=0, r0=0x69, ft=2):
    return {"status_read_raw": [r0, 0, 0, 255, r4], "status_read_errors": err,
            "decoded": {"documented": {"status_r0_is_r82xx_check_value": r0 == 0x69, "vco_fine_tune": ft,
                                       "div_num_adjustment_by_librtlsdr": adj, "div_num": div}}}


def build(tmp, rows_a=None, rows_b=None, per_sec=None, dual=None, blocks=None, cal=None):
    d = str(tmp)
    os.makedirs(d, exist_ok=True)

    def tl(role, over):
        out = [{"slot": 0, "status": "INITIAL"}]
        for s in range(1, SLOTS):
            r = {"slot": s, "planned_hz": 90_000_000 + 200_000 * s, "status": "OK", "t_request_ns": s * 1_000_000_000,
                 "valid_from_accepted": s * 100_000 + 20_000, "accepted_at_request": s * 100_000, "ctrl_errors": 0,
                 "clock_bracket_ok": True, "lateness_ms": 1.0, "pll": {"status": "LOCKED", "retry": False}, "tuner_state": _ts()}
            r.update((over or {}).get(s, {}))
            out.append(r)
        open(os.path.join(d, f"timeline_{role}.jsonl"), "w").write("".join(json.dumps(x) + "\n" for x in out))
    tl("A", rows_a); tl("B", rows_b)
    ds = [{"slot": s, "shared_valid": True, "a_blocks": 9, "b_blocks": 9, "a_floor_dbfs": -75.0, "b_floor_dbfs": -75.0} for s in range(1, SLOTS)]
    for s, v in (dual or {}).items():
        ds[s - 1].update(v)
    open(os.path.join(d, "dual_slots.jsonl"), "w").write("".join(json.dumps(x) + "\n" for x in ds))
    for role in "AB":
        bl = [{"from_accepted": s * 100_000 + 20_000 + k * 8_000, "to_accepted": s * 100_000 + 28_000 + k * 8_000,
               "clipped_fraction": 0.0, "complete": True} for s in range(1, SLOTS) for k in range(9)]
        for (r, s), frac in (blocks or {}).items():
            if r == role:
                for b in bl:
                    if s * 100_000 + 20_000 <= b["from_accepted"] < (s + 1) * 100_000:
                        b["clipped_fraction"] = frac
        open(os.path.join(d, f"blocks_{role}.jsonl"), "w").write("".join(json.dumps(x) + "\n" for x in bl))
    if cal:
        open(os.path.join(d, "vpr_calibrated.jsonl"), "w").write("".join(json.dumps(dict(v, slot=s)) + "\n" for s, v in cal.items()))
    rows = per_sec or [[63, 18.0, 13.0, 0, 0]] * (SLOTS + 1)
    man = {"run_id": "synthetic_r1", "receivers": {r: {"stats": {"ring_capacity": RING, "first_callback_ns": 0},
                                                       "delivery_timing": {"per_second": {"columns": ["callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"],
                                                                                          "rows": rows}}} for r in ("RX-A", "RX-B")}}
    json.dump(man, open(os.path.join(d, "manifest.json"), "w"))
    return d


class Stub:
    def __init__(self, verdict="PASS", criteria=None, dh1=None, dh2=None, ref="session median"):
        self.v, self.c, self.dh1, self.dh2, self.ref = verdict, criteria or {}, dh1 or [], dh2 or [], ref

    def __call__(self, name):
        st = self

        class M:
            VERSION = "stub"

            @staticmethod
            def verify(d):
                return {"verifier": "stub", "verdict": st.v, "criteria": st.c}

            @staticmethod
            def assess(d, b):
                return {"dh1_flags": st.dh1, "dh2_runs": st.dh2, "dh2_reference": st.ref}

            @staticmethod
            def load_baseline(p):
                return {"baseline_id": "b"}
        return M


def run(monkeypatch, d, stub=None, baseline=None):
    monkeypatch.setattr(RH, "_load", stub or Stub())
    return RH.assess(d, baseline)


def cls(r, s, role):
    return r["slots"][str(s)][role]["class"]


def reasons(r, s, role):
    return [f[1] for f in r["slots"][str(s)][role]["flags"]]


# ------------------------------------------------------------------------------------------------ synthetic rules
def test_healthy_session_is_healthy_and_does_not_block_promotion(tmp_path, monkeypatch):
    r = run(monkeypatch, build(tmp_path))
    assert all(v["slot_class"] == "HEALTHY" for v in r["slots"].values())
    assert r["baseline_promotion"]["automatic_promotion_blocked"] is False


def test_confirmed_deaf_dwell_is_a_receiver_fault_and_blocks_promotion(tmp_path, monkeypatch):
    r = run(monkeypatch, build(tmp_path), Stub(dh1=[{"rx": "RX-B", "slot": 3, "kind": "DEAF_DWELL"}]))
    assert cls(r, 3, "RX-B") == "RECEIVER_FAULT" and cls(r, 3, "RX-A") == "HEALTHY"
    assert r["slots"]["3"]["slot_class"] == "RECEIVER_FAULT"
    bp = r["baseline_promotion"]
    assert bp["automatic_promotion_blocked"] and "RX-B slot 3" in bp["reasons"][0] and "nothing deleted" in bp["note"]


def test_legitimate_divider_transition_is_not_flagged(tmp_path, monkeypatch):
    rows = {4: {"tuner_state": _ts(div=3, adj=0)}}                 # nominal divider changed (band boundary), no adjustment
    r = run(monkeypatch, build(tmp_path, rows_a=rows))
    assert cls(r, 4, "RX-A") == "HEALTHY" and r["slots"]["4"]["RX-A"]["tuner_state"] == "OK"


def test_unexpected_divider_alone_requires_review(tmp_path, monkeypatch):
    rows = {4: {"tuner_state": _ts(div=3, adj=-1, r4=0xFF, ft=3)}}
    r = run(monkeypatch, build(tmp_path, rows_b=rows))
    assert cls(r, 4, "RX-B") == "DEGRADED_EVIDENCE" and any("unexpected divider (review)" in x for x in reasons(r, 4, "RX-B"))
    assert r["baseline_promotion"]["automatic_promotion_blocked"] is False and r["baseline_promotion"]["review_required"]


def test_unexpected_divider_with_deaf_dwell_or_failed_lock_is_a_fault(tmp_path, monkeypatch):
    rows = {4: {"tuner_state": _ts(div=3, adj=-1, r4=0xFF, ft=3)},
            5: {"tuner_state": _ts(div=3, adj=-1, r4=0xFF, ft=3), "pll": {"status": "NOT_LOCKED"}}}
    r = run(monkeypatch, build(tmp_path, rows_b=rows), Stub(dh1=[{"rx": "RX-B", "slot": 4, "kind": "DEAF_DWELL"}]))
    assert any("corroborated by deaf dwell" in x for x in reasons(r, 4, "RX-B"))
    assert any("corroborated by failed lock" in x for x in reasons(r, 5, "RX-B")) and cls(r, 5, "RX-B") == "RECEIVER_FAULT"


def test_unreliable_or_missing_register_reads_are_not_evaluable_not_faults(tmp_path, monkeypatch):
    rows = {2: {"tuner_state": _ts(div=3, adj=-1, err=1)}, 3: {"tuner_state": _ts(div=3, adj=-1, r0=0x00)}, 4: {"tuner_state": None}}
    r = run(monkeypatch, build(tmp_path, rows_a=rows))
    for s in (2, 3, 4):
        assert r["slots"][str(s)]["RX-A"]["tuner_state"] == "NOT_EVALUABLE" and cls(r, s, "RX-A") == "HEALTHY"


def test_hard_acquisition_failures_versus_timing_warnings(tmp_path, monkeypatch):
    ok = [63, 18.0, 13.0, 0, 0]
    per_sec = [ok] * 5 + [[60, 31.5, 13.0, 1, 0], ok, [63, 18.0, 13.0, 0, 600_000], ok]     # one slot per second
    rows = {2: {"lateness_ms": 25.0}, 3: {"status": "FAILED"}, 6: {"ctrl_errors": 1}}
    r = run(monkeypatch, build(tmp_path, rows_a=rows, per_sec=per_sec))
    assert cls(r, 3, "RX-A") == "ACQUISITION_INVALID"                     # slot not executed OK
    assert cls(r, 5, "RX-A") == "ACQUISITION_INVALID"                     # second 5: a late callback (> 30 ms, existing limit)
    assert cls(r, 4, "RX-A") == "HEALTHY"                                 # the neighbouring slot is not blamed
    assert cls(r, 2, "RX-A") == "DEGRADED_EVIDENCE"                       # lateness warning only
    assert cls(r, 6, "RX-A") == "DEGRADED_EVIDENCE"                       # control error
    assert cls(r, 7, "RX-A") == "DEGRADED_EVIDENCE" and any("ring fill" in x for x in reasons(r, 7, "RX-A"))


def test_session_level_hard_limit_marks_the_session(tmp_path, monkeypatch):
    r = run(monkeypatch, build(tmp_path), Stub(verdict="FAIL", criteria={"RX-A": {"no_ring_drops": False}}))
    assert r["acquisition"]["hard_limit_failures"] and r["baseline_promotion"]["automatic_promotion_blocked"]
    assert all(v["slot_class"] == "ACQUISITION_INVALID" for v in r["slots"].values())


def test_clipping_and_one_sided_floor_shift_are_review_not_failure(tmp_path, monkeypatch):
    d = build(tmp_path, blocks={("A", 2): 0.01}, dual={4: {"b_floor_dbfs": -70.0}, 5: {"a_floor_dbfs": -70.0, "b_floor_dbfs": -70.0}})
    os.makedirs(os.path.join(d, "bes"))
    json.dump({"frequencies": [{"hz": 90_000_000 + 200_000 * s, "receivers": {"RX-A": {"floor_dbfs_median": -75.0}, "RX-B": {"floor_dbfs_median": -75.0}}}
                               for s in range(SLOTS)]}, open(os.path.join(d, "bes", "bes_baseline.json"), "w"))
    r = run(monkeypatch, d, baseline=os.path.join(d, "bes"))
    assert cls(r, 2, "RX-A") == "DEGRADED_EVIDENCE" and any("clipping" in x for x in reasons(r, 2, "RX-A"))
    assert cls(r, 4, "RX-B") == "DEGRADED_EVIDENCE" and any("review" in x for x in reasons(r, 4, "RX-B"))
    assert cls(r, 5, "RX-A") == "HEALTHY" and cls(r, 5, "RX-B") == "HEALTHY"   # both receivers moved: environment, not one front end
    assert r["baseline_promotion"]["automatic_promotion_blocked"] is False


def test_missing_data_is_insufficient_never_healthy(tmp_path, monkeypatch):
    r = run(monkeypatch, build(tmp_path, dual={3: {"shared_valid": False}, 4: {"b_blocks": 1}}))
    assert r["slots"]["3"]["slot_class"] == "INSUFFICIENT_DATA" and cls(r, 4, "RX-B") == "INSUFFICIENT_DATA"


def test_rf_change_only_on_healthy_slots_and_never_called_a_transmitter(tmp_path, monkeypatch):
    big = {"thresholds": {"z": {"A": 0, "B": 0, "AB": 6}}, "change_db": {"A": 0, "B": 0, "AB": 4}}
    r = run(monkeypatch, build(tmp_path, cal={2: big, 3: big}), Stub(dh1=[{"rx": "RX-B", "slot": 3, "kind": "DEAF_DWELL"}]))
    assert r["slots"]["2"]["slot_class"] == "HEALTHY_WITH_RF_CHANGE" and r["slots"]["2"]["rf_change"] == "DIFFERENTIAL"
    assert r["slots"]["3"]["slot_class"] == "RECEIVER_FAULT"            # a faulty receiver's "change" is not an RF change
    assert "transmitter" in RH.__doc__ and "never by itself evidence of a transmitter" in RH.__doc__


def test_dh2_reference_decides_fault_or_review(tmp_path, monkeypatch):
    run2 = [{"rx": "RX-B", "first_slot": 3, "last_slot": 7, "slots": 5}]
    r = run(monkeypatch, build(tmp_path / "a"), Stub(dh2=run2))
    assert cls(r, 4, "RX-B") == "DEGRADED_EVIDENCE"                       # session-median reference: attribution uncertain
    d = build(tmp_path / "b")
    os.makedirs(os.path.join(d, "bes"))
    json.dump({"frequencies": []}, open(os.path.join(d, "bes", "bes_baseline.json"), "w"))
    r = run(monkeypatch, d, Stub(dh2=run2, ref="baseline b"), baseline=os.path.join(d, "bes"))
    assert cls(r, 4, "RX-B") == "RECEIVER_FAULT"


def test_every_flag_names_a_root_cause_group(tmp_path, monkeypatch):
    rows = {4: {"tuner_state": _ts(div=3, adj=-1, r4=0xFF, ft=3)}}
    r = run(monkeypatch, build(tmp_path, rows_b=rows), Stub(dh1=[{"rx": "RX-B", "slot": 4, "kind": "DEAF_DWELL"}]))
    groups = {f[2] for f in r["slots"]["4"]["RX-B"]["flags"]}
    assert groups == {"equipment:RX-B:slot4"}                              # deaf dwell + divider: ONE root cause


# ------------------------------------------------------------------------------------------------ local evidence
P = os.path.join(PROCESSED_ROOT)
W = os.path.join(P, "phase8_task010w_rxb_deaf_dwell")
SESS = {"w1a": os.path.join(W, "w1a", "transfer", "20261112_000001_android_diag_w1"),
        "swap": os.path.join(W, "w1a_swap", "transfer", "20261112_000002_android_diag_w1"),
        "d2d3": os.path.join(W, "w1a_d3", "transfer", "20261112_000003_android_diag_w1"),
        "d1d3_diag": os.path.join(W, "w1a_d1d3", "transfer", "20261112_000004_android_diag_w1"),
        "d1d3_bes": os.path.join(W, "bes_d1d3", "transfer", "20261112_000005_android_m4_bes"),
        "d1d3_vpr": os.path.join(W, "vpr_d1d3", "transfer", "20261112_000006_android_m4_inv"),
        "bes_200705": os.path.join(P, "phase8_task010v_tuner_diagnostics", "bes_vpr", "transfer", "20261111_000006_android_m4_bes")}
local = pytest.mark.skipif(not all(os.path.isfile(os.path.join(v, "seal.json")) for v in SESS.values()), reason="010V/010W evidence not present (local only)")


@local
def test_historical_d2_deaf_dwells_are_receiver_faults_exactly():
    exp = {"w1a": ("RX-B", {27, 81, 87, 183}), "swap": ("RX-A", {3, 9}), "d2d3": ("RX-A", {3, 27, 39, 75, 87, 135})}
    for k, (rx, slots) in exp.items():
        r = RH.assess(SESS[k])
        assert {(x["rx"], x["slot"]) for x in r["receiver_fault_slots"]} == {(rx, s) for s in slots}, k
        assert r["baseline_promotion"]["automatic_promotion_blocked"]
    r = RH.assess(SESS["w1a"], SESS["bes_200705"])                         # persistent collapse attributed with a baseline
    faults = {x["slot"] for x in r["receiver_fault_slots"] if x["rx"] == "RX-B"}
    assert {27, 81, 87} <= faults and set(range(183, 600)) <= faults


@local
def test_healthy_d1_d3_controls_have_no_fault_or_acquisition_failure():
    for k, b in (("d1d3_diag", None), ("d1d3_bes", None), ("d1d3_vpr", None), ("d1d3_vpr", SESS["d1d3_bes"])):
        r = RH.assess(SESS[k], b)
        c = r["slot_class_counts"]
        assert c["RECEIVER_FAULT"] == 0 and c["ACQUISITION_INVALID"] == 0 and not r["baseline_promotion"]["automatic_promotion_blocked"], k


@local
def test_m4_verifier_is_unchanged_without_the_flag_and_reports_m4_2_with_it(tmp_path):
    out = tmp_path / "v.json"
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "verify_android_m4_session.py"), SESS["d1d3_bes"], "--out", str(out)],
                   check=True, capture_output=True)
    assert out.read_bytes() == open(os.path.join(W, "bes_d1d3", "verify_m4_bes_d1d3.json"), "rb").read()
    out2 = tmp_path / "v2.json"
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "verify_android_m4_session.py"), SESS["bes_200705"], "--receiver-health",
                    "--out", str(out2)], capture_output=True)
    v = json.load(open(out2))
    assert v["verdict"] == "PASS" and v["baseline_assessment"]["eligibility"]["pass"] is True        # M4.1 unchanged
    assert v["baseline_assessment_m4_2"]["eligible"] is False and "RX-B slot 12" in v["baseline_assessment_m4_2"]["reasons"][0]
