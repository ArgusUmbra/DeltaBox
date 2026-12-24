"""Android M2.1: verifier v2 on synthetic sealed sessions, on the Kotlin-written fixture (when exported), and on the
historical first M2 session (when its hash-checked copies are present).  No device, no receiver."""
import copy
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


V2 = _load("verify_m2_v2", "verify_android_m2_session_v2.py")
V1 = _load("verify_m2_v1_for_v2_tests", "verify_android_m2_session.py")

HIST = os.path.join(PROCESSED_ROOT, "phase8_task010f_m2_first_hw", "transfer", "20261109_000003_android_m2")
HIST_V1_RESULT = os.path.join(PROCESSED_ROOT, "phase8_task010f_m2_first_hw", "windows_verification_m2.json")
KOTLIN_FIXTURE = os.path.join(ROOT, "android", ".build-guard", "fixture_m21", "FIXTURE_M21")

CH = [88_100_000 + 200_000 * i for i in range(100)]
RATE, BUF, DWELL, SETTLE = 1_024_000, 32_768, 200, 10
EXCL = 2 * BUF + 2 * RATE * SETTLE // 1000
SLOT_B = 2 * RATE * DWELL // 1000                  # 409 600 bytes per 200 ms slot
WIN = 102_400
T0 = 10 ** 12
REC = 4096


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _write(d, name, data):
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


def _session(d, edit=None, n_slots=299, n_obs=600):
    """an internally consistent M2.1 session: 60 s, 200 ms dwell, 28 ms retunes, one clock"""
    os.makedirs(d)
    plan = {"schema": "deltabox.android.sweep_plan/1", "start_hz": CH[0], "stop_hz": CH[-1], "step_hz": 200_000, "dwell_ms": DWELL,
            "settle_ms": SETTLE, "order": "ascending, cyclic", "channel_count": 100, "channels_hz": CH}
    psha = _sha(V1.canonical(plan).encode())
    _write(d, "sweep_plan.json", V1.canonical(dict(plan, sha256_of_canonical_plan=psha)).encode())
    rows = [{"slot": 0, "cycle": 0, "planned_hz": CH[0], "requested_hz": CH[0], "rc": 0, "readback_hz": CH[0], "status": "INITIAL",
             "attributed_hz": CH[0], "t_nominal_ns": T0 - 60_000_000, "t_request_ns": T0 - 60_000_000, "t_ack_ns": T0 - 55_000_000,
             "accepted_at_request": 0, "accepted_at_ack": 0, "valid_from_accepted": EXCL, "plan_sha256": psha,
             "t_call_ns": T0 - 60_000_000, "t_return_ns": T0 - 55_000_000, "clock_domain": "CLOCK_BOOTTIME"}]
    for k in range(1, n_slots + 1):
        hz = CH[k % 100]
        nom = T0 + k * DWELL * 1_000_000
        call = nom + 300_000; req = call + 10_000; ack = req + 28_000_000 + (k % 7) * 100_000; ret = ack + 10_000
        a_req = k * SLOT_B; a_ack = a_req + 2 * BUF
        rows.append({"slot": k, "cycle": k // 100, "planned_hz": hz, "requested_hz": hz, "rc": 0, "readback_hz": hz, "status": "OK",
                     "attributed_hz": hz, "t_nominal_ns": nom, "t_request_ns": req, "t_ack_ns": ack, "retune_ms": (ack - req) / 1e6,
                     "lateness_ms": (req - nom) / 1e6, "accepted_at_request": a_req, "accepted_at_ack": a_ack,
                     "valid_from_accepted": a_ack + EXCL, "plan_sha256": psha, "t_call_ns": call, "t_return_ns": ret,
                     "clock_bracket_ok": True, "ctrl_transfers": 14, "ctrl_errors": 0, "ctrl_sum_ms": 21.0, "ctrl_min_ms": 1.2,
                     "ctrl_max_ms": 2.1, "ctrl_hist": [0, 0, 0, 14, 0, 0, 0], "host_overhead_ms": (ack - req) / 1e6 - 21.0,
                     "clock_domain": "CLOCK_BOOTTIME"})
    acc = (n_slots + 1) * SLOT_B
    obs = [{"index": i, "from_accepted": i * 2 * WIN, "to_accepted": (i + 1) * 2 * WIN, "complete": True} for i in range(n_obs)]
    m = {"schema": V2.SCHEMA_M21, "run_id": os.path.basename(d), "simulated": True, "status": "COMPLETE", "aborted": False,
         "identity_assessment": {"serial_status": "DUPLICATE"},
         "config": {"sweep_plan_sha256": psha, "monitor_window_samples": WIN, "usb_buf_len": BUF, "sample_rate": RATE},
         "clock": {"domain": "CLOCK_BOOTTIME", "rx_a_domain": "CLOCK_BOOTTIME", "rx_b_domain": "CLOCK_BOOTTIME",
                   "consistent": True, "bracket_violations": 0},
         "dsp": {"throughput_preflight": {"passed": True, "monitor_x_realtime": 6.6, "fm_x_realtime": 5.4, "required_x_realtime": 3.0}},
         "audio": {"input_chunks_dropped": 0, "samples_produced": 1_920_000, "samples_written": 1_900_000},
         "monitor": {"observations": n_obs, "incomplete_windows": 0, "input_chunks_dropped": 0, "input_bytes_dropped": 0},
         "receivers": {}, "files": {}}
    for role, seed in (("RX-A", 1), ("RX-B", 2)):
        data = bytes((i * 13 + seed) % 256 for i in range(REC))
        name = f"rx_{role[-1]}.iq.u8"
        _write(d, name, data)
        m["files"][name] = {"sha256": _sha(data), "bytes": REC}
        m["receivers"][role] = {
            "clock_domain": "CLOCK_BOOTTIME",
            "stats": {"drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0, "max_callback_gap_ns": 21_000_000, "state_name": "STOPPED",
                      "bytes_accepted": acc if role == "RX-A" else n_obs * 2 * WIN, "start_ns": T0 - 80_000_000, "stop_ns": T0 + 60_100_000_000},
            "derived": {"delivered_over_expected": 0.99998, "callback_span_s_phone_clock": 60.0},
            "recording": {"file": name, "complete": True, "verified": True, "sha256": _sha(data)}, "stopped": True, "closed": True}
    scored = rows[1:]
    rt = [r["retune_ms"] for r in scored]; lt = [r["lateness_ms"] for r in scored]
    valid = sum(b - a for a, b, _, v in V2.segments(rows, acc) if v)
    m["sweep"] = {"plan_sha256": psha, "dwell_ms": DWELL, "slots_requested": len(scored), "slots_failed": 0,
                  "retune_ms_p50": V2.pct(rt, 0.5), "retune_ms_p99": V2.pct(rt, 0.99), "retune_ms_max": max(rt),
                  "request_lateness_ms_p50": V2.pct(lt, 0.5), "request_lateness_ms_p99": V2.pct(lt, 0.99),
                  "exclusion_bytes_after_ack": EXCL, "valid_attributed_bytes": valid,
                  "retune_instrumentation": {"ctrl_transfers_total": 14 * len(scored)}}
    if edit:
        edit(m, rows, obs)
    _write(d, "sweep_timeline.jsonl", "".join(json.dumps(s) + "\n" for s in rows).encode())
    _write(d, "rxb_observations.jsonl", "".join(json.dumps(o) + "\n" for o in obs).encode())
    _write(d, "manifest.json", json.dumps(m).encode())
    covers = {f: {"bytes": os.path.getsize(os.path.join(d, f)), "sha256": _sha(open(os.path.join(d, f), "rb").read())}
              for f in sorted(os.listdir(d))}
    _write(d, "seal.json", json.dumps({"schema": "deltabox.android.session_seal/1", "covers": covers, "excludes": ["seal.json"]}).encode())
    return d


def test_thresholds_are_the_v1_values_unchanged():
    for k, v in V2.THRESHOLDS.items():
        assert getattr(V1, k) == v
    assert V2.THRESHOLDS["MAX_RETUNE_MS_P99"] == 30.0 and V2.THRESHOLDS["MIN_VALID_FRACTION"] == 0.30


def test_consistent_m21_session_passes(tmp_path):
    r = V2.verify(_session(str(tmp_path / "S")))
    assert r["verdict"] == "PASS", r["problems"]
    assert r["clock"]["consistent"] and r["recomputed"]["retune_ms_p99"] < 30
    assert r["slots"] == 299 and r["slots_allowed"] == 299


def _offset(m, rows, obs, off=16_080_229_892_930):
    for s in rows[1:]:
        s["t_request_ns"] += off; s["t_ack_ns"] += off


def test_historical_clock_offset_is_identified_even_when_the_manifest_claims_consistency(tmp_path):
    r = V2.verify(_session(str(tmp_path / "S"), edit=_offset))
    assert r["verdict"] == "FAIL"
    assert not r["checks"]["single_clock_domain"] and not r["checks"]["clock_metadata_agrees_with_rows"]
    assert any(p.startswith("clock_domain_mismatch") and "16080.2" in p for p in r["problems"]), r["problems"]
    assert r["recomputed"]["request_lateness_ms_p99"] is None          # never a lateness from mixed clocks
    assert r["criteria"]["sweep"]["request_lateness_ms_p99_le_20"] is False


@pytest.mark.parametrize("edit,check", [
    (lambda m, s, o: m["sweep"].update(retune_ms_p99=20.0), "retune_timing_recomputed_matches_manifest"),
    (lambda m, s, o: m["sweep"].update(valid_attributed_bytes=m["sweep"]["valid_attributed_bytes"] + 1), "attribution_recomputed_matches_manifest"),
    (lambda m, s, o: s[5].update(valid_from_accepted=s[5]["valid_from_accepted"] - 32_768), "attribution_recomputed_matches_manifest"),
    (lambda m, s, o: s[9].update(t_call_ns=s[9]["t_request_ns"] + 1), "single_clock_domain"),
    (lambda m, s, o: s[9].update(clock_domain="CLOCK_MONOTONIC"), "single_clock_domain"),
    (lambda m, s, o: m["clock"].update(bracket_violations=2), "clock_metadata_agrees_with_rows"),
    (lambda m, s, o: s[12].pop("ctrl_transfers"), "retune_instrumentation_complete"),
    (lambda m, s, o: m["sweep"].update(slots_requested=300), "slot_counts_match_manifest"),
    (lambda m, s, o: o.insert(10, dict(o[10])), "observations_indexed_without_missing_or_duplicates"),
    (lambda m, s, o: o[20].update(from_accepted=o[20]["from_accepted"] - 2048), "observations_without_overlap"),
    (lambda m, s, o: o.pop(30), "observations_indexed_without_missing_or_duplicates"),
    (lambda m, s, o: o[40].update(to_accepted=o[40]["to_accepted"] - 2), "observation_lengths_valid"),
    (lambda m, s, o: [x.update(from_accepted=x["from_accepted"] + 4096, to_accepted=x["to_accepted"] + 4096) for x in o[50:]],
     "observation_gaps_accounted_by_monitor_loss"),
    (lambda m, s, o: m["monitor"].update(incomplete_windows=1), "observation_counts_match_manifest"),
])
def test_contradictory_metadata_and_window_defects_fail(tmp_path, edit, check):
    r = V2.verify(_session(str(tmp_path / "S"), edit=edit))
    assert r["verdict"] == "FAIL" and r["checks"][check] is False, (check, r["problems"])


def test_a_gap_with_counted_monitor_loss_is_accounted_but_fails_the_monitor_criteria(tmp_path):
    def e(m, s, o):
        for x in o[50:]:
            x["from_accepted"] += 2 * WIN; x["to_accepted"] += 2 * WIN
        o[49]["complete"] = False; o[49]["to_accepted"] -= 4096
        m["monitor"].update(input_chunks_dropped=7, input_bytes_dropped=2 * WIN + 4096, observations=599, incomplete_windows=1)
    r = V2.verify(_session(str(tmp_path / "S"), edit=e))
    assert r["checks"]["observation_gaps_accounted_by_monitor_loss"] and r["checks"]["observation_counts_match_manifest"]
    assert r["verdict"] == "FAIL" and r["criteria"]["rx_b_monitor"]["no_monitor_input_loss"] is False


def test_a_failed_dsp_preflight_and_missing_or_unsealed_evidence_fail(tmp_path):
    r = V2.verify(_session(str(tmp_path / "A"), edit=lambda m, s, o: m["dsp"]["throughput_preflight"].update(passed=False)))
    assert r["verdict"] == "FAIL" and r["criteria"]["m21_evidence"]["dsp_preflight_passed"] is False
    d = _session(str(tmp_path / "B"))
    os.remove(os.path.join(d, "rxb_observations.jsonl"))
    r = V2.verify(d)
    assert r["verdict"] == "FAIL" and not r["checks"]["required_files_present"] and not r["checks"]["seal_hashes_match"]
    d = _session(str(tmp_path / "C"))
    _write(d, "notes.txt", b"added later")
    assert V2.verify(d)["checks"]["seal_covers_every_file"] is False
    d = _session(str(tmp_path / "D"))
    os.remove(os.path.join(d, "seal.json"))
    assert V2.verify(d)["verdict"] == "INCOMPLETE"


def test_real_retune_times_above_30_ms_still_fail_unchanged(tmp_path):
    def slow(m, rows, obs):
        for s in rows[1:]:
            s["t_ack_ns"] += 8_000_000; s["t_return_ns"] += 8_000_000; s["retune_ms"] = (s["t_ack_ns"] - s["t_request_ns"]) / 1e6
        rt = [s["retune_ms"] for s in rows[1:]]
        m["sweep"].update(retune_ms_p50=V2.pct(rt, 0.5), retune_ms_p99=V2.pct(rt, 0.99), retune_ms_max=max(rt))
    r = V2.verify(_session(str(tmp_path / "S"), edit=slow))
    assert r["checks"]["retune_timing_recomputed_matches_manifest"]
    assert r["verdict"] == "FAIL" and r["criteria"]["sweep"]["retune_ms_p99_le_30"] is False


@pytest.mark.skipif(not os.path.isdir(HIST), reason="historical M2 transfer copies not present")
def test_historical_first_m2_session_stays_fail_and_the_clock_defect_is_named():
    r = V2.verify(HIST)
    assert r["verdict"] == "FAIL"
    assert r["schema"] == V2.SCHEMA_M2
    assert r["checks"]["seal_hashes_match"] and r["checks"]["seal_covers_every_file"] and r["checks"]["plan_hash_reproduced"]
    assert r["checks"]["single_clock_domain"] is False
    assert any(p.startswith("clock_domain_mismatch") and "16080.2" in p for p in r["problems"]), r["problems"]
    assert r["clock"]["native_request_ack_within_stream_span"] is True and r["clock"]["planned_times_within_stream_span"] is False
    assert abs(r["recomputed"]["retune_ms_p99"] - 36.649984) < 1e-6           # recomputed from the raw rows
    assert r["checks"]["retune_timing_recomputed_matches_manifest"] and r["checks"]["attribution_recomputed_matches_manifest"]
    assert r["recomputed"]["valid_attributed_bytes"] == 34_385_920
    assert r["criteria"]["sweep"]["retune_ms_p99_le_30"] is False and r["criteria"]["sweep"]["valid_attributed_fraction_ge_0.30"] is False
    assert r["criteria"]["rx_b_monitor"]["no_monitor_input_loss"] is False


@pytest.mark.skipif(not (os.path.isdir(HIST) and os.path.isfile(HIST_V1_RESULT)), reason="historical M2 evidence not present")
def test_the_original_v1_verdict_is_reproduced_unchanged():
    assert V1.verify(HIST) == json.load(open(HIST_V1_RESULT, encoding="utf-8"))


@pytest.mark.skipif(not os.path.isdir(KOTLIN_FIXTURE), reason="Kotlin M2.1 fixture not exported (DELTABOX_FIXTURE_OUT)")
def test_kotlin_written_m21_session_is_structurally_valid(tmp_path):
    d = str(tmp_path / "FIXTURE_M21")
    shutil.copytree(KOTLIN_FIXTURE, d)
    r = V2.verify(d)
    structural = ["seal_covers_every_file", "seal_hashes_match", "required_files_present", "manifest_agrees_with_seal",
                  "plan_hash_reproduced", "timeline_follows_plan_without_substitution", "slot_counts_match_manifest",
                  "single_clock_domain", "clock_metadata_agrees_with_rows", "retune_timing_recomputed_matches_manifest",
                  "retune_instrumentation_complete", "attribution_recomputed_matches_manifest",
                  "observations_indexed_without_missing_or_duplicates", "observations_without_overlap", "observation_lengths_valid",
                  "observation_gaps_accounted_by_monitor_loss", "observation_counts_match_manifest"]
    assert {k: r["checks"][k] for k in structural} == {k: True for k in structural}, r["problems"]
    assert r["simulated"] is True and r["schema"] == V2.SCHEMA_M21
