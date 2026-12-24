"""MOCK receivers only: scheduling logic of the sweep engine (no hardware claims)."""
import threading
import time

import pytest

from deltabox.sweep.engine import ReceiverWorker, build_schedule, run_engine
from deltabox.sweep.plan import SweepPlan, flatten, verify_pass


class FakeLib:
    def __init__(self, api_s):
        self.api_s, self.freq = api_s, {}

    def rtlsdr_set_center_freq(self, h, f):
        time.sleep(self.api_s)
        self.freq[h] = f
        return 0

    def rtlsdr_get_center_freq(self, h):
        return self.freq.get(h, 0)


class FakeDev:
    def __init__(self, lib, h):
        self.lib, self.h = lib, h


class NoLog:
    def drain(self):
        return []


def make_workers(n, api_s, margin_s):
    lib = FakeLib(api_s)
    lock = threading.Lock()
    ws = [ReceiverWorker(f"M{i}", FakeDev(lib, i), NoLog(), lock, margin_s) for i in range(n)]
    for w in ws:
        w.start()
    return ws


def stop(ws):
    for w in ws:
        w.q.put(None)


def run(arch, api_s, margin_s, dwell, policy="record", plan=None, rate=1_024_000):
    plan = plan or SweepPlan(88_000_000, 90_000_000, 100_000, "bounce")
    passes = plan.passes(2)
    seq = flatten(passes)
    freqs = [s[3] for s in seq]
    wins, nrx = build_schedule(freqs, rate, 2, arch, 100_000, 0.8, 0 if arch == "hybrid" else 150_000)
    ws = make_workers(nrx, api_s, margin_s)
    try:
        res = run_engine(ws, wins, dwell, policy, pass_info=[(s[1], s[2]) for s in seq], start_delay_s=0.05)
    finally:
        stop(ws)
    return res, plan, freqs, wins


@pytest.mark.parametrize("arch", ["hybrid", "alternate"])
def test_every_position_once_per_pass_in_order(arch):
    res, plan, freqs, wins = run(arch, api_s=0.005, margin_s=0.002, dwell=0.02)
    slots = res["slots"]
    assert [s["freq_hz"] for s in slots] == freqs
    assert [s["seq"] for s in slots] == list(range(len(freqs)))
    for p in (0, 1):
        assert verify_pass(plan, [s["freq_hz"] for s in slots if s["pass"] == p]) == []
    assert not any(s["deadline_missed"] for s in slots)
    # receiver alternates exactly at window boundaries
    for a, b in zip(slots, slots[1:]):
        assert (a["rx"] != b["rx"]) == (a["window"] != b["window"])
    # slots are contiguous in time
    for a, b in zip(slots, slots[1:]):
        assert b["t_start"] == pytest.approx(a["t_end"], abs=1e-9)


def test_alternate_misses_deadlines_when_api_exceeds_one_dwell_and_record_policy_keeps_schedule():
    # API 40 ms, dwell 20 ms: each receiver gets 1 dwell (20 ms) to prepare -> must miss
    res, plan, freqs, _ = run("alternate", api_s=0.040, margin_s=0.0, dwell=0.02, policy="record")
    slots = res["slots"]
    assert [s["freq_hz"] for s in slots] == freqs            # nothing skipped
    assert sum(s["deadline_missed"] for s in slots) > len(slots) // 2
    assert res["slip_total_ms"] == 0.0


def test_hold_policy_slips_but_never_skips():
    res, plan, freqs, _ = run("alternate", api_s=0.040, margin_s=0.0, dwell=0.02, policy="hold")
    slots = res["slots"]
    assert [s["freq_hz"] for s in slots] == freqs
    assert res["slip_total_ms"] > 0
    assert any(s.get("extended_ms", 0) > 0 for s in slots)
    for a, b in zip(slots, slots[1:]):
        assert b["t_start"] >= a["t_start"]
        assert b["t_start"] == pytest.approx(a["t_end"], abs=1e-9)


def test_single_receiver_every_boundary_is_a_miss_under_record():
    res, plan, freqs, wins = run("single", api_s=0.010, margin_s=0.0, dwell=0.02)
    firsts = [s for s in res["slots"] if s["window_first"]][1:]
    assert all(s["deadline_missed"] for s in firsts)
    assert len({s["rx"] for s in res["slots"]}) == 1
