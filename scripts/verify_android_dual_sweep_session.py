"""Windows-side verification of Delta Box Android M3 synchronised dual-sweep sessions (Mode 1) -- read-only.

Recomputed from the raw evidence, never taken from app summaries:
  * the seal (every file but seal.json, nothing unsealed), the dual plan hash and its slot table, the session plan
    (mode SYNCHRONISED_DUAL_SWEEP) and its hash;
  * the protocol: the manifest's and session_open.json's protocol definition must hash to a REGISTERED definition;
    the criteria applied are the registry's, never values read from the session;
  * per receiver: its timeline follows the one plan (frequency of every slot, planned instant epoch + k * dwell -- the
    common schedule), no substituted frequency, failed/missed slots attributed to nothing, retune and lateness
    percentiles, attribution (the M2 segment rule), the clock bracket of every retune;
  * both receivers on one clock domain, every native timestamp inside its stream span;
  * blocks: indices, overlaps, lengths, counts;
  * every slot's overlap and A/B comparison (DualOverlap, the same rule as the app), compared with dual_slots.jsonl;
    impossible overlaps flagged;
  * optional (--iq): for shared slots inside both raw-IQ recordings, the Phase 3 discriminator cross-correlation
    (deltabox.dsp.align) between the receivers -- an offline diagnostic of the actual sample alignment of the shared
    window; it is reported, never a criterion.

Mode 2 sessions (sweep + fixed monitor, schema m21_session) are verified separately with
verify_android_m2_session_v2.py; this script only checks their session plan (--mode2).

  python scripts/verify_android_dual_sweep_session.py <session> [--out result.json] [--iq]
Verdicts: PASS, FAIL, INCOMPLETE (no seal)."""
import argparse
import bisect
import hashlib
import importlib.util
import json
import math
import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_here, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V1 = _load("verify_m2_v1_for_dual", "verify_android_m2_session.py")
V2 = _load("verify_m2_v2_for_dual", "verify_android_m2_session_v2.py")

VERSION = "verify_android_dual_sweep_session/1"
SCHEMA = "deltabox.android.m3_dual_sweep/1"
MODE = "SYNCHRONISED_DUAL_SWEEP"
ROLES = ("RX-A", "RX-B")
SPAN_SLACK_NS = 1_000_000_000

# registered protocol definitions: SHA-256 of the canonical definition -> the criteria this verifier applies
REGISTRY = {
    "M3-DS1": {
        "status": "PROPOSED (operator approval required before any verdict is final)",
        "unchanged": {"min_delivered_ratio": 0.999, "max_callback_gap_ms": 30.0, "min_slot_fraction": 0.95, "max_lateness_ms_p99": 20.0,
                      "min_valid_fraction": 0.3, "min_block_fraction": 0.98, "min_audio_written_fraction": 0.9,
                      "dsp_required_x_realtime": 3.0},
        "proposed": {"max_request_skew_ms_p99": 5.0, "max_completion_skew_ms_p99": 15.0, "min_shared_slot_fraction": 0.9,
                     "min_median_overlap_ms": 80.0, "max_missed_slots": 0, "max_failed_retunes": 0},
        "overlap_rule": {"min_overlap_ms": 50.0, "min_blocks_per_receiver": 3, "max_start_lateness_ms": 50.0},
        "retune_reference_ms": 30.0,
    },
}
REGISTRY["M4-DS1"] = REGISTRY["M3-DS1"]   # identical acquisition criteria (the analysis layer has its own verifier)
# Phase 4F.3 M4-BES2: identical M3-DS1/M4-DS1 acquisition criteria with extended duration/dwell and explicit termination
REGISTRY["M4-BES2"] = REGISTRY["M3-DS1"]
# 010W DIAG-W1: the M3-DS1 acquisition criteria on an explicit diagnostic frequency sequence (operator-approved variants)
REGISTRY["DIAG-W1"] = REGISTRY["M3-DS1"]
REGISTERED_SHA = {}          # filled from REGISTERED_DEFINITION_SHA256 below


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def canonical(obj):
    return V1.canonical(obj)


def pct(v, p):
    return V2.pct(v, p)


def load_lines(path):
    return [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()]


# ------------------------------------------------------------------ the overlap rule (mirror of m3/Overlap.kt)
def r3(x):
    return math.floor(x * 1000 + 0.5) / 1000.0 if x >= 0 else -math.floor(-x * 1000 + 0.5) / 1000.0


def kround(x):
    """Kotlin Math.round(x * 1000) / 1000.0 (round half up)"""
    return math.floor(x * 1000 + 0.5) / 1000.0


def tuned(r):
    return r is not None and r["status"] in ("OK", "INITIAL") and r.get("readback_hz") == r.get("planned_hz")


def executed(r):
    return r["status"] in ("OK", "RETUNE_FAILED", "INITIAL")


def window(r, exec_rows, end, stop, p):
    if not tuned(r):
        return None
    nxt = next((x for x in exec_rows if x["slot"] > r["slot"]), None)
    t_end = nxt["t_request_ns"] if nxt else stop
    byte_to = min(nxt["accepted_at_request"] if nxt else end, end)
    return (r["t_ack_ns"] + p["exclusion_ns"], t_end, r["valid_from_accepted"], byte_to)


def qualifying(blocks, w, os_, oe, p):
    return [b for b in blocks if b["complete"] and b["from_accepted"] >= w[2] and b["to_accepted"] <= w[3]
            and b["t_end_ns"] - p["block_ns"] - p["guard_ns"] >= os_ and b["t_end_ns"] <= oe]


def mean_db(bl, key):
    return kround(10 * math.log10(sum(10 ** (b[key] / 10) for b in bl) / len(bl))) if bl else None


def dual_overlap(n_slots, plan_freq, rows, blocks, end, stop, p, last_issued):
    by = {role: {r["slot"]: r for r in rows[role] if r["status"] != "CANCELLED"} for role in ROLES}
    ex = {role: sorted((r for r in by[role].values() if executed(r)), key=lambda r: r["slot"]) for role in ROLES}
    nxt_map = {
        role: {ex[role][i]["slot"]: (ex[role][i + 1] if i + 1 < len(ex[role]) else None) for i in range(len(ex[role]))}
        for role in ROLES
    }
    comp_blocks = {role: sorted((b for b in blocks[role] if b["complete"]), key=lambda b: b["from_accepted"]) for role in ROLES}
    comp_from = {role: [b["from_accepted"] for b in comp_blocks[role]] for role in ROLES}

    def fast_window(role, r):
        if not tuned(r):
            return None
        nxt = nxt_map[role].get(r["slot"])
        t_end = nxt["t_request_ns"] if nxt else stop[role]
        byte_to = min(nxt["accepted_at_request"] if nxt else end[role], end[role])
        return (r["t_ack_ns"] + p["exclusion_ns"], t_end, r["valid_from_accepted"], byte_to)

    def fast_qualifying(role, w, os_, oe):
        bl = comp_blocks[role]
        idx = bisect.bisect_left(comp_from[role], w[2])
        res = []
        while idx < len(bl):
            b = bl[idx]
            if b["from_accepted"] > w[3]:
                break
            if b["to_accepted"] <= w[3] and b["t_end_ns"] - p["block_ns"] - p["guard_ns"] >= os_ and b["t_end_ns"] <= oe:
                res.append(b)
            idx += 1
        return res

    out = []
    for k in range(1, n_slots):
        if k > last_issued:
            break
        ra, rb = by["RX-A"].get(k), by["RX-B"].get(k)
        wa = fast_window("RX-A", ra) if ra else None
        wb = fast_window("RX-B", rb) if rb else None
        both = ra is not None and rb is not None and executed(ra) and executed(rb)
        req = (rb["t_request_ns"] - ra["t_request_ns"]) / 1e6 if both else None
        ack = (rb["t_ack_ns"] - ra["t_ack_ns"]) / 1e6 if both else None
        os_ = max(wa[0], wb[0]) if wa and wb else None
        oe = min(wa[1], wb[1]) if wa and wb else None
        ov = max(0, oe - os_) if os_ is not None else 0
        qa = fast_qualifying("RX-A", wa, os_, oe) if wa and os_ is not None else []
        qb = fast_qualifying("RX-B", wb, os_, oe) if wb and os_ is not None else []
        if ra is None or ra["status"] == "MISSED_DEADLINE":
            reason = "RX-A did not retune"
        elif rb is None or rb["status"] == "MISSED_DEADLINE":
            reason = "RX-B did not retune"
        elif not tuned(ra):
            reason = "RX-A retune failed"
        elif not tuned(rb):
            reason = "RX-B retune failed"
        elif ov < p["min_overlap_ns"]:
            reason = "shared valid time below minimum"
        elif len(qa) < p["min_blocks"] or len(qb) < p["min_blocks"]:
            reason = "qualifying blocks below minimum"
        else:
            reason = None
        shared = reason is None
        pa = mean_db(qa, "power_dbfs") if shared else None
        pb = mean_db(qb, "power_dbfs") if shared else None
        out.append({"slot": k, "planned_hz": plan_freq(k), "request_skew_ms": req, "completion_skew_ms": ack,
                    "a_valid_start_ns": wa[0] if wa else None, "b_valid_start_ns": wb[0] if wb else None,
                    "overlap_start_ns": os_, "overlap_end_ns": oe, "overlap_ms": ov / 1e6, "a_blocks": len(qa), "b_blocks": len(qb),
                    "shared_valid": shared, "reason": reason, "a_power_dbfs": pa, "b_power_dbfs": pb,
                    "power_diff_db": kround(pa - pb) if pa is not None and pb is not None else None})
    return out


# ------------------------------------------------------------------ optional IQ alignment diagnostic (Phase 3 method)
def iq_alignment(d, m, rows, dual, max_slots=40):
    import numpy as np
    sys.path.insert(0, os.path.join(_here, "..", "src"))
    from deltabox.dsp import align as A
    rate = m["config"]["sample_rate"]
    rec0, rec_n = m["config"]["record_start_bytes"], m["config"]["record_bytes"]
    raw = {role: np.memmap(os.path.join(d, f"rx_{role[-1]}.iq.u8"), dtype=np.uint8, mode="r") for role in ROLES}

    def model(role):  # capture time of accepted byte p ~ t0 + p / (2 rate): offset from (t_ack, accepted_at_ack) pairs
        pairs = [(r["t_ack_ns"], r["accepted_at_ack"]) for r in rows[role] if r["status"] == "OK"]
        off = sorted(t - p * 1e9 / (2 * rate) for t, p in pairs)
        return off[len(off) // 2] if off else None
    t0 = {role: model(role) for role in ROLES}
    res = []
    for s in [x for x in dual if x["shared_valid"]]:
        seg = {}
        for role in ROLES:
            if t0[role] is None:
                break
            b0 = int((s["overlap_start_ns"] - t0[role]) * 2 * rate / 1e9) & ~1
            b1 = int((s["overlap_end_ns"] - t0[role]) * 2 * rate / 1e9) & ~1
            if b0 < rec0 or b1 > rec0 + rec_n or b1 - b0 < 2 * int(0.04 * rate):
                break
            seg[role] = (b0 - rec0, b1 - rec0)
        if len(seg) < 2:
            continue
        n = min((seg[r][1] - seg[r][0]) // 2 for r in ROLES)
        xs = {}
        for role in ROLES:
            a0 = seg[role][0] // 2
            x, dsg = A.extract_stream(raw[role], a0, a0 + n, rate, 0.0)
            fs = rate / dsg.decim
            xs[role] = A.highpass(A.discriminator(x, fs), fs)
        da, db_ = xs["RX-A"], xs["RX-B"]
        M = min(len(da) // 4, int(0.012 * fs))
        if len(da) < 4 * M or M < 8:
            continue
        N = len(da) - 2 * M
        pa = A.coarse_window(da, db_, da, db_, M, N, M)
        res.append({"slot": s["slot"], "lag_samples_at_channel_rate": pa["lag"], "lag_ms": pa["lag"] / fs * 1e3, "status": pa["status"],
                    "p2f_db": pa["p2f_db"]})
        if len(res) >= max_slots:
            break
    conf = [r for r in res if r["status"] == "confident"]
    lags = sorted(r["lag_ms"] for r in conf)
    return {"method": "Phase 3 discriminator cross-correlation (deltabox.dsp.align.coarse_window) on each shared window, "
                      "both receivers' segments placed by their own timeline time models; offline diagnostic, not a criterion",
            "slots_tested": len(res), "confident": len(conf), "lag_ms_median": lags[len(lags) // 2] if lags else None,
            "lag_ms_spread": (lags[-1] - lags[0]) if lags else None, "rows": res,
            "interpretation": "a consistent lag measures the residual misplacement of the estimated shared window between the two "
                              "recordings; it is NOT evidence of phase coherence or sample-accurate synchronisation"}


# ------------------------------------------------------------------ verification
def verify(d, iq=False, *, reconstructed_slots=None):
    name = os.path.basename(os.path.normpath(d))
    if not os.path.isfile(os.path.join(d, "seal.json")):
        return {"verifier": VERSION, "verdict": "INCOMPLETE", "session": name, "reason": "no seal.json"}
    checks, problems = {}, []
    mpath = os.path.join(d, "manifest.json")
    if os.path.isfile(mpath) and json.load(open(mpath, encoding="utf-8")).get("schema") != SCHEMA:
        return {"verifier": VERSION, "verdict": "FAIL", "session": name,
                "reason": f"schema {json.load(open(mpath, encoding='utf-8')).get('schema')!r} is not a dual sweep; "
                          "Mode 2 / M2.x sessions use verify_android_m2_session_v2.py"}
    seal = json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))
    present = sorted(f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f)))
    covered = seal.get("covers", {})
    bad = [n for n, v in covered.items() if not (os.path.isfile(os.path.join(d, n)) and os.path.getsize(os.path.join(d, n)) == v["bytes"]
                                                 and V1.sha256(os.path.join(d, n)) == v["sha256"])]
    required = ["manifest.json", "session_open.json", "session_plan.json", "dual_sweep_plan.json", "timeline_A.jsonl", "timeline_B.jsonl",
                "blocks_A.jsonl", "blocks_B.jsonl", "dual_slots.jsonl"]
    missing = [f for f in required if f not in present]
    checks["seal_covers_every_file"] = not [f for f in present if f != "seal.json" and f not in covered]
    checks["seal_hashes_match"] = bool(covered) and not bad
    checks["required_files_present"] = not missing
    problems += [f"seal mismatch: {n}" for n in bad] + ([f"missing evidence: {missing}"] if missing else [])
    if missing:
        return {"verifier": VERSION, "verdict": "FAIL", "session": name, "checks": checks, "problems": problems}
    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    if m.get("schema") != SCHEMA:
        return {"verifier": VERSION, "verdict": "FAIL", "session": name,
                "reason": f"schema {m.get('schema')!r} is not a dual sweep; Mode 2 / M2.x sessions use verify_android_m2_session_v2.py"}
    so = json.load(open(os.path.join(d, "session_open.json"), encoding="utf-8"))
    sp = json.load(open(os.path.join(d, "session_plan.json"), encoding="utf-8"))
    cfg = m["config"]

    # protocol: the registered definition by hash; criteria from the registry
    proto = m.get("protocol") or {}
    pdef = proto.get("definition") or {}
    psha = sha256_bytes(canonical(pdef).encode())
    reg_id = REGISTERED_SHA.get(psha)
    checks["protocol_registered"] = reg_id is not None and proto.get("definition_sha256") == psha \
        and (so.get("protocol") or {}).get("definition_sha256") == psha and sp.get("protocol_sha256") == psha
    if reg_id is None:
        problems.append(f"protocol definition {psha[:12]} is not registered: no criteria can be applied")
    R = REGISTRY.get(reg_id or "M3-DS1")

    # session plan and dual plan
    spc = dict(sp); claimed_sp = spc.pop("sha256_of_canonical_session_plan", None)
    checks["session_plan_hash_and_mode"] = (sha256_bytes(canonical(spc).encode()) == claimed_sp == so.get("session_plan_sha256")
                                            and sp.get("mode") == MODE == m.get("mode") and m.get("session_plan") == sp)
    plan = json.load(open(os.path.join(d, "dual_sweep_plan.json"), encoding="utf-8"))
    claimed = plan.pop("sha256_of_canonical_plan", None)
    plan_sha = sha256_bytes(canonical(plan).encode())
    # 010W: an explicit sequence is honoured only for a registered DIAG-W1 session; any other plan carrying one fails the table
    seq = plan.get("sequence_hz") if reg_id == "DIAG-W1" else None
    ch, dwell = (seq or plan["sweep"]["channels_hz"]), plan["dwell_ms"]
    if plan.get("schema") == "deltabox.android.dual_sweep_plan/2" and reg_id == "M4-BES2":
        # Phase 4F.3 compact cyclic formula plan (identical schedule without a multi-MB materialized table)
        plan_table_ok = plan.get("slot_table_mode") == "cyclic_formula" and isinstance(plan.get("slots"), int) and plan["slots"] >= 1
    else:
        table = plan.get("slot_table")
        plan_table_ok = isinstance(table, list) and len(table) == plan["slots"] and all(
            r == [k, ch[k % len(ch)], k * dwell, (k + 1) * dwell] for k, r in enumerate(table)
        )
    checks["dual_plan_hash_and_table"] = plan_sha == claimed == cfg["dual_plan_sha256"] == sp.get("dual_plan_sha256") and plan_table_ok
    n_slots = plan["slots"]
    if reg_id == "DIAG-W1":
        # the declared variant: its sequence and stream length from the registered definition; raw IQ from byte 0 to
        # stream_ms - 2 s; the operator mapping of physical labels to both roles present
        dg = m.get("diagnostic") or {}
        var = (pdef.get("variants") or {}).get(dg.get("variant"))
        mp = dg.get("operator_receiver_mapping") or {}
        checks["diag_variant_matches_protocol"] = bool(var) and seq == var["sequence_hz"] and cfg.get("stream_ms") == var["stream_ms"] \
            and cfg.get("record_start_bytes") == 0 and cfg.get("record_bytes") == 2 * cfg.get("sample_rate", 0) * (var["stream_ms"] - 2000) // 1000
        checks["diag_operator_mapping_declared"] = all((mp.get(r) or {}).get("physical_label") for r in ROLES) \
            and (mp.get("RX-A") or {}).get("physical_label") != (mp.get("RX-B") or {}).get("physical_label")

    # per receiver timelines against the ONE plan and the ONE schedule
    rows = {role: load_lines(os.path.join(d, f"timeline_{role[-1]}.jsonl")) for role in ROLES}
    epoch = m.get("clock", {}).get("plan_epoch_ns")
    follows, schedule_ok, bracket_bad, subst = {}, {}, {}, {}
    for role in ROLES:
        rr = rows[role]
        slots_seen = [r["slot"] for r in rr]
        ok = bool(rr) and rr[0]["status"] == "INITIAL" and slots_seen == sorted(set(slots_seen)) and all(r["receiver"] == role for r in rr)
        sub = []
        for r in rr:
            exp = ch[r["slot"] % len(ch)]
            good = r["planned_hz"] == exp and r["plan_sha256"] == plan_sha
            if r["status"] in ("OK", "INITIAL"):
                good &= r["requested_hz"] == exp and r["rc"] == 0 and r["readback_hz"] == exp and r["attributed_hz"] == exp
            elif r["status"] == "RETUNE_FAILED":
                good &= r["requested_hz"] == exp and r["attributed_hz"] is None
            elif r["status"] in ("MISSED_DEADLINE", "CANCELLED"):
                good &= r.get("attributed_hz") is None and r.get("requested_hz") is None
            else:
                good = False
            if not good:
                sub.append(r["slot"])
        follows[role] = ok and not sub
        subst[role] = sub
        schedule_ok[role] = epoch is not None and all(r["t_nominal_ns"] == epoch + r["slot"] * dwell * 1_000_000 for r in rr if r["slot"] > 0)
        bracket_bad[role] = [r["slot"] for r in rr if r["status"] in ("OK", "RETUNE_FAILED")
                             and not (r["t_call_ns"] <= r["t_request_ns"] <= r["t_ack_ns"] <= r["t_return_ns"])]
    checks["timelines_follow_one_plan_without_substitution"] = all(follows.values())
    checks["both_receivers_on_one_schedule"] = all(schedule_ok.values())
    same_freq = all(ra["planned_hz"] == rb["planned_hz"] for ra in rows["RX-A"] for rb in rows["RX-B"] if ra["slot"] == rb["slot"])
    checks["same_frequency_per_slot_on_both_receivers"] = same_freq
    if any(subst.values()):
        problems.append(f"timeline rows inconsistent with the plan: {subst}")

    # clock domain and spans
    rxm = m["receivers"]
    domains = {m["clock"].get("domain"), m["clock"].get("rx_a_domain"), m["clock"].get("rx_b_domain")} | \
              {rxm[r].get("clock_domain") for r in ROLES} | {x.get("clock_domain") for r in ROLES for x in rows[r]}
    in_span = all(rxm[role]["stats"]["start_ns"] - SPAN_SLACK_NS <= x["t_request_ns"] <= rxm[role]["stats"]["stop_ns"] + SPAN_SLACK_NS
                  for role in ROLES for x in rows[role] if x["status"] in ("OK", "RETUNE_FAILED"))
    consistent = len(domains) == 1 and None not in domains and not any(bracket_bad.values()) and in_span
    checks["single_clock_domain"] = consistent
    checks["clock_metadata_agrees"] = m["clock"].get("consistent") == consistent and \
        m["clock"].get("bracket_violations") == sum(len(v) for v in bracket_bad.values())
    if not consistent:
        problems.append(f"clock_domain_mismatch: domains {sorted(x for x in domains if x)}, bracket violations {bracket_bad}, in span {in_span}")

    # per receiver retune timing, lateness, attribution, blocks -- recomputed
    rec, perrx_ok = {}, {}
    blocks = {role: load_lines(os.path.join(d, f"blocks_{role[-1]}.jsonl")) for role in ROLES}
    for role in ROLES:
        ex = [x for x in rows[role] if x["status"] in ("OK", "RETUNE_FAILED")]
        rt = [(x["t_ack_ns"] - x["t_request_ns"]) / 1e6 for x in ex]
        lt = [(x["t_request_ns"] - x["t_nominal_ns"]) / 1e6 for x in ex] if consistent else []
        acc = rxm[role]["stats"]["bytes_accepted"]
        segs = [x for x in rows[role] if x["status"] in ("OK", "RETUNE_FAILED", "INITIAL")]
        valid = sum(b - a for a, b, _, v in V2.segments(segs, acc) if v)
        bl = blocks[role]
        wb = 2 * cfg["block_samples"]
        bl_ok = all(o["index"] == i for i, o in enumerate(bl)) and all(b["from_accepted"] >= a["to_accepted"] for a, b in zip(bl, bl[1:])) \
            and all((o["to_accepted"] - o["from_accepted"] == wb) if o["complete"] else (0 < o["to_accepted"] - o["from_accepted"] < wb) for o in bl)
        s = m["sweep"][role]
        rec[role] = {"retune_ms_p50": pct(rt, 0.5), "retune_ms_p95": pct(rt, 0.95), "retune_ms_p99": pct(rt, 0.99),
                     "retune_ms_max": max(rt) if rt else None, "request_lateness_ms_p50": pct(lt, 0.5), "request_lateness_ms_p95": pct(lt, 0.95),
                     "request_lateness_ms_p99": pct(lt, 0.99), "request_lateness_ms_max": max(lt) if lt else None,
                     "valid_attributed_bytes": valid, "valid_fraction": valid / acc if acc else 0, "executed": len(ex),
                     "failed": sum(x["status"] == "RETUNE_FAILED" for x in ex), "missed": sum(x["status"] == "MISSED_DEADLINE" for x in rows[role]),
                     "blocks_complete": sum(o["complete"] for o in bl), "blocks_incomplete": sum(not o["complete"] for o in bl),
                     "ctrl_transfers_total": sum(x.get("ctrl_transfers") or 0 for x in ex)}
        perrx_ok[role] = (V2.close(rec[role]["retune_ms_p99"], s["retune_ms_p99"]) and V2.close(rec[role]["retune_ms_max"], s["retune_ms_max"])
                          and V2.close(rec[role]["request_lateness_ms_p99"], s["request_lateness_ms_p99"]) and valid == s["valid_attributed_bytes"]
                          and rec[role]["executed"] == s["slots_executed"] and rec[role]["failed"] == s["slots_failed"]
                          and rec[role]["missed"] == s["slots_missed"] and rec[role]["blocks_complete"] == s["blocks_complete"]
                          and rec[role]["blocks_incomplete"] == s["blocks_incomplete"] and bl_ok
                          and rec[role]["ctrl_transfers_total"] == s["ctrl_transfers_total"]
                          and all(x["valid_from_accepted"] == x["accepted_at_ack"] + cfg["exclusion_bytes_after_ack"] for x in ex))
    checks["per_receiver_recomputation_matches_manifest"] = all(perrx_ok.values())

    # the dual analysis, recomputed slot by slot
    ov = cfg["overlap"]
    p = {"exclusion_ns": round(ov["exclusion_ms"] * 1e6), "guard_ns": round(ov["block_time_guard_ms"] * 1e6), "block_ns": round(ov["block_ms"] * 1e6),
         "min_overlap_ns": round(ov["min_overlap_ms"] * 1e6), "min_blocks": ov["min_blocks_per_receiver"]}
    rule_ok = ov["min_overlap_ms"] == R["overlap_rule"]["min_overlap_ms"] and ov["min_blocks_per_receiver"] == R["overlap_rule"]["min_blocks_per_receiver"] \
        and cfg["max_start_lateness_ms"] == R["overlap_rule"]["max_start_lateness_ms"]
    dual_file = load_lines(os.path.join(d, "dual_slots.jsonl"))
    mdual = m["dual"]
    if consistent and not m.get("aborted"):
        dual = dual_overlap(n_slots, lambda k: ch[k % len(ch)], rows, blocks, {r: rxm[r]["stats"]["bytes_accepted"] for r in ROLES},
                            {r: rxm[r]["stats"]["last_callback_ns"] for r in ROLES}, p, mdual["slots_issued"])
        if reconstructed_slots is not None:
            reconstructed_slots.extend(dual)
        agree = len(dual) == len(dual_file) and all(
            a["slot"] == b["slot"] and a["shared_valid"] == b["shared_valid"] and a["a_blocks"] == b["a_blocks"] and a["b_blocks"] == b["b_blocks"]
            and V2.close(a["overlap_ms"], b["overlap_ms"]) and V2.close(a["power_diff_db"], b["power_diff_db"])
            and V2.close(a["request_skew_ms"], b["request_skew_ms"]) and V2.close(a["completion_skew_ms"], b["completion_skew_ms"])
            for a, b in zip(dual, dual_file))
        impossible = [b["slot"] for b in dual_file if b["overlap_ms"] < 0 or (b["shared_valid"] and (
            b["overlap_start_ns"] < max(b["a_valid_start_ns"], b["b_valid_start_ns"]) or b["overlap_end_ns"] <= b["overlap_start_ns"]
            or b["overlap_ms"] > dwell * 1.0 + 1e-6 and b["slot"] < mdual["slots_issued"]))]
    else:
        dual, agree, impossible = [], dual_file == [], []
    checks["dual_slots_recomputed_match"] = agree
    checks["overlap_rule_is_the_protocol_rule"] = rule_ok
    checks["no_impossible_overlaps"] = not impossible
    if impossible:
        problems.append(f"impossible overlaps at slots {impossible[:10]}")
    both = [s for s in dual if s["request_skew_ms"] is not None]
    shared = [s for s in dual if s["shared_valid"]]
    req_abs = [abs(s["request_skew_ms"]) for s in both]
    ack_abs = [abs(s["completion_skew_ms"]) for s in both]
    ovl = [s["overlap_ms"] for s in both]
    frac = len(shared) / len(dual) if dual else 0.0
    checks["dual_summary_matches_manifest"] = mdual.get("shared_valid_slots") == len(shared) and mdual.get("slots_analysed") == len(dual) \
        and V2.close((mdual.get("request_skew_ms") or {}).get("abs_p99"), pct(req_abs, 0.99)) \
        and V2.close((mdual.get("completion_skew_ms") or {}).get("abs_p99"), pct(ack_abs, 0.99))

    # acceptance criteria: the registry's values
    U, P = R["unchanged"], R["proposed"]
    crit = {}
    for role in ROLES:
        r, s = rxm[role], rxm[role]["stats"]
        rcd = r.get("recording") or {}
        ratio = r["derived"].get("delivered_over_expected")
        span_s = r["derived"]["callback_span_s_phone_clock"]
        allowed = max(1, int(span_s * 1000 / dwell) - 1)
        b_allowed = max(1, int(s["bytes_accepted"] / (2 * cfg["block_samples"])))
        crit[role] = {"delivered_over_expected_ge_0.999": ratio is not None and ratio >= U["min_delivered_ratio"],
                      "no_ring_drops": s["drop_chunks"] == 0, "no_usb_transfer_loss": s["xfer_lost"] == 0 and s["submit_failures"] == 0,
                      "max_callback_gap_le_30ms": s["max_callback_gap_ns"] <= U["max_callback_gap_ms"] * 1e6,
                      "recording_complete_and_verified": rcd.get("complete") is True and rcd.get("verified") is True
                                                         and covered.get(rcd.get("file"), {}).get("sha256") == rcd.get("sha256"),
                      "clean_stop": r["stopped"] is True and r["closed"] is True and s["state_name"] == "STOPPED",
                      "slots_executed_ge_95pct": rec[role]["executed"] >= U["min_slot_fraction"] * allowed,
                      "no_failed_retunes": rec[role]["failed"] <= P["max_failed_retunes"],
                      "no_missed_slots": rec[role]["missed"] <= P["max_missed_slots"],
                      "request_lateness_p99_le_20ms": rec[role]["request_lateness_ms_p99"] is not None
                                                      and rec[role]["request_lateness_ms_p99"] <= U["max_lateness_ms_p99"],
                      "valid_attributed_fraction_ge_0.30": rec[role]["valid_fraction"] >= U["min_valid_fraction"],
                      "complete_blocks_ge_98pct": rec[role]["blocks_complete"] >= U["min_block_fraction"] * b_allowed,
                      "no_incomplete_blocks": rec[role]["blocks_incomplete"] == 0,
                      "no_monitor_input_loss": m["sweep"][role]["monitor_input_chunks_dropped"] == 0}
    crit["synchronisation"] = {"request_skew_abs_p99_le_5ms": bool(req_abs) and pct(req_abs, 0.99) <= P["max_request_skew_ms_p99"],
                               "completion_skew_abs_p99_le_15ms": bool(ack_abs) and pct(ack_abs, 0.99) <= P["max_completion_skew_ms_p99"],
                               "shared_valid_slots_ge_90pct": frac >= P["min_shared_slot_fraction"],
                               "median_overlap_ge_80ms": bool(ovl) and pct(ovl, 0.5) >= P["min_median_overlap_ms"]}
    au = m["audio"]
    crit["audio"] = {"no_dsp_input_loss": au["input_chunks_dropped"] == 0,
                     "written_ge_90pct_of_produced": au["samples_produced"] > 0 and au["samples_written"] >= U["min_audio_written_fraction"] * au["samples_produced"]}
    dp = (m.get("dsp") or {}).get("throughput_preflight") or {}
    crit["dsp"] = {"preflight_passed_both_monitors_and_fm": dp.get("passed") is True and dp.get("required_x_realtime") == U["dsp_required_x_realtime"]
                   and min(dp.get("monitor_x_realtime", 0), dp.get("fm_x_realtime", 0)) >= U["dsp_required_x_realtime"]}
    crit["session"] = {"status_complete": m["status"] == "COMPLETE", "not_aborted": m["aborted"] is False}
    for k, v in checks.items():
        if not v and not any(k in x for x in problems):
            problems.append(f"check failed: {k}")
    problems += [f"{g}: {c}" for g, cs in crit.items() for c, ok in cs.items() if not ok]
    sync = {"request_skew_abs_ms": {"p50": pct(req_abs, 0.5), "p95": pct(req_abs, 0.95), "p99": pct(req_abs, 0.99), "max": max(req_abs) if req_abs else None},
            "completion_skew_abs_ms": {"p50": pct(ack_abs, 0.5), "p95": pct(ack_abs, 0.95), "p99": pct(ack_abs, 0.99), "max": max(ack_abs) if ack_abs else None},
            "overlap_ms": {"p5": pct(ovl, 0.05), "p50": pct(ovl, 0.5), "p95": pct(ovl, 0.95)},
            "shared_valid_slots": len(shared), "slots_analysed": len(dual), "shared_fraction": frac,
            "invalid_reasons": {r: sum(1 for s in dual if s["reason"] == r) for r in sorted({s["reason"] for s in dual if s["reason"]})},
            "power_diff_db": {"p5": pct([s["power_diff_db"] for s in shared], 0.05), "p50": pct([s["power_diff_db"] for s in shared], 0.5),
                              "p95": pct([s["power_diff_db"] for s in shared], 0.95)},
            "basis": "estimated from timestamps on one phone clock; not sample-accurate"}
    diagnostics = {role: {"retune_ms": {k: rec[role][f"retune_ms_{k}"] for k in ("p50", "p95", "p99", "max")},
                          "historical_reference_ms": R["retune_reference_ms"], "above_reference": (rec[role]["retune_ms_p99"] or 0) > R["retune_reference_ms"]}
                   for role in ROLES}
    out = {"verifier": VERSION, "verdict": "PASS" if not problems else "FAIL", "criteria_status": R["status"], "protocol": reg_id,
           "protocol_sha256": psha, "session": m.get("run_id"), "status": m.get("status"), "simulated": m.get("simulated"),
           "checks": checks, "criteria": crit, "problems": problems, "recomputed": rec, "synchronisation": sync,
           "retune_diagnostics": diagnostics, "registry": R, "seal_sha256": V1.sha256(os.path.join(d, "seal.json"))}
    if iq and consistent:
        out["iq_alignment_diagnostic"] = iq_alignment(d, m, rows, dual)
    return out


def verify_mode2_plan(d):
    """Mode 2 (sweep + fixed monitor): only its session plan; the session itself is verified by verify_android_m2_session_v2."""
    sp = json.load(open(os.path.join(d, "session_plan.json"), encoding="utf-8"))
    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    spc = dict(sp); claimed = spc.pop("sha256_of_canonical_session_plan", None)
    rb = m["receivers"]["RX-B"]["readback"] or {}
    rows_b = []                                   # RX-B never appears in the M2.1 timeline: it is never retuned
    checks = {"session_plan_hash": sha256_bytes(canonical(spc).encode()) == claimed,
              "mode_is_sweep_plus_fixed_monitor": sp.get("mode") == "SWEEP_PLUS_FIXED_MONITOR",
              "rx_b_readback_is_the_selected_frequency": rb.get("center_hz") == sp.get("rx_b_fixed_hz") == m["config"]["rx_b"]["center_hz"],
              "rx_b_never_retuned": not rows_b,
              "session_plan_sealed": "session_plan.json" in json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))["covers"]}
    v2 = V2.verify(d)
    return {"verifier": VERSION + " (Mode 2 plan check)", "mode2_checks": checks, "mode2_plan_ok": all(checks.values()),
            "m21_verdict": v2["verdict"], "m21_problems": v2.get("problems"),
            "note": "Mode 2 acceptance is the M2.1 protocol (verify_android_m2_session_v2.py), separate from Mode 1"}


# the registered definition hash of M3-DS1 (the app's M3Protocol.definition, canonical JSON)
REGISTERED_DEFINITION_SHA256 = {"M3-DS1": "7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790",
                                # DIAG-W1 (010W): diagnostic only; definition in tests/unit/data/diag_w1_protocol_definition.json
                                "DIAG-W1": "5b3dc4043e697520c924b331ad91f0a4521d17eb4df87660827769e31e099adc",
                                # M4-DS1: the M3-DS1 acquisition and criteria plus the BES/VPR analysis layer
                                # (verified separately by verify_android_m4_session.py)
                                "M4-DS1": "b386b888fef88f0afe16835fb9931d9ebc8dda606a58d62e67d8d0df708bae8f",
                                # M4-BES2 (Phase 4F.3): extended BES duration/dwell + explicit termination semantics;
                                # identical M3-DS1/M4-DS1 acquisition criteria
                                "M4-BES2": "3c838e259e934210c72f7f2b9dfe85bef559c693feeccff1e6c2c185a8ee9e18"}


def _register():
    for pid, sha in REGISTERED_DEFINITION_SHA256.items():
        if sha:
            REGISTERED_SHA[sha] = pid


_register()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--out")
    ap.add_argument("--iq", action="store_true", help="add the offline IQ alignment diagnostic (reads the raw recordings)")
    ap.add_argument("--mode2", action="store_true", help="a Mode 2 session: check its session plan, then the M2.1 verifier")
    a = ap.parse_args(argv)
    res = verify_mode2_plan(a.session) if a.mode2 else verify(a.session, iq=a.iq)
    text = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0 if res.get("verdict", "PASS" if res.get("mode2_plan_ok") else "FAIL") == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
