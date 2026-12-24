"""Phase 008J: hybrid sweep engine v2 - deterministic tests (SIMULATED receivers; no hardware claims) and
regression fixtures on the real 008H / 17 Oct recordings (read-only)."""
import hashlib
import json
import os
import time

import numpy as np
import pytest
from scipy.io import wavfile

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import engine_v2 as E2
from deltabox.sweep import hybrid_v2 as H
from deltabox.sweep import sim
from deltabox.sweep import tuning as TU

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
RAW = os.path.join(RAW_ROOT)
S1_RUN = "20261102_000001_hybrid_hybrid_50ms_100k_1024000"
S2_RUN = "20261102_000002_hybrid_hybrid_25ms_100k_1024000"
DEAF_RUN = "20261017_000006_hybrid_hybrid_25ms_100k_1024000"
RATE = 1_024_000


# ======================================================================== driver layer and retry rule (pure)
def test_driver_outcomes_never_treat_the_call_alone_as_rf_proof():
    assert TU.driver_outcome(0, 100, 100, []) == "OK"
    assert TU.driver_outcome(-9, 100, 0, ["r82xx_set_freq: failed=-9"]) == "RC_ERROR"
    assert TU.driver_outcome(0, 100, 0, []) == "READBACK_MISMATCH"
    assert TU.driver_outcome(0, 100, 200, []) == "READBACK_MISMATCH"
    # messages from the shared librtlsdr log cannot be attributed to this call: driver OK with a warning
    assert TU.driver_outcome(0, 100, 100, ["[R82XX] PLL not locked!"]) == "OK_WARN"
    assert TU.driver_outcome(0, 100, 100, ["rtlsdr_demod_write_reg failed with -9"]) == "OK_WARN"
    assert "OK_WARN" in TU.DRIVER_OK and "RC_ERROR" not in TU.DRIVER_OK


def test_retry_only_when_a_full_retune_and_settling_fit_before_the_deadline():
    now = 100.0
    assert TU.attempt_allowed(now, now + 0.001, 0)                      # first attempt always made (late is logged)
    assert not TU.attempt_allowed(now, now + 0.025, 1)                  # one 25 ms slot: no blind retry
    assert not TU.attempt_allowed(now, now + TU.API_BUDGET_S + TU.SETTLE_S - 1e-6, 1)
    assert TU.attempt_allowed(now, now + TU.API_BUDGET_S + TU.SETTLE_S, 1)
    assert not TU.attempt_allowed(now, now + 10.0, TU.MAX_ATTEMPTS)     # hard attempt limit
    assert TU.MAX_ATTEMPTS == 2


def test_window_state_precedence():
    assert TU.window_state(False, True, "RF_CONFIRMED") == "RETUNE_FAILED"   # RF can never rescue a failed retune
    assert TU.window_state(True, False, "RF_CONFIRMED") == "DATA_UNAVAILABLE"
    assert TU.window_state(True, True, "RF_CONFIRMED") == "CONFIRMED"
    assert TU.window_state(True, True, "RF_CONTRADICTED") == "CONTRADICTED"
    assert TU.window_state(True, True, "RF_UNCONFIRMED") == "UNCONFIRMED"
    assert set(TU.AUDIO_STATES) == {"CONFIRMED", "UNCONFIRMED"}


# ======================================================================== RF layer (synthetic spectra)
def _band(rng):
    f = np.arange(87_000_000, 93_000_000, 1000)
    p = rng.standard_normal(len(f)) * 0.5
    for c in rng.choice(f[100:-100], 25, replace=False):
        p += 20 * np.exp(-0.5 * ((f - c) / 40_000) ** 2)
    return {int(k / 1000): float(v) for k, v in zip(f, p)}


def _view(band, center, rng=None):
    f = np.arange(-409_000, 410_000, 1000).astype(float)
    p = np.array([band[int((center + x) / 1000)] for x in f])
    if rng is not None:
        p = p + rng.standard_normal(len(p)) * 0.5
    return f, p - np.median(p)


def test_rf_confirms_a_window_that_moved_to_the_request():
    rng = np.random.default_rng(4)
    band = _band(rng)
    f, p = _view(band, 90_000_000, rng)
    ev = TU.rf_evidence(f, p, band, 90_000_000, previous_hz=88_600_000)
    assert ev["rf_status"] == "RF_CONFIRMED" and ev["c_nom"] > 0.9


def test_rf_contradicts_a_window_still_on_the_previous_tuning():
    rng = np.random.default_rng(5)
    band = _band(rng)
    f, p = _view(band, 88_600_000, rng)                        # tuner stayed at the previous centre
    ev = TU.rf_evidence(f, p, band, 90_000_000, previous_hz=88_600_000)
    assert ev["rf_status"] == "RF_CONTRADICTED" and ev["inferred_center_hz"] == 88_600_000


def test_rf_is_conservative_for_quiet_unknown_or_unmapped_spectra():
    rng = np.random.default_rng(6)
    band = _band(rng)
    flat_f = np.arange(-409_000, 410_000, 1000).astype(float)
    flat = rng.standard_normal(len(flat_f)) * 0.5                # quiet channel / ADC floor: featureless
    assert TU.rf_evidence(flat_f, flat, band, 90_000_000, 88_600_000)["rf_status"] == "RF_UNCONFIRMED"
    f, p = _view(band, 90_000_000, rng)
    assert TU.rf_evidence(f, p, {}, 90_000_000, 88_600_000)["rf_status"] == "RF_UNCONFIRMED"     # no map
    assert TU.rf_evidence(f, p, band, 90_000_000, None)["rf_status"] == "RF_UNCONFIRMED"         # no previous
    other_f, other_p = _view(band, 91_500_000, rng)              # matches only a coarse-search centre
    ev = TU.rf_evidence(other_f, other_p, band, 90_000_000, previous_hz=88_600_000)
    assert ev["rf_status"] != "RF_CONTRADICTED"                  # the search alone never proves a wrong frequency


# ======================================================================== engine v2 with simulated receivers
class _Dev:
    def __init__(self, lib, h):
        self.lib, self.h = lib, h


def _engine(faults=None, dwell=0.025, start="88.0", stop="90.6", max_attempts=TU.MAX_ATTEMPTS, slow_s=0.25, **abort):
    plan, seq, wins = H.plan_sweep(start, stop, "100", "bounce", 2)
    lib = sim.SimLib(faults=faults or {}, slow_s=slow_s)
    lock = __import__("threading").Lock()
    ws = [E2.TunerWorkerV2(f"S{i}", _Dev(lib, i), sim.SimLog(lib), lock, max_attempts=max_attempts) for i in range(2)]
    for w in ws:
        w.start()
    try:
        res = E2.run_engine_v2(ws, wins, dwell, pass_info=[(s[1], s[2]) for s in seq], start_delay_s=0.05, **abort)
    finally:
        for w in ws:
            w.q.put(None)
    return res, ws, wins, seq


def test_success_alternates_and_prepares_the_idle_receiver_in_advance():
    res, ws, wins, seq = _engine()
    slots = res["slots"]
    assert [s["freq_hz"] for s in slots] == [s[3] for s in seq] and res["aborted"] is None
    assert all(s["driver_ready"] for s in slots)
    for a, b in zip(slots, slots[1:]):
        assert (a["rx"] != b["rx"]) == (a["window"] != b["window"])
    hist = {h["window"]: h for w in ws for h in w.history}
    first = {}
    for s in slots:
        first.setdefault(s["window"], s)
    for k in range(2, len(wins)):                   # window k is commanded while window k-1 plays
        assert first[k - 1]["t_start"] - 0.005 <= hist[k]["t_start"] < first[k]["t_start"]
    assert all(h["outcome"] == "OK" and h["requested_hz"] == h["readback_hz"] for w in ws for h in w.history)


def test_rc_failure_is_retried_within_budget_and_recorded():
    res, ws, _, _ = _engine(faults={(0, 1): "rc_fail"})
    h0 = [h for h in ws[0].history if h["window"] == 2]
    assert [h["outcome"] for h in h0] == ["RC_ERROR", "OK"] and ws[0].result[2]["attempts"] == 2
    assert all(s["driver_ready"] for s in res["slots"] if s["window"] == 2)


def test_rc_failure_without_retry_marks_the_window_and_recovers_at_the_next_window():
    res, ws, _, _ = _engine(faults={(0, 1): "rc_fail"}, max_attempts=1)
    assert ws[0].result[2]["status"] == "FAILED" and "recovery_action" in ws[0].result[2]
    assert not any(s["driver_ready"] for s in res["slots"] if s["window"] == 2)
    assert ws[0].result[4]["status"] == "OK" and ws[0].result[4]["recovered_after_failure"]
    assert res["aborted"] is None


def test_deadline_exhaustion_slow_retune_is_late_and_never_retried():
    res, ws, _, _ = _engine(faults={(1, 1): "slow"}, slow_s=0.40)
    w3 = [h for h in ws[1].history if h["window"] == 3]
    assert len(w3) == 1 and w3[0]["late"]                       # succeeded, but after its deadline
    s3 = [s for s in res["slots"] if s["window"] == 3]
    assert not s3[0]["driver_ready"] and s3[0]["deadline_missed"]
    assert any(not s["driver_ready"] for s in s3)


def test_repeated_failures_abort_at_the_predefined_limit():
    faults = {(0, n): "rc_fail" for n in range(1, 40)}
    res, ws, wins, _ = _engine(faults=faults, max_attempts=1)
    assert res["aborted"] is not None and "failed windows" in res["aborted"]["reason"]
    assert len(res["slots"]) < res["planned_slots"]


def test_both_receivers_unavailable_aborts_before_any_slot():
    faults = {(h, n): "rc_fail" for h in (0, 1) for n in range(40)}
    res, _, _, _ = _engine(faults=faults)
    assert res["aborted"] is not None and res["slots"] == []


# ======================================================================== end to end: engine + IQ + attribution
def _sha_dir(d):
    return {f: hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest() for f in sorted(os.listdir(d))}


def _e2e(tmp_path, faults=None, dwell=0.025, start="88.0", stop="90.6", max_attempts=TU.MAX_ATTEMPTS,
         drop=None, max_seconds=30.0, settle_late_s=0.06, ref_post=None):
    plan, seq, wins = H.plan_sweep(start, stop, "100", "bounce", 2)
    lib = sim.SimLib(faults=faults or {}, settle_late_s=settle_late_s)
    devs = [sim.SimDev(lib, 0), sim.SimDev(lib, 1)]
    sts = [sim.SimStream(d, seed=i, drop=(drop or {}).get(i), max_seconds=max_seconds) for i, d in enumerate(devs)]
    for s in sts:
        s.start()
    art = H.run_core(lib, devs, sts, ["S0", "S1"], wins, seq, dwell, sim.SimLog(lib), max_attempts=max_attempts,
                     start_delay_s=0.3)
    run = str(tmp_path / "run")
    H.write_run(run, art, RATE, dwell, ["S0", "S1"], {"S0": 0, "S1": 0})
    before = _sha_dir(run)
    res = AV.analyse(run, str(tmp_path / "attr"), {"reference_post": ref_post} if ref_post else None)
    assert _sha_dir(run) == before                                # recorded evidence is never modified
    return res, art, str(tmp_path / "attr")


def _wav(path):
    r, a = wavfile.read(path)
    return r, a.astype(float)


def test_e2e_clean_run_is_valid_aligned_and_has_no_quarantine(tmp_path):
    res, art, out = _e2e(tmp_path)
    s = res["summary"]
    assert s["attribution_integrity"]["valid_slots_in_non_audio_states"] == []
    assert set(s["window_states"]) <= {"CONFIRMED", "UNCONFIRMED"} and s["window_states"].get("CONFIRMED", 0) >= 3
    assert s["availability"]["valid_audio_slots"] == s["executed_slots"] == s["planned_slots"]
    assert s["audio"]["wav_matches_log"] and s["audio"]["log_contiguous"]
    rate, a = _wav(os.path.join(out, "sweep_v2_listening.wav"))
    assert rate == 48000 and len(a) == s["audio"]["listening_frames"]
    assert res["quarantine"] == []


def test_e2e_008h_pattern_rc_failure_is_silenced_never_attributed_and_quarantined(tmp_path):
    res, art, out = _e2e(tmp_path, faults={(0, 1): "rc_fail"}, max_attempts=1)
    w2 = res["windows"][2]
    assert w2["state"] == "RETUNE_FAILED" and w2["inferred_center_hz"] == res["windows"][0]["center_hz"]
    ev2 = [e for e in res["events"] if e["window"] == 2]
    assert ev2 and not any(e["audio_valid"] for e in ev2)
    assert all(e["attributed_hz"] != e["requested_hz"] for e in ev2)       # never labelled as the request
    _, a = _wav(os.path.join(out, "sweep_v2_listening.wav"))
    for e in ev2:
        assert np.all(a[e["listen_start_sample"]:e["listen_end_sample"]] == 0)   # explicit silence, no repeat
    q = [x for x in res["quarantine"] if x["seq"] in {e["seq"] for e in ev2}]
    assert len(q) == len(ev2) and all("inferred" in x["attribution_basis"] for x in q)
    _, qa = _wav(os.path.join(out, "sweep_v2_quarantine.wav"))
    assert len(qa) == q[-1]["end_sample"] and np.abs(qa).max() > 0
    assert res["summary"]["attribution_integrity"]["valid_slots_in_non_audio_states"] == []
    # recovery: the same receiver's next window is retuned normally and is usable again
    assert res["windows"][4]["state"] in TU.AUDIO_STATES
    assert all(e["audio_valid"] for e in res["events"] if e["window"] == 4)
    assert any(h["window"] == 4 and h["outcome"] == "OK" for h in art["history"]["S0"])


def test_e2e_silent_stale_tuning_is_contradicted_by_rf(tmp_path):
    res, _, _ = _e2e(tmp_path, faults={(0, 1): "stale_silent"})
    w2 = res["windows"][2]
    assert w2["driver_ok"] and w2["state"] == "CONTRADICTED" and w2["inferred_center_hz"] == res["windows"][0]["center_hz"]
    assert not any(e["audio_valid"] for e in res["events"] if e["window"] == 2)


def test_e2e_readback_mismatch_is_a_failed_retune(tmp_path):
    res, _, _ = _e2e(tmp_path, faults={(1, 1): "readback_wrong"}, max_attempts=1)
    assert res["windows"][3]["state"] == "RETUNE_FAILED"
    assert res["windows"][3]["attempts"][0]["outcome"] == "READBACK_MISMATCH"


@pytest.mark.parametrize("late_s", [0.22, 0.25, 0.30])
def test_e2e_delayed_settlement_invalidates_every_slot_not_wholly_after_the_rf_switch(tmp_path, late_s):
    # the RF of window 2 switches late_s after the driver returned: inside the window, long after the ready margin
    # and beyond the frozen settle search; slots before or straddling the switch must never be valid audio
    res, art, _ = _e2e(tmp_path, faults={(0, 1): "settle_late"}, settle_late_s=late_s)
    ok = [h for h in art["history"]["S0"] if h["window"] == 2 and h["outcome"] == "OK"][-1]
    t_switch = ok["t_end"] + late_s
    ev2 = [e for e in res["events"] if e["window"] == 2]
    straddle = [e for e in ev2 if e["t_start"] < t_switch]
    assert straddle and not any(e["audio_valid"] for e in straddle)
    assert all(e["frequency_state"] == "CONTRADICTED" for e in straddle)
    assert res["summary"]["attribution_integrity"]["valid_slots_in_non_audio_states"] == []


def test_e2e_receiver_at_adc_floor_is_never_valid_audio(tmp_path):
    res, _, _ = _e2e(tmp_path, faults={(0, 1): "deaf"}, ref_post={"S0": {"healthy": False}, "S1": {"healthy": True}})
    for k in (2, 4, 6):
        w = res["windows"][k]
        assert w["health"] == "DEAD_CONFIRMED" and w["state"] != "CONFIRMED"
    assert not any(e["audio_valid"] for e in res["events"] if e["window"] in (2, 4, 6))
    assert any(e["audio_valid"] for e in res["events"] if e["rx"] == "S1")


def test_e2e_silent_but_valid_channel_is_not_invalidated(tmp_path):
    res, _, _ = _e2e(tmp_path, start="91.2", stop="93.8")        # no simulated stations above 90.9 MHz
    s = res["summary"]
    assert set(s["receiver_health"]) == {"LIVE_QUIET"}
    assert "CONTRADICTED" not in s["window_states"] and "RETUNE_FAILED" not in s["window_states"]
    assert s["availability"]["valid_audio_slots"] == s["executed_slots"]          # quiet RF is a correct slot


def test_e2e_missing_samples_are_localised_and_flagged(tmp_path):
    res, art, _ = _e2e(tmp_path, drop={0: [(1.2, 3000)]})       # 2.9 ms lost upstream on S0 at 1.2 s
    flagged = [e for e in res["events"] if e["discontinuity"]]
    assert 1 <= len(flagged) <= 3 and all(e["rx"] == "S0" and not e["audio_valid"] for e in flagged)
    d = res["summary"]["discontinuities"]["S0"]
    assert len(d) == 1 and 2.0 < d[0]["ms"] < 3.8


def test_e2e_capture_ending_early_gives_data_unavailable(tmp_path):
    res, _, _ = _e2e(tmp_path, max_seconds=1.2)
    states = res["summary"]["window_states"]
    assert states.get("DATA_UNAVAILABLE", 0) >= 1
    assert not any(e["audio_valid"] for e in res["events"] if e["frequency_state"] == "DATA_UNAVAILABLE")


# ======================================================================== 008H / 17 Oct regression fixtures (read-only)
needs = lambda r: pytest.mark.skipif(not os.path.isdir(os.path.join(RAW, r)), reason="historical RAW not present")


@needs(S2_RUN)
def test_008h_s2_failed_retunes_are_detected_and_attributed_to_the_previous_tuning(tmp_path):
    man = os.path.join(RAW, S2_RUN, "manifest.json")
    h0 = hashlib.sha256(open(man, "rb").read()).hexdigest()
    res = AV.analyse(os.path.join(RAW, S2_RUN), str(tmp_path / "a"))
    W = res["windows"]
    bad = sorted(k for k, w in W.items() if w["state"] not in TU.AUDIO_STATES)
    assert bad == [4, 41]
    assert W[4]["state"] == W[41]["state"] == "RETUNE_FAILED"
    assert W[4]["inferred_center_hz"] == 89_700_000 and W[41]["inferred_center_hz"] == 100_000_000
    assert not any(e["audio_valid"] for e in res["events"] if e["window"] in (4, 41))
    assert res["summary"]["attribution_integrity"]["valid_slots_in_non_audio_states"] == []
    # the RF layer alone (driver evidence ignored, as for a silent failure) contradicts both windows
    diag = AV.analyse(os.path.join(RAW, S2_RUN), str(tmp_path / "b"), render=False, assume_driver_ok=True)
    assert diag["windows"][4]["state"] == diag["windows"][41]["state"] == "CONTRADICTED"
    assert hashlib.sha256(open(man, "rb").read()).hexdigest() == h0


@needs(S1_RUN)
def test_008h_s1_has_no_false_failure_or_contradiction(tmp_path):
    res = AV.analyse(os.path.join(RAW, S1_RUN), str(tmp_path / "a"), render=False)
    assert set(res["summary"]["window_states"]) <= {"CONFIRMED", "UNCONFIRMED"}
    assert res["summary"]["window_states"]["CONFIRMED"] >= 40


@needs(DEAF_RUN)
def test_17oct_deaf_receiver_windows_are_never_confirmed_or_valid(tmp_path):
    res = AV.analyse(os.path.join(RAW, DEAF_RUN), str(tmp_path / "a"), render=False)
    b = [w for w in res["windows"].values() if w["rx"] == "RX-B"]
    assert all(w["state"] != "CONFIRMED" and w["health"] in ("DEAD_CONFIRMED", "FLOOR_UNCONFIRMED") for w in b)
    assert not any(e["audio_valid"] for e in res["events"] if e["rx"] == "RX-B")


def test_frozen_files_and_legacy_engine_are_untouched():
    from deltabox.research import xdop_v02_protocol as P
    assert P.verify_frozen() == []
    eng = os.path.join(ROOT, "src", "deltabox", "sweep", "engine.py")
    assert hashlib.sha256(open(eng, "rb").read()).hexdigest().startswith("f9495be2")
    import deltabox.cli_hybrid as CH
    import deltabox.sweep.engine as E1
    assert CH.cmd_hybrid.__module__ == "deltabox.cli_hybrid" and E1.ReceiverWorker.__module__ == "deltabox.sweep.engine"
