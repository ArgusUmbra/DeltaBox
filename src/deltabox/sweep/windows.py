"""Window planning for channelized / hybrid sweeps.

A *window* is one hardware tuning (centre frequency) of one receiver.  Every
sweep position is assigned to exactly one window, windows are consecutive runs
of the ordered sweep, and each position is extracted digitally inside it.

Constraints for a position p in a window centred at c (all integer Hz):
  |p - c| + channel_half_hz <= usable_half_hz   (stay inside the flat passband)
  |p - c| >= dc_guard_hz                         (keep the DC artefact out of the channel centre)

usable_half_hz is a property of the RTL2832U decimation filter at the chosen
sample rate and must be confirmed experimentally (see reports); the default
fraction is a starting assumption, not a measurement.
"""
from dataclasses import dataclass, field


@dataclass
class Window:
    index: int
    center_hz: int
    positions: list = field(default_factory=list)   # in sweep order

    @property
    def offsets(self):
        return [p - self.center_hz for p in self.positions]


def _feasible_center(run, reach, guard):
    """Integer centre c with every |p-c| <= reach and >= guard, closest to run midpoint; None if impossible."""
    lo_p, hi_p = min(run), max(run)
    lo_c, hi_c = hi_p - reach, lo_p + reach
    if lo_c > hi_c:
        return None
    mid = (lo_p + hi_p) // 2
    srt = sorted(run)
    cands = {lo_c, hi_c, min(max(mid, lo_c), hi_c)}
    cands.update((a + b) // 2 for a, b in zip(srt, srt[1:]))
    cands.update(p + s * guard for p in srt for s in (-1, 1))
    best = None
    for c in cands:
        if lo_c <= c <= hi_c and all(abs(p - c) >= guard for p in run):
            if best is None or abs(c - mid) < abs(best - mid):
                best = c
    return best


def plan_windows(sequence, sample_rate, channel_half_hz=100_000, usable_fraction=0.8, dc_guard_hz=0,
                 max_positions=None):
    """Greedy partition of an ordered frequency sequence into windows."""
    usable_half = int(sample_rate * usable_fraction / 2)
    reach = usable_half - channel_half_hz
    if reach < 0 or reach < dc_guard_hz:
        raise ValueError("channel does not fit in usable bandwidth at this sample rate")
    windows, run, center = [], [], None
    for f in sequence:
        trial = run + [f]
        c = _feasible_center(trial, reach, dc_guard_hz)
        if c is not None and (max_positions is None or len(trial) <= max_positions):
            run, center = trial, c
            continue
        if not run:
            raise ValueError(f"position {f} cannot be placed in any window")
        windows.append(Window(len(windows), center, run))
        run, center = [f], _feasible_center([f], reach, dc_guard_hz)
        if center is None:
            raise ValueError(f"position {f} cannot be placed with dc_guard {dc_guard_hz}")
    if run:
        windows.append(Window(len(windows), center, run))
    return windows


def lead_times(windows, dwell_s, receivers=2):
    """Time each window's receiver has to retune and become valid before its first position.

    With R receivers in rotation, the receiver for window k last served
    window k-R, so its preparation time is the play time of windows k-R+1..k-1.
    With one receiver there is no preparation time: every boundary is a gap.
    """
    out = []
    for k, w in enumerate(windows):
        if receivers <= 1 or k == 0:
            out.append(None if k == 0 else 0.0)
            continue
        prev = windows[max(0, k - receivers + 1):k]
        out.append(sum(len(p.positions) for p in prev) * dwell_s)
    return out


def check_coverage(sequence, windows):
    """Every position appears exactly once, in order.  Returns problems list."""
    flat = [p for w in windows for p in w.positions]
    problems = []
    if flat != list(sequence):
        problems.append("window assignment does not reproduce the sweep order exactly")
    return problems
