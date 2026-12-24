"""Phase 010W: the read-only receiver-health report (DH-1 transient deaf dwells, DH-2 persistent collapse).
Synthetic sessions exercise each rule and its exclusions; the historical sessions (when present locally) must give
exactly the four Phase 010W events.  Dataset-specific checks, not a proven detection rate."""
import hashlib
import importlib.util
import json
import os

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
spec = importlib.util.spec_from_file_location("rh", os.path.join(ROOT, "scripts", "verify_android_receiver_health.py"))
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)

BLK = 20480
SLOT_BLOCKS = 20          # 200 ms dwell of 10 ms blocks
STEP = 200_000


def write_session(d, levels, flat=None, hz0=88_100_000, n_hz=None, ack_shift=3, valid_shift=8):
    """levels[rx][slot] = block power dBFS; flat[rx][slot] = peak_over_floor dB (default 25).  Plan ascending in 200 kHz
    steps, wrapping after n_hz channels.  Block powers carry a deterministic +-0.05 dB ripple."""
    os.makedirs(d, exist_ok=True)
    n = len(levels["A"])
    n_hz = n_hz or n
    for rx in "AB":
        tl, bl = [], []
        for s in range(n):
            req = s * SLOT_BLOCKS * BLK
            tl.append({"slot": s, "planned_hz": hz0 + (s % n_hz) * STEP, "status": "INITIAL" if s == 0 else "OK",
                       "accepted_at_request": req, "accepted_at_ack": req + ack_shift * BLK,
                       "valid_from_accepted": req + valid_shift * BLK})
        for i in range(n * SLOT_BLOCKS):
            s = i // SLOT_BLOCKS
            pof = (flat or {}).get(rx, {}).get(s, 25.0)
            bl.append({"index": i, "from_accepted": i * BLK, "to_accepted": (i + 1) * BLK, "complete": True,
                       "power_dbfs": levels[rx][s] + 0.05 * ((i * 7) % 3 - 1), "noise_floor_dbfs_per_bin": -74.0,
                       "peak_over_floor_db": pof})
        for name, rows in ((f"timeline_{rx}.jsonl", tl), (f"blocks_{rx}.jsonl", bl)):
            with open(os.path.join(d, name), "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
    return d


def band(n, base=-20.0):
    """a smooth band: neighbours within a few dB, like the recorded FM band at 1.024 MS/s"""
    return [base + 3.0 * ((s * 37) % 5 - 2) / 2 for s in range(n)]


def flags(res):
    return [(f["rx"], f["slot"], f["kind"]) for f in res["dh1_flags"]]


def test_normal_band_has_no_flags(tmp_path):
    lv = {"A": band(60), "B": [x + 3 for x in band(60)]}
    res = R.assess(write_session(str(tmp_path), lv))
    assert res["verdict"] == "NO_FLAGS" and not res["dh1_flags"] and not res["dh2_runs"]
    assert res["dh1_scored_receiver_dwells"] == 2 * 58


def test_quiet_flat_channel_at_normal_level_is_not_flagged(tmp_path):
    lv = {"A": band(30), "B": band(30)}
    res = R.assess(write_session(str(tmp_path), lv, flat={"B": {12: 4.0}, "A": {12: 4.0}}))
    assert not res["dh1_flags"]                      # flat but not a notch: a legitimately quiet channel


def test_natural_notch_on_both_receivers_is_not_flagged(tmp_path):
    lv = {"A": band(30), "B": band(30)}
    for rx in "AB":
        lv[rx][12] -= 20                             # the environment: both receivers see it
    res = R.assess(write_session(str(tmp_path), lv, flat={"A": {12: 4.0}, "B": {12: 4.0}}))
    assert not res["dh1_flags"]


def test_moderate_one_receiver_notch_is_not_flagged(tmp_path):
    lv = {"A": band(30), "B": band(30)}
    lv["B"][12] -= 10                                 # less than 15 dB
    res = R.assess(write_session(str(tmp_path), lv, flat={"B": {12: 4.0}}))
    assert not res["dh1_flags"]


def test_band_wide_attenuation_on_one_receiver_is_not_flagged(tmp_path):
    lv = {"A": band(60), "B": [x - 6 for x in band(60)]}          # e.g. antenna or environment, sustained -6 dB
    lv["B"][20:] = [x - 3 for x in lv["B"][20:]]
    res = R.assess(write_session(str(tmp_path), lv))
    assert res["verdict"] == "NO_FLAGS"


def test_deaf_dwell_is_flagged_with_edges(tmp_path):
    lv = {"A": band(40), "B": band(40)}
    lv["B"][12] = -44.4
    res = R.assess(write_session(str(tmp_path), lv, flat={"B": {12: 4.2}}))
    assert flags(res) == [("RX-B", 12, "DEAF_DWELL")]
    f = res["dh1_flags"][0]
    assert f["class"] == "TRANSIENT" and f["other_notch_db"] > -5
    assert f["onset_step_blocks_vs_ack"] is not None and f["recovery_step_blocks_vs_next_ack"] is not None
    assert res["verdict"] == "TRANSIENT_FAULTS"


def test_deaf_dwell_that_is_not_flat_is_not_flagged(tmp_path):
    lv = {"A": band(40), "B": band(40)}
    lv["B"][12] = -44.4
    res = R.assess(write_session(str(tmp_path), lv, flat={"B": {12: 15.0}}))
    assert not res["dh1_flags"]


def test_threshold_semantics_at_the_boundaries(tmp_path):
    base = band(40)
    lv = {"A": list(base), "B": list(base)}
    m = min(base[11], base[13])
    lv["B"][12] = m - 15.0                             # notch exactly -15 dB: included (<=)
    res = R.assess(write_session(str(tmp_path / "a"), lv, flat={"B": {12: 6.0}}))   # flatness exactly 6 dB: included
    assert ("RX-B", 12, "DEAF_DWELL") in flags(res)
    lv2 = {"A": list(base), "B": list(base)}
    lv2["B"][12] = m - 30
    mA = min(base[11], base[13])
    lv2["A"][12] = mA - 5.0                            # other receiver exactly -5 dB: excluded (needs > -5)
    res2 = R.assess(write_session(str(tmp_path / "b"), lv2, flat={"B": {12: 4.0}}))
    assert ("RX-B", 12, "DEAF_DWELL") not in flags(res2)


def test_plan_wrap_is_not_a_neighbour(tmp_path):
    lv = {"A": band(30), "B": band(30)}
    lv["B"][10] = -44.4                                 # slot 10 = first channel of the second cycle (n_hz = 10)
    res = R.assess(write_session(str(tmp_path), lv, flat={"B": {10: 4.0}}, n_hz=10))
    assert ("RX-B", 10, "DEAF_DWELL") not in flags(res)


def test_persistent_collapse_onset_and_dh2_with_baseline(tmp_path):
    n = 60
    lv = {"A": band(n), "B": band(n)}
    for s in range(30, n):
        lv["B"][s] = lv["B"][s] - 32
    d = write_session(str(tmp_path / "s"), lv, flat={"B": {30: 4.3}, **{"B2": {}}})
    bl = {"frequencies": [{"hz": 88_100_000 + s * STEP, "receivers": {"RX-A": {"power_dbfs": {"median": band(n)[s]}},
                                                                      "RX-B": {"power_dbfs": {"median": band(n)[s]}}}} for s in range(n)],
          "baseline_id": "SYNTH"}
    os.makedirs(tmp_path / "b")
    with open(tmp_path / "b" / "bes_baseline.json", "w") as f:
        json.dump(bl, f)
    res = R.assess(d, R.load_baseline(str(tmp_path / "b")))
    assert ("RX-B", 30, "DEAF_ONSET") in flags(res)
    assert res["dh2_runs"] == [{"rx": "RX-B", "first_slot": 30, "last_slot": n - 1, "slots": n - 30, "worst_asymmetry_db": res["dh2_runs"][0]["worst_asymmetry_db"]}]
    assert res["dh1_flags"][0]["class"] == "PERSISTENT_ONSET" and res["verdict"] == "PERSISTENT_FAULT"
    assert res["dh2_reference_warning"] is None


def test_dh2_needs_five_consecutive_slots(tmp_path):
    # 4 cycles of 10 channels, so the no-baseline reference (median over each channel's visits) is not the dwell itself
    cyc = band(10)
    lv = {"A": cyc * 4, "B": cyc * 4}
    lv["B"] = list(lv["B"])
    for s in range(21, 25):                              # 4 slots of -12 dB on one receiver: not a DH-2 run
        lv["B"][s] -= 12
    res = R.assess(write_session(str(tmp_path / "a"), lv, n_hz=10))
    assert not res["dh2_runs"]
    lv2 = {"A": cyc * 4, "B": list(cyc * 4)}
    for s in range(21, 27):                              # 6 slots: a run
        lv2["B"][s] -= 12
    res2 = R.assess(write_session(str(tmp_path / "b"), lv2, n_hz=10))
    assert [(r["rx"], r["first_slot"], r["slots"]) for r in res2["dh2_runs"]] == [("RX-B", 21, 6)]
    assert res2["dh2_reference_warning"]                  # no baseline: attribution caveat reported


def test_report_is_read_only_and_never_overwrites(tmp_path):
    lv = {"A": band(30), "B": band(30)}
    d = write_session(str(tmp_path / "s"), lv)

    def digest():
        return {n: hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest() for n in sorted(os.listdir(d))}
    before = digest()
    out = str(tmp_path / "report.json")
    assert R.main([d, "--out", out]) == 0
    assert digest() == before
    with pytest.raises(FileExistsError):
        R.main([d, "--out", out])


def test_tuner_state_decode_matches_librtlsdr_semantics():
    # status: R0 raw 0x69 (librtlsdr R82XX_CHECK_VAL), R2 raw 0x0f -> reversed 0xf0: lock 1, low6 48; R4 raw 0x04 ->
    # reversed 0x20: fine tune 2.  PLL write regs 0x10..0x16: div_num 4 (0x80), VCO current 0x80 (4), nint 51, sdm 0x1234
    ni, si = (51 - 13) // 4, (51 - 13) % 4
    d = R.decode_tuner_state({"schema": "deltabox.tuner_state/1", "status_read_raw": [0x69, 0, 0x0F, 0, 0x04],
                              "pll_write_raw": [0x80, 0, 0x80, 0, ni + (si << 6), 0x34, 0x12], "vco_current_retry_writes": 0})
    assert d["status"] == {"r0_is_check_value": True, "documented": {"lock": True, "vco_fine_tune": 2},
                           "hypothesis": {"r2_low6_vco_band": 48}}
    assert d["pll_write"]["documented"] == {"div_num": 4, "refdiv2": False, "vco_current": 4, "pw_sdm": False, "nint": 51, "sdm": 0x1234}


# ---- historical evidence (local only): exactly the four Phase 010W events
P = os.path.join(PROCESSED_ROOT)
HIST = {
    "20261109_000007_android_m3": "phase8_task010k_m3_first_hw/transfer",
    "20261110_000005_android_m4_bes": None, "20261110_000008_android_m4_bes": None, "20261111_000001_android_m4_inv": None,
    "20261111_000002_android_m4_bes": "phase8_task010u_vpr_calibration/hw_validation/transfer",
    "20261111_000003_android_m4_inv": "phase8_task010u_vpr_calibration/hw_validation/transfer",
    "20261111_000004_android_m3": "phase8_task010u_vpr_calibration/mode1_diagnostic/transfer",
    "20261111_000005_android_m3": "phase8_task010v_tuner_diagnostics/hw_sweep/transfer",
    "20261111_000006_android_m4_bes": "phase8_task010v_tuner_diagnostics/bes_vpr/transfer",
    "20261111_000007_android_m4_inv": "phase8_task010v_tuner_diagnostics/bes_vpr/transfer",
}
EXPECTED = {("20261109_000007_android_m3", "RX-B", 212, "DEAF_DWELL"), ("20261111_000002_android_m4_bes", "RX-B", 212, "DEAF_DWELL"),
            ("20261111_000003_android_m4_inv", "RX-B", 112, "DEAF_ONSET"), ("20261111_000006_android_m4_bes", "RX-B", 12, "DEAF_DWELL")}


def _find(run):
    import glob
    hits = glob.glob(os.path.join(P, "phase8_task010*", "**", run, "blocks_B.jsonl"), recursive=True)
    return os.path.dirname(sorted(hits)[0]) if hits else None


@pytest.mark.skipif(not os.path.isdir(P) or _find("20261111_000003_android_m4_inv") is None,
                    reason="Phase 010U/010V evidence not present locally")
def test_historical_sessions_give_exactly_the_four_010w_events():
    got, scored = set(), 0
    for run in HIST:
        d = _find(run)
        if d is None:
            pytest.skip(f"{run} not present")
        res = R.assess(d)
        scored += res["dh1_scored_receiver_dwells"]
        got |= {(run, f["rx"], f["slot"], f["kind"]) for f in res["dh1_flags"]}
        if run not in ("20261111_000003_android_m4_inv",):
            assert not res["dh2_runs"], run
    assert got == EXPECTED
    assert scored == 9408 + 588 + 588          # the 11 sessions minus 20261110_000003 (no attribution fields): 10 584
    base = R.load_baseline(_find("20261111_000002_android_m4_bes"))
    res = R.assess(_find("20261111_000003_android_m4_inv"), base)
    assert all(r["rx"] == "RX-B" for r in res["dh2_runs"]) and res["dh2_runs"][0]["first_slot"] == 112
    assert [f["class"] for f in res["dh1_flags"]] == ["PERSISTENT_ONSET"]
