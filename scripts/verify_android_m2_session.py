"""Windows-side verification of a Delta Box Android M2 session (schema deltabox.android.m2_session/1).

Read-only.  Recomputes the seal (every file except seal.json, which must cover the whole folder), re-derives the sweep
plan hash, checks every sweep slot against the plan (no substituted frequency, failed slots attributed to nothing),
checks RX-B observation continuity, and evaluates the M2 acceptance criteria fixed in
android/docs/M2_HARDWARE_TEST_PROTOCOL.md (thresholds below; never changed after a run).

  python scripts/verify_android_m2_session.py <session dir> [--out result.json]

Verdicts: PASS, FAIL, INCOMPLETE (no seal: the session did not finish)."""
import argparse
import hashlib
import json
import os
import sys

SCHEMA = "deltabox.android.m2_session/1"
# acceptance thresholds (M2 protocol section 7)
MIN_DELIVERED_RATIO = 0.999
MAX_GAP_NS = 30_000_000
MIN_SLOT_FRACTION = 0.95          # retunes requested / slots the duration allows
MAX_RETUNE_MS_P99 = 30.0          # R820T retune = several I2C writes over USB control transfers
MAX_LATENESS_MS_P99 = 20.0
MIN_VALID_FRACTION = 0.30         # RX-A bytes attributed to a frequency: 100 ms slots minus 32 ms in flight, 10 ms settle, retune
MIN_OBS_FRACTION = 0.98           # complete RX-B windows / windows the duration allows
MIN_AUDIO_WRITTEN_FRACTION = 0.90


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def canonical(obj):
    """the app's JSON form (record.Json, indent 1) for re-deriving the plan hash"""
    return json.dumps(obj, indent=1, ensure_ascii=False) + "\n"


def verify(d):
    if not os.path.isfile(os.path.join(d, "seal.json")):
        return {"verdict": "INCOMPLETE", "session": os.path.basename(d), "reason": "no seal.json: the session did not finish"}
    problems, checks = [], {}
    seal = json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))
    present = sorted(f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f)))
    covered = seal.get("covers", {})
    seal_ok = {}
    for name, v in covered.items():
        p = os.path.join(d, name)
        seal_ok[name] = (os.path.isfile(p) and os.path.getsize(p) == v["bytes"] and sha256(p) == v["sha256"])
    unsealed = [f for f in present if f != "seal.json" and f not in covered]
    checks["seal_covers_every_file"] = not unsealed
    checks["seal_hashes_match"] = bool(seal_ok) and all(seal_ok.values())
    if unsealed: problems.append(f"files not covered by the seal: {unsealed}")
    problems += [f"seal mismatch: {n}" for n, ok in seal_ok.items() if not ok]

    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    if m.get("schema") != SCHEMA:
        return {"verdict": "FAIL", "session": os.path.basename(d), "reason": f"unknown schema {m.get('schema')!r}"}
    for name, v in m.get("files", {}).items():
        if covered.get(name, {}).get("sha256") != v["sha256"]:
            problems.append(f"manifest and seal disagree on {name}")
    cfg = m["config"]

    # sweep plan: re-derive its hash from the plan fields
    plan = json.load(open(os.path.join(d, "sweep_plan.json"), encoding="utf-8"))
    claimed = plan.pop("sha256_of_canonical_plan", None)
    plan_sha = hashlib.sha256(canonical(plan).encode()).hexdigest()
    checks["plan_hash_reproduced"] = plan_sha == claimed == cfg["sweep_plan_sha256"] == m["sweep"]["plan_sha256"]
    ch = plan["channels_hz"]
    slots = [json.loads(line) for line in open(os.path.join(d, "sweep_timeline.jsonl"), encoding="utf-8") if line.strip()]
    bad_slots = []
    for i, s in enumerate(slots):
        exp_hz = ch[s["slot"] % len(ch)]
        ok = (s["slot"] == i and s["planned_hz"] == exp_hz and s["requested_hz"] == exp_hz and s["plan_sha256"] == plan_sha)
        if s["status"] in ("OK", "INITIAL"):
            ok &= s["rc"] == 0 and s["readback_hz"] == exp_hz and s["attributed_hz"] == exp_hz
        elif s["status"] == "RETUNE_FAILED":
            ok &= s["attributed_hz"] is None
        else:
            ok = False
        if i and s["accepted_at_request"] < slots[i - 1]["accepted_at_request"]:
            ok = False
        if not ok:
            bad_slots.append(s["slot"])
    checks["timeline_follows_plan_without_substitution"] = not bad_slots and bool(slots) and slots[0]["status"] == "INITIAL"
    if bad_slots: problems.append(f"timeline slots inconsistent with the plan: {bad_slots[:10]}")

    # RX-B observations
    obs = [json.loads(line) for line in open(os.path.join(d, "rxb_observations.jsonl"), encoding="utf-8") if line.strip()]
    cont = all(o["index"] == i for i, o in enumerate(obs)) and all(
        a["to_accepted"] == b["from_accepted"] for a, b in zip(obs, obs[1:]) if a["complete"] and b["complete"])
    checks["observations_continuous"] = cont

    crit = {}
    rx = m["receivers"]
    for role, r in sorted(rx.items()):
        s, rec, der = r["stats"], r.get("recording") or {}, r["derived"]
        ratio = der.get("delivered_over_expected")
        crit[role] = {
            "delivered_over_expected_ge_0.999": ratio is not None and ratio >= MIN_DELIVERED_RATIO,
            "no_ring_drops": s["drop_chunks"] == 0,
            "no_usb_transfer_loss": s["xfer_lost"] == 0 and s["submit_failures"] == 0,
            "max_callback_gap_le_30ms": s["max_callback_gap_ns"] <= MAX_GAP_NS,
            "recording_complete_and_verified": rec.get("complete") is True and rec.get("verified") is True
                                               and covered.get(rec.get("file"), {}).get("sha256") == rec.get("sha256"),
            "clean_stop": r["stopped"] is True and r["closed"] is True and s["state_name"] == "STOPPED",
        }
    sw, au, mo = m["sweep"], m["audio"], m["monitor"]
    span_s = rx["RX-A"]["derived"]["callback_span_s_phone_clock"]
    slots_allowed = max(1, int(span_s * 1000 / plan["dwell_ms"]) - 1)
    a_bytes = rx["RX-A"]["stats"]["bytes_accepted"]
    windows_allowed = max(1, int(rx["RX-B"]["stats"]["bytes_accepted"] / (2 * cfg["monitor_window_samples"])))
    crit["sweep"] = {
        "no_failed_retunes": sw["slots_failed"] == 0,
        "slots_requested_ge_95pct": sw["slots_requested"] >= MIN_SLOT_FRACTION * slots_allowed,
        "retune_ms_p99_le_30": sw["retune_ms_p99"] is not None and sw["retune_ms_p99"] <= MAX_RETUNE_MS_P99,
        "request_lateness_ms_p99_le_20": sw["request_lateness_ms_p99"] is not None and sw["request_lateness_ms_p99"] <= MAX_LATENESS_MS_P99,
        "valid_attributed_fraction_ge_0.30": a_bytes > 0 and sw["valid_attributed_bytes"] / a_bytes >= MIN_VALID_FRACTION,
    }
    crit["rx_b_monitor"] = {
        "complete_windows_ge_98pct": mo["observations"] >= MIN_OBS_FRACTION * windows_allowed,
        "no_incomplete_windows": mo["incomplete_windows"] == 0,
        "no_monitor_input_loss": mo["input_chunks_dropped"] == 0,
        "file_matches_count": len([o for o in obs if o["complete"]]) == mo["observations"],
    }
    crit["audio"] = {
        "no_dsp_input_loss": au["input_chunks_dropped"] == 0,
        "written_ge_90pct_of_produced": au["samples_produced"] > 0 and au["samples_written"] >= MIN_AUDIO_WRITTEN_FRACTION * au["samples_produced"],
    }
    crit["session"] = {"status_complete": m["status"] == "COMPLETE", "not_aborted": m["aborted"] is False,
                       "duplicate_serial_reported": m.get("identity_assessment", {}).get("serial_status") in ("DUPLICATE", "UNIQUE", "UNREADABLE")}
    for k, v in checks.items():
        if not v and not any(k in p for p in problems): problems.append(f"check failed: {k}")
    problems += [f"{g}: {c}" for g, cs in crit.items() for c, ok in cs.items() if not ok]
    return {"verdict": "PASS" if not problems else "FAIL", "session": m.get("run_id"), "status": m.get("status"),
            "simulated": m.get("simulated"), "checks": checks, "criteria": crit, "problems": problems,
            "slots": len(slots), "slots_allowed": slots_allowed, "observations": len(obs), "windows_allowed": windows_allowed,
            "degradations": m.get("degradations"), "seal_sha256": sha256(os.path.join(d, "seal.json")),
            "not_established": m.get("limits_of_evidence", [])}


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
