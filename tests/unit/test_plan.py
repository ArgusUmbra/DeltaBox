import pytest

from deltabox.sweep.plan import SweepPlan, flatten, mhz_to_hz, verify_pass, SUPPORTED_STEPS_HZ
from deltabox.sweep.windows import plan_windows, check_coverage, lead_times

FM_LO, FM_HI = 88_000_000, 108_000_000


@pytest.mark.parametrize("step,count", [(100_000, 201), (50_000, 401), (20_000, 1001), (10_000, 2001)])
def test_full_fm_counts_inclusive(step, count):
    p = SweepPlan(FM_LO, FM_HI, step)
    pos = p.positions()
    assert len(pos) == count
    assert pos[0] == FM_LO and pos[-1] == FM_HI
    assert len(set(pos)) == count
    assert all(b - a == step for a, b in zip(pos, pos[1:]))
    assert all(isinstance(f, int) for f in pos)
    assert verify_pass(p, pos) == []


@pytest.mark.parametrize("step", SUPPORTED_STEPS_HZ)
def test_descending_is_exact_reverse(step):
    up = SweepPlan(FM_LO, FM_HI, step, "ascending").positions()
    down = SweepPlan(FM_LO, FM_HI, step, "descending").positions()
    assert down == up[::-1]
    assert verify_pass(SweepPlan(FM_LO, FM_HI, step, "descending"), down) == []


def test_no_float_drift_against_independent_formula():
    pos = SweepPlan(FM_LO, FM_HI, 10_000).positions()
    for k, f in enumerate(pos):
        assert f == int(round((88.0 + k * 0.01) * 1e6))   # float only used here as an oracle


def test_mhz_parsing_exact():
    assert mhz_to_hz("88.1") == 88_100_000
    assert mhz_to_hz(107.9) == 107_900_000
    assert mhz_to_hz("99.12345") == 99_123_450
    with pytest.raises(ValueError):
        mhz_to_hz("99.0000001")
    with pytest.raises(ValueError):
        mhz_to_hz("abc")
    assert SweepPlan.from_mhz("88.0", "108.0", 100).count == 201
    assert SweepPlan.from_mhz("88.0", "108.0", "12.5").count == 1601


@pytest.mark.parametrize("args,exc", [
    ((FM_LO, FM_HI, 0), ValueError),
    ((FM_LO, FM_HI, -100_000), ValueError),
    ((FM_HI, FM_LO, 100_000), ValueError),          # reversed endpoints: use direction instead
    ((FM_LO, FM_LO, 100_000), ValueError),
    ((FM_LO, FM_HI, 30_000), ValueError),           # 20 MHz not a multiple of 30 kHz -> endpoint missed
    ((88.0e6, FM_HI, 100_000), TypeError),          # float Hz rejected
    ((FM_LO, FM_HI, 100_000, "sideways"), ValueError),
    ((10_000_000, FM_HI, 100_000), ValueError),     # below tuner range
])
def test_malformed_configs_rejected(args, exc):
    with pytest.raises(exc):
        SweepPlan(*args)


def test_bounce_every_pass_complete_and_reversed():
    p = SweepPlan(FM_LO, FM_HI, 100_000, "bounce")
    passes = p.passes(4)
    for i, ps in enumerate(passes):
        assert verify_pass(p, ps) == []
        assert ps[0] == (FM_LO if i % 2 == 0 else FM_HI)
    seq = flatten(passes)
    assert len(seq) == 4 * 201
    assert [s[0] for s in seq] == list(range(len(seq)))     # sequence numbers dense
    # collapsed turnaround: endpoint played once at each reversal
    col = flatten(passes, collapse_turnaround=True)
    assert len(col) == 4 * 201 - 3
    freqs = [s[3] for s in col]
    assert all(a != b for a, b in zip(freqs, freqs[1:]))


def test_verify_pass_detects_skip_duplicate_and_foreign():
    p = SweepPlan(FM_LO, FM_HI, 100_000)
    good = p.positions()
    skipped = good[:50] + good[51:]
    assert any("missing" in m for m in verify_pass(p, skipped))
    dup = good[:51] + good[50:]
    assert any("duplicate" in m for m in verify_pass(p, dup))
    foreign = good[:-1] + [108_050_000]
    probs = verify_pass(p, foreign)
    assert any("unexpected" in m for m in probs) and any("missing" in m for m in probs)
    swapped = list(good); swapped[10], swapped[11] = swapped[11], swapped[10]
    assert any("monotonic" in m for m in verify_pass(p, swapped))


@pytest.mark.parametrize("step", SUPPORTED_STEPS_HZ)
@pytest.mark.parametrize("rate", [1_024_000, 2_048_000, 2_400_000])
@pytest.mark.parametrize("direction", ["ascending", "descending"])
@pytest.mark.parametrize("guard", [0, 30_000])
def test_windows_cover_every_position_in_order(step, rate, direction, guard):
    seq = SweepPlan(FM_LO, FM_HI, step, direction).positions()
    wins = plan_windows(seq, rate, channel_half_hz=100_000, usable_fraction=0.8, dc_guard_hz=guard)
    assert check_coverage(seq, wins) == []
    reach = int(rate * 0.8 / 2) - 100_000
    for w in wins:
        for off in w.offsets:
            assert abs(off) <= reach and abs(off) >= guard
    # windows alternate between receivers: transitions are exactly the window boundaries
    owners = [w.index % 2 for w in wins for _ in w.positions]
    boundaries = sum(1 for a, b in zip(owners, owners[1:]) if a != b)
    assert boundaries == len(wins) - 1


def test_window_sizes_and_lead_time_example():
    seq = SweepPlan(FM_LO, FM_HI, 100_000).positions()
    wins = plan_windows(seq, 1_024_000, dc_guard_hz=0)
    # reach = 409600-100000 = 309600 Hz -> span 619.2 kHz -> 7 positions at 100 kHz
    assert max(len(w.positions) for w in wins) == 7
    lt = lead_times(wins, 0.050, receivers=2)
    assert lt[0] is None and min(x for x in lt[1:]) >= 0.050
    assert lt[1] == pytest.approx(7 * 0.050)
    single = lead_times(wins, 0.050, receivers=1)
    assert all(x == 0.0 for x in single[1:])


def test_window_rejects_impossible_geometry():
    with pytest.raises(ValueError):
        plan_windows([FM_LO], 200_000, channel_half_hz=100_000, usable_fraction=0.8)
    with pytest.raises(ValueError):   # guard larger than reach
        plan_windows([FM_LO], 1_024_000, channel_half_hz=100_000, dc_guard_hz=400_000)
    # boundary: reach exactly 0 -> one position per window, centred on it
    wins = plan_windows([FM_LO, FM_LO + 100_000], 250_000, channel_half_hz=100_000, usable_fraction=0.8)
    assert [w.offsets for w in wins] == [[0], [0]]
