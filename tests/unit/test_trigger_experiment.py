"""SIMULATED receiver only: Task-2 trigger-experiment logic (no hardware claims)."""
import numpy as np
import pytest

from deltabox.benchmarks import trigger as T

RATE = 2_048_000
REF, REF_OFF = 99_800_000, 200_000


# ---- frequency plan from driver source -------------------------------------------------------------
def test_if_matches_hand_derivation_from_source():
    assert T.r82xx_if_hz(1_024_000) == 1_700_000      # LPF 1.2 MHz, no HP shifts: 2.3 - 0.6
    assert T.r82xx_if_hz(2_048_000) == 1_625_000      # HP1 on, LPF 1.7 MHz: 2.65 - 1.025
    assert T.r82xx_if_hz(2_400_000) == 1_815_000      # HP1+HP2 on, LPF 1.7 MHz: 3.03 - 1.215
    assert T.r82xx_if_hz(6_500_000) == 4_570_000
    assert T.r82xx_if_hz(3_000_000) == 3_570_000


@pytest.mark.parametrize("rate", [1_024_000, 2_048_000, 2_400_000])
def test_no_divider_boundary_inside_fm_band(rate):
    if_hz = T.r82xx_if_hz(rate)
    assert T.divider_boundary_rf_hz(if_hz) > 108_000_000
    divs = {T.mix_div(f, if_hz) for f in range(88_000_000, 108_000_001, 100_000)}
    assert divs == {32}


def test_divider_flips_at_computed_boundary():
    if_hz = T.r82xx_if_hz(2_048_000)
    b = T.divider_boundary_rf_hz(if_hz)
    assert b == 109_000_000
    assert T.mix_div(b - 1_000, if_hz) == 32 and T.mix_div(b + 1_000, if_hz) == 16


def test_mux_ranges_and_transition_meta():
    if_hz = T.r82xx_if_hz(2_048_000)
    m = T.transition_meta(88_000_000, 98_000_000, if_hz)       # LO 89.6 -> 99.6
    assert (m["mux_from_mhz"], m["mux_to_mhz"], m["crosses_mux_range"]) == (80, 90, True)
    m = T.transition_meta(107_000_000, 108_000_000, if_hz)     # LO 108.6 -> 109.6 : same 100 MHz range
    assert not m["crosses_mux_range"] and not m["crosses_divider"] and m["dest_upper_band"]
    assert T.transition_meta(98_000_000, 89_000_000, if_hz)["direction"] == "down"


# ---- simulated receiver ----------------------------------------------------------------------------
class SimRx:
    """Live: gaussian noise (+ carrier at REF offset when on REF). Deaf: mid-scale 127/128 codes."""

    def __init__(self, triggers=(), recover_by="ref", seed=0):
        self.rng = np.random.default_rng(seed)
        self.triggers, self.recover_by = set(triggers), recover_by
        self.f, self.deaf, self.reopens = None, False, 0

    def tune(self, f):
        if (self.f, f) in self.triggers:
            self.deaf = True
        elif self.deaf and self.recover_by == "ref" and f == REF:
            self.deaf = False
        elif self.deaf and self.recover_by == "down" and self.f is not None and self.f - f >= 10_000_000:
            self.deaf = False
        self.f = f
        return {"rc": 0, "api_ms": 55.0, "driver_msgs": [], "pll_not_locked": False, "readback_hz": f}

    def snapshot(self, n=40960):
        if self.deaf:
            return np.where(self.rng.random(2 * n) < 0.74, 127, 128).astype(np.uint8)
        z = 8 * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))
        if self.f == REF:
            z += 40 * np.exp(2j * np.pi * REF_OFF * np.arange(n) / RATE)
        if self.f == 90_000_000:                      # second known station (90.1 MHz at +100 kHz)
            z += 40 * np.exp(2j * np.pi * 100_000 * np.arange(n) / RATE)
        a = np.empty(2 * n); a[0::2], a[1::2] = z.real, z.imag
        return np.clip(np.round(a + 127.4), 0, 255).astype(np.uint8)

    def reopen(self):
        self.reopens += 1
        if self.recover_by != "never":
            self.deaf = False
        self.f = None


TESTS = {"A": (88_000_000, 98_000_000), "B": (88_000_000, 108_000_000), "C": (107_000_000, 108_000_000),
         "D": (108_000_000, 88_000_000), "E": (98_000_000, 89_000_000)}
FREQS = sorted({f for p in TESTS.values() for f in p})


def run(sim, repeats=6):
    ex = T.Experiment(sim, RATE, T.r82xx_if_hz(RATE), REF, REF_OFF)
    assert ex.calibrate(FREQS, reps=2)
    return ex, ex.run_trials(TESTS, repeats, seed=1)


def test_healthy_receiver_all_trials_healthy():
    ex, res = run(SimRx())
    assert all(r["status"] == "done" and r["dest_label"] == "HEALTHY" for r in res)
    assert len(res) == 5 * 6 and all(r["recovery"].startswith("immediate") for r in res)


def test_specific_trigger_is_isolated_and_recovery_recorded():
    ex, res = run(SimRx(triggers={(88_000_000, 108_000_000)}, recover_by="down"))
    b = [r for r in res if r["test"] == "B"]
    others = [r for r in res if r["test"] != "B"]
    assert all(r["dest_label"] == "ADC_FLOOR" for r in b)
    assert all(r["recovery"] == "down_jump_then_ref" for r in b)
    assert all(r["dest_label"] == "HEALTHY" for r in others)


def test_unhealthy_start_is_excluded_not_counted_as_test_failure():
    # approaching start 108 from the reference (99.8 -> 108) deafens: test D never has a healthy start
    ex, res = run(SimRx(triggers={(REF, 108_000_000)}, recover_by="ref"))
    d = [r for r in res if r["test"] == "D"]
    assert d and all(r["status"] == "no_healthy_start" and "dest_label" not in r for r in d)
    assert all(r["approach_failure"] == "ADC_FLOOR" for r in d)


def test_condition_stops_after_repeated_reopen_recoveries():
    ex, res = run(SimRx(triggers={(88_000_000, 108_000_000)}, recover_by="reopen_only"), repeats=8)
    b = [r for r in res if r["test"] == "B"]
    assert sum(r.get("recovery") == "reopen" for r in b) == 3
    assert any(r["status"] == "condition_stopped" for r in b)


def test_unrecoverable_receiver_aborts():
    ex, res = run(SimRx(triggers={(88_000_000, 98_000_000)}, recover_by="never"), repeats=4)
    assert ex.aborted and res[-1]["status"] == "aborted"


def test_abnormal_low_subtype_requires_verified_same_frequency_baseline():
    base_station = {"rms": 50.0, "station_excess_db": 20.0, "n": 3}
    base_overloaded = {"rms": 50.0, "station_excess_db": 6.0, "n": 3}   # overload hides the peak; level still known
    base_empty = {"rms": 5.0, "station_excess_db": 3.0, "n": 3}       # genuinely quiet destination
    low = {"rms": 4.0, "pct_iq_both_127_128": 4.0, "unique_values": 50, "station_excess_db": 4.0}
    assert T.subtype(low, "AMBIGUOUS", base_station) == "abnormal_low_no_rf"
    assert T.subtype(low, "AMBIGUOUS", base_overloaded) == "abnormal_low_no_rf"
    assert T.subtype(low, "AMBIGUOUS", base_empty) is None            # empty channel: never called abnormal
    assert T.subtype(low, "AMBIGUOUS", dict(base_station, n=1)) is None
    assert T.subtype(low, "AMBIGUOUS", None) is None
    assert T.subtype(dict(low, station_excess_db=18.0), "AMBIGUOUS", base_station) is None
    assert T.subtype(low, "ADC_FLOOR", base_station) is None


def test_low_noise_without_rf_is_ambiguous_not_floor_not_healthy():
    st = {"rms": 4.0, "rms_i": 4.0, "rms_q": 4.0, "pct_iq_both_127_128": 4.0, "unique_values": 50,
          "station_excess_db": 4.0}
    label, _ = T.health(st, {"rms": 50.0, "station_excess_db": 20.0}, quiet_rms=30.0)
    assert label == "AMBIGUOUS"


def test_reference_check_tolerates_compressed_carrier_only_at_normal_level():
    assert T.ref_healthy(22.0, 50.0, None)
    assert not T.ref_healthy(19.0, 50.0, None)              # no verified level yet: strict only
    assert T.ref_healthy(19.0, 55.0, 56.0)                  # compressed carrier, normal level
    assert not T.ref_healthy(19.0, 6.0, 56.0)               # compressed carrier AND 19 dB low
    assert not T.ref_healthy(5.0, 56.0, 56.0)               # normal level but carrier missing


def test_task3_starts_straddle_tracking_filter_boundary():
    from deltabox.cli_ext import TASK3_TESTS
    if_hz = T.r82xx_if_hz(2_048_000)
    below = [k for k, (f0, f1) in TASK3_TESTS.items() if f1 == 98_000_000 and T.mux_range(f0, if_hz) == 80]
    above = [k for k, (f0, f1) in TASK3_TESTS.items() if f1 == 98_000_000 and T.mux_range(f0, if_hz) == 90]
    assert below == ["S88.0", "S88.1", "S88.2", "S88.3"]
    assert above == ["S88.4", "S88.5", "S89.0", "S90.0"]
    assert all(T.mix_div(f, if_hz) == 32 for p in TASK3_TESTS.values() for f in p)   # no divider change anywhere


def test_task3_contrast_preset_is_subset():
    from deltabox.cli_ext import TASK3_TESTS, TASK3_CONTRAST
    assert set(TASK3_CONTRAST) == {"S88.0", "S88.3", "S88.4"}
    assert all(TASK3_CONTRAST[k] == TASK3_TESTS[k] for k in TASK3_CONTRAST)


# ---- Task 4 extensions ------------------------------------------------------------------------------
SWEEP = list(range(87_000_000, 89_000_001, 100_000))
CHECKS = [(90_000_000, 100_000)]


def make_ex(sim):
    ex = T.Experiment(sim, RATE, T.r82xx_if_hz(RATE), REF, REF_OFF)
    return ex


def test_chain_path_classifies_every_step_and_continues():
    sim = SimRx(triggers={(88_000_000, 88_100_000)}, recover_by="down")
    ex = make_ex(sim)
    chain = (87_800_000, 88_000_000, 88_100_000, 88_200_000)
    assert ex.calibrate(sorted(set(chain)), reps=2)
    res = ex.run_trials({"chain": chain}, 3, seed=2)
    for r in res:
        assert [s["to_hz"] for s in r["steps"]] == list(chain[1:])
        labs = [s["label"] for s in r["steps"]]
        assert labs[0] == "HEALTHY" and labs[1] == "ADC_FLOOR" and labs[2] == "ADC_FLOOR"   # stays deaf, chain continues
        assert r["dest_event"] == r["steps"][-1]["event"]


def test_physical_sweep_visits_every_position_in_order_with_timing():
    ex = make_ex(SimRx())
    out = ex.physical_sweep(SWEEP, 0, CHECKS)
    assert out["status"] == "complete" and out["pre_health"]["reference"] and all(out["pre_health"]["stations"])
    sw = [ex.events[i] for i in out["events"] if ex.events[i].get("role") == "sweep"]
    assert [e["to_hz"] for e in sw] == SWEEP
    assert all(e["fresh"] and e["cycle_ms"] >= e["snapshot_ms"] for e in sw)


def test_physical_sweep_stops_on_persistent_floor_and_reports_last_good():
    sim = SimRx(triggers={(88_000_000, 88_100_000)}, recover_by="reopen_only")
    ex = make_ex(sim)
    out = ex.physical_sweep(SWEEP, 0, CHECKS)
    assert out["status"] == "stopped_persistent_floor"
    assert out["last_unpinned_hz"] == 88_000_000
    assert out["stopped_at_hz"] == 88_500_000          # 88.1 .. 88.5 pinned = 5 consecutive
    assert out.get("post_recovery") == "reopen" and sim.reopens == 1


def test_task4b_preset_shapes():
    from deltabox.cli_ext import TASK4B_TESTS
    assert TASK4B_TESTS["B1"] == (87_800_000, 88_000_000, 88_100_000, 88_200_000)
    assert {k: v[-1] for k, v in TASK4B_TESTS.items() if k != "B1"} == {"B2": 98_000_000, "B3": 98_000_000, "B4": 98_000_000}


def test_per_test_repeat_counts():
    ex = T.Experiment(SimRx(), RATE, T.r82xx_if_hz(RATE), REF, REF_OFF)
    tests = {"A": (88_000_000, 98_000_000), "C": (89_000_000, 98_000_000)}
    assert ex.calibrate(sorted({f for p in tests.values() for f in p}), reps=2)
    res = ex.run_trials(tests, {"A": 4, "C": 2}, seed=3)
    assert [r["test"] for r in res].count("A") == 4 and [r["test"] for r in res].count("C") == 2


def test_task5_preset_counts():
    from deltabox.cli_ext import TASK5_TESTS, PRESET_REPEATS
    assert TASK5_TESTS == {"T88-98": (88_000_000, 98_000_000), "T88-88.1": (88_000_000, 88_100_000),
                           "C89-98": (89_000_000, 98_000_000)}
    assert PRESET_REPEATS["task5"] == {"T88-98": 30, "T88-88.1": 15, "C89-98": 15}


def test_task6b_block_preset_and_settle_patterns():
    from deltabox.cli_ext import TRIGGER_PRESETS, PRESET_REPEATS, TASK5_TESTS, settle_targets
    assert TRIGGER_PRESETS["task6b-block"] == TASK5_TESTS
    assert PRESET_REPEATS["task6b-block"] == {"T88-98": 15, "T88-88.1": 8, "C89-98": 8}
    seq = settle_targets(["t88_98", "t88_881", "c89_98"], 3)
    pairs = [(a[1], b[1]) for a, b in zip(seq, seq[1:]) if a[0] == b[0]]
    assert pairs.count((88_000_000, 98_000_000)) == 3 and pairs.count((88_000_000, 88_100_000)) == 3
    assert pairs.count((89_000_000, 98_000_000)) == 3
