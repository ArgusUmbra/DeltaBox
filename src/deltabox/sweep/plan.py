"""Exact sweep plans: every configured position, integer Hz, never content-filtered.

A plan is a pure function of (start, stop, step, direction).  Positions are
computed as start + k*step in integers, so there is no cumulative float error.
Nothing in this module looks at RF content; silent channels are never dropped.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

DIRECTIONS = ("ascending", "descending", "bounce")
SUPPORTED_STEPS_HZ = (100_000, 50_000, 20_000, 10_000)
# R820T/R820T2 practical tuning limits (librtlsdr r82xx PLL range); FM work stays well inside.
TUNER_MIN_HZ, TUNER_MAX_HZ = 24_000_000, 1_766_000_000


def mhz_to_hz(value):
    """'88.1' / 88.1 / Decimal -> 88100000 exactly; rejects sub-Hz precision."""
    try:
        d = Decimal(str(value)) * 1_000_000
    except InvalidOperation:
        raise ValueError(f"not a frequency: {value!r}")
    if d != d.to_integral_value():
        raise ValueError(f"{value} MHz is not a whole number of Hz")
    return int(d)


@dataclass(frozen=True)
class SweepPlan:
    start_hz: int
    stop_hz: int
    step_hz: int
    direction: str = "ascending"

    def __post_init__(self):
        for name in ("start_hz", "stop_hz", "step_hz"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool):
                raise TypeError(f"{name} must be int Hz, got {type(v).__name__}")
        if self.step_hz <= 0:
            raise ValueError("step must be positive (direction sets the order)")
        if self.start_hz >= self.stop_hz:
            raise ValueError("start must be below stop (inclusive endpoints, low..high)")
        if (self.stop_hz - self.start_hz) % self.step_hz:
            raise ValueError(f"span {self.stop_hz - self.start_hz} Hz is not a multiple of step {self.step_hz} Hz; "
                             "endpoints would not both be visited")
        if self.start_hz < TUNER_MIN_HZ or self.stop_hz > TUNER_MAX_HZ:
            raise ValueError("range outside R820T tuning limits")
        if self.direction not in DIRECTIONS:
            raise ValueError(f"direction must be one of {DIRECTIONS}")

    @classmethod
    def from_mhz(cls, start, stop, step_khz, direction="ascending"):
        return cls(mhz_to_hz(start), mhz_to_hz(stop), int(Decimal(str(step_khz)) * 1000), direction)

    @property
    def count(self):
        return (self.stop_hz - self.start_hz) // self.step_hz + 1

    def positions(self):
        """One pass.  'bounce' starts ascending; use passes() for its reversals."""
        up = [self.start_hz + k * self.step_hz for k in range(self.count)]
        return up[::-1] if self.direction == "descending" else up

    def passes(self, n_passes):
        """List of passes.  In bounce mode the direction alternates and every
        pass is complete (the turnaround endpoint belongs to both passes)."""
        out = []
        base = self.positions()
        for p in range(n_passes):
            if self.direction == "bounce" and p % 2:
                out.append(base[::-1])
            else:
                out.append(list(base))
        return out


def flatten(passes, collapse_turnaround=False):
    """Sequence of (seq, pass_index, position_index, freq_hz).

    collapse_turnaround=True plays a bounce turnaround endpoint once, counted
    as the last position of one pass and the first of the next."""
    seq, out = 0, []
    for p, pos in enumerate(passes):
        for k, f in enumerate(pos):
            if collapse_turnaround and k == 0 and out and out[-1][3] == f:
                continue
            out.append((seq, p, k, f))
            seq += 1
    return out


def verify_pass(plan, observed):
    """Check one observed pass against the plan.  Returns list of problems (empty = OK)."""
    expected = plan.positions()
    problems = []
    exp_set, seen = set(expected), {}
    for i, f in enumerate(observed):
        seen[f] = seen.get(f, 0) + 1
        if f not in exp_set:
            problems.append(f"unexpected frequency {f} at {i}")
    for f in expected:
        c = seen.get(f, 0)
        if c == 0:
            problems.append(f"missing {f}")
        elif c > 1:
            problems.append(f"duplicate {f} x{c}")
    if not problems:
        diffs = {b - a for a, b in zip(observed, observed[1:])}
        if len(diffs) != 1 or abs(next(iter(diffs))) != plan.step_hz:
            problems.append(f"not monotonic at step {plan.step_hz}: diffs {sorted(diffs)[:5]}")
    return problems
