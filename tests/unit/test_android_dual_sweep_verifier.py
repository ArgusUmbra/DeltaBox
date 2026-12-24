"""M3 synchronised dual sweep: the independent verifier on synthetic sealed sessions built here from first principles,
on the Kotlin-written fixture (when exported), and backward compatibility with the M2 / M2.1 evidence and verifiers.
No device, no receiver."""
import hashlib
import importlib.util
import json
import os
import shutil

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load("verify_dual", "verify_android_dual_sweep_session.py")
V1 = _load("verify_m2_v1_for_dual_tests", "verify_android_m2_session.py")
V2 = _load("verify_m2_v2_for_dual_tests", "verify_android_m2_session_v2.py")

DEF = json.load(open(os.path.join(ROOT, "tests", "unit", "data", "m3_ds1_protocol_definition.json"), encoding="utf-8"))
KOTLIN_FIXTURE = os.path.join(ROOT, "android", ".build-guard", "fixture_m21", "FIXTURE_M3")
P_M2 = os.path.join(PROCESSED_ROOT, "phase8_task010f_m2_first_hw")
P_M21 = os.path.join(PROCESSED_ROOT, "phase8_task010i_m21_first_hw")
HIST_M2 = os.path.join(P_M2, "transfer", "20261109_000003_android_m2")
HIST_M21 = os.path.join(P_M21, "transfer", "20261109_000005_android_m21")

RATE, BUF, DWELL, SETTLE, BLOCK = 1_024_000, 32_768, 200, 10, 10_240
CH = [88_100_000 + 200_000 * i for i in range(100)]
EXCL = 2 * BUF + 2 * RATE * SETTLE // 1000
BPMS = 2 * RATE // 1000                                   # bytes per ms
EPOCH = 10 ** 12
MS = 1_000_000


def sha(b):
    return hashlib.sha256(b).hexdigest()


def write(d, n, data):
    with open(os.path.join(d, n), "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


def jl(rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


def reseal(d):
    covers = {f: {"bytes": os.path.getsize(os.path.join(d, f)), "sha256": sha(open(os.path.join(d, f), "rb").read())}
              for f in sorted(os.listdir(d)) if f != "seal.json"}
    write(d, "seal.json", json.dumps({"schema": "deltabox.android.session_seal/1", "covers": covers, "excludes": ["seal.json"]}))


def session(d, n_slots=50, ack_ms=(30, 32), req_ms=(1.0, 1.4), edit=None, b_status=None):
    """a consistent M3 session: n_slots slots of 200 ms on one schedule (epoch + k * 200 ms); positions follow time"""
    os.makedirs(d)
    sweep = {"schema": "deltabox.android.sweep_plan/1", "start_hz": CH[0], "stop_hz": CH[-1], "step_hz": 200_000, "dwell_ms": DWELL,
             "settle_ms": SETTLE, "order": "ascending, cyclic", "channel_count": 100, "channels_hz": CH}
    plan = {"schema": "deltabox.android.dual_sweep_plan/1", "receivers": ["RX-A", "RX-B"],
            "rule": "both receivers tune slot k to frequency_hz at plan_epoch_ns + start_ms; slot 0 is the initial tune", "sweep": sweep,
            "sweep_sha256": sha(V1.canonical(sweep).encode()), "dwell_ms": DWELL, "slots": n_slots,
            "slot_table_columns": ["slot", "frequency_hz", "start_ms", "end_ms"],
            "slot_table": [[k, CH[k % 100], k * DWELL, (k + 1) * DWELL] for k in range(n_slots)]}
    psha = sha(V1.canonical(plan).encode())
    write(d, "dual_sweep_plan.json", V1.canonical(dict(plan, sha256_of_canonical_plan=psha)))
    dsha = sha(V1.canonical(DEF).encode())
    sp = {"schema": "deltabox.android.session_plan/1", "mode": "SYNCHRONISED_DUAL_SWEEP", "mode_label": "x", "rx_a": "x", "rx_b": "x",
          "dual_plan_sha256": psha, "protocol": "M3-DS1", "protocol_sha256": dsha, "acceptance_protocol": "M3-DS1"}
    sp["sha256_of_canonical_session_plan"] = sha(V1.canonical(sp).encode())
    write(d, "session_plan.json", V1.canonical(sp))
    proto = {"id": "M3-DS1", "definition_sha256": dsha, "definition": DEF}
    write(d, "session_open.json", json.dumps({"protocol": proto, "session_plan_sha256": sp["sha256_of_canonical_session_plan"]}))
    end_ns = EPOCH + n_slots * DWELL * MS
    rows, blocks = {}, {}
    for j, role in enumerate(("RX-A", "RX-B")):
        rr = [{"slot": 0, "cycle": 0, "planned_hz": CH[0], "requested_hz": CH[0], "rc": 0, "readback_hz": CH[0], "status": "INITIAL",
               "attributed_hz": CH[0], "t_nominal_ns": EPOCH - 300 * MS, "t_request_ns": EPOCH - 300 * MS, "t_ack_ns": EPOCH - 280 * MS,
               "accepted_at_request": 0, "accepted_at_ack": 0, "valid_from_accepted": EXCL, "plan_sha256": psha, "receiver": role,
               "clock_domain": "CLOCK_BOOTTIME", "t_call_ns": EPOCH - 300 * MS, "t_return_ns": EPOCH - 280 * MS}]
        for k in range(1, n_slots):
            st = (b_status or {}).get(k) if role == "RX-B" else None
            nom = EPOCH + k * DWELL * MS
            if st == "MISSED_DEADLINE":
                rr.append({"slot": k, "cycle": k // 100, "planned_hz": CH[k % 100], "requested_hz": None, "status": st, "reason": "x",
                           "attributed_hz": None, "t_nominal_ns": nom, "t_decision_ns": nom + 60 * MS, "receiver": role,
                           "clock_domain": "CLOCK_BOOTTIME", "plan_sha256": psha})
                continue
            req = nom + int(req_ms[j] * MS); ack = req + ack_ms[j] * MS + (k % 3) * 300_000
            a_req = (req - EPOCH + 300 * MS) * BPMS // MS // 2 * 2; a_ack = (ack - EPOCH + 300 * MS) * BPMS // MS // 2 * 2
            fail = st == "RETUNE_FAILED"
            rr.append({"slot": k, "cycle": k // 100, "planned_hz": CH[k % 100], "requested_hz": CH[k % 100], "rc": -5 if fail else 0,
                       "readback_hz": 0 if fail else CH[k % 100], "status": "RETUNE_FAILED" if fail else "OK",
                       "attributed_hz": None if fail else CH[k % 100], "t_nominal_ns": nom, "t_request_ns": req, "t_ack_ns": ack,
                       "retune_ms": (ack - req) / 1e6, "lateness_ms": (req - nom) / 1e6, "accepted_at_request": a_req, "accepted_at_ack": a_ack,
                       "valid_from_accepted": a_ack + EXCL, "plan_sha256": psha, "t_call_ns": req - 10_000, "t_return_ns": ack + 10_000,
                       "clock_bracket_ok": True, "ctrl_transfers": 11, "ctrl_sum_ms": (ack - req) / 1e6 - 0.05, "host_overhead_ms": 0.05,
                       "receiver": role, "clock_domain": "CLOCK_BOOTTIME"})
        rows[role] = rr
        total_ms = (end_ns - EPOCH) // MS + 300
        blocks[role] = [{"index": i, "from_accepted": i * 10 * BPMS, "to_accepted": (i + 1) * 10 * BPMS,
                         "t_end_ns": EPOCH - 300 * MS + (i + 1) * 10 * MS, "power_dbfs": -20.0 - 6 * j, "noise_floor_dbfs_per_bin": -60.0,
                         "complete": True} for i in range(total_ms // 10)]
    acc = (end_ns - EPOCH + 300 * MS) * BPMS // MS
    p = {"exclusion_ns": 42 * MS, "guard_ns": 16 * MS, "block_ns": 10 * MS, "min_overlap_ns": 50 * MS, "min_blocks": 3}
    vb = [dict(b, power_dbfs=b["power_dbfs"]) for b in []]
    dual = V.dual_overlap(n_slots, lambda k: CH[k % 100], rows, blocks, {r: acc for r in V.ROLES}, {r: end_ns for r in V.ROLES}, p, n_slots - 1)
    both = [s for s in dual if s["request_skew_ms"] is not None]
    m = {"schema": V.SCHEMA, "run_id": os.path.basename(d), "simulated": True, "mode": "SYNCHRONISED_DUAL_SWEEP", "status": "COMPLETE",
         "aborted": False, "protocol": proto, "session_plan": sp,
         "config": {"sample_rate": RATE, "block_samples": BLOCK, "exclusion_bytes_after_ack": EXCL, "max_start_lateness_ms": 50,
                    "dual_plan_sha256": psha, "record_start_bytes": 0, "record_bytes": 4096,
                    "overlap": {"exclusion_ms": 42.0, "block_time_guard_ms": 16.0, "block_ms": 10.0, "min_overlap_ms": 50.0, "min_blocks_per_receiver": 3}},
         "clock": {"domain": "CLOCK_BOOTTIME", "rx_a_domain": "CLOCK_BOOTTIME", "rx_b_domain": "CLOCK_BOOTTIME", "plan_epoch_ns": EPOCH,
                   "bracket_violations": 0, "consistent": True},
         "dsp": {"throughput_preflight": {"passed": True, "monitor_x_realtime": 8.0, "fm_x_realtime": 7.0, "required_x_realtime": 3.0}},
         "audio": {"input_chunks_dropped": 0, "samples_produced": 100_000, "samples_written": 99_000},
         "receivers": {}, "sweep": {}, "files": {}}
    for j, role in enumerate(("RX-A", "RX-B")):
        data = bytes((i * 7 + j) % 256 for i in range(4096))
        write(d, f"rx_{role[-1]}.iq.u8", data)
        ex = [x for x in rows[role] if x["status"] in ("OK", "RETUNE_FAILED")]
        rt = [(x["t_ack_ns"] - x["t_request_ns"]) / 1e6 for x in ex]; lt = [(x["t_request_ns"] - x["t_nominal_ns"]) / 1e6 for x in ex]
        segs = [x for x in rows[role] if x["status"] in ("OK", "RETUNE_FAILED", "INITIAL")]
        m["receivers"][role] = {"clock_domain": "CLOCK_BOOTTIME", "readback": {"center_hz": CH[0]},
            "stats": {"drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0, "max_callback_gap_ns": 21 * MS, "state_name": "STOPPED",
                      "bytes_accepted": acc, "start_ns": EPOCH - 400 * MS, "stop_ns": end_ns + 50 * MS, "last_callback_ns": end_ns},
            "derived": {"delivered_over_expected": 0.99998, "callback_span_s_phone_clock": n_slots * DWELL / 1000},
            "recording": {"file": f"rx_{role[-1]}.iq.u8", "complete": True, "verified": True, "sha256": sha(data)}, "stopped": True, "closed": True}
        m["sweep"][role] = {"slots_executed": len(ex), "slots_failed": sum(x["status"] == "RETUNE_FAILED" for x in ex),
            "slots_missed": sum(x["status"] == "MISSED_DEADLINE" for x in rows[role]), "retune_ms_p99": V.pct(rt, 0.99), "retune_ms_max": max(rt),
            "request_lateness_ms_p99": V.pct(lt, 0.99), "valid_attributed_bytes": sum(b - a for a, b, _, v in V2.segments(segs, acc) if v),
            "blocks_complete": len(blocks[role]), "blocks_incomplete": 0, "monitor_input_chunks_dropped": 0, "ctrl_transfers_total": 11 * len(ex)}
    m["dual"] = {"slots_issued": n_slots - 1, "slots_analysed": len(dual), "shared_valid_slots": sum(s["shared_valid"] for s in dual),
                 "request_skew_ms": {"abs_p99": V.pct([abs(s["request_skew_ms"]) for s in both], 0.99)},
                 "completion_skew_ms": {"abs_p99": V.pct([abs(s["completion_skew_ms"]) for s in both], 0.99)}}
    dual_file = [dict(s, invalid_reason=s.pop("reason")) for s in dual]
    if edit:
        edit(m, rows, blocks, dual_file)
    for role in V.ROLES:
        write(d, f"timeline_{role[-1]}.jsonl", jl(rows[role])); write(d, f"blocks_{role[-1]}.jsonl", jl(blocks[role]))
    write(d, "dual_slots.jsonl", jl(dual_file))
    write(d, "manifest.json", json.dumps(m))
    reseal(d)
    return d


def test_registry_holds_the_app_definition_and_its_criteria():
    assert sha(V1.canonical(DEF).encode()) == "7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790"
    assert V.REGISTERED_SHA["7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790"] == "M3-DS1"
    R = V.REGISTRY["M3-DS1"]
    assert DEF["criteria"]["unchanged"] == R["unchanged"] and DEF["criteria"]["proposed"] == R["proposed"]
    assert DEF["overlap_rule"]["min_overlap_ms"] == R["overlap_rule"]["min_overlap_ms"]
    assert DEF["diagnostics"]["retune_ms_p99_reference"] == R["retune_reference_ms"] == 30.0
    # the unchanged single-receiver thresholds are the v1 values
    assert R["unchanged"]["min_delivered_ratio"] == V1.MIN_DELIVERED_RATIO and R["unchanged"]["max_lateness_ms_p99"] == V1.MAX_LATENESS_MS_P99
    assert R["unchanged"]["min_valid_fraction"] == V1.MIN_VALID_FRACTION


def test_consistent_dual_session_passes_with_measured_synchronisation(tmp_path):
    r = V.verify(session(str(tmp_path / "S")))
    assert r["verdict"] == "PASS", r["problems"]
    s = r["synchronisation"]
    assert abs(s["request_skew_abs_ms"]["p99"] - 0.4) < 1e-9 and s["shared_fraction"] == 1.0
    assert s["overlap_ms"]["p50"] > 80 and s["power_diff_db"]["p50"] == 6.0
    assert r["retune_diagnostics"]["RX-A"]["historical_reference_ms"] == 30.0


@pytest.mark.parametrize("edit,check", [
    (lambda m, r, b, dl: r["RX-B"][5].update(planned_hz=CH[9], requested_hz=CH[9], readback_hz=CH[9], attributed_hz=CH[9]),
     "timelines_follow_one_plan_without_substitution"),
    (lambda m, r, b, dl: r["RX-B"][7].update(t_nominal_ns=r["RX-B"][7]["t_nominal_ns"] + 3 * MS), "both_receivers_on_one_schedule"),
    (lambda m, r, b, dl: r["RX-B"][9].update(clock_domain="CLOCK_MONOTONIC"), "single_clock_domain"),
    (lambda m, r, b, dl: [x.update(t_request_ns=x["t_request_ns"] + 16_080 * 10 ** 9, t_ack_ns=x["t_ack_ns"] + 16_080 * 10 ** 9)
                          for x in r["RX-B"][1:]], "single_clock_domain"),
    (lambda m, r, b, dl: dl[4].update(overlap_ms=dl[4]["overlap_ms"] + 5), "dual_slots_recomputed_match"),
    (lambda m, r, b, dl: dl[6].update(shared_valid=False), "dual_slots_recomputed_match"),
    (lambda m, r, b, dl: dl[8].update(power_diff_db=0.0), "dual_slots_recomputed_match"),
    (lambda m, r, b, dl: dl[3].update(overlap_start_ns=dl[3]["a_valid_start_ns"] - 20 * MS), "no_impossible_overlaps"),
    (lambda m, r, b, dl: m["sweep"]["RX-A"].update(retune_ms_p99=20.0), "per_receiver_recomputation_matches_manifest"),
    (lambda m, r, b, dl: b["RX-A"].insert(5, dict(b["RX-A"][5])), "per_receiver_recomputation_matches_manifest"),
    (lambda m, r, b, dl: m["dual"].update(shared_valid_slots=48), "dual_summary_matches_manifest"),
    (lambda m, r, b, dl: m["config"]["overlap"].update(min_overlap_ms=20.0), "overlap_rule_is_the_protocol_rule"),
    (lambda m, r, b, dl: m["protocol"]["definition"]["criteria"]["proposed"].update(max_completion_skew_ms_p99=99.0), "protocol_registered"),
    (lambda m, r, b, dl: m["session_plan"].update(mode="SWEEP_PLUS_FIXED_MONITOR"), "session_plan_hash_and_mode"),
])
def test_tampering_and_inconsistencies_fail_the_named_check(tmp_path, edit, check):
    r = V.verify(session(str(tmp_path / "S"), edit=edit))
    assert r["verdict"] == "FAIL" and r["checks"][check] is False, (check, r["problems"][:4])


def test_unregistered_protocol_cannot_supply_its_own_criteria(tmp_path):
    def e(m, r, b, dl):
        m["protocol"]["definition"]["criteria"]["proposed"]["max_completion_skew_ms_p99"] = 1000.0
    r = V.verify(session(str(tmp_path / "S"), ack_ms=(30, 60), edit=e))
    assert r["protocol"] is None and r["checks"]["protocol_registered"] is False
    assert r["criteria"]["synchronisation"]["completion_skew_abs_p99_le_15ms"] is False       # the registry's 15 ms applies


def test_skew_overlap_missed_and_failed_slots_are_graded_by_the_registered_criteria(tmp_path):
    r = V.verify(session(str(tmp_path / "A"), ack_ms=(30, 52)))                              # completion skew ~22 ms
    assert r["checks"]["dual_slots_recomputed_match"] and r["criteria"]["synchronisation"]["completion_skew_abs_p99_le_15ms"] is False
    r = V.verify(session(str(tmp_path / "B"), req_ms=(1.0, 9.0)))                             # request skew 8 ms
    assert r["criteria"]["synchronisation"]["request_skew_abs_p99_le_5ms"] is False
    r = V.verify(session(str(tmp_path / "C"), b_status={5: "MISSED_DEADLINE", 9: "RETUNE_FAILED"}))
    assert r["checks"]["timelines_follow_one_plan_without_substitution"] and r["checks"]["dual_slots_recomputed_match"]
    assert r["criteria"]["RX-B"]["no_missed_slots"] is False and r["criteria"]["RX-B"]["no_failed_retunes"] is False
    assert r["synchronisation"]["shared_valid_slots"] == 47 and r["verdict"] == "FAIL"
    r = V.verify(session(str(tmp_path / "D"), ack_ms=(30, 110)))                             # only ~44 ms shared: none valid
    assert r["synchronisation"]["shared_valid_slots"] == 0 and r["criteria"]["synchronisation"]["shared_valid_slots_ge_90pct"] is False


def test_missing_evidence_and_unsealed_files_fail_and_no_seal_is_incomplete(tmp_path):
    d = session(str(tmp_path / "A")); os.remove(os.path.join(d, "blocks_B.jsonl"))
    assert V.verify(d)["verdict"] == "FAIL"
    d = session(str(tmp_path / "B")); write(d, "notes.txt", "later")
    assert V.verify(d)["checks"]["seal_covers_every_file"] is False
    d = session(str(tmp_path / "C")); os.remove(os.path.join(d, "seal.json"))
    assert V.verify(d)["verdict"] == "INCOMPLETE"


def test_mode2_and_historical_sessions_are_not_dual_sweeps():
    for d in (HIST_M2, HIST_M21):
        if os.path.isdir(d):
            r = V.verify(d)
            assert r["verdict"] == "FAIL" and "not a dual sweep" in r["reason"]


@pytest.mark.skipif(not os.path.isdir(HIST_M2), reason="historical M2 evidence not present")
def test_historical_verdicts_are_reproduced_unchanged():
    assert V1.verify(HIST_M2) == json.load(open(os.path.join(P_M2, "windows_verification_m2.json"), encoding="utf-8"))
    assert V2.verify(HIST_M2)["verdict"] == "FAIL"
    if os.path.isdir(HIST_M21):
        v = V2.verify(HIST_M21)
        assert v == json.load(open(os.path.join(P_M21, "v2_verification_m21.json"), encoding="utf-8"))
        assert v["verdict"] == "FAIL" and v["problems"] == ["sweep: retune_ms_p99_le_30"]


@pytest.mark.skipif(not os.path.isdir(KOTLIN_FIXTURE), reason="Kotlin M3 fixture not exported (DELTABOX_FIXTURE_OUT)")
def test_kotlin_written_dual_session_recomputes_exactly(tmp_path):
    d = str(tmp_path / "FIXTURE_M3")
    shutil.copytree(KOTLIN_FIXTURE, d)
    r = V.verify(d)
    structural = [k for k in r["checks"] if k != "overlap_rule_is_the_protocol_rule"]
    assert {k: r["checks"][k] for k in structural} == {k: True for k in structural}, r["problems"]
    # the fixture runs the test-scale timing (400 ms dwell, 150 ms lateness limit): flagged, as it must be
    assert r["checks"]["overlap_rule_is_the_protocol_rule"] is False
    assert r["protocol"] == "M3-DS1" and r["synchronisation"]["shared_fraction"] == 1.0
    assert abs(r["synchronisation"]["power_diff_db"]["p50"] - 6.02) < 0.4
