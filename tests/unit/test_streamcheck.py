"""SIMULATED data only: Task 6C streaming checks and gain-selection rule."""
import numpy as np

from deltabox.benchmarks import streamcheck as S
from deltabox.benchmarks import trigger as T
from deltabox.cli_ext import gain_point_stats

RATE = 2_048_000


def counter(start, n):
    return ((np.arange(n) + start) & 0xFF).astype(np.uint8)


def test_counter_continuous_has_no_breaks_across_buffers():
    b1, b2 = counter(0, 16384), counter(16384, 16384)
    bad1, nxt = S.counter_breaks(b1.tobytes(), None)
    bad2, _ = S.counter_breaks(b2.tobytes(), nxt)
    assert len(bad1) == 0 and len(bad2) == 0


def test_counter_gap_inside_packet_and_on_boundary_are_located():
    a = counter(0, 4096)
    a[1000:] = counter(1000 + 37, 4096 - 1000)          # 37 bytes lost inside a 512-byte packet
    b = counter(0, 4096)
    b[1024:] = counter(1024 + 512, 4096 - 1024)          # whole packet lost (multiple of 256: counter-blind)
    c = counter(0, 4096)
    c[1024:] = counter(1024 + 100, 4096 - 1024)          # 100 bytes lost exactly at a packet boundary
    bad_a, _ = S.counter_breaks(a.tobytes(), None)
    bad_b, _ = S.counter_breaks(b.tobytes(), None)
    bad_c, _ = S.counter_breaks(c.tobytes(), None)
    assert list(bad_a) == [1000] and 1000 % S.USB_PACKET != 0
    assert list(bad_b) == []                              # documented limitation -> throughput check covers it
    assert list(bad_c) == [1024] and 1024 % S.USB_PACKET == 0


def test_buffer_stats_carrier_and_floor():
    rng = np.random.default_rng(0)
    n = 8192
    z = 30 * np.exp(2j * np.pi * 200_000 * np.arange(n) / RATE) + 2 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    a = np.empty(2 * n); a[0::2], a[1::2] = z.real, z.imag
    raw = np.clip(np.round(a + 127.4), 0, 255).astype(np.uint8)
    st = S.buffer_stats(raw.tobytes(), 200_000, RATE, want_carrier=True)
    assert st["carrier_db"] > 30 and st["clip_frac"] == 0 and st["mid_pct"] < 20
    floor = np.where(rng.random(2 * n) < 0.74, 127, 128).astype(np.uint8)
    st2 = S.buffer_stats(floor.tobytes(), 200_000, RATE, want_carrier=False)
    assert st2["rms"] < 0.75 and st2["mid_pct"] == 100.0


def test_gain_point_stats_cfr_rises_with_carrier():
    rng = np.random.default_rng(1)
    n = 16384
    def mk(amp):
        z = amp * np.exp(2j * np.pi * 100_000 * np.arange(n) / RATE) + 3 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        a = np.empty(2 * n); a[0::2], a[1::2] = z.real, z.imag
        return np.clip(np.round(a + 127.4), 0, 255).astype(np.uint8)
    lo, hi = gain_point_stats(mk(5), RATE, 100_000, T), gain_point_stats(mk(50), RATE, 100_000, T)
    assert hi["cfr_db"] > lo["cfr_db"] + 15
    assert not hi["pinned"] and hi["clip_frac"] == 0


def test_pick_gain_rule():
    rows = [{"gain_tenth_db": 77, "clip_max": 0.0, "pinned": False, "cfr_min": 30.0},
            {"gain_tenth_db": 125, "clip_max": 0.0, "pinned": False, "cfr_min": 38.0},
            {"gain_tenth_db": 166, "clip_max": 0.0, "pinned": False, "cfr_min": 38.6},
            {"gain_tenth_db": 207, "clip_max": 0.02, "pinned": False, "cfr_min": 40.0},   # clips -> excluded
            {"gain_tenth_db": 254, "clip_max": 0.0, "pinned": True, "cfr_min": 41.0}]     # pinned -> excluded
    g, why = S.pick_gain(rows)
    assert g == 125                                   # within 1 dB of the best eligible (166) -> lower gain
    assert S.pick_gain([dict(r, clip_max=1.0) for r in rows])[0] is None
