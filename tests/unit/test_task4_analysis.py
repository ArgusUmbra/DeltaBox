"""SIMULATED event dicts only: Task 4 sweep-classification rules (scripts/phase2_task4_sweep.py)."""
import importlib.util
import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
spec = importlib.util.spec_from_file_location("t4", os.path.join(ROOT, "scripts", "phase2_task4_sweep.py"))
t4 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t4)


def ev(f, rms, sweep=0, peak=20.0, uniq=60, mid=2.0):
    return {"to_hz": f, "rms": rms, "sweep": sweep, "station_excess_db": peak, "unique_values": uniq,
            "pct_iq_both_127_128": mid}


FREQS = list(range(80_000_000, 81_000_001, 100_000))


def build(level_fn, overrides=None):
    evs = [ev(f, level_fn(f), s) for s in range(3) for f in FREQS]
    for (s, f), e in (overrides or {}).items():
        idx = next(i for i, x in enumerate(evs) if x["sweep"] == s and x["to_hz"] == f)
        evs[idx] = dict(evs[idx], **e)
    return evs


def classes(evs):
    lv = t4.sweep_levels(evs)
    return {(e["sweep"], e["to_hz"]): t4.classify_pos(e, lv[e["to_hz"]]) for e in evs}


def test_empty_quiet_region_is_not_a_failure():
    # 3 rms everywhere (quiet, nothing broadcast) in every sweep: all HEALTHY
    c = classes(build(lambda f: 3.0))
    assert set(c.values()) == {"HEALTHY"}


def test_isolated_drop_among_normal_neighbours_is_low():
    c = classes(build(lambda f: 40.0, {(1, 80_500_000): {"rms": 3.0, "station_excess_db": 4.0}}))
    assert c[(1, 80_500_000)] == "LOW_NO_RF"
    assert c[(0, 80_500_000)] == "HEALTHY" and c[(2, 80_500_000)] == "HEALTHY"


def test_attenuated_with_station_visible():
    c = classes(build(lambda f: 40.0, {(2, 80_300_000): {"rms": 3.0, "station_excess_db": 25.0}}))
    assert c[(2, 80_300_000)] == "LOW_ATTENUATED"


def test_pinned_is_adc_floor_even_in_quiet_region():
    c = classes(build(lambda f: 2.0, {(0, 80_200_000): {"rms": 0.45, "unique_values": 2, "pct_iq_both_127_128": 100.0}}))
    assert c[(0, 80_200_000)] == "ADC_FLOOR"


def test_gradual_level_change_across_band_is_not_flagged():
    # level ramps 5 -> 50 across the span (a station entering the window): neighbours keep it HEALTHY
    c = classes(build(lambda f: 5.0 + 45.0 * (f - FREQS[0]) / (FREQS[-1] - FREQS[0])))
    assert list(c.values()).count("HEALTHY") == len(c)
