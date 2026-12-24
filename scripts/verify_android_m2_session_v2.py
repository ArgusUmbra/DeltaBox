"""Windows-side verification of Delta Box Android M2 / M2.1 sessions, version 2 (read-only).

Successor of verify_android_m2_session.py (v1, frozen and still used for the historical M2 verdict).  v2 trusts no
summary it can recompute: it re-derives from the raw evidence

  * the seal (every file except seal.json, and nothing unsealed) and the sweep plan hash,
  * every retune duration and request lateness from the timeline rows (the INITIAL tune excluded), and compares them
    with the manifest (a disagreement is contradictory metadata: FAIL),
  * the clock domain: M2.1 records one clock and brackets every native request/ack with session-clock reads; for M2 v1
    sessions (no clock metadata) the planned slot times are tested against the native stream clock span -- the first
    M2 session fails this with an offset of about 16 080 s (Kotlin CLOCK_MONOTONIC vs native CLOCK_BOOTTIME),
  * the frequency-to-byte attribution (the M2 Attribution.segments rule) and its exclusion after each ack,
  * RX-B window indices, overlaps, duplicates, gaps, lengths and completeness counts,

and applies the acceptance thresholds of verify_android_m2_session.py unchanged (imported from it), plus the M2.1
evidence requirements (clock consistency, a passed device-side DSP preflight, retune instrumentation for every slot).

  python scripts/verify_android_m2_session_v2.py <session dir> [--out result.json]

Verdicts: PASS, FAIL, INCOMPLETE (no seal: the session did not finish)."""
import argparse
import hashlib
import importlib.util
import json
import os
import statistics
import sys

_v1_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_android_m2_session.py")
_spec = importlib.util.spec_from_file_location("verify_android_m2_session_v1", _v1_path)
V1 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(V1)

VERSION = "verify_android_m2_session_v2/1"
SCHEMA_M2 = "deltabox.android.m2_session/1"
SCHEMA_M21 = "deltabox.android.m21_session/1"
# unchanged acceptance thresholds: the v1 values themselves
THRESHOLDS = {k: getattr(V1, k) for k in ("MIN_DELIVERED_RATIO", "MAX_GAP_NS", "MIN_SLOT_FRACTION", "MAX_RETUNE_MS_P99",
                                         "MAX_LATENESS_MS_P99", "MIN_VALID_FRACTION", "MIN_OBS_FRACTION",
                                         "MIN_AUDIO_WRITTEN_FRACTION")}
CLOCK_SPAN_SLACK_NS = 1_000_000_000      # a native timestamp must lie within RX-A's stream span +- 1 s
REQUIRED_FILES = ("manifest.json", "sweep_plan.json", "sweep_timeline.jsonl", "rxb_observations.jsonl")


def pct(values, p):
    """the app's percentile rule: sorted[min(n-1, floor(p*(n-1)))]"""
    s = sorted(values)
    return s[min(len(s) - 1, int(p * (len(s) - 1)))] if s else None


def segments(slots, end):
    """M2 Attribution.segments (Sweep.kt), for slot dicts from the timeline"""
    out, pos = [], 0
    for i, s in enumerate(slots):
        slot_end = min(slots[i + 1]["accepted_at_request"] if i + 1 < len(slots) else end, end)
        start = max(pos, min(s["accepted_at_request"], slot_end))
        if start > pos:
            out.append((pos, start, None, False))
        valid_from = max(start, min(s["valid_from_accepted"], slot_end))
        hz = s["attributed_hz"]
        if valid_from > start:
            out.append((start, valid_from, None, False))
        if slot_end > valid_from:
            out.append((valid_from, slot_end, hz, hz is not None))
        pos = max(pos, slot_end)
    if end > pos:
        out.append((pos, end, None, False))
    return [x for x in out if x[1] > x[0]]


def close(a, b, tol=1e-6):
    return a is None and b is None or (a is not None and b is not None and abs(a - b) <= tol)


def verify(d):
    name = os.path.basename(os.path.normpath(d))
    if not os.path.isfile(os.path.join(d, "seal.json")):
        return {"verifier": VERSION, "verdict": "INCOMPLETE", "session": name, "reason": "no seal.json: the session did not finish"}
    problems, checks, info = [], {}, {}

    # ---------------------------------------------------------------- seal
    seal = json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))
    present = sorted(f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f)))
    covered = seal.get("covers", {})
    bad_seal = [n for n, v in covered.items() if not (os.path.isfile(os.path.join(d, n)) and os.path.getsize(os.path.join(d, n)) == v["bytes"]
                                                       and V1.sha256(os.path.join(d, n)) == v["sha256"])]
    unsealed = [f for f in present if f != "seal.json" and f not in covered]
    missing = [f for f in REQUIRED_FILES if f not in present]
    checks["seal_covers_every_file"] = not unsealed
    checks["seal_hashes_match"] = bool(covered) and not bad_seal
    checks["required_files_present"] = not missing
    problems += [f"files not covered by the seal: {unsealed}"] if unsealed else []
    problems += [f"seal mismatch: {n}" for n in bad_seal] + ([f"missing evidence: {missing}"] if missing else [])
    if missing:
        return {"verifier": VERSION, "verdict": "FAIL", "session": name, "checks": checks, "problems": problems}

    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    schema = m.get("schema")
    if schema not in (SCHEMA_M2, SCHEMA_M21):
        return {"verifier": VERSION, "verdict": "FAIL", "session": name, "reason": f"unknown schema {schema!r}"}
    m21 = schema == SCHEMA_M21
    disagree = [n for n, v in m.get("files", {}).items() if covered.get(n, {}).get("sha256") != v["sha256"]]
    checks["manifest_agrees_with_seal"] = not disagree
    problems += [f"manifest and seal disagree on {n}" for n in disagree]
    cfg, sw, rx = m["config"], m["sweep"], m["receivers"]

    # ---------------------------------------------------------------- plan and timeline
    plan = json.load(open(os.path.join(d, "sweep_plan.json"), encoding="utf-8"))
    claimed = plan.pop("sha256_of_canonical_plan", None)
    plan_sha = hashlib.sha256(V1.canonical(plan).encode()).hexdigest()
    checks["plan_hash_reproduced"] = plan_sha == claimed == cfg["sweep_plan_sha256"] == sw["plan_sha256"]
    rows = [json.loads(line) for line in open(os.path.join(d, "sweep_timeline.jsonl"), encoding="utf-8") if line.strip()]
    ch = plan["channels_hz"]
    bad = []
    for i, s in enumerate(rows):
        exp = ch[s["slot"] % len(ch)]
        ok = s["slot"] == i and s["planned_hz"] == exp and s["requested_hz"] == exp and s["plan_sha256"] == plan_sha
        if s["status"] in ("OK", "INITIAL"):
            ok &= s["rc"] == 0 and s["readback_hz"] == exp and s["attributed_hz"] == exp
        elif s["status"] == "RETUNE_FAILED":
            ok &= s["attributed_hz"] is None
        else:
            ok = False
        if i and (s["accepted_at_request"] < rows[i - 1]["accepted_at_request"] or s["accepted_at_ack"] < s["accepted_at_request"]):
            ok = False
        if not ok:
            bad.append(s["slot"])
    checks["timeline_follows_plan_without_substitution"] = bool(rows) and rows[0]["status"] == "INITIAL" and not bad
    if bad:
        problems.append(f"timeline slots inconsistent with the plan: {bad[:10]}")
    scored = [s for s in rows if s["status"] != "INITIAL"]
    failed = sum(s["status"] == "RETUNE_FAILED" for s in scored)
    checks["slot_counts_match_manifest"] = sw["slots_requested"] == len(scored) and sw["slots_failed"] == failed

    # ---------------------------------------------------------------- clock domain
    a_stats = rx["RX-A"]["stats"]
    lo, hi = a_stats["start_ns"] - CLOCK_SPAN_SLACK_NS, a_stats["stop_ns"] + CLOCK_SPAN_SLACK_NS
    req_in_span = all(lo <= s["t_request_ns"] <= hi and lo <= s["t_ack_ns"] <= hi for s in scored)
    nom_in_span = all(lo <= s["t_nominal_ns"] <= hi for s in scored)
    offsets = [s["t_request_ns"] - s["t_nominal_ns"] for s in scored]
    clock = {"native_request_ack_within_stream_span": req_in_span, "planned_times_within_stream_span": nom_in_span,
             "median_request_minus_planned_s": statistics.median(offsets) / 1e9 if offsets else None}
    if m21:
        mc = m.get("clock", {})
        domains = {mc.get("domain"), mc.get("rx_a_domain"), mc.get("rx_b_domain"), rx["RX-A"].get("clock_domain"),
                   rx["RX-B"].get("clock_domain")} | {s.get("clock_domain") for s in rows}
        bracket = [s["slot"] for s in scored if not (s["t_call_ns"] <= s["t_request_ns"] <= s["t_ack_ns"] <= s["t_return_ns"])]
        flagged = [s["slot"] for s in scored if s.get("clock_bracket_ok") is not True]
        clock.update(domains=sorted(x for x in domains if x is not None), bracket_violations=bracket,
                     manifest_consistent=mc.get("consistent"), manifest_violations=mc.get("bracket_violations"))
        consistent = (len(domains) == 1 and None not in domains and not bracket and req_in_span and nom_in_span)
        checks["clock_metadata_agrees_with_rows"] = (mc.get("consistent") == consistent and mc.get("bracket_violations") == len(bracket)
                                                     and sorted(flagged) == sorted(bracket))
    else:
        consistent = req_in_span and nom_in_span
        clock["note"] = "M2 v1 records no clock identity; tested by placing planned and native times in the native stream span"
    clock["consistent"] = consistent
    checks["single_clock_domain"] = consistent
    if not consistent:
        off = clock["median_request_minus_planned_s"]
        problems.append("clock_domain_mismatch: planned slot times and native retune timestamps are not on one clock"
                        + (f" (median request - planned = {off:.3f} s)" if off is not None else ""))

    # ---------------------------------------------------------------- retune timing, recomputed
    retune = [(s["t_ack_ns"] - s["t_request_ns"]) / 1e6 for s in scored]
    late = [(s["t_request_ns"] - s["t_nominal_ns"]) / 1e6 for s in scored]
    rec = {"retune_ms_p50": pct(retune, 0.5), "retune_ms_p95": pct(retune, 0.95), "retune_ms_p99": pct(retune, 0.99),
           "retune_ms_max": max(retune) if retune else None,
           "request_lateness_ms_p50": pct(late, 0.5) if consistent else None,
           "request_lateness_ms_p99": pct(late, 0.99) if consistent else None,
           "request_lateness_ms_as_recorded_p99": pct(late, 0.99)}
    timing_agree = close(rec["retune_ms_p50"], sw.get("retune_ms_p50")) and close(rec["retune_ms_p99"], sw.get("retune_ms_p99")) \
        and close(rec["retune_ms_max"], sw.get("retune_ms_max"))
    late_agree = close(rec["request_lateness_ms_as_recorded_p99"], sw.get("request_lateness_ms_p99")) if not m21 or consistent \
        else sw.get("request_lateness_ms_p99") is None
    checks["retune_timing_recomputed_matches_manifest"] = timing_agree and late_agree
    if m21:
        missing_ctrl = [s["slot"] for s in scored if not isinstance(s.get("ctrl_transfers"), int) or s.get("ctrl_sum_ms") is None]
        ctrl_total = sum(s.get("ctrl_transfers") or 0 for s in scored)
        ins = sw.get("retune_instrumentation", {})
        checks["retune_instrumentation_complete"] = not missing_ctrl and ins.get("ctrl_transfers_total") == ctrl_total
        rec["ctrl_transfers_per_retune"] = sorted({s["ctrl_transfers"] for s in scored if isinstance(s.get("ctrl_transfers"), int)})
        rec["ctrl_sum_ms_p50"] = pct([s["ctrl_sum_ms"] for s in scored if s.get("ctrl_sum_ms") is not None], 0.5)
        rec["host_overhead_ms_p50"] = pct([s["host_overhead_ms"] for s in scored if s.get("host_overhead_ms") is not None], 0.5)

    # ---------------------------------------------------------------- attribution, recomputed
    excl = 2 * cfg["usb_buf_len"] + 2 * cfg["sample_rate"] * plan["settle_ms"] // 1000
    excl_ok = all(s["valid_from_accepted"] == s["accepted_at_ack"] + excl for s in rows if s["status"] != "INITIAL") \
        and sw.get("exclusion_bytes_after_ack") == excl
    acc_a = a_stats["bytes_accepted"]
    valid = sum(b - a for a, b, _, v in segments(rows, acc_a) if v)
    checks["attribution_recomputed_matches_manifest"] = excl_ok and valid == sw["valid_attributed_bytes"]
    rec["valid_attributed_bytes"] = valid

    # ---------------------------------------------------------------- RX-B windows, recomputed
    obs = [json.loads(line) for line in open(os.path.join(d, "rxb_observations.jsonl"), encoding="utf-8") if line.strip()]
    wb = 2 * cfg["monitor_window_samples"]
    idx_ok = all(o["index"] == i for i, o in enumerate(obs))
    overlaps = [o["index"] for p, o in zip(obs, obs[1:]) if o["from_accepted"] < p["to_accepted"]]
    gap_bytes = sum(max(0, o["from_accepted"] - p["to_accepted"]) for p, o in zip(obs, obs[1:]))
    bad_len = [o["index"] for o in obs if (o["complete"] and o["to_accepted"] - o["from_accepted"] != wb)
               or (not o["complete"] and not 0 < o["to_accepted"] - o["from_accepted"] < wb)]
    complete_n = sum(o["complete"] for o in obs)
    mo = m["monitor"]
    dropped = mo.get("input_bytes_dropped", 0)
    checks["observations_indexed_without_missing_or_duplicates"] = idx_ok
    checks["observations_without_overlap"] = not overlaps
    checks["observation_lengths_valid"] = not bad_len
    checks["observation_gaps_accounted_by_monitor_loss"] = gap_bytes <= dropped and (gap_bytes == 0 or dropped > 0)
    checks["observation_counts_match_manifest"] = complete_n == mo["observations"] and len(obs) - complete_n == mo["incomplete_windows"]
    if overlaps:
        problems.append(f"overlapping or duplicated RX-B windows at {overlaps[:10]}")
    rec.update(rxb_windows=len(obs), rxb_complete=complete_n, rxb_gap_bytes=gap_bytes)

    # ---------------------------------------------------------------- acceptance criteria (v1 thresholds, unchanged)
    T = THRESHOLDS
    crit = {}
    for role, r in sorted(rx.items()):
        s, rc, der = r["stats"], r.get("recording") or {}, r["derived"]
        ratio = der.get("delivered_over_expected")
        crit[role] = {
            "delivered_over_expected_ge_0.999": ratio is not None and ratio >= T["MIN_DELIVERED_RATIO"],
            "no_ring_drops": s["drop_chunks"] == 0,
            "no_usb_transfer_loss": s["xfer_lost"] == 0 and s["submit_failures"] == 0,
            "max_callback_gap_le_30ms": s["max_callback_gap_ns"] <= T["MAX_GAP_NS"],
            "recording_complete_and_verified": rc.get("complete") is True and rc.get("verified") is True
                                               and covered.get(rc.get("file"), {}).get("sha256") == rc.get("sha256"),
            "clean_stop": r["stopped"] is True and r["closed"] is True and s["state_name"] == "STOPPED"}
    span_s = rx["RX-A"]["derived"]["callback_span_s_phone_clock"]
    slots_allowed = max(1, int(span_s * 1000 / plan["dwell_ms"]) - 1)
    windows_allowed = max(1, int(rx["RX-B"]["stats"]["bytes_accepted"] / wb))
    crit["sweep"] = {
        "no_failed_retunes": failed == 0,
        "slots_requested_ge_95pct": len(scored) >= T["MIN_SLOT_FRACTION"] * slots_allowed,
        "retune_ms_p99_le_30": rec["retune_ms_p99"] is not None and rec["retune_ms_p99"] <= T["MAX_RETUNE_MS_P99"],
        "request_lateness_ms_p99_le_20": rec["request_lateness_ms_p99"] is not None and rec["request_lateness_ms_p99"] <= T["MAX_LATENESS_MS_P99"],
        "valid_attributed_fraction_ge_0.30": acc_a > 0 and valid / acc_a >= T["MIN_VALID_FRACTION"]}
    crit["rx_b_monitor"] = {
        "complete_windows_ge_98pct": complete_n >= T["MIN_OBS_FRACTION"] * windows_allowed,
        "no_incomplete_windows": len(obs) == complete_n,
        "no_monitor_input_loss": mo["input_chunks_dropped"] == 0}
    au = m["audio"]
    crit["audio"] = {"no_dsp_input_loss": au["input_chunks_dropped"] == 0,
                     "written_ge_90pct_of_produced": au["samples_produced"] > 0
                                                    and au["samples_written"] >= T["MIN_AUDIO_WRITTEN_FRACTION"] * au["samples_produced"]}
    crit["session"] = {"status_complete": m["status"] == "COMPLETE", "not_aborted": m["aborted"] is False,
                       "duplicate_serial_reported": m.get("identity_assessment", {}).get("serial_status") in ("DUPLICATE", "UNIQUE", "UNREADABLE")}
    if m21:
        dp = (m.get("dsp") or {}).get("throughput_preflight") or {}
        crit["m21_evidence"] = {"single_clock_domain": consistent, "dsp_preflight_passed": dp.get("passed") is True
                                and dp.get("required_x_realtime") is not None and min(dp.get("monitor_x_realtime", 0), dp.get("fm_x_realtime", 0)) >= dp["required_x_realtime"],
                                "retune_instrumentation_complete": checks["retune_instrumentation_complete"]}
    for k, v in checks.items():
        if not v and not any(k in p for p in problems):
            problems.append(f"check failed: {k}")
    problems += [f"{g}: {c}" for g, cs in crit.items() for c, ok in cs.items() if not ok]
    return {"verifier": VERSION, "verdict": "PASS" if not problems else "FAIL", "session": m.get("run_id"), "schema": schema,
            "status": m.get("status"), "simulated": m.get("simulated"), "checks": checks, "criteria": crit, "problems": problems,
            "clock": clock, "recomputed": rec, "slots": len(scored), "slots_allowed": slots_allowed, "windows_allowed": windows_allowed,
            "thresholds": T, "degradations": m.get("degradations"), "seal_sha256": V1.sha256(os.path.join(d, "seal.json"))}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = verify(a.session)
    text = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
