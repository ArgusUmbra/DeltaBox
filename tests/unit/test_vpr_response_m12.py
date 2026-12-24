"""011A-M1.2: adjacent_channel_test/2.1 (fragment-specific best-of-offsets null excluding slots near in tuned frequency,
leakage source requirement, detection power from injected leakage).  Synthetic sessions from the M1 test builder; nothing touches recorded evidence."""
import os
import sys

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(__file__))
from vpr_response import adjacent, evidence, similarity  # noqa: E402

import test_vpr_response as T  # noqa: E402
from test_vpr_response_m11 import GEOM  # noqa: E402


def _session(tmp, geom, leak=frozenset({8})):
    saved = {k: getattr(T, k) for k in geom}
    try:
        for k, v in geom.items():
            setattr(T, k, v)
        return evidence.Session(T.build_session(str(tmp), leak=set(leak)))
    finally:
        for k, v in saved.items():
            setattr(T, k, v)


@pytest.fixture(scope="module")
def offgrid(tmp_path_factory):
    s = _session(tmp_path_factory.mktemp("a2") / "s", GEOM)
    return s, adjacent.run_v2(s, list(range(GEOM["IQ_SLOTS"])) + [23])


def test_fast_statistic_equals_the_similarity_score():
    rng = np.random.default_rng(3)
    fs, w = 32_000, int(adjacent.SEARCH_MS * 32_000 / 1000)
    for n_a, n_b in ((3800, 3800), (3700, 3900), (3900, 3650)):
        a = rng.standard_normal(n_a); b = np.roll(a[:n_b] if n_b <= n_a else np.r_[a, a][:n_b], 17) + rng.standard_normal(n_b)
        A, B = similarity.band(a, fs), similarity.band(b, fs)
        got = adjacent._best((A, float(np.linalg.norm(A))), [(B, float(np.linalg.norm(B)))], w)
        assert got == pytest.approx(similarity.score(a, b, fs, 0, search_ms=adjacent.SEARCH_MS)[0], abs=1e-12)


def test_v2_detects_real_leakage_and_reports_no_source_for_isolated_channels(offgrid):
    s, a = offgrid
    assert a["fragments"][8]["status"] == "SUPPORTED"                       # the off-grid carrier's audio reaches the centre
    others = [k for k in range(GEOM["IQ_SLOTS"]) if k != 8]
    assert all(a["fragments"][k]["status"] != "SUPPORTED" for k in others)  # no false positive on any other slot
    for k in others:                                                        # nothing nearby to leak: a physical negative
        for r in ("RX-A", "RX-B"):
            x = a["roles"][r]["slots"][k]
            assert x["sources_hz"] == [] and x["status"] == "NOT SUPPORTED" and "no leakage source" in x["reason"]
    assert a["fragments"][23]["status"] == "INSUFFICIENT DATA"


def test_v2_null_matches_the_statistic_and_excludes_neighbouring_slots(offgrid):
    s, a = offgrid
    x = a["roles"]["RX-A"]["slots"][8]
    n_others = len([k for k in range(GEOM["IQ_SLOTS"]) if abs(k - 8) > 2])
    assert x["null"]["n"] == n_others and x["n_comparisons_per_value"] == 4 * (2 * int(adjacent.SEARCH_MS * 32) + 1)


def test_v2_negative_requires_power_and_own_detection(tmp_path, monkeypatch):
    """on-grid neighbour 200 kHz away (in the filter stop band): a source exists, the centre does not carry its audio.
    NOT SUPPORTED is allowed only with population power >= 0.8 and detection of this fragment's own injection;
    with the power requirement unreachable the same data must give UNKNOWN"""
    s = _session(tmp_path / "s", dict(GEOM, LEAK_HZ=200_000))
    slots = list(range(GEOM["IQ_SLOTS"]))
    a = adjacent.run_v2(s, slots)
    for r in ("RX-A", "RX-B"):
        x = a["roles"][r]["slots"][8]
        assert x["sources_hz"] and x["status"] != "SUPPORTED"
        if x["status"] == "NOT SUPPORTED":
            assert x["power_at_required_level"] >= adjacent.MIN_POWER and x["own_injection_detected"][str(adjacent.REQUIRED_LEVEL_DB)]
    monkeypatch.setattr(adjacent, "MIN_POWER", 1.01)
    b = adjacent.run_v2(s, slots)
    assert all(b["roles"][r]["slots"][8]["status"] == "UNKNOWN" for r in ("RX-A", "RX-B"))
    assert all(b["roles"][r]["slots"][k]["status"] == "NOT SUPPORTED" for r in ("RX-A", "RX-B") for k in slots if k != 8)   # no source


def test_null_excludes_by_tuned_frequency_including_the_window_wrap():
    """amendment 1: the VPR window (slots 50..149, slot s tuned to 88.1 + 0.2 (s mod 100) MHz) is discontinuous in
    frequency twice: slot 149 (97.9 MHz) is a neighbour of slot 50 (98.1 MHz) although 99 slot numbers apart, and
    slots 99 (107.9 MHz) and 100 (88.1 MHz) are 19.8 MHz apart although adjacent in number"""
    slots = list(range(50, 150))
    hz = {s: 88_100_000 + 200_000 * (s % 100) for s in slots}
    near = lambda s: sorted(set(slots) - set(adjacent._null_slots(s, slots, hz)) - {s})
    assert near(50) == [51, 52, 148, 149] and near(149) == [50, 51, 147, 148]
    assert near(99) == [97, 98] and near(100) == [101, 102] and near(98) == [96, 97, 99]
    for s in list(range(52, 98)) + list(range(102, 148)):     # elsewhere: identical to the declared slot-distance rule
        assert near(s) == [t for t in slots if 0 < abs(t - s) <= 2]
    assert adjacent._null_slots(60, slots, {**hz, 60: None}) == []          # unknown frequency: no null
    assert 120 not in adjacent._null_slots(60, slots, {**hz, 120: None})     # unknown null slot: excluded


def test_v2_null_uses_the_timeline_frequency(offgrid, monkeypatch):
    s, _ = offgrid
    orig = s.timeline

    def wrapped(role):                                        # slot 18 re-tuned onto slot 8's frequency
        tl = {k: dict(v) for k, v in orig(role).items()}
        tl[18]["requested_hz"] = tl[8]["requested_hz"]
        return tl
    monkeypatch.setattr(s, "timeline", wrapped)
    a = adjacent.run_v2(s, list(range(GEOM["IQ_SLOTS"])))
    n_linear = len([k for k in range(GEOM["IQ_SLOTS"]) if abs(k - 8) > 2])
    assert a["version"] == "adjacent_channel_test/2.1" and len(a["amendments"]) == 2
    assert a["roles"]["RX-A"]["slots"][8]["null"]["n"] == n_linear - 1


# ---------------------------------------------------------------------------------------- detection power curve
def _curve_problems(pc, n_null):
    """Acceptance of a power curve {level_db: {"n", "power"}} for a population whose every slot has a source.
    Expected values (synthetic, not recorded data):
      - chance level: a slot's null p99 over n_null values sits at about the null maximum, so an undetectable injection
        still 'detects' at about p0 = 1 / (n_null + 1) (0.056 for 17).  The weakest level must stay at or below the
        99.9 % binomial upper bound of Bin(n, p0);
      - strong leakage (the highest level, stronger than the centre content) must be detected with at least the power
        the rule itself requires for a negative (MIN_POWER), otherwise no NOT SUPPORTED could ever be issued;
      - rise: power may fall between consecutive levels by at most 2 binomial standard deviations (2 sqrt(0.25 / n)),
        and must rise from the weakest to the strongest level by at least 0.5.
    A flat curve (broken or constant detector), a zero curve or a falling curve fails."""
    from scipy.stats import binom
    lv = sorted(pc, key=float)
    n = pc[lv[0]]["n"]
    pw = [pc[k]["power"] for k in lv]
    bad = []
    if any(pc[k]["n"] != n for k in lv) or n < 15 or any(v is None for v in pw):
        return ["population"]
    p0 = 1.0 / (n_null + 1)
    if pw[0] * n > binom.ppf(0.999, n, p0):
        bad.append("weak level above chance")
    if pw[-1] < adjacent.MIN_POWER:
        bad.append("strong leakage not detected")
    if pw[-1] - pw[0] < 0.5:
        bad.append("no rise")
    tol = 2 * (0.25 / n) ** 0.5
    if any(b < a - tol for a, b in zip(pw, pw[1:])):
        bad.append("falls")
    return bad


@pytest.fixture(scope="module")
def all_sources(tmp_path_factory):
    """every slot's capture holds a modulated neighbour at +200 kHz (filter stop band) over an empty centre"""
    s = _session(tmp_path_factory.mktemp("a2p") / "s", dict(GEOM, LEAK_HZ=200_000), leak=set(range(GEOM["IQ_SLOTS"])))
    return s, adjacent.run_v2(s, list(range(GEOM["IQ_SLOTS"])))


def test_v2_power_curve_meets_the_expected_shape(all_sources):
    s, a = all_sources
    for r in ("RX-A", "RX-B"):
        pc, n_null = a["roles"][r]["power_curve"], a["roles"][r]["slots"][8]["null"]["n"]
        assert pc[str(adjacent.REQUIRED_LEVEL_DB)]["n"] == GEOM["IQ_SLOTS"]
        assert _curve_problems(pc, n_null) == [], (r, pc)


def test_curve_check_rejects_broken_detectors(all_sources, monkeypatch):
    s, _ = all_sources
    n, lv = GEOM["IQ_SLOTS"], [str(x) for x in sorted(adjacent.LEVELS_DB)]
    curve = lambda vals: {k: {"n": n, "power": v} for k, v in zip(lv, vals)}
    assert _curve_problems(curve([0.0] * 6), 17) == ["strong leakage not detected", "no rise"]
    assert "no rise" in _curve_problems(curve([1.0] * 6), 17)
    assert "falls" in _curve_problems(curve([0.0, 0.05, 0.9, 0.4, 0.95, 1.0]), 17)
    assert "weak level above chance" in _curve_problems(curve([0.5, 0.6, 0.7, 0.8, 0.9, 1.0]), 17)
    monkeypatch.setattr(adjacent, "_inject", lambda z, rate, off, level_db, half=90_000: z)   # injection does nothing
    b = adjacent.run_v2(s, list(range(n)))
    for r in ("RX-A", "RX-B"):
        assert _curve_problems(b["roles"][r]["power_curve"], b["roles"][r]["slots"][8]["null"]["n"]) != []
