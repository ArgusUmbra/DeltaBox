"""Independent BES Gate/4 replay. Requires an externally preserved seal SHA-256.
The Android model is compared only after evaluating the authenticated raw inputs.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import sys

if __package__:
    from . import verify_android_m4_session as m4, verify_android_dual_audio as audio
else:
    import verify_android_m4_session as m4
    import verify_android_dual_audio as audio

ROLES = ("RX-A", "RX-B")
LIMIT = 30_000_000


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON keys")
    return result


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda: f.read(1048576), b""):
            h.update(data)
    return h.hexdigest()


def authenticate(d, anchor):
    path = d / "seal.json"
    require(anchor and digest(path) == anchor.lower(), "external seal digest missing or mismatched")
    seal = read(path)
    require(seal["schema"] == "deltabox.android.session_seal/1" and not path.is_symlink(), "unsupported seal")
    files = seal["covers"]
    require(seal["run_id"] == d.name and "seal.json" not in files, "seal identity")
    require({p.name for p in d.iterdir()} == set(files) | {"seal.json"}, "incomplete or extra session files")
    for name, meta in files.items():
        p = d / name
        require(p.is_file() and not p.is_symlink() and p.stat().st_size == meta["bytes"]
                and digest(p) == meta["sha256"], "file integrity: " + name)
    return files


def late_seconds(rx, errors):
    s, t = rx["stats"], rx["delivery_timing"]
    version = t.get("schema")
    require(version in (None, "deltabox.delivery_timing/1", "deltabox.delivery_timing/2"), "unsupported timing")
    bins, events = t["per_second"], t["late_callback_events"]
    cols, rows = bins["columns"], bins["rows"]
    require(cols == ["callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"], "timing columns")
    first = s["first_callback_ns"]
    last = (s["last_callback_ns"] - first) // 10**9
    if version == "deltabox.delivery_timing/2":
        ov = t["per_second_overflow"]
        if ov["overflow"] or ov["callbacks"] or ov["late"]:
            errors.append("per-second overflow")
        require(ov["capacity"] == t["per_second_capacity"] == 7500 and ov["max_second_index"] == last,
                "inconsistent timing capacity")
    elif last >= 1200:
        raise ValueError("legacy timing may be folded")
    require(len(rows) == last + 1 == t["seconds"] and rows, "incomplete timing bins")
    require(all(len(row) == len(cols) and all(type(v) in (int, float) and math.isfinite(v) and v >= 0
                                              for v in row) for row in rows), "malformed timing bin")
    require(sum(row[0] for row in rows) == s["callbacks"], "callback count mismatch")
    require(events["threshold_ms"] == t["late_threshold_ms"] == 30, "unregistered late threshold")
    if events["overflow"] or events["overflow_count"]:
        errors.append("late event overflow")
    require(len(events["events"]) == events["recorded"] == events["total_observed"] == t["late_total"]
            and events["recorded"] <= events["capacity"], "incomplete event list")
    counts = Counter()
    maximum = 0
    previous = first
    for event in events["events"]:
        end, gap = event["t_callback_ns"], event["gap_ns"]
        k = (end - first) // 10**9
        require(first <= end-gap and previous < end <= s["last_callback_ns"] and gap > LIMIT,
                "invalid late event")
        require(gap / 1e6 <= rows[k][1] + 0.000501, "bin gap mismatch")
        previous = end
        counts[k] += 1
        maximum = max(maximum, gap)
    peak = s["max_callback_gap_ns"]
    require(all(row[3] == counts[i] and (row[1] <= 30 or row[3] > 0)
                for i, row in enumerate(rows)), "bin event mismatch")
    require(abs(max(row[1] for row in rows) - peak / 1e6) <= 0.000501 and
            (maximum == peak if peak > LIMIT else not counts), "gap mismatch")
    if peak > 80_000_000 or len(counts)*100 > 2*len(rows) or any(k+1 in counts for k in counts):
        errors.append("non-localizable delivery timing")
    return sorted(counts)


def exclusions(role, timeline, stats, seconds, planned, reasons, errors):
    executed = []
    bad = streak = longest = cancels = 0
    previous_bad = -2
    for row in timeline:
        slot, status = row["slot"], row["status"]
        if status == "CANCELLED":
            cancels += 1
            continue
        if row.get("t_request_ns") is not None:
            executed.append(row)
        if slot <= 0:
            continue
        def add(label):
            reasons[slot].add(role + ": " + label)
        if status in ("MISSED_DEADLINE", "RETUNE_FAILED"):
            add("missed_slot" if status == "MISSED_DEADLINE" else "retune_failed")
            bad += 1
        else:
            require(status == "OK" and row["readback_hz"] is not None, "missing successful readback")
            if row["readback_hz"] != row["planned_hz"]:
                add("readback_mismatch")
        if status != "OK" or row["readback_hz"] != row["planned_hz"]:
            streak = streak + 1 if slot == previous_bad + 1 else 1
            longest = max(streak, longest)
            previous_bad = slot
        if row.get("clock_bracket_ok") is False:
            add("clock_bracket_violation")
        if (row.get("pll") or {}).get("status") == "NOT_LOCKED":
            add("pll_not_locked")
    if bad*100 > planned or (bad and longest > 2) or cancels > 1:
        errors.append(role + " retune limits")
    for k in seconds:
        lo = stats["first_callback_ns"] + k*10**9
        for i, row in enumerate(executed):
            end = executed[i+1]["t_request_ns"] if i+1 < len(executed) else stats["last_callback_ns"]
            if row["slot"] > 0 and row["t_request_ns"] < lo + 10**9 and end > lo:
                reasons[row["slot"]].add(f"{role}: late_callback_second_{k} (> 30.0 ms)")


def coverage(ch, planned, measures, dual, reasons):
    counts = Counter(ch[i % len(ch)] for i in range(1, planned+1))
    raw = {x["slot"] for x in dual if x["shared_valid"] and x["power_diff_db"] is not None}
    retained = raw - reasons.keys()
    shared = Counter(ch[i % len(ch)] for i in retained)
    omitted = Counter(ch[i % len(ch)] for i in reasons)
    valid = [Counter(x["hz"] for x in measures[r] if x["slot"] not in reasons and x["robust_cof"] is not None)
             for r in ROLES]
    result = {}
    for hz in ch:
        a, b, n = valid[0][hz], valid[1][hz], shared[hz]
        label = ("INSUFFICIENT" if min(a, b) < 5 or n < 3 else
                 "FULL" if min(a, b, n)*100 >= 85*counts[hz] else "REDUCED")
        result[hz] = dict(planned_visits=counts[hz], valid_visits_rx_a=a, valid_visits_rx_b=b,
                          valid_shared_visits=n, excluded_visits_acquisition=omitted[hz], coverage_label=label)
    return len(raw), len(retained), result


def decide(errors, warnings, reasons, planned, visits):
    insufficient = sum(x["coverage_label"] == "INSUFFICIENT" for x in visits.values())
    if len(reasons)*100 > 2*planned or not visits or insufficient*100 > 5*len(visits):
        errors.append("excluded-slot or insufficient-frequency limit")
    if insufficient:
        warnings.append("partial coverage")
    return "INELIGIBLE" if errors else "ELIGIBLE_WITH_WARNINGS" if warnings or reasons else "ELIGIBLE"


def check_inputs(m, plan, role, errors):
    cfg = m["config"]
    fp = m["analysis"]["fingerprint"]
    rx = m["receivers"][role]
    s = rx["stats"]
    span = s["last_callback_ns"] - s["first_callback_ns"]
    require(span > 0 and s["callbacks"] > 1, "callback span")
    expected = 2.0 * cfg["sample_rate"] * span / 1e9
    after = s["bytes_delivered"] - min(s["bytes_delivered"], s["buf_len"])
    require(rx["derived"]["delivered_over_expected"] == after / expected and
            rx["derived"]["callback_span_s_phone_clock"] == span / 1e9, "delivery ratio")
    if s["bytes_consumed"] != s["bytes_accepted"] or s["bytes_delivered"] != s["bytes_accepted"]:
        errors.append(role + " byte loss")
    rec = rx["recording"]
    if rec["drops_in_window"] or rec["bytes"] != cfg["record_bytes"]:
        errors.append(role + " IQ recording loss")
    key = role[-1].lower()
    require(fp["sweep_sha256"] == plan["sweep_sha256"] == cfg["sweep_plan_sha256"] and
            fp["settle_ms"] == plan["sweep"]["settle_ms"] and fp["dwell_ms"] == plan["dwell_ms"] and
            fp["exclusion_bytes"] == cfg["exclusion_bytes_after_ack"] and
            fp["gain_tenth_db_rx_" + key] == cfg["gain_tenth_db"][role] and
            fp["tuner_type_rx_" + key] == rx["readback"]["tuner_type"] and
            fp["setup_label"] == m["analysis"]["setup_label"] and
            all(fp[k] == cfg[k] for k in ("usb_buf_len","block_samples","fft_size","agc","sample_rate")),
            "inconsistent acquisition fingerprint")
    losses = m["loss_accounting"]
    expiry = losses["audio_history_expiration"][role]
    if any(expiry[k] != 0 for k in ("segments","samples","duration_ns")):
        errors.append(role + " audio history expiration")
    if losses["processing"]["vad_slots_dropped_by_receiver"][role]:
        errors.append(role + " VAD loss")


def reconstruct(d, m, strict, dual, audio_ok):
    errors, warnings, reasons, late = [], [], defaultdict(set), {}
    plan = read(d/"dual_sweep_plan.json")
    ch = plan["sweep"]["channels_hz"]
    cfg, bes = m["config"], m["bes_acquisition"]
    require(m["analysis"]["purpose"] == "BASELINE" and m["simulated"] is False and
            m["run_id"] == d.name and m4.REGISTERED_M4_PROTOCOLS[m["protocol"]["id"]] ==
            m["protocol"]["definition_sha256"], "unsupported BES identity")
    require(bes["duration_mode"] in ("TIMED", "CONTINUOUS"), "unsupported duration")
    continuous = bes["duration_mode"] == "CONTINUOUS"
    planned = bes["slots_issued"] if continuous else max(1, cfg["stream_ms"] // plan["dwell_ms"] - 1)
    require(planned > 0 and bes["dwell_ms"] == plan["dwell_ms"], "invalid plan")
    if not continuous and bes["termination_kind"] != "TIMED_COMPLETE":
        errors.append("non-timed termination")
    if m["loss_accounting"]["evidence_recording"]["timeline_events_lost"]:
        errors.append("timeline loss")
    if continuous and (bes["termination_kind"] != "CONTINUOUS_OPERATOR_STOP" or len(dual) != planned):
        errors.append("unconfirmed continuous stop")
    errors.extend(k for k, ok in strict["checks"].items() if not ok)
    conditional = {"max_callback_gap_le_30ms", "no_failed_retunes", "no_missed_slots", "no_incomplete_blocks"}
    for group, checks in strict["criteria"].items():
        for key, ok in checks.items():
            if not ok and key not in conditional:
                (warnings if key == "written_ge_90pct_of_produced" else errors).append(group + ": " + key)
    if not audio_ok:
        errors.append("recording integrity")
    measures = {}
    for role in ROLES:
        rx = m["receivers"][role]
        s = rx["stats"]
        check_inputs(m, plan, role, errors)
        late[role] = late_seconds(rx, errors)
        if late[role]:
            warnings.append(role + " localized timing")
        tl = m4.lines(str(d), "timeline_"+role[-1]+".jsonl")
        exclusions(role, tl, s, late[role], planned, reasons, errors)
        blocks = m4.lines(str(d), "blocks_"+role[-1]+".jsonl")
        incomplete = [i for i, b in enumerate(blocks) if not b["complete"]]
        if incomplete:
            complete = [i for i, b in enumerate(blocks) if b["complete"]]
            if not complete or len(incomplete) > 2 or any(complete[0] < i < complete[-1] for i in incomplete):
                errors.append(role + " incomplete blocks")
            warnings.append(role + " boundary blocks")
        measures[role] = m4.slot_measures(m4.rows_lite(tl, ch), blocks)
        del blocks
    if any("missed_slot" in reason or "retune_failed" in reason for rs in reasons.values() for reason in rs):
        warnings.append("localized missed or failed retunes")
    raw, retained, visits = coverage(ch, planned, measures, dual, reasons)
    verdict = decide(errors, warnings, reasons, planned, visits)
    return dict(verdict=verdict, errors=errors, warnings=warnings, planned=planned, raw=raw, retained=retained,
                late_seconds=late, coverage=visits, exclusions={k: sorted(v) for k, v in sorted(reasons.items())})


def compare(model, independent):
    ex = model["acquisition_exclusions"]
    actual = {int(k): sorted(v) for k, v in ex["excluded_slots"].items()}
    frequencies = {x["hz"]: x["coverage"] for x in model["frequencies"]}
    return dict(exclusions=actual == independent["exclusions"],
                late_seconds=ex["late_seconds_by_role"] == independent["late_seconds"],
                coverage=frequencies.keys() == independent["coverage"].keys() and
                all(frequencies[hz].get(k) == v for hz, row in independent["coverage"].items() for k, v in row.items()))


def verify(directory, anchor, registry=None):
    d = Path(directory)
    out = dict(session=d.name, strict="UNVERIFIED", independent_gate4="UNVERIFIED",
               android_gate4="UNAVAILABLE", r1_shadow="UNAVAILABLE", limitations=[])
    try:
        files = authenticate(d, anchor)
        out["seal_sha256"] = anchor
        m = read(d/"manifest.json")
        require(m["host"]["app_version_code"] in (35, 36, 37, 38, 39) and "bes_acquisition" in m, "unsupported BES build/schema")
        dual = []
        strict = m4.D.verify(str(d), reconstructed_slots=dual)
        out.update(strict=strict["verdict"], strict_problems=strict["problems"])
        sound = audio.verify_dual_audio(str(d))
        require(sound["verdict"] in ("PASS", "FAIL"), "incomplete audio checks")
        result = reconstruct(d, m, strict, dual, sound["verdict"] == "PASS")
        # Only now read Android's model, registry verdict and R1 assessment.
        model = read(d/"bes_baseline.json")
        require(model["schema"] == m4.BES_SCHEMA_V2 and model["baseline_id"] == d.name and
                model["fingerprint"] == m["analysis"]["fingerprint"] and
                files["bes_baseline.json"]["sha256"] == m["analysis"]["baseline"]["sha256"], "model identity")
        required = {"preflight.bin", "dual_slots.jsonl", "audio_index.jsonl", "audio_index_B.jsonl",
                    "vad_slots.jsonl", "vad_slots_B.jsonl"}
        required.update(name.format(letter) for name in ("blocks_{}.jsonl", "timeline_{}.jsonl",
                        "rx_{}.iq.u8", "audio_{}.s16le") for letter in "AB")
        require(model["rules"]["version"] == "deltabox.bes_rules/2" and
                required <= model["source_files"].keys() and
                all(files[n]["sha256"] == h for n,h in model["source_files"].items()),
                "source mismatch")
        out["independent_gate4"] = result["verdict"]
        out["reconstruction"] = result
        out["comparison"] = compare(model, result)
        if registry:
            entry, = [r for r in read(Path(registry))["entries"] if r["baseline_id"] == d.name]
            require(entry["gate"] == "deltabox.baseline_gate/4" and anchor.lower() in entry["source"]
                    and entry["sha256"] == files["bes_baseline.json"]["sha256"], "unbound registry")
            out["android_gate4"] = entry["quality_verdict"]
            out["comparison"]["verdict"] = entry["quality_verdict"] == result["verdict"]
        if "r1_health_shadow.json" in files:
            r1 = read(d/"r1_health_shadow.json")
            out["r1_shadow"] = {k:r1[k] for k in ("would_decide", "mode", "enforcement")}
        if not registry:
            out["limitations"].append("No external registry supplied. Android verdict unavailable.")
        if "r1_health_shadow.json" not in files:
            out["limitations"].append("R1 shadow output unavailable.")
        out["verification"] = "MATCH" if all(out["comparison"].values()) else "MISMATCH"
    except (ValueError, TypeError, KeyError, IndexError, OSError, ArithmeticError, AttributeError, AssertionError) as err:
        out["verification"] = "UNVERIFIED"
        out["limitations"].append(str(err))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session")
    parser.add_argument("--seal-sha256", required=True)
    parser.add_argument("--registry")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = verify(args.session, args.seal_sha256, args.registry)
    if args.out:
        with args.out.open("x", encoding="utf8") as f:
            json.dump(report, f, indent=2)
    print(json.dumps({k:v for k,v in report.items() if k != "reconstruction"}, indent=2))
    sys.exit(0 if report["verification"] == "MATCH" else 1)
