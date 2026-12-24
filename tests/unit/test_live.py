"""SIMULATED data only: Phase 3 Tasks 002D/002E live synchronisation monitor (in-process and spawned-process).

002E additions: bit-exactness of the optimised channelizer against the frozen 002D implementation, bounded
sliding buffers (compaction, invalid reads), ring transport (wraparound, delayed consumer without overwrite,
explicit gaps), gap handling in the synchroniser, stop/shutdown, contention.
"""
import time

import numpy as np
import pytest

from deltabox.analysis import live_monitor as LM
from deltabox.analysis import perf_002e as P
from deltabox.dsp import align as A
from deltabox.dsp import causal as C
from deltabox.dsp import fmsim as S
from deltabox.dsp.live import DC, ChanBuf, IncrementalChannelizer, LiveSync

RAW_FS = 1_024_000
OFF = 200_000
D0_RAW = 4956.6          # surveillance starts ~4.84 ms later (raw samples)
DROP_AT = int(1.9 * RAW_FS)


@pytest.fixture(scope="module")
def raw_pair():
    """3 s raw uint8 pair at 1.024 MS/s: station at +200 kHz, drifting clocks/CFO, 94 raw samples lost by surv."""
    n = 3 * RAW_FS
    pr = S.program(17)
    r = S.receive(pr, n, RAW_FS, carrier_hz=OFF, snr_db=30, seed=1)
    s = S.receive(pr, n, RAW_FS, start_s=D0_RAW / RAW_FS, rate_ppm=-0.2, cfo_hz=20.0, cfo_rate_hz_s=-0.05,
                  carrier_hz=OFF, snr_db=30, seed=2, drops=[(DROP_AT, 94)])
    return {"ref": S.to_u8(r, dc=(0.8, -0.5)), "surv": S.to_u8(s, dc=(-0.3, 0.6))}


def offline(raw_pair, n_raw=None, block_s=0.05):
    """Reference: whole-array channel extraction (same fixed DC) + CausalSync driven to completion."""
    n = n_raw or len(raw_pair["ref"]) // 2
    xs, d = A.extract_stream(raw_pair["surv"], 0, n, RAW_FS, OFF, dc=DC)
    xr, _ = A.extract_stream(raw_pair["ref"], 0, n, RAW_FS, OFF, dc=DC)
    fs = d.ch_rate
    warm = len(d.ch_taps) // d.decim + 64
    cs = C.CausalSync(fs, block_s, warm, warm, hist_s=0.5, raw_per_ch=2, mix_cycles_per_ch=OFF / fs)
    ds, dr = A.discriminator(xs, fs), A.discriminator(xr, fs)
    disc = (ds, dr, A.highpass(ds, fs), A.highpass(dr, fs))
    while cs.step(xs, xr, len(xs), len(xr), lambda lo, hi: disc):
        pass
    return cs


def new_live(**kw):
    kw.setdefault("keep_rows", True)
    return LiveSync(RAW_FS, OFF, **kw)


def feed_live(raw_pair, rng, n_limit=None, ls=None, chunk=(4096, 40000)):
    """Feed both streams in random chunk sizes with random relative arrival order."""
    n = n_limit or len(raw_pair["ref"]) // 2
    ls = ls or new_live()
    got = {"ref": 0, "surv": 0}
    while min(got.values()) < n:
        lb = rng.choice(["ref", "surv"])
        got[lb] = min(n, got[lb] + int(rng.integers(*chunk)))
        ls.poll(raw_pair, dict(got))
    while ls.poll(raw_pair, dict(got)):
        pass
    return ls


KEYS = ("k", "p", "D_hat", "cfo_hat", "D_meas", "Phi_meas", "pred_abs", "status", "state")


def same_rows(a, b):
    assert len(a) == len(b) > 0
    for x, y in zip(a, b):
        for k in KEYS:
            if isinstance(x[k], float):
                assert x[k] == pytest.approx(y[k], abs=1e-9, rel=1e-9), (k, x["k"])
            else:
                assert x[k] == y[k], (k, x["k"])


# --- channelizer exactness ---------------------------------------------------------------------------------
def test_optimised_channelizer_is_bit_identical_to_002d_and_whole_stream(raw_pair):
    """Random input chunking (1..70000 samples): identical bits to the frozen 002D channelizer and to the
    whole-stream extract_stream(dc=DC)."""
    rng = np.random.default_rng(3)
    n = len(raw_pair["ref"]) // 2
    new = IncrementalChannelizer(RAW_FS, OFF, capacity_s=4.0)
    old = P.LegacyChannelizer(RAW_FS, OFF, n)
    got = 0
    while got < n:
        got = min(n, got + int(rng.integers(1, 70000)))
        new.feed_from(raw_pair["ref"], got)
        old.feed(raw_pair["ref"], got)
    whole, _ = A.extract_stream(raw_pair["ref"], 0, n, RAW_FS, OFF, dc=DC)
    assert new.buf.n == old.n_out == len(whole)
    y = np.asarray(new.buf[0:new.buf.n])
    assert np.array_equal(y, old.out[:old.n_out])
    assert np.array_equal(y, whole)


def test_channelizer_without_periodic_table_matches_direct_formula(raw_pair):
    """An offset whose oscillator period is not tabulated falls back to the per-sample formula exactly."""
    n = RAW_FS // 2
    ch = IncrementalChannelizer(RAW_FS, 200_001.5, capacity_s=1.0)
    assert ch.P == 0
    ch.feed_from(raw_pair["ref"], n)
    whole, _ = A.extract_stream(raw_pair["ref"], 0, n, RAW_FS, 200_001.5, dc=DC)
    assert np.array_equal(np.asarray(ch.buf[0:ch.buf.n]), whole)


def test_frac_delay_matrix_grid_equals_legacy_on_hardware_like_blocks(raw_pair):
    """Grid via cached matrix vs the 002D list evaluation: same delay (|d| <= 1e-6 samples) and coherence."""
    xs, d = A.extract_stream(raw_pair["surv"], 0, RAW_FS, RAW_FS, OFF, dc=DC)
    xr, _ = A.extract_stream(raw_pair["ref"], 0, RAW_FS, RAW_FS, OFF, dc=DC)
    L = int(round(D0_RAW / 2))
    worst = 0.0
    for p in range(2000, 400_000, 25_600):
        a, b = xs[p:p + 25_600], xr[p + L:p + L + 25_600]
        t1, r1 = A.frac_delay(a, b, d.ch_rate)
        t0, r0 = P.legacy_frac_delay(a, b, d.ch_rate)
        worst = max(worst, abs(t1 - t0))
        assert abs(r1 - r0) < 1e-9
    assert worst <= 1e-6


# --- bounded buffers ------------------------------------------------------------------------------------------
def test_chanbuf_compaction_absolute_indexing_and_invalid_reads():
    b = ChanBuf(100, np.float64)
    b.append(np.arange(60.0))
    b.append(np.arange(60.0, 130.0), protect_from=70)         # forces compaction, keeps >= 70
    assert len(b.arr) == 100 and b.n == 130 and b.base <= 70 and b.valid_from == b.base
    assert np.array_equal(b[70:80], np.arange(70.0, 80.0))     # absolute indices survive compaction
    with pytest.raises(IndexError):
        b[0:10]                                                 # displaced data is never returned
    with pytest.raises(IndexError):
        b[125:131]                                              # not yet available
    b.jump_to(500, warmup=16)
    with pytest.raises(IndexError):
        b[500:510]                                              # filter warm-up after a discontinuity
    b.append(np.zeros(40))
    assert b.n == 540 and np.asarray(b[516:520]).shape == (4,)


def test_small_buffers_with_compaction_still_equal_offline(raw_pair):
    """1.5 s sliding buffers (compaction every ~0.75 s over a 3 s stream): live output identical to the
    whole-array offline replay - absolute indexing and alignment survive buffer movement."""
    ls = feed_live(raw_pair, np.random.default_rng(11), ls=new_live(buffer_s=1.5, max_backlog_s=0.4))
    assert ls.ch["surv"].buf.base > 0 and len(ls.ch["surv"].buf.arr) == int(1.5 * ls.fs)
    assert ls.counts["skipped_blocks"] == 0
    same_rows(ls.cs.rows, offline(raw_pair).rows)


# --- live == offline, causality, initialisation (002D tests on the new pipeline) -------------------------------
def test_live_equals_offline_replay_regardless_of_arrival_pattern(raw_pair):
    off = offline(raw_pair)
    for seed in (1, 2):
        ls = feed_live(raw_pair, np.random.default_rng(seed))
        same_rows(ls.cs.rows, off.rows)
        st_l = [e for e in ls.cs.events if e["type"] == "step"]
        st_o = [e for e in off.events if e["type"] == "step"]
        assert [(e["block_first"], round(e["size"], 9)) for e in st_l] == [(e["block_first"], round(e["size"], 9)) for e in st_o]
    steps = [e for e in off.events if e["type"] == "step"]
    assert len(steps) == 1 and steps[0]["size"] == pytest.approx(47.0, abs=0.1)
    assert steps[0]["classification"] == "consistent_with_sample_loss"


def test_reference_starting_later_is_handled(raw_pair):
    swapped = {"ref": raw_pair["surv"], "surv": raw_pair["ref"]}
    ls = feed_live(swapped, np.random.default_rng(5))
    assert ls.cs.acq is not None and ls.cs.acq["D"] == pytest.approx(-D0_RAW / 2, abs=0.1)
    same_rows(ls.cs.rows, offline(swapped).rows)


def test_live_output_is_causal_future_data_cannot_change_it(raw_pair):
    n_cut = int(1.5 * RAW_FS)
    ls_a = feed_live(raw_pair, np.random.default_rng(7), n_limit=n_cut)
    corrupt = {lb: v.copy() for lb, v in raw_pair.items()}
    m_ = len(corrupt["surv"]) // 2 - n_cut
    corrupt["surv"][2 * n_cut:] = S.to_u8(S.receive(S.program(99), m_, RAW_FS, carrier_hz=OFF, snr_db=30, seed=9))
    ls_b = feed_live(corrupt, np.random.default_rng(8))
    m = len(ls_a.cs.rows)
    assert m > 10
    same_rows(ls_a.cs.rows, ls_b.cs.rows[:m])


def test_acquisition_retries_until_signal_present(raw_pair):
    noisy = {lb: v.copy() for lb, v in raw_pair.items()}
    k = int(1.0 * RAW_FS)
    rng = np.random.default_rng(0)
    noisy["surv"][:2 * k] = np.clip(np.round(rng.normal(127.4, 5, 2 * k)), 0, 255).astype(np.uint8)
    ls = feed_live(noisy, np.random.default_rng(1))
    types = [e["type"] for e in ls.cs.events]
    assert types[:2] == ["acquisition_failed", "acquisition_failed"]
    first_lock = next(e for e in ls.cs.events if e["type"] == "lock")
    assert first_lock["t"] > 1.0
    assert ls.cs.acq["D"] == pytest.approx(D0_RAW / 2 + 0.2e-6 * 512_000 * first_lock["t"], abs=0.02)


def test_backlog_overrun_discards_blocks_marks_invalid_and_relocks(raw_pair):
    n = len(raw_pair["ref"]) // 2
    ls = new_live(max_backlog_s=0.3)
    feed_live(raw_pair, np.random.default_rng(2), n_limit=int(0.8 * RAW_FS), ls=ls)
    b = int(1.6 * RAW_FS)
    ls.poll(raw_pair, {"ref": b, "surv": b})
    rng = np.random.default_rng(4)
    got = b
    while got < n:
        got = min(n, got + int(rng.integers(4096, 20000)))
        while ls.poll(raw_pair, {"ref": got, "surv": got}):
            pass
    ev = [e["type"] for e in ls.cs.events]
    inv = [e for e in ls.cs.events if e["type"] == "invalid_interval"]
    assert inv and inv[0]["reason"] == "monitor_backlog" and ls.counts["skipped_blocks"] > 10
    assert "unlock" in ev and ev[ev.index("unlock") + 1:].count("lock") >= 1
    t_from, t_to = inv[0]["t_from"], inv[0]["t_to"]
    assert not any(t_from <= r["t_s"] < t_to for r in ls.cs.rows)
    after = [r for r in ls.cs.rows if r["t_s"] > t_to + 0.3]
    assert after and np.mean([r["valid"] for r in after]) > 0.8
    assert any(e["type"] == "step" and e["size"] == pytest.approx(47.0, abs=0.1) for e in ls.cs.events)


def test_stop_limit_excludes_data_after_the_stop_request(raw_pair):
    stop = int(2.0 * RAW_FS)
    ls = new_live()
    ls.stop_raw = {"ref": stop, "surv": stop}
    feed_live(raw_pair, np.random.default_rng(6), ls=ls)
    assert ls.ch["surv"].n_raw == stop and ls.ch["ref"].n_raw == stop
    assert max(r["p"] + ls.cs.N for r in ls.cs.rows) <= stop // 2


# --- ring transport ---------------------------------------------------------------------------------------------
def test_ring_producer_never_overwrites_unreleased_bytes_and_records_gap():
    """Consumer stalls: the producer drops NEW monitoring data instead of overwriting, then records the dropped
    range; the consumer receives the old data intact, the gap, and the resumed data, in order."""
    cap = 16384 * 4
    ring = np.zeros(cap, np.uint8)
    ctrl = LM.new_control()
    c = ctrl[0:LM.STRIDE]
    src = (np.arange(16384 * 20) % 251).astype(np.uint8)
    reader = LM.RingReader({"ref": ring, "surv": np.zeros(cap, np.uint8)}, ctrl)
    LM.produce(c, ring, src, 16384 * 3)                       # 3 of 4 ring buffers written, nothing released
    snapshot = ring.copy()
    for k in range(5, 10):                                     # consumer stalled: these would overwrite -> dropped
        LM.produce(c, ring, src, 16384 * k)
    assert np.array_equal(ring, snapshot)                      # nothing unreleased was overwritten
    assert int(c[3]) == 16384 * 6 and int(c[6]) == 1
    items = reader.read()["ref"]
    assert len(items) == 1 and np.array_equal(items[0][1], src[:16384 * 3])
    reader.consumed({"ref": 16384 * 3 // 2, "surv": 0})
    LM.produce(c, ring, src, 16384 * 11)                       # space again: gap recorded, writing resumes
    items = reader.read()["ref"]
    assert items[0] == ("gap", 16384 * 3 // 2, 16384 * 9 // 2)
    assert np.array_equal(np.concatenate([x[1] for x in items[1:]]), src[16384 * 9:16384 * 11])


def test_ring_wraparound_preserves_byte_order():
    cap = 16384 * 3
    ring = np.zeros(cap, np.uint8)
    ctrl = LM.new_control()
    c = ctrl[0:LM.STRIDE]
    src = (np.arange(16384 * 40) * 7 % 256).astype(np.uint8)
    reader = LM.RingReader({"ref": ring, "surv": np.zeros(cap, np.uint8)}, ctrl)
    got = []
    w = 0
    rng = np.random.default_rng(1)
    while w < len(src):
        w = min(len(src), w + int(rng.integers(1, 3)) * 16384 // 2 * 2)
        LM.produce(c, ring, src, w)
        for kind, data in reader.read()["ref"]:
            assert kind == "data"
            got.append(np.array(data))
        reader.consumed({"ref": sum(len(g) for g in got) // 2, "surv": 0})
    assert np.array_equal(np.concatenate(got), src) and int(c[3]) == 0


def test_monitor_data_gap_skips_relocks_and_is_not_reported_as_sample_loss(raw_pair):
    """A 0.25 s monitoring gap in the surveillance stream (data the monitor never received): explicit gap event,
    invalid interval, unlock, relock - and no 'step' (the raw capture itself lost nothing there)."""
    step = 20480
    g0, g1 = int(1.2 * RAW_FS) // step * step, int(1.45 * RAW_FS) // step * step

    class Src:
        def __init__(self):
            self.k, self.n = 0, len(raw_pair["ref"]) // 2

        def read(self):
            a, b = self.k * step, min(self.n, (self.k + 1) * step)
            self.k += 1
            out = {"ref": [("data", raw_pair["ref"][2 * a:2 * b])] if a < b else [], "surv": []}
            if a < b:
                if a == g0:
                    out["surv"] = [("gap", g0, g1)]
                elif not (g0 < a < g1):
                    out["surv"] = [("data", raw_pair["surv"][2 * a:2 * b])]
            return out

        def consumed(self, n):
            pass
    ls, src = new_live(), Src()
    for _ in range(200):
        ls.poll_source(src)
    while ls.can_advance() and ls.poll_source(src):
        pass
    ev = [e["type"] for e in ls.cs.events]
    gap = next(e for e in ls.cs.events if e["type"] == "monitor_data_gap")
    assert gap["stream"] == "surv" and gap["raw_samples_not_monitored"] >= g1 - g0
    inv = next(e for e in ls.cs.events if e["type"] == "invalid_interval")
    assert inv["reason"] == "monitor_data_gap" and "unlock" in ev
    assert ev[ev.index("monitor_data_gap"):].count("lock") >= 1
    g_from_t, g_to_t = gap["raw_from"] / 2 / ls.fs, gap["raw_to"] / 2 / ls.fs
    assert not any(g_from_t - 0.05 < r["t_s"] < g_to_t for r in ls.cs.rows if r["valid"])
    assert [e for e in ls.cs.events if e["type"] == "step" and abs(e["t_first"] - 1.3) < 0.3] == []
    assert any(e["type"] == "step" and e["size"] == pytest.approx(47.0, abs=0.1) for e in ls.cs.events)


# --- spawned monitor process ------------------------------------------------------------------------------------
def _producer(handle, raw_pair, realtime, stop_bytes=None, lateness=None, burst_until_s=0.0):
    """Mimics the acquisition side: publishes the (private) capture buffer every 20 ms; never waits on the monitor.
    With stop_bytes, the stop is set when that position is published (like the cancel point of a capture) and
    publishing then continues (post-cancel data)."""
    n = len(raw_pair["ref"])
    t0 = time.perf_counter()
    k = 0
    stopped = False
    while True:
        k += 1
        e = min(n, int(k * 0.02 * RAW_FS) // 8192 * 16384)
        if stop_bytes and not stopped and e >= stop_bytes[0]:
            for lb in ("ref", "surv"):
                handle.publish_stream(lb, raw_pair[lb], stop_bytes[0])
            handle.set_stop(*stop_bytes)
            stopped = True
        for lb in ("ref", "surv"):
            handle.publish_stream(lb, raw_pair[lb], e)
        if realtime and k * 0.02 >= burst_until_s:
            due = t0 + (k * 0.02 - burst_until_s)
            while time.perf_counter() < due:
                time.sleep(0.0005)
            if lateness is not None:
                lateness.append(time.perf_counter() - due)
        if e >= n:
            break
    if not stopped:
        handle.set_stop(n, n)


@pytest.mark.parametrize("mode", ["realtime_small_ring", "burst_overrun", "stop_midway"])
def test_monitor_process_end_to_end(raw_pair, tmp_path, mode):
    """Spawned monitor on bounded shared rings.  realtime_small_ring: 0.5 s rings wrap 6 times; output identical
    to the offline replay; producer never late.  burst_overrun: the first 1.5 s arrive at once into 0.3 s rings -
    the producer drops monitoring data (recorded as a gap, never blocking), then real time resumes; the monitor
    accounts for the gap explicitly and locks on the data after it.  stop_midway: nothing after
    the stop request is processed; clean shutdown."""
    n = len(raw_pair["ref"])
    cfg = {"rate": RAW_FS, "offset_hz": OFF, "block_s": 0.05, "hist_s": 0.5,
           "max_backlog_s": 1.0 if mode != "burst_overrun" else 0.3, "drain_limit_s": 60.0}
    ring_s = 0.5 if mode == "realtime_small_ring" else (0.3 if mode == "burst_overrun" else 2.0)
    h = LM.MonitorHandle(cfg, str(tmp_path / "live.json"), ring_s=ring_s)
    half = n // 2 // 16384 * 16384
    stop = (half, half) if mode == "stop_midway" else None
    try:
        assert h.start() == 1
        lat = []
        t0 = time.perf_counter()
        _producer(h, raw_pair, realtime=True, stop_bytes=stop, lateness=lat,
                  burst_until_s=1.5 if mode == "burst_overrun" else 0.0)
        producer_s = time.perf_counter() - t0
        info, res = h.finish()
    finally:
        h.close()
    assert info["error"] is None and info["state"] == 3 and not info["timed_out"], info
    rows = LM.load_rows(str(tmp_path / "live_rows.jsonl"))
    s = res["summary"]
    if mode == "realtime_small_ring":
        assert s["skipped_blocks"] == 0 and sum(info["producer_dropped_bytes"].values()) == 0
        same_rows(rows, offline(raw_pair).rows)
        assert max(lat) < 0.05
    elif mode == "burst_overrun":
        assert producer_s < 2.0                                 # 1.5 s burst + 1.5 s real time, never waited
        assert sum(info["producer_dropped_bytes"].values()) > 0 and s["monitor_data_gaps"] >= 1
        gaps = [e for e in res["events"] if e["type"] == "monitor_data_gap"]
        assert sum(g["raw_samples_not_monitored"] for g in gaps) >= sum(info["producer_dropped_bytes"].values()) // 2 // 2
        assert s["events"]["lock"] >= 1 and rows
        for g in gaps:                                          # no row uses data the monitor never received
            assert not any(g["raw_from"] / 2 / 512_000 - 0.05 < r["t_s"] < g["raw_to"] / 2 / 512_000 for r in rows)
    else:
        assert max(r["p"] + 2560 for r in rows) <= half // 4
        assert res["channel_samples"]["surv"] <= half // 4


def test_monitor_under_cpu_contention_never_delays_the_producer(raw_pair, tmp_path):
    """6 CPU-burner processes during a real-time run: the producer (acquisition side) is never held up; the monitor
    completes and any work it could not do is explicitly recorded (skips/gaps), never silently lost."""
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    ev = ctx.Event()
    burners = [ctx.Process(target=P._burn, args=(ev,), daemon=True) for _ in range(6)]
    cfg = {"rate": RAW_FS, "offset_hz": OFF, "block_s": 0.05, "hist_s": 0.5, "max_backlog_s": 1.0, "drain_limit_s": 60.0}
    h = LM.MonitorHandle(cfg, str(tmp_path / "live.json"), ring_s=2.0)
    try:
        assert h.start() == 1
        for b in burners:
            b.start()
        lat = []
        _producer(h, raw_pair, realtime=True, lateness=lat)
        info, res = h.finish()
    finally:
        ev.set()
        for b in burners:
            b.join(5)
        h.close()
    assert info["state"] == 3 and max(lat) < 0.05
    s = res["summary"]
    assert s["blocks"] + s["skipped_blocks"] >= 40
    if s["skipped_blocks"] or s["monitor_data_gaps"]:
        assert s["events"]["invalid_interval"] >= 1


def test_live_compare_step_matching_tolerances():
    from deltabox.analysis.live_compare import match_steps
    ev = lambda t, s: {"type": "step", "t_first": t, "size": s}                            # noqa: E731
    a = [ev(1.00, 47.0), ev(2.00, -94.0), ev(3.00, 47.0), {"type": "lock", "t": 0.3}]
    b = [ev(1.10, 47.1), ev(2.50, -94.0), ev(3.00, 47.6)]
    m = match_steps(a, b, 0.05)
    assert m["matched"] == 1 and m["pairs"][0]["t_live"] == 1.00
    assert m["live_only"] == [2.0, 3.0] and m["offline_only"] == [2.5, 3.0]
