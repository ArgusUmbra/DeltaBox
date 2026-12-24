#!/usr/bin/env python3
"""R1 Python/Kotlin parity tool (011A-R1d preparation).  Read-only on evidence.

The reference is scripts/receiver_health_rules.py, run UNCHANGED.  Its one session-level input that Kotlin does not
recompute, the dual-sweep verifier's result (hard acquisition limits), is passed to both sides: for synthetic fixtures
it is the fixture's acquisition.json (the verifier is stubbed with it); for sealed sessions it is the real verifier's
result, exported as hard_limit_failures.

  r1_parity.py fixtures OUT_DIR     write the deterministic synthetic fixture sessions and their expected.json
  r1_parity.py export OUT_DIR       expected results for the sealed sessions (local evidence, gitignored output)
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
from deltabox.provenance.results_root import bound_paths  # noqa: E402  (011S: active results root)
RP = bound_paths()[1]


def _module(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def assess(session, baseline=None, acquisition=None):
    """receiver_health_rules.assess(); with acquisition given, the dual-sweep verifier is replaced by that result"""
    rules = _module("receiver_health_rules")
    if acquisition is not None:
        real_load = rules._load

        class Stub:
            @staticmethod
            def verify(_session):
                return acquisition

        rules._load = lambda name: Stub if name == "verify_android_dual_sweep_session" else real_load(name)
    return rules.assess(session, baseline)


def normalize(r):
    """the comparable part of an R1 result (identical shape is produced by the Kotlin test)"""
    slots = {}
    for s, per in r["slots"].items():
        slots[s] = {"slot_class": per["slot_class"], "rf_change": per["rf_change"]}
        for role in ("RX-A", "RX-B"):
            if role in per:
                v = per[role]
                slots[s][role] = {"class": v["class"], "tuner_state": v["tuner_state"], "tuner_detail": v["tuner_detail"],
                                  "flags": [list(f) for f in v["flags"]]}
    p = r["baseline_promotion"]
    return {"version": r["version"], "slots": slots, "slot_class_counts": r["slot_class_counts"],
            "receiver_fault_slots": [[x["rx"], x["slot"]] for x in r["receiver_fault_slots"]],
            "promotion": {"blocked": p["automatic_promotion_blocked"], "reasons": p["reasons"], "review_required": p["review_required"]},
            "hard_limit_failures": r["acquisition"]["hard_limit_failures"]}


# ------------------------------------------------------------------------------------------- synthetic fixtures
T0 = 1_000_000_000_000
SLOT_NS = 200_000_000
SLOT_BYTES = 409_600              # 200 ms at 1.024 MS/s, 2 bytes per sample
BLOCK = 20_480                    # 10 ms
HZ0 = 88_100_000
COLS = ["callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"]


def tuner(fine=2, adj=0, div=4, r0=105, r4=39, errors=0, explicit_adj=True):
    doc = {"status_r0_is_r82xx_check_value": r0 == 105, "vco_fine_tune": fine, "div_num": div}
    if explicit_adj:
        doc["div_num_adjustment_by_librtlsdr"] = adj
    return {"schema": "deltabox.tuner_state/1", "status_read_raw": [r0, 69, 183, 255, r4], "status_read_errors": errors,
            "decoded": {"documented": doc}}


def build(d, n, hz_of, power, pof=None, row_extra=None, dual_extra=None, clip=None, missing_from=None, per_sec_extra=None,
          cal=None, baseline=None, acquisition=None):
    """a minimal two-receiver session: n slots of 200 ms; power(role, slot) in dBFS; everything else nominal"""
    os.makedirs(d, exist_ok=False)
    pof = pof or (lambda role, s: 20.0)
    row_extra = row_extra or {}
    dual_extra = dual_extra or {}
    clip = clip or {}
    nsec = (n * SLOT_NS + 100_000_000) // 1_000_000_000 + 1
    man = {"run_id": os.path.basename(d), "receivers": {}}
    for role, rx in (("RX-A", "A"), ("RX-B", "B")):
        tl, bl = [], []
        for s in range(n):
            req = s * SLOT_BYTES
            row = {"slot": s, "planned_hz": hz_of(s), "requested_hz": hz_of(s), "rc": 0, "status": "INITIAL" if s == 0 else "OK",
                   "t_request_ns": T0 + s * SLOT_NS, "t_ack_ns": T0 + s * SLOT_NS + 30_000_000, "lateness_ms": 0.7,
                   "accepted_at_request": req, "accepted_at_ack": req + 61_440, "valid_from_accepted": req + 86_016,
                   "clock_bracket_ok": True, "ctrl_errors": 0, "pll": {"status": "LOCKED"}, "tuner_state": tuner()}
            for k, v in row_extra.get((role, s), {}).items():
                if v is None:
                    row.pop(k, None)
                else:
                    row[k] = v
            tl.append(row)
            if missing_from is not None and s >= missing_from:
                continue
            for b in range(SLOT_BYTES // BLOCK):
                fr = req + b * BLOCK
                bl.append({"from_accepted": fr, "to_accepted": fr + BLOCK, "complete": True,
                           "power_dbfs": round(power(role, s) + 0.01 * (b % 3), 3), "peak_over_floor_db": pof(role, s),
                           "clipped_fraction": clip.get((role, s), 0.0) if b == 10 else 0.0})
        rows = [[63, 18.2, 13.8, 0, 0] for _ in range(nsec)]
        for (r, sec), (late, fill) in (per_sec_extra or {}).items():
            if r == role:
                rows[sec] = [63, 31.0 if late else 18.2, 13.8, late, fill]
        man["receivers"][role] = {"stats": {"ring_capacity": 16_777_216, "first_callback_ns": T0 - 100_000_000},
                                  "delivery_timing": {"per_second": {"columns": COLS, "rows": rows}}}
        with open(os.path.join(d, f"timeline_{rx}.jsonl"), "w", encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(x) + "\n" for x in tl)
        with open(os.path.join(d, f"blocks_{rx}.jsonl"), "w", encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(x) + "\n" for x in bl)
    dual = []
    for s in range(1, n if missing_from is None else missing_from):
        r = {"slot": s, "planned_hz": hz_of(s), "shared_valid": True, "a_blocks": 9, "b_blocks": 9,
             "a_floor_dbfs": -75.0, "b_floor_dbfs": -76.0}
        r.update(dual_extra.get(s, {}))
        dual.append(r)
    with open(os.path.join(d, "dual_slots.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        f.writelines(json.dumps(x) + "\n" for x in dual)
    if cal:
        with open(os.path.join(d, "vpr_calibrated.jsonl"), "w", encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(x) + "\n" for x in cal)
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(man, f, indent=1)
    with open(os.path.join(d, "acquisition.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(acquisition or {"verifier": "fixture stub", "verdict": "PASS", "criteria": {"session": {"complete": True}}}, f, indent=1)
    if baseline:
        os.makedirs(os.path.join(d, "baseline"))
        with open(os.path.join(d, "baseline", "bes_baseline.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(baseline, f, indent=1)


def baseline_for(hzs, pa=-30.0, pb=-33.0, fa=-75.0, fb=-76.0):
    return {"baseline_id": "fixture", "frequencies": [
        {"hz": h, "receivers": {"RX-A": {"power_dbfs": {"median": pa}, "floor_dbfs_median": fa},
                                "RX-B": {"power_dbfs": {"median": pb}, "floor_dbfs_median": fb}}} for h in sorted(set(hzs))]}


def fixtures(out):
    lin = lambda s: HZ0 + 200_000 * s
    base = lambda role, s: -30.0 if role == "RX-A" else -33.0
    # mixed: one case per rule, on separate slots
    n = 25
    rows = {("RX-A", 2): {"ctrl_errors": 2}, ("RX-B", 2): {"lateness_ms": 25.3}, ("RX-B", 5): {"clock_bracket_ok": False},
            ("RX-A", 7): {"tuner_state": tuner(fine=3, adj=-1, div=5, r4=43)},                       # divider alone: review
            ("RX-B", 9): {"tuner_state": tuner(fine=1, div=3, r4=23, explicit_adj=False), "pll": {"status": "NOT_LOCKED"}},
            ("RX-A", 11): {"tuner_state": tuner(r0=0)}, ("RX-B", 12): {"tuner_state": None},
            ("RX-A", 13): {"tuner_state": tuner(errors=1)}, ("RX-A", 20): {"status": "RETUNE_FAILED"}}
    power = lambda role, s: -58.0 if (role, s) == ("RX-B", 4) else base(role, s)
    pof = lambda role, s: 3.0 if (role, s) == ("RX-B", 4) else 20.0
    cal = [{"slot": 11, "thresholds": {"z": {"AB": 5.0}}, "change_db": {"AB": 4.0}},
           {"slot": 12, "thresholds": {"z": {"A": 6.0, "B": 5.0}}, "change_db": {"A": 3.5, "B": 4.0}},
           {"slot": 13, "thresholds": {"z": {"A": 6.0, "B": 5.0}}, "change_db": {"A": 3.5, "B": -4.0}}]
    common = dict(n=n, hz_of=lin, power=power, pof=pof, row_extra=rows,
                  dual_extra={6: {"shared_valid": False}, 8: {"b_blocks": 2}, 18: {"a_floor_dbfs": -70.0}},
                  clip={("RX-A", 10): 0.0012}, missing_from=23, per_sec_extra={("RX-A", 4): (1, 0), ("RX-B", 3): (0, 9_000_000)},
                  cal=cal)
    build(os.path.join(out, "mixed"), baseline=baseline_for([lin(s) for s in range(n)]), **common)
    build(os.path.join(out, "mixed_no_baseline"), **common)
    build(os.path.join(out, "hard_limits"), acquisition={"verifier": "fixture stub", "verdict": "FAIL",
          "criteria": {"rx_a": {"late_callbacks_zero": False}, "synchronisation": {"overlap": True}}}, **common)
    # DH-2: RX-B collapses by 12 dB for 9 consecutive slots on a 6-channel cycle (5 visits per channel)
    cyc = lambda s: HZ0 + 200_000 * (s % 6)
    collapse = lambda role, s: -45.0 if role == "RX-B" and 12 <= s <= 20 else base(role, s)
    build(os.path.join(out, "dh2_collapse"), 31, cyc, collapse, pof=lambda r, s: 15.0, baseline=baseline_for([cyc(s) for s in range(31)]))
    build(os.path.join(out, "dh2_collapse_no_baseline"), 31, cyc, collapse, pof=lambda r, s: 15.0)
    build(os.path.join(out, "healthy"), 12, lin, base, baseline=baseline_for([lin(s) for s in range(12)]))
    for case in sorted(os.listdir(out)):
        d = os.path.join(out, case)
        acq = json.load(open(os.path.join(d, "acquisition.json"), encoding="utf-8"))
        bdir = os.path.join(d, "baseline") if os.path.isdir(os.path.join(d, "baseline")) else None
        with open(os.path.join(d, "expected.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(normalize(assess(d, bdir, acq)), f, indent=1, sort_keys=True)


# ----------------------------------------------------------------------------------------------- sealed sessions
SESSIONS = [  # (label, session folder under results/processed, baseline folder or None)
    ("d1d3_bes", "phase8_task010w_rxb_deaf_dwell/bes_d1d3/transfer/20261112_000005_android_m4_bes", None),
    ("d1d3_vpr_vs_bes", "phase8_task010w_rxb_deaf_dwell/vpr_d1d3/transfer/20261112_000006_android_m4_inv",
     "phase8_task010w_rxb_deaf_dwell/bes_d1d3/transfer/20261112_000005_android_m4_bes"),
    ("d1d2_vpr_052000_vs_bes", "phase8_task010u_vpr_calibration/hw_validation/transfer/20261111_000003_android_m4_inv",
     "phase8_task010u_vpr_calibration/hw_validation/transfer/20261111_000002_android_m4_bes"),
    ("d1d2_vpr_052000_no_baseline", "phase8_task010u_vpr_calibration/hw_validation/transfer/20261111_000003_android_m4_inv", None),
    ("d1d2_w1a_002643_vs_bes", "phase8_task010w_rxb_deaf_dwell/w1a/transfer/20261112_000001_android_diag_w1",
     "phase8_task010v_tuner_diagnostics/bes_vpr/transfer/20261111_000006_android_m4_bes"),
    ("d2d3_w1a_025328", "phase8_task010w_rxb_deaf_dwell/w1a_d3/transfer/20261112_000003_android_diag_w1", None),
    ("m4_bes_044518_hard_limits", "phase8_task010n_m4_first_hw/transfer/20261110_000003_android_m4_bes", None),
    ("m3_084307_transient", "phase8_task010k_m3_first_hw/transfer/20261109_000007_android_m3", None),
]


def export(out):
    os.makedirs(out, exist_ok=True)
    for label, s, b in SESSIONS:
        sp, bp = os.path.join(RP, s), (os.path.join(RP, b) if b else None)
        if not os.path.isfile(os.path.join(sp, "manifest.json")):
            print("missing", label)
            continue
        r = normalize(assess(sp, bp))
        r["inputs"] = {"session": "results/processed/" + s, "baseline": ("results/processed/" + b) if b else None}
        with open(os.path.join(out, label + ".json"), "x", encoding="utf-8", newline="\n") as f:
            json.dump(r, f, indent=1, sort_keys=True)
        print(label, {k: v for k, v in r["slot_class_counts"].items() if v}, "faults", len(r["receiver_fault_slots"]),
              "hard", len(r["hard_limit_failures"]))


if __name__ == "__main__":
    cmd, out = sys.argv[1], sys.argv[2]
    {"fixtures": fixtures, "export": export}[cmd](out)
