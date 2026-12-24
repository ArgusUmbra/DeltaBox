"""Phase 008E regression tests: F1 (missing queue-gap metric), F2 (unavailable vs failed), F3 (zero spread / invalid
input), the drift policy 1.1, R1 (O(1) append, torn-write recovery, tamper), R2 (separate CAB process, bounded
interprocess channel), schema versioning and the preserved scientific gates.  Synthetic data only; no receiver."""
import copy
import hashlib
import json
import os
import sys
import time
import tracemalloc
import warnings

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_bes_v1 as T                                   # noqa: E402  (synthetic run and scan helpers)
from deltabox.bes import canon, measure as MS, scan as SC, store  # noqa: E402
from deltabox.cab import interface as CI, process as CP    # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BES_V1_0_CONFIG_SHA256 = "4ad6a194552a2fa513396a86cb9b855e6956b62817df9edb8b791ce34af4f1b3"   # cited by 008C/008D


def _streams_patch(monkeypatch, edit):
    orig = MS.streams

    def patched(run_dir, meta, manifest):
        st = orig(run_dir, meta, manifest)
        edit(st)
        return st
    monkeypatch.setattr(MS, "streams", patched)


# ===================================================================== F1 / F2: tri-state required checks
def test_tri_state_combination_never_turns_unavailable_into_pass():
    assert SC.tri([True, True]) is True
    assert SC.tri([True, None]) is None                  # unavailable is not a pass
    assert SC.tri([None, False]) is False                # a measured failure dominates
    assert SC.tri([]) is None
    assert [SC.status(v) for v in (True, False, None)] == ["PASS", "FAIL", "UNAVAILABLE"]


def test_f1_missing_gaps_over_queue_is_unavailable_not_pass(env, monkeypatch):
    _streams_patch(monkeypatch, lambda st: st["surv"]["timing"].pop("gaps_over_queue"))
    s, _ = T.do_scan(env)
    assert s["checks"]["gaps_over_queue_max"] is None
    assert s["check_status"]["gaps_over_queue_max"] == "UNAVAILABLE"
    assert s["verdict"] == "NOT_FIT" and "required check unavailable: gaps_over_queue_max" in s["verdict_reasons"]


def test_f1_measured_gap_is_a_failure(env, monkeypatch):
    _streams_patch(monkeypatch, lambda st: st["ref"]["timing"].__setitem__("gaps_over_queue", 2))
    s, _ = T.do_scan(env)
    assert s["check_status"]["gaps_over_queue_max"] == "FAIL"


def test_f2_missing_stream_summary_is_unavailable_for_all_three_checks(env, monkeypatch):
    _streams_patch(monkeypatch, lambda st: st["surv"].__setitem__("summary", None))
    s, _ = T.do_scan(env)
    for k in ("no_pinned_segments", "clip_frac_max", "station_present_all_segments"):
        assert s["checks"][k] is None and s["check_status"][k] == "UNAVAILABLE", k
        assert f"required check unavailable: {k}" in s["verdict_reasons"]
    assert s["verdict"] == "NOT_FIT"


def test_f2_measured_failure_dominates_an_unavailable_receiver(env, monkeypatch):
    def edit(st):
        st["surv"]["summary"] = None                                      # unavailable on one receiver...
        st["ref"]["summary"] = dict(st["ref"]["summary"], clip_frac_max=0.5, pinned_segments=3,
                                    station_present_all_segments=False)   # ...measured failures on the other
    _streams_patch(monkeypatch, edit)
    s, _ = T.do_scan(env)
    for k in ("no_pinned_segments", "clip_frac_max", "station_present_all_segments"):
        assert s["check_status"][k] == "FAIL", k


@pytest.mark.parametrize("value,expected", [(None, "UNAVAILABLE"), ("stopped_early", "FAIL")])
def test_f2_recording_status_missing_or_incomplete(env, value, expected):
    p = os.path.join(env["raw"], env["rid"], "manifest.json")             # manifest.json is not in its own file list
    man = json.load(open(p))
    if value is None:
        man.pop("recording_status")
    else:
        man["recording_status"] = value
    json.dump(man, open(p, "w"))
    s, _ = T.do_scan(env)
    assert s["check_status"]["recording_status_complete"] == expected
    assert s["verdict"] == "NOT_FIT"


def test_all_measured_passes_still_give_fit(env):
    s, _ = T.do_scan(env)
    assert set(s["check_status"].values()) == {"PASS"} and s["verdict"] == "FIT"


# ===================================================================== F3: zero spread and invalid input
def _bl(**metrics):
    return {"metrics": {m: {"median": med, "mad": mad} for m, (med, mad) in metrics.items()}}


def test_f3_zero_mad_gives_no_score_and_no_flag():
    rules = SC.load_config()[0]["rules"]["drift_screen"]
    this = _bl(coherence_db=(30.0, 0.1), static_near_db=(-9.0, 1.0))
    prior = {"bes_id": "P", "baseline": _bl(coherence_db=(25.0, 0.0), static_near_db=(-9.0, 1.0))}
    c = SC.compare(this, prior, rules)
    assert MS.is_na(c["metrics"]["coherence_db"]["robust_z"])             # never inf, never 0
    assert c["metrics"]["coherence_db"]["exceeds_provisional_threshold"] is None
    assert "coherence_db" in c["scores_unavailable"] and "coherence_db" not in c["flags"]
    assert c["status"] == "PROVISIONAL_THRESHOLD_NOT_EXCEEDED"             # only scored metrics were judged
    prior0 = {"bes_id": "P", "baseline": _bl(**{m: (1.0, 0.0) for m in rules["metrics"]})}
    this0 = _bl(**{m: (2.0, 0.0) for m in rules["metrics"]})
    assert SC.compare(this0, prior0, rules)["status"] == "NOT_COMPARABLE"  # nothing scorable: no judgement


@pytest.mark.parametrize("v,med,mad", [(float("nan"), 0, 1), (1, float("inf"), 1), (1, 0, float("nan")),
                                        (1, 0, -1.0), (None, 0, 1), (True, 0, 1)])
def test_f3_invalid_inputs_give_no_score(v, med, mad):
    assert SC.robust_z(v, med, mad)[0] is None
    assert CI.robust_z(v, med, mad) is None


def test_f3_cab_zero_mad_quarantines_without_inventing_certainty():
    snap = {"bes_id": "B", "baseline": {"metrics": {"coherence_db": {"median": 25.0, "mad": 0.0},
                                                    "background_far_db": {"median": -80.0, "mad": 0.5}}}}
    ref = CI.BESReference(snap)
    e = CI.evaluate(_obs(0, bes_id="B", coh=99.0), ref, CI.QuarantinePolicy())
    assert "coherence_db" not in e["z"] and list(e["z_unavailable"]) == ["coherence_db"]
    assert "SCORE_UNAVAILABLE" in e["quarantine_reasons"] and e["state"] == "QUARANTINED"
    assert CI.update_candidates([e]) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "25.0", True])
def test_f3_observation_rejects_non_finite_or_non_numeric_metrics(bad):
    with pytest.raises(ValueError, match="finite"):
        _obs(0, coh=bad)


# ===================================================================== drift policy 1.1
def test_drift_policy_records_scores_but_never_establishes_drift():
    rules = SC.load_config()[0]["rules"]["drift_screen"]
    assert rules["threshold_status"] == "PROVISIONAL_NOT_VALIDATED" and rules["abs_robust_z_threshold"] == 5.0
    this = _bl(**{m: (10.0, 1.0) for m in rules["metrics"]})
    prior = {"bes_id": "P", "baseline": _bl(**{m: (0.0, 1.0) for m in rules["metrics"]})}
    c = SC.compare(this, prior, rules)
    assert c["status"] == "PROVISIONAL_THRESHOLD_EXCEEDED" and set(c["flags"]) == set(rules["metrics"])
    assert c["drift_established"] is False and c["baseline_invalidated"] is False
    assert c["physical_change_status"] == "UNKNOWN"
    assert all(c["metrics"][m]["robust_z"] == 10.0 and c["metrics"][m]["prior_mad"] == 1.0 for m in rules["metrics"])
    assert "NEW_BES_RECOMMENDED" not in json.dumps(c)
    assert SC.compare(this, None, rules)["status"] == "NO_PRIOR_BES_WITH_THIS_FINGERPRINT"


def test_declared_setup_change_is_an_established_trigger_not_a_drift_judgement(env):
    s1, _ = T.do_scan(env)
    rid2 = T.make_run(env["raw"], rid="20990105_000000_dual_capture_6s_1024000")
    s2, _ = T.do_scan(env, rid=rid2, rec=T.setup_rec(antenna_placement_id="SIM-PLACEMENT-2"), cpi=T.fake_cpi(shift=9))
    assert s2["fingerprint"]["hash"] != s1["fingerprint"]["hash"]         # declared change: new fingerprint
    assert s2["comparison"]["status"] == "NO_PRIOR_BES_WITH_THIS_FINGERPRINT"   # never compared to the old baseline
    assert store.verify(env["bes"], s1["bes_id"])["ok"]                    # the old BES is untouched


def test_flagged_windows_are_never_update_candidates():
    ref = CI.BESReference(_snap())
    ev = [CI.evaluate(_obs(i, coh=25.0 + 10 * (i % 2)), ref, CI.QuarantinePolicy()) for i in range(6)]
    assert [e["state"] for e in ev] == ["WITHIN_PROVISIONAL_LIMITS", "EXCEEDS_PROVISIONAL_LIMIT"] * 3
    assert all(e["drift_established"] is False and e["threshold_status"] == "PROVISIONAL_NOT_VALIDATED" for e in ev)
    assert [c["observation"]["seq"] for c in CI.update_candidates(ev)] == [0, 2, 4]
    with pytest.raises(NotImplementedError):
        CI.AdaptiveUpdater().update(ev)


# ===================================================================== schema versioning and identity
def test_method_1_1_schema_and_identity(env):
    s, _ = T.do_scan(env)
    assert s["schema"] == "deltabox.bes.snapshot/1.1" and s["method_version"] == "deltabox.bes.method/1.1"
    assert s["config"]["path"] == "configs/bes_v1_1.json" and s["config"]["sha256"] == SC.load_config()[1]
    s2, info = T.do_scan(env)
    assert s2["bes_id"] == s["bes_id"] and info["event"] == "REPRODUCED"  # deterministic identity


def test_method_1_0_config_is_preserved_and_refused_for_new_scans():
    p = os.path.join(ROOT, "configs", "bes_v1.json")
    assert hashlib.sha256(open(p, "rb").read()).hexdigest() == BES_V1_0_CONFIG_SHA256
    with pytest.raises(SC.ScanError, match="not supported by this source"):
        SC.load_config(p)


def test_any_config_change_gives_a_new_fingerprint(env, tmp_path):
    s1, _ = T.do_scan(env)
    cfg = json.load(open(SC.CONFIG_PATH))
    cfg["rules"]["caveats"]["assessable_cpis_min"] = 31
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg))
    s2, _ = SC.scan(env["rid"], T.setup_rec(), raw_root=env["raw"], bes_root=str(tmp_path / "b2"),
                    config_path=str(p), cpi_fn=T.fake_cpi())
    assert s2["fingerprint"]["hash"] != s1["fingerprint"]["hash"] and s2["bes_id"] != s1["bes_id"]


def test_store_verification_is_schema_agnostic_for_older_snapshots(tmp_path):
    """A method 1.0 style snapshot (no check_status, comparison without policy fields) stays verifiable."""
    body = {"schema": "deltabox.bes.snapshot/1", "method_version": "deltabox.bes.method/1.0", "verdict": "FIT",
            "checks": {"a": True}, "comparison": {"status": "NO_ADVISORY_DRIFT"}, "rem_records_sha256": canon.sha_bytes(b"")}
    bid = f"BES1_old_{canon.sha(body)[:12]}"
    snap = dict(body, bes_id=bid)
    store.write(str(tmp_path), bid, (canon.dumps(snap) + "\n").encode(), b"", "old\n",
                {"run_id": "r", "fingerprint": "f", "snapshot_sha256": canon.sha(snap), "verdict": "FIT"})
    assert store.verify(str(tmp_path), bid)["ok"]
    assert store.load(str(tmp_path), bid)["method_version"] == "deltabox.bes.method/1.0"


# ===================================================================== R1: append cost, recovery, tamper
def _rec(i, pad=600):
    return {"i": i, "stream_time_s": [2.0 * i, 2.0 * i + 2.0], "baseline_version": "bes-fixed:B", "pad": "x" * pad}


def test_r1_append_cost_does_not_grow_with_log_length(tmp_path):
    log = CI.AppendOnlyLog(str(tmp_path / "long.jsonl"), fsync=False)
    times = []
    for i in range(6000):
        t0 = time.perf_counter()
        log.append(_rec(i))
        times.append(time.perf_counter() - t0)
    early, late = sorted(times[200:700])[250], sorted(times[-500:])[250]  # medians of two 500-append windows
    assert late < 3 * early + 2e-4, (early, late)                         # O(1): no growth with length (v1 was O(n))
    tracemalloc.start()
    chk = CI.AppendOnlyLog.verify_file(log.path)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert chk["ok"] and chk["records"] == 6000
    assert os.path.getsize(log.path) > 3_000_000 and peak < 1_000_000     # streamed: memory does not grow with file


def test_r1_records_keep_timestamp_and_baseline_version_provenance(tmp_path):
    log = CI.AppendOnlyLog(str(tmp_path / "e.jsonl"), fsync=False)
    ref = CI.BESReference(_snap())
    for i in range(3):
        log.append(CI.evaluate(_obs(i), ref, CI.QuarantinePolicy()))
    recs = log.read()
    assert [list(r["observation"]["stream_time_s"]) for r in recs] == [[0.0, 2.0], [2.0, 4.0], [4.0, 6.0]]
    assert all(r["baseline_version"] == "bes-fixed" and r["baseline_sha256"] == ref.sha256 for r in recs)
    env = json.loads(open(log.path, encoding="utf-8").readline())
    assert env["log_format"] == CI.LOG_FORMAT and env["seq"] == 0 and env["prev_sha256"] is None


def test_r1_torn_write_is_recovered_without_rewriting(tmp_path):
    p = str(tmp_path / "t.jsonl")
    log = CI.AppendOnlyLog(p, fsync=False)
    for i in range(5):
        log.append(_rec(i, 10))
    good = open(p, "rb").read()
    torn = canon.dumps({"log_format": CI.LOG_FORMAT, "seq": 5, "prev_sha256": "x", "kind": "RECORD",
                        "record": _rec(5, 10)}).encode()[:37]
    with open(p, "ab") as f:
        f.write(torn)                                                     # interrupted write: no newline
    chk = CI.AppendOnlyLog.verify_file(p)
    assert not chk["ok"] and chk["torn_tail"]["kind"] == "torn_record"
    with pytest.raises(CI.ProvenanceError):
        CI.AppendOnlyLog(p, recover=False)
    log2 = CI.AppendOnlyLog(p, fsync=False)                               # recovery is appended, nothing truncated
    after = open(p, "rb").read()
    assert after.startswith(good + torn + b"\n")
    chk = log2.verify()
    assert chk["ok"] and len(chk["recoveries"]) == 1 and chk["recoveries"][0]["length"] == 37
    log2.append(_rec(6, 10))
    assert [r["i"] for r in log2.read()] == [0, 1, 2, 3, 4, 6]            # torn bytes are not a record
    assert CI.AppendOnlyLog.verify_file(p)["ok"]


def test_r1_complete_record_missing_its_newline_is_kept(tmp_path):
    p = str(tmp_path / "n.jsonl")
    log = CI.AppendOnlyLog(p, fsync=False)
    log.append(_rec(0, 10))
    log.append(_rec(1, 10))
    data = open(p, "rb").read()
    open(p, "wb").write(data[:-1])                                       # the final newline was not written
    assert CI.AppendOnlyLog.verify_file(p)["torn_tail"]["kind"] == "missing_newline"
    log2 = CI.AppendOnlyLog(p, fsync=False)
    assert open(p, "rb").read() == data and [r["i"] for r in log2.read()] == [0, 1]


@pytest.mark.parametrize("how", ["edit", "delete", "swap", "insert_garbage", "unrecovered_torn_in_middle"])
def test_r1_tampered_history_is_refused(tmp_path, how):
    p = str(tmp_path / "h.jsonl")
    log = CI.AppendOnlyLog(p, fsync=False)
    for i in range(6):
        log.append(_rec(i, 10))
    lines = open(p, "rb").read().split(b"\n")[:-1]
    if how == "edit":
        lines[2] = lines[2].replace(b'"i":2', b'"i":7')
    elif how == "delete":
        del lines[3]
    elif how == "swap":
        lines[1], lines[2] = lines[2], lines[1]
    elif how == "insert_garbage":
        lines.insert(3, b"not json")
    else:
        lines.insert(3, lines[3][:20])
    open(p, "wb").write(b"\n".join(lines) + b"\n")
    assert not CI.AppendOnlyLog.verify_file(p)["ok"]
    with pytest.raises(CI.ProvenanceError):
        CI.AppendOnlyLog(p)


def test_r1_append_refuses_a_file_changed_by_another_writer(tmp_path):
    p = str(tmp_path / "w.jsonl")
    log = CI.AppendOnlyLog(p, fsync=False)
    log.append(_rec(0, 10))
    other = CI.AppendOnlyLog(p, fsync=False)
    other.append(_rec(1, 10))                                             # a second writer moved the end
    with pytest.raises(CI.ProvenanceError, match="outside this writer"):
        log.append(_rec(2, 10))


def test_r1_recovery_is_refused_when_history_is_also_broken(tmp_path):
    p = str(tmp_path / "b.jsonl")
    log = CI.AppendOnlyLog(p, fsync=False)
    for i in range(3):
        log.append(_rec(i, 10))
    lines = open(p, "rb").read().split(b"\n")[:-1]
    lines[0] = lines[0].replace(b'"i":0', b'"i":9')
    open(p, "wb").write(b"\n".join(lines) + b"\n" + b'{"torn')
    size = os.path.getsize(p)
    with pytest.raises(CI.ProvenanceError):
        CI.AppendOnlyLog(p)
    assert os.path.getsize(p) == size                                     # nothing was appended to tampered history


def test_r1_legacy_logs_verify_read_only(tmp_path):
    p = str(tmp_path / "legacy.jsonl")
    prev, lines = None, []
    for i in range(3):
        line = canon.dumps(dict(_rec(i, 5), prev_sha256=prev))
        lines.append(line)
        prev = hashlib.sha256(line.encode()).hexdigest()
    open(p, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")
    chk = CI.AppendOnlyLog.verify_file(p)
    assert chk["ok"] and chk["format"] == "legacy-1" and chk["records"] == 3
    with pytest.raises(CI.ProvenanceError, match="read-only"):
        CI.AppendOnlyLog(p)


# ===================================================================== R2: separate process, bounded channel
def test_r2_worker_refuses_to_run_in_the_main_process():
    with pytest.raises(RuntimeError, match="separate process"):
        CP.worker_main(None, None, None, _snap(), "unused", None)


def test_r2_cab_runs_in_a_separate_process_and_accounts_everything(tmp_path):
    snap = _snap()
    before = canon.sha(snap)
    ch = CP.ProcessChannel(64)
    w = CP.CABWorker(ch, snap, str(tmp_path / "proc.jsonl")).start()
    for i in range(40):                                                   # 40 < capacity: no drop possible
        assert ch.offer(_obs(i, coh=25.0 + 10 * (i % 4 == 3)))
    res = w.stop_and_join()
    st = ch.stats()
    assert res["separate_process"] and res["exitcode"] == 0 and res["seq_in_order"]
    assert res["evaluated"] == st["sent"] == 40 and st["dropped"] == 0 and st["conservation_ok"]
    chk = CI.AppendOnlyLog.verify_file(str(tmp_path / "proc.jsonl"))
    assert chk["ok"] and chk["records"] == 40
    states = [r["state"] for r in CI.AppendOnlyLog(str(tmp_path / "proc.jsonl")).read()]
    assert states.count("EXCEEDS_PROVISIONAL_LIMIT") == 10
    assert canon.sha(snap) == before                                      # the pinned BES was not modified


def test_r2_overflow_drops_are_accounted_and_offer_never_blocks(tmp_path):
    ch = CP.ProcessChannel(4)
    w = CP.CABWorker(ch, _snap(), str(tmp_path / "slow.jsonl"), test_delay_s=0.05).start()
    t0 = time.perf_counter()
    sent = [ch.offer(_obs(i)) for i in range(200)]
    elapsed = time.perf_counter() - t0
    res = w.stop_and_join()
    st = ch.stats()
    assert st["dropped"] > 0 and st["full_events"] == st["dropped"] and st["conservation_ok"]
    assert st["offered"] == 200 == st["sent"] + st["dropped"] and sum(sent) == st["sent"]
    assert res["evaluated"] == st["sent"]                                 # end to end: offered = evaluated + dropped
    assert len(st["drop_log"]) == st["dropped"] and st["dropped_samples"] == st["dropped"] * 1024_000
    assert elapsed < 5.0 and st["offer_ns_max"] < 0.5e9                   # 200 offers against a stalled consumer
    assert CI.AppendOnlyLog.verify_file(str(tmp_path / "slow.jsonl"))["records"] == st["sent"]


def test_r2_radar_and_receiver_code_never_imports_the_cab():
    import ast
    pkg = os.path.join(ROOT, "src", "deltabox")
    for d, _, files in os.walk(pkg):
        rel = os.path.relpath(d, pkg)
        if rel.split(os.sep)[0] in ("cab", "bes"):
            continue
        for fn in files:
            if fn.endswith(".py"):
                with warnings.catch_warnings():                 # some docstrings hold backslashes
                    warnings.simplefilter("ignore")
                    tree = ast.parse(open(os.path.join(d, fn), encoding="utf-8").read())
                mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
                       {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
                assert not any("cab" in m.split(".") for m in mods), os.path.join(rel, fn)
    src = open(CP.__file__, encoding="utf-8").read()
    assert "import threading" not in src and "Thread(" not in src          # no in-process worker exists


# ===================================================================== preserved scientific gates
def test_frozen_code_and_registered_gates_are_untouched():
    from deltabox.research import xdop_v02_protocol as P, xdop_v02_analysis as A
    assert P.verify_frozen() == []
    assert P.verify_protocol()[0]
    assert A.lockdown() == []


# --------------------------------------------------------------------- helpers
def _snap(bes_id="BES1_sim"):
    return {"bes_id": bes_id, "baseline": {"fingerprint": "f", "metrics": {
        "coherence_db": {"median": 25.0, "mad": 1.0}, "background_far_db": {"median": -80.0, "mad": 0.5}}}}


def _obs(seq, coh=25.0, bes_id="BES1_sim", n=1024_000):
    return CI.Observation(seq=seq, source="replay", run_id="sim", sample_range=(seq * n, (seq + 1) * n),
                          block_range=(seq * 40, seq * 40 + 39), stream_time_s=(seq * 2.0, seq * 2.0 + 2.0),
                          sync={"valid_fraction": 1.0}, metrics={"coherence_db": coh, "background_far_db": -80.0},
                          quality={"assessable": True, "reasons": []}, bes_id=bes_id, baseline_version="bes-fixed")


env = T.env
