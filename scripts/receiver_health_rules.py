"""receiver_health_rules/1 (R1a): per-slot, per-receiver health classes for sealed Android dual-sweep sessions.
Offline and read-only; the reference implementation for the R1 gate.  Existing acceptance criteria are used as they are
(the dual-sweep verifier's criteria are the hard acquisition limits); nothing here weakens or replaces them.

Classes per slot and receiver (all flags are kept; the class is the highest of this precedence):
  ACQUISITION_INVALID   a hard acquisition limit failed: a session-level criterion of the dual-sweep verifier, a slot
                        that was not executed OK, or a late callback (> 30 ms, the existing gap limit) in the slot's
                        second
  RECEIVER_FAULT        confirmed deaf dwell (DH-1); persistent asymmetry (DH-2) against a baseline reference; PLL not
                        locked; an unexpected divider adjustment corroborated by a deaf dwell or a failed lock
  INSUFFICIENT_DATA     no OK timeline row, no shared-valid dual slot, < 3 complete blocks
  DEGRADED_EVIDENCE     review, not failure: unexpected divider adjustment alone; DH-2 on a session-median reference;
                        retune control errors; clock bracket violation; request lateness > 20 ms; ring fill > 50 % in the
                        slot's second; clipped blocks; one receiver's noise floor > 3 dB from its baseline floor while the
                        other's is not (a review criterion, bes_rules/1 floor_shift_flag_db, not a hardware-failure boundary)
  HEALTHY_WITH_RF_CHANGE healthy, and the calibrated VPR layer shows a differential or common-mode change (|z| >= 4 and
                        |change| >= 3 dB, vpr_calibration/1 unchanged); never by itself evidence of a transmitter
  HEALTHY               none of the above
Divider rule: librtlsdr writes div_num = nominal(LO) + adjustment, adjustment = -1 / +1 when the VCO fine-tune read
before programming is > 2 / < 2.  A change of the nominal divider between frequencies (band boundary) is expected and
never flagged; a non-zero adjustment is "unexpected divider behaviour".  Register reads are unreliable when the status
read reported errors or R0 is not the R82xx check value; tuner-state tests are then NOT_EVALUABLE for that retune.
Every flag carries a correlation group (root cause) so that one equipment defect counts once downstream."""
import importlib.util
import json
import os
import sys

VERSION = "receiver_health_rules/1"
HERE = os.path.dirname(os.path.abspath(__file__))
PRECEDENCE = ("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA", "DEGRADED_EVIDENCE", "HEALTHY_WITH_RF_CHANGE", "HEALTHY")
LATE_GAP_MS = 30.0             # existing acquisition criterion (max callback gap)
LATENESS_WARN_MS = 20.0        # existing p99 request-lateness criterion, applied per slot as a warning
RING_WARN_FRACTION = 0.5
FLOOR_REVIEW_DB = 3.0          # bes_rules/1 floor_shift_flag_db (review criterion only)
MIN_BLOCKS = 3
RULES = {"version": VERSION, "precedence": PRECEDENCE, "late_gap_ms": LATE_GAP_MS, "lateness_warn_ms": LATENESS_WARN_MS,
         "ring_warn_fraction": RING_WARN_FRACTION, "floor_review_db": FLOOR_REVIEW_DB, "min_blocks": MIN_BLOCKS,
         "rf_change": "vpr_calibration/1: |z| >= 4 and |change| >= 3 dB (differential A-B; common-mode A and B same sign)",
         "divider": "nominal changes expected; non-zero fine-tune adjustment = review; + deaf dwell or failed lock = fault"}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _jl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def _rows(d, name):
    p = os.path.join(d, name)
    return _jl(p) if os.path.isfile(p) else None


def _tuner(row):
    """(state, details): state in OK / UNEXPECTED_DIVIDER / NOT_EVALUABLE"""
    ts = row.get("tuner_state")
    if not ts:
        return "NOT_EVALUABLE", "no tuner telemetry recorded"
    doc = (ts.get("decoded") or {}).get("documented") or {}
    raw = ts.get("status_read_raw")
    if ts.get("status_read_errors") or not raw or doc.get("status_r0_is_r82xx_check_value") is False or (raw and raw[0] != 0x69):
        return "NOT_EVALUABLE", "tuner register read unreliable (read error or R0 != 0x69)"
    adj = doc.get("div_num_adjustment_by_librtlsdr")
    if adj is None:
        ft = doc.get("vco_fine_tune")
        adj = 0 if ft in (2, None) else (-1 if ft > 2 else 1)
    if adj != 0:
        return "UNEXPECTED_DIVIDER", f"div_num {doc.get('div_num')} = nominal {doc.get('div_num', 0) - adj} {adj:+d} (VCO fine tune {doc.get('vco_fine_tune')}, R4 raw {raw[4]:#04x})"
    return "OK", f"div_num {doc.get('div_num')} nominal (fine tune {doc.get('vco_fine_tune')})"


def assess(session, baseline=None):
    dual_v = _load("verify_android_dual_sweep_session")
    health = _load("verify_android_receiver_health")
    man = json.load(open(os.path.join(session, "manifest.json"), encoding="utf-8"))
    acq = dual_v.verify(session)
    hard = []
    for grp, crit in (acq.get("criteria") or {}).items():
        for k, v in (crit or {}).items():
            if v is not True:
                hard.append(f"{grp}: {k}")
    if acq.get("verdict") not in ("PASS",):
        hard.append(f"dual-sweep verifier verdict {acq.get('verdict')}")
    bl = health.load_baseline(baseline) if baseline else None
    h = health.assess(session, bl)
    deaf = {(f["rx"], f["slot"]): f["kind"] for f in h.get("dh1_flags", [])}
    dh2 = {}
    for run in h.get("dh2_runs", []):
        for s in range(run["first_slot"], run["last_slot"] + 1):
            dh2[(run["rx"], s)] = run
    dh2_ref_baseline = bool(bl)
    floors = {}
    if baseline:
        mod = json.load(open(os.path.join(baseline, "bes_baseline.json"), encoding="utf-8"))
        for f in mod["frequencies"]:
            floors[f["hz"]] = {
                r: ((f["receivers"].get(r) or {}).get("legacy_median_floor_dbfs_median")
                    if "legacy_median_floor_dbfs_median" in (f["receivers"].get(r) or {})
                    else (f["receivers"].get(r) or {}).get("floor_dbfs_median"))
                for r in ("RX-A", "RX-B")
            }
    dual = {r["slot"]: r for r in (_rows(session, "dual_slots.jsonl") or [])}
    cal = {r["slot"]: r for r in (_rows(session, "vpr_calibrated.jsonl") or [])}
    out_slots = {}
    for role in ("RX-A", "RX-B"):
        tl = {r["slot"]: r for r in (_rows(session, f"timeline_{role[-1]}.jsonl") or []) if "slot" in r}
        rec = man.get("receivers", {}).get(role, {}) or {}
        stats = rec.get("stats") or {}
        dt = rec.get("delivery_timing") or {}
        per_sec = (dt.get("per_second") or {}).get("rows") or []
        cols = (dt.get("per_second") or {}).get("columns") or []
        ring = stats.get("ring_capacity")
        first = stats.get("first_callback_ns")
        blocks = _rows(session, f"blocks_{role[-1]}.jsonl") or []
        slots_sorted = sorted(tl)
        bi = 0
        for i, s in enumerate(slots_sorted):
            row = tl[s]
            if row.get("status") == "INITIAL":
                continue
            flags = []
            nxt = tl.get(slots_sorted[i + 1]) if i + 1 < len(slots_sorted) else None
            # ---------------- acquisition (hard limits, existing)
            if row.get("status") != "OK":
                flags.append(("ACQUISITION_INVALID", f"slot status {row.get('status')}", f"acq:{role}:slot{s}"))
            if per_sec and first is not None and row.get("t_request_ns") is not None:
                k0 = int((row["t_request_ns"] - first) // 1_000_000_000)
                end = (nxt or {}).get("t_request_ns")
                k1 = int(((end - 1) if end is not None else row["t_request_ns"]) - first) // 1_000_000_000   # slot ends before the next request
                for k in range(max(0, k0), min(len(per_sec) - 1, k1) + 1):
                    sec = dict(zip(cols, per_sec[k]))
                    if sec.get("late", 0) > 0:
                        flags.append(("ACQUISITION_INVALID", f"late callback (> {LATE_GAP_MS} ms) in second {k}", f"acq:{role}:sec{k}"))
                    if ring and sec.get("max_ring_fill_bytes", 0) > RING_WARN_FRACTION * ring:
                        flags.append(("DEGRADED_EVIDENCE", f"ring fill {sec['max_ring_fill_bytes']} B > {RING_WARN_FRACTION:.0%} in second {k}", f"timing:{role}:sec{k}"))
            # ---------------- timing warnings (review)
            if row.get("ctrl_errors"):
                flags.append(("DEGRADED_EVIDENCE", f"{row['ctrl_errors']} control-transfer error(s) in the retune", f"timing:{role}:slot{s}"))
            if row.get("clock_bracket_ok") is False:
                flags.append(("DEGRADED_EVIDENCE", "clock bracket violation", f"timing:{role}:slot{s}"))
            if (row.get("lateness_ms") or 0) > LATENESS_WARN_MS:
                flags.append(("DEGRADED_EVIDENCE", f"request lateness {row['lateness_ms']:.1f} ms > {LATENESS_WARN_MS} ms", f"timing:{role}:slot{s}"))
            # ---------------- receiver
            pll = row.get("pll") or {}
            tstate, tdet = _tuner(row)
            not_locked = pll.get("status") == "NOT_LOCKED"
            deaf_kind = deaf.get((role, s))
            if deaf_kind:
                flags.append(("RECEIVER_FAULT", f"DH-1 {deaf_kind} (confirmed deaf dwell; observation invalid)", f"equipment:{role}:slot{s}"))
            if not_locked:
                flags.append(("RECEIVER_FAULT", "PLL not locked at librtlsdr's checks (tuning unverified)", f"equipment:{role}:slot{s}"))
            if tstate == "UNEXPECTED_DIVIDER":
                if deaf_kind or not_locked:
                    flags.append(("RECEIVER_FAULT", f"unexpected divider corroborated by {'deaf dwell' if deaf_kind else 'failed lock'}: {tdet}", f"equipment:{role}:slot{s}"))
                else:
                    flags.append(("DEGRADED_EVIDENCE", f"unexpected divider (review): {tdet}", f"equipment:{role}:slot{s}"))
            run = dh2.get((role, s))
            if run:
                if dh2_ref_baseline:
                    flags.append(("RECEIVER_FAULT", f"DH-2 persistent asymmetry vs baseline (run {run['first_slot']}-{run['last_slot']})", f"equipment:{role}:dh2:{run['first_slot']}"))
                else:
                    flags.append(("DEGRADED_EVIDENCE", "DH-2 run on a session-median reference (receiver attribution uncertain)", f"equipment:dh2:{run['first_slot']}"))
            # ---------------- data
            d = dual.get(s)
            if d is None or not d.get("shared_valid"):
                flags.append(("INSUFFICIENT_DATA", "no shared-valid dual slot", f"data:slot{s}"))
            elif (d.get("a_blocks") if role == "RX-A" else d.get("b_blocks") or 0) < MIN_BLOCKS:
                flags.append(("INSUFFICIENT_DATA", f"< {MIN_BLOCKS} complete blocks", f"data:{role}:slot{s}"))
            # ---------------- clipping (blocks inside the slot's valid span)
            lo = row.get("valid_from_accepted"); hi = (nxt or {}).get("accepted_at_request")
            if lo is not None and hi is not None:
                while bi < len(blocks) and blocks[bi]["to_accepted"] <= lo:
                    bi += 1
                j = bi; clip = 0.0
                while j < len(blocks) and blocks[j]["from_accepted"] < hi:
                    clip = max(clip, blocks[j].get("clipped_fraction") or 0.0); j += 1
                if clip > 0:
                    flags.append(("DEGRADED_EVIDENCE", f"clipping: max block clipped fraction {clip:.4f}", f"clipping:{role}:slot{s}"))
            # ---------------- noise floor vs this receiver's baseline floor (review)
            if floors and d is not None:
                hz = row.get("planned_hz")
                fl = floors.get(hz, {})
                fa, fb = d.get("a_floor_dbfs"), d.get("b_floor_dbfs")
                if None not in (fa, fb, fl.get("RX-A"), fl.get("RX-B")):
                    da, db = fa - fl["RX-A"], fb - fl["RX-B"]
                    mine, other = (da, db) if role == "RX-A" else (db, da)
                    if abs(mine) > FLOOR_REVIEW_DB and abs(other) <= FLOOR_REVIEW_DB:
                        flags.append(("DEGRADED_EVIDENCE", f"noise floor {mine:+.1f} dB from this receiver's baseline floor, other receiver {other:+.1f} dB (review)", f"frontend:{role}:slot{s}"))
            out_slots.setdefault(s, {})[role] = {"flags": flags, "tuner_state": tstate, "tuner_detail": tdet,
                                                  "class": next((c for c in PRECEDENCE if any(f[0] == c for f in flags)), "HEALTHY")}
    # ---------------- RF change (healthy slots only) and slot class
    summary = {c: 0 for c in PRECEDENCE}
    for s, per in out_slots.items():
        c = cal.get(s)
        change = None
        if c:
            z, ch = (c.get("thresholds") or {}).get("z") or {}, c.get("change_db") or {}
            big = lambda k: abs(z.get(k) or 0) >= 4 and abs(ch.get(k) or 0) >= 3
            if big("AB"):
                change = "DIFFERENTIAL"
            elif big("A") and big("B") and (ch.get("A") or 0) * (ch.get("B") or 0) > 0:
                change = "COMMON_MODE"
        worst = min((PRECEDENCE.index(v["class"]) for v in per.values()), default=PRECEDENCE.index("INSUFFICIENT_DATA"))
        cls = PRECEDENCE[worst]
        if hard and cls in ("HEALTHY", "DEGRADED_EVIDENCE", "INSUFFICIENT_DATA", "RECEIVER_FAULT"):
            cls = "ACQUISITION_INVALID" if PRECEDENCE.index("ACQUISITION_INVALID") < worst else cls
        if cls == "HEALTHY" and change:
            cls = "HEALTHY_WITH_RF_CHANGE"
        per["slot_class"] = cls
        per["rf_change"] = change if c else "NOT_EVALUATED (no calibrated VPR layer)"
        summary[cls] += 1
    faults = sorted({(r, s) for s, per in out_slots.items() for r in ("RX-A", "RX-B")
                     if r in per and any(f[0] == "RECEIVER_FAULT" for f in per[r]["flags"])}, key=lambda x: (x[1], x[0]))
    deaf_any = any(k for k in deaf)
    return {"version": VERSION, "rules": RULES, "session": os.path.basename(os.path.normpath(session)), "run_id": man.get("run_id"),
            "baseline": os.path.basename(os.path.normpath(baseline)) if baseline else None,
            "acquisition": {"dual_verifier": acq.get("verifier"), "verdict": acq.get("verdict"), "hard_limit_failures": hard},
            "dh2_reference": h.get("dh2_reference"), "slot_class_counts": summary,
            "receiver_fault_slots": [{"rx": r, "slot": s} for r, s in faults],
            "baseline_promotion": {"policy": "M4.2-BASELINE/1 (proposed; operator policy 2026-11-12)",
                                   "automatic_promotion_blocked": bool(deaf_any or hard),
                                   "reasons": (["confirmed deaf dwell(s): " + ", ".join(f"{r} slot {s}" for r, s in sorted(deaf, key=lambda x: x[1]))] if deaf_any else [])
                                              + (["acquisition hard limit(s): " + "; ".join(hard)] if hard else []),
                                   "review_required": summary["DEGRADED_EVIDENCE"] > 0,
                                   "note": "recording preserved; affected observations invalid; nothing deleted or demoted"},
            "slots": {str(s): v for s, v in sorted(out_slots.items())}}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("session"); ap.add_argument("--baseline"); ap.add_argument("--out")
    a = ap.parse_args(argv)
    r = assess(a.session, a.baseline)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:
            json.dump(r, f, indent=1)
    print(json.dumps({k: r[k] for k in ("version", "run_id", "acquisition", "slot_class_counts", "receiver_fault_slots", "baseline_promotion")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
