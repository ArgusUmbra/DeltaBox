#!/usr/bin/env python3
"""Read-only receiver-health report for an Android dual-sweep session (Phase 010W).  PROPOSED rules, not a gate:
the result is a diagnostic report; it changes no verdict, no baseline and no evidence.

Rules as defined in results/processed/phase8_task010w_rxb_deaf_dwell/PHASE_010W_REPORT.md section 5 (offline evaluation
dwell_health_eval.py).  X is the receiver assessed, Y the other one; d a scored slot; d-1, d+1 the plan's neighbours.

  dwell measures   P_X(d)  median block power_dbfs, F_X(d) median block peak_over_floor_db, over the complete blocks
                   that lie inside the slot's attributed valid bytes [valid_from_accepted, next accepted_at_request);
                   at least 3 blocks, else the slot is not measured
  DH-1 (transient deaf dwell), only where d-1 and d+1 are measured on both receivers and are exactly one 200 kHz
  plan step away (the neighbours share about 80 % of the 1.024 MHz window; plan wraps are not neighbours):
     notch_X  = P_X(d) - min(P_X(d-1), P_X(d+1))        onset_X = P_X(d) - P_X(d-1)        (dB; negative = lower)
     F1 notch:  notch_X <= -15 dB              F1 onset: onset_X <= -15 dB
     F2:        the same quantity for Y > -5 dB  (the other receiver does not show it: not the RF environment or plan)
     F3:        F_X(d) <= 6 dB                (no station structure left in the 1 MHz window)
     DEAF_DWELL = F1 notch & F2(notch) & F3;   DEAF_ONSET = (not DEAF_DWELL) & F1 onset & F2(onset) & F3
     F4 (reported, not required): block index of the power step relative to the retune acknowledgement
  DH-2 (persistent collapse):
     asym_X(d) = (P_X(d) - ref_X(hz)) - (P_Y(d) - ref_Y(hz))   flagged when <= -10 dB for >= 5 consecutive slots
     (consecutive = consecutive slot numbers measured on both receivers).  ref = the baseline's per-frequency
     power median when a BES baseline is given (--baseline); otherwise the median over ALL of this session's visits of
     that frequency by that receiver (operationalisation of "robust multi-cycle reference"; it fails when most visits
     of a frequency are themselves collapsed, so a baseline is preferred).
  Classification: a DEAF_DWELL outside every DH-2 run is TRANSIENT; a DH-2 run is PERSISTENT (with the DEAF_ONSET, if
  any, at or one slot before its start).  No absolute power threshold is used.

Optional (010W): when the timeline rows carry "tuner_state" (deltabox.tuner_state/1) the raw tuner bytes are decoded
independently here and reported per flagged slot and its predecessor.

usage: verify_android_receiver_health.py SESSION_DIR [--baseline BES_DIR_OR_bes_baseline.json] [--out OUT.json]"""
import argparse
import json
import os
import statistics as st
import sys

VERSION = "verify_android_receiver_health/1"
RULES = {
    "status": "PROPOSED (Phase 010W): diagnostic report only, not a gate",
    "dh1": {"notch_db": -15.0, "other_receiver_gt_db": -5.0, "flatness_max_db": 6.0, "min_blocks": 3,
            "neighbour_step_hz": 200_000},
    "dh2": {"asymmetry_max_db": -10.0, "min_consecutive_slots": 5},
}
BLOCK_BYTES = 20480
R82XX_CHECK_VAL = 0x69          # librtlsdr: tuner register 0x00 identifies an R82xx (R82XX_CHECK_VAL)


def jl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def dwell_measures(session, rx):
    """{slot: {hz, p, pof, n, ack, row}} for one receiver ('A' or 'B')"""
    rows = [e for e in jl(os.path.join(session, f"timeline_{rx}.jsonl")) if "valid_from_accepted" in e]
    blocks = [b for b in jl(os.path.join(session, f"blocks_{rx}.jsonl")) if b.get("complete")]
    out, j = {}, 0
    for i, e in enumerate(rows):
        lo = e["valid_from_accepted"]
        hi = rows[i + 1]["accepted_at_request"] if i + 1 < len(rows) else float("inf")
        while j < len(blocks) and blocks[j]["from_accepted"] < lo:
            j += 1
        sel, k = [], j
        while k < len(blocks) and blocks[k]["from_accepted"] < hi:
            if blocks[k]["to_accepted"] <= hi:
                sel.append(blocks[k])
            k += 1
        if len(sel) >= RULES["dh1"]["min_blocks"]:
            out[e["slot"]] = {"hz": e["planned_hz"], "p": st.median(b["power_dbfs"] for b in sel),
                              "pof": st.median(b["peak_over_floor_db"] for b in sel), "n": len(sel),
                              "ack": e.get("accepted_at_ack"), "row": e}
    return out, blocks


def step_block(blocks, ack, before, after):
    """F4: first block within [-6, +4] blocks of ack whose power is nearer the new level, relative to ack (blocks)"""
    if ack is None:
        return None
    for b in blocks:
        if ack - 6 * BLOCK_BYTES <= b["from_accepted"] <= ack + 4 * BLOCK_BYTES and abs(b["power_dbfs"] - after) < abs(b["power_dbfs"] - before):
            return round((b["from_accepted"] - ack) / BLOCK_BYTES, 1)
    return None


def bitrev(b):
    return int(f"{b:08b}"[::-1], 2)


def decode_tuner_state(ts):
    """Independent decode of the raw bytes in a tuner_state record (deltabox.tuner_state/1).  'documented' = the meaning
    librtlsdr's own code gives the field (tuner_r82xx.c); 'hypothesis' = inferred, not documented."""
    if not ts:
        return None
    out = {"schema": ts.get("schema")}
    st5 = ts.get("status_read_raw")
    if st5 and len(st5) == 5:
        v = [bitrev(x) for x in st5]
        out["status"] = {"r0_is_check_value": st5[0] == R82XX_CHECK_VAL,
                         "documented": {"lock": bool(v[2] & 0x40), "vco_fine_tune": (v[4] & 0x30) >> 4},
                         "hypothesis": {"r2_low6_vco_band": v[2] & 0x3F}}
    w = ts.get("pll_write_raw")
    if w and len(w) == 7:
        ni, si = w[4] & 0x3F, w[4] >> 6
        out["pll_write"] = {"documented": {"div_num": (w[0] & 0xE0) >> 5, "refdiv2": bool(w[0] & 0x10),
                                           "vco_current": (w[2] & 0xE0) >> 5, "pw_sdm": bool(w[2] & 0x08),
                                           "nint": 4 * ni + si + 13, "sdm": w[5] | (w[6] << 8)}}
    out["vco_current_retry_writes"] = ts.get("vco_current_retry_writes")
    return out


def load_baseline(path):
    if not path:
        return None
    p = path if path.endswith(".json") else os.path.join(path, "bes_baseline.json")
    with open(p, encoding="utf-8") as f:
        b = json.load(f)
    ref = {"A": {}, "B": {}}
    for f in b["frequencies"]:
        for rx in "AB":
            r = f["receivers"].get("RX-" + rx, {})
            m = (r.get("power_dbfs") or {}).get("median")
            if m is not None:
                ref[rx][f["hz"]] = m
    return {"baseline_id": b.get("baseline_id"), "file": os.path.abspath(p), "ref": ref}


def dh2_runs(sx, sy, ref_x, ref_y, role):
    """runs of >= min_consecutive_slots consecutive slot numbers with asym_X <= asymmetry_max_db"""
    c2 = RULES["dh2"]
    runs, cur = [], []

    def close():
        if len(cur) >= c2["min_consecutive_slots"]:
            runs.append({"rx": role, "first_slot": cur[0][0], "last_slot": cur[-1][0], "slots": len(cur),
                         "worst_asymmetry_db": round(min(a for _, a in cur), 3)})

    for s in sorted(set(sx) & set(sy)):
        hz = sx[s]["hz"]
        asym = None
        if hz in ref_x and hz in ref_y:
            asym = (sx[s]["p"] - ref_x[hz]) - (sy[s]["p"] - ref_y[hz])
        if asym is not None and asym <= c2["asymmetry_max_db"]:
            if cur and s != cur[-1][0] + 1:
                close()
                cur = []
            cur.append((s, asym))
        else:
            close()
            cur = []
    close()
    return runs


def assess(session, baseline=None):
    S = {rx: dwell_measures(session, rx) for rx in "AB"}
    c1 = RULES["dh1"]
    flags, scored = [], 0
    for x, y in (("A", "B"), ("B", "A")):
        sx, blocks = S[x]
        sy, _ = S[y]
        for s, v in sorted(sx.items()):
            if not all(k in sx and k in sy for k in (s - 1, s, s + 1)):
                continue
            if abs(sx[s - 1]["hz"] - v["hz"]) != c1["neighbour_step_hz"] or abs(sx[s + 1]["hz"] - v["hz"]) != c1["neighbour_step_hz"]:
                continue
            scored += 1
            notch = v["p"] - min(sx[s - 1]["p"], sx[s + 1]["p"])
            onset = v["p"] - sx[s - 1]["p"]
            notch_y = sy[s]["p"] - min(sy[s - 1]["p"], sy[s + 1]["p"])
            onset_y = sy[s]["p"] - sy[s - 1]["p"]
            f3 = v["pof"] <= c1["flatness_max_db"]
            kind = None
            if notch <= c1["notch_db"] and notch_y > c1["other_receiver_gt_db"] and f3:
                kind = "DEAF_DWELL"
            elif onset <= c1["notch_db"] and onset_y > c1["other_receiver_gt_db"] and f3:
                kind = "DEAF_ONSET"
            if not kind:
                continue
            row = {"rx": "RX-" + x, "slot": s, "hz": v["hz"], "kind": kind, "notch_db": round(notch, 3),
                   "onset_db": round(onset, 3), "other_notch_db": round(notch_y, 3), "other_onset_db": round(onset_y, 3),
                   "peak_over_floor_db": round(v["pof"], 3), "power_dbfs": round(v["p"], 3),
                   "previous": {"slot": s - 1, "hz": sx[s - 1]["hz"], "power_dbfs": round(sx[s - 1]["p"], 3)},
                   "onset_step_blocks_vs_ack": step_block(blocks, v["ack"], sx[s - 1]["p"], v["p"])}
            if kind == "DEAF_DWELL":
                row["recovery_step_blocks_vs_next_ack"] = step_block(blocks, sx[s + 1]["ack"], v["p"], sx[s + 1]["p"])
            for key, slot in (("tuner_state", s), ("previous_tuner_state", s - 1)):
                d = decode_tuner_state(sx[slot]["row"].get("tuner_state"))
                if d:
                    row[key] = d
            flags.append(row)
    # DH-2
    c2 = RULES["dh2"]
    if baseline:
        ref, ref_kind = baseline["ref"], f"baseline {baseline['baseline_id']}"
    else:
        ref, ref_kind = {}, "session median over all visits of each frequency (no baseline given)"
        for rx in "AB":
            by = {}
            for v in S[rx][0].values():
                by.setdefault(v["hz"], []).append(v["p"])
            ref[rx] = {hz: st.median(ps) for hz, ps in by.items()}
    persistent = []
    for x, y in (("A", "B"), ("B", "A")):
        persistent += dh2_runs(S[x][0], S[y][0], ref[x], ref[y], "RX-" + x)
    for f in flags:
        f["class"] = "TRANSIENT" if f["kind"] == "DEAF_DWELL" else "ONSET_WITHOUT_RECOVERY"
        for r in persistent:
            if r["rx"] == f["rx"] and r["first_slot"] - 1 <= f["slot"] <= r["last_slot"]:
                f["class"] = "PERSISTENT_ONSET" if f["kind"] == "DEAF_ONSET" else "INSIDE_PERSISTENT_RUN"
    verdict = "PERSISTENT_FAULT" if persistent else ("TRANSIENT_FAULTS" if flags else "NO_FLAGS")
    warning = None
    if persistent and not baseline:
        # the session median is itself pulled down when most visits of a frequency are collapsed: the receiver that is
        # NOT at fault can then appear low (seen on 20261111_000003 without its baseline).  Reported, not resolved.
        warning = ("DH-2 used the session median as reference: receiver attribution of the runs is not reliable when a "
                   "collapse covers most visits; re-run with --baseline")
    return {"verifier": VERSION, "rules": RULES, "session": os.path.basename(os.path.normpath(session)),
            "dh1_scored_receiver_dwells": scored, "measured_slots": {f"RX-{rx}": len(S[rx][0]) for rx in "AB"},
            "dh1_flags": flags, "dh2_reference": ref_kind, "dh2_reference_warning": warning,
            "dh2_runs": persistent, "dh2_flagged_slots": {r: sum(x["slots"] for x in persistent if x["rx"] == r) for r in ("RX-A", "RX-B")},
            "verdict": verdict,
            "note": "dataset-specific diagnostic; not a gate and not a proven detection rate"}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--baseline")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = assess(a.session, load_baseline(a.baseline))
    text = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:   # never overwrite an earlier report
            f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
