"""SIMULATED data only: Phase 3 Task 002F bounded-memory streaming recorder, its AsyncStream integration, the live
monitor reading from the recorder ring, long-run bookkeeping (tracker history, sample indices) and the capture
health rules.  No hardware: USB callbacks are driven directly with ctypes pointers."""
import ctypes as C
import hashlib
import os
import threading
import time

import numpy as np
import pytest

from deltabox.analysis import live_monitor as LM
from deltabox.capture import dualfile as DF
from deltabox.cli_dual import (MAX_SECONDS, MAX_SECONDS_STREAM, MIN_FREE_BYTES, RUN_MIN_FREE_BYTES, capture_bytes,
                               check_capture_request, health_stop_reason)
from deltabox.dsp import causal as CS
from deltabox.dsp import fmsim as S
from deltabox.streaming.recorder import RingRecorder
from deltabox.streaming.stream import AsyncStream

RATE = 1_024_000
BUF = 16384


class FakeLib:
    def __init__(self):
        self.cancels = 0

    def rtlsdr_get_sample_rate(self, h):
        return RATE

    def rtlsdr_cancel_async(self, h):
        self.cancels += 1


class FakeDev:
    def __init__(self):
        self.lib, self.h = FakeLib(), None


def make_raw_pair():
    """Same synthetic pair as test_live.raw_pair (3 s, station at +200 kHz, 94 raw samples lost by surv)."""
    from test_live import D0_RAW, DROP_AT, OFF, RAW_FS
    n = 3 * RAW_FS
    pr = S.program(17)
    r = S.receive(pr, n, RAW_FS, carrier_hz=OFF, snr_db=30, seed=1)
    s = S.receive(pr, n, RAW_FS, start_s=D0_RAW / RAW_FS, rate_ppm=-0.2, cfo_hz=20.0, cfo_rate_hz_s=-0.05,
                  carrier_hz=OFF, snr_db=30, seed=2, drops=[(DROP_AT, 94)])
    return {"ref": S.to_u8(r, dc=(0.8, -0.5)), "surv": S.to_u8(s, dc=(-0.3, 0.6))}


@pytest.fixture(scope="module")
def raw_pair():
    return make_raw_pair()


def ptr(a):
    return a.ctypes.data_as(C.POINTER(C.c_ubyte))


def deliver(st, data, lengths):
    """Drive AsyncStream._callback exactly as librtlsdr would (one call per USB buffer)."""
    pos = 0
    for n in lengths:
        chunk = np.ascontiguousarray(data[pos:pos + n])
        st._callback(ptr(chunk), n, None)
        pos += n
    return pos


def pattern(n, seed=0):
    return np.random.default_rng(seed).integers(0, 256, n, dtype=np.uint8)


def lengths_with_partials(total, rng):
    """Mostly whole buffers; some short (even and odd) ones and a partial final buffer, so ring positions drift
    off the buffer grid and later buffers wrap across the ring end."""
    out, left = [], total
    while left > 0:
        n = BUF if rng.random() > 0.15 else int(rng.integers(1, BUF))
        n = min(n, left)
        out.append(n)
        left -= n
    return out


class SlowFile:
    """File wrapper: sleeps per write (slow disk) and/or fails after fail_after bytes (I/O error)."""

    def __init__(self, path, delay_s=0.0, fail_after=None, block=None):
        self.f = open(path, "wb", buffering=0)
        self.delay, self.fail_after, self.block, self.n = delay_s, fail_after, block, 0

    def write(self, mv):
        if self.block is not None:
            self.block.wait()
        if self.delay:
            time.sleep(self.delay)
        if self.fail_after is not None and self.n + len(mv) > self.fail_after:
            raise OSError(28, "No space left on device (simulated)")
        k = self.f.write(mv)
        self.n += k
        return k

    def flush(self):
        self.f.flush()

    def fileno(self):
        return self.f.fileno()

    def close(self):
        self.f.close()


class NullFile:
    """Discarding sink (counts, hashes nothing) for long simulated durations without disk or RAM growth."""

    def __init__(self, path):
        open(path, "wb").close()
        self.n = 0

    def write(self, mv):
        self.n += len(mv)
        return len(mv)

    def flush(self):
        pass

    def fileno(self):
        return None

    def close(self):
        pass


@pytest.fixture
def no_fsync(monkeypatch):
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: None if fd is None else real(fd))


# --- byte-exactness ----------------------------------------------------------------------------------------------
def test_streamed_file_is_byte_identical_to_ram_path_with_partial_and_wrapping_buffers(tmp_path):
    rng = np.random.default_rng(3)
    data = pattern(BUF * 300 + 777, 1)
    lens = lengths_with_partials(len(data), rng)
    assert lens[-1] != BUF or any(n % 2 for n in lens)
    ram = AsyncStream(FakeDev(), max_seconds=5.0)
    deliver(ram, data, lens)
    ram.iq_bytes().tofile(tmp_path / "ram.u8")
    rec = RingRecorder(str(tmp_path / "rec.u8"), BUF * 5, BUF).start()           # small ring: ~60 wraps
    st = AsyncStream(FakeDev(), max_seconds=5.0, recorder=rec)
    pos = 0
    for n in lens:                                       # real-time-like pacing: never outrun the writer here
        while rec.backlog() > rec.cap - 2 * BUF:
            time.sleep(0.001)
        deliver(st, data[pos:pos + n], [n])
        pos += n
    info = rec.close()
    assert info["status"] == "complete" and info["finalized"] and not os.path.exists(tmp_path / "rec.u8.part")
    a, b = (tmp_path / "ram.u8").read_bytes(), (tmp_path / "rec.u8").read_bytes()
    assert a == b == data.tobytes()
    assert info["sha256_streamed"] == DF.sha256_file(str(tmp_path / "rec.u8")) == hashlib.sha256(a).hexdigest()
    assert info["bytes_accepted"] == info["bytes_written"] == st.bytes == ram.bytes == len(data)
    assert np.array_equal(st.timeline()[0], ram.timeline()[0]) and len(st.iq) == 0      # no full-capture buffer


def test_two_receivers_are_recorded_independently_with_different_start_and_stop(tmp_path):
    rng = np.random.default_rng(5)
    d = {"ref": pattern(BUF * 120 + 100, 11), "surv": pattern(BUF * 90 + 3, 12)}
    recs = {lb: RingRecorder(str(tmp_path / f"iq_{lb}.u8"), BUF * 8, BUF).start() for lb in d}
    sts = {lb: AsyncStream(FakeDev(), 5.0, recorder=recs[lb]) for lb in d}
    plan = {lb: lengths_with_partials(len(d[lb]), rng) for lb in d}
    pos, idx = {lb: 0 for lb in d}, {lb: 0 for lb in d}
    order = ["surv"] * 7 + list(rng.choice(["ref", "surv"], 400))       # surv starts first; ref ends last
    for lb in order + ["ref"] * 400:
        if idx[lb] >= len(plan[lb]):
            continue
        while recs[lb].backlog() > recs[lb].cap - 2 * BUF:
            time.sleep(0.001)
        n = plan[lb][idx[lb]]
        deliver(sts[lb], d[lb][pos[lb]:pos[lb] + n], [n])
        pos[lb] += n
        idx[lb] += 1
    for lb in d:
        assert recs[lb].close()["status"] == "complete"
        assert (tmp_path / f"iq_{lb}.u8").read_bytes() == d[lb].tobytes()
        rows = DF.buffer_table(*sts[lb].timeline(), 0.0)
        assert rows[-1]["byte_end"] == len(d[lb]) and all(r["bytes"] == n for r, n in zip(rows, plan[lb]))


# --- backpressure, slow disks, failures --------------------------------------------------------------------------
def test_writer_backlog_is_bounded_and_overflow_is_explicit_never_padded(tmp_path):
    """Writer blocked: the ring fills, the next buffer is REJECTED (callback returns at once), the stream is
    cancelled once and flagged; the file holds exactly the accepted prefix after the writer resumes."""
    gate = threading.Event()
    rec = RingRecorder(str(tmp_path / "x.u8"), BUF * 4, BUF, opener=lambda p: SlowFile(p, block=gate)).start()
    dev = FakeDev()
    st = AsyncStream(dev, 5.0, recorder=rec)
    data = pattern(BUF * 10, 2)
    t0 = time.perf_counter()
    deliver(st, data, [BUF] * 10)
    assert time.perf_counter() - t0 < 0.5                       # callbacks never waited on the writer
    assert st.overflow and st.stop_reason == "recorder" and dev.lib.cancels == 1
    assert rec.overflow["at_byte"] == BUF * 4 and rec.rejected_buffers == 6 and rec.rejected_bytes == BUF * 6
    assert st.bytes == BUF * 4 and rec.max_backlog <= rec.cap
    assert health_stop_reason({"ref": rec}, 10 * 2**30, 0) == "writer_backlog:ref"
    gate.set()
    info = rec.close()
    assert info["status"] == "incomplete" and info["incomplete_reasons"] == ["writer_overflow"]
    assert (tmp_path / "x.u8").read_bytes() == data[:BUF * 4].tobytes()


@pytest.mark.parametrize("delay_s, expect_overflow", [(0.02, False), (0.6, True)])
def test_slow_disk_simulation(tmp_path, delay_s, expect_overflow):
    """Real-time 1.6 s of one stream (2.048 MB/s) into a 0.5 s ring.  20 ms per 1 MiB write (~50 MB/s) keeps up with
    a small backlog; 0.6 s per write (~1.7 MB/s) cannot and must end in an explicit overflow, not silent loss."""
    rec = RingRecorder(str(tmp_path / "s.u8"), RATE, BUF, opener=lambda p: SlowFile(p, delay_s=delay_s)).start()
    st = AsyncStream(FakeDev(), 5.0, recorder=rec)
    data = pattern(BUF * 200, 4)
    t0 = time.perf_counter()
    for k in range(200):
        due = t0 + k * BUF / 2 / RATE
        while time.perf_counter() < due:
            time.sleep(0.0005)
        deliver(st, data[k * BUF:(k + 1) * BUF], [BUF])
        if st.overflow:
            break
    info = rec.close()
    got = (tmp_path / "s.u8").read_bytes()
    assert got == data[:len(got)].tobytes() and len(got) == st.bytes == info["bytes_written"]
    if expect_overflow:
        assert st.overflow and info["status"] == "incomplete" and info["rejected_bytes"] > 0
    else:
        assert not st.overflow and info["status"] == "complete" and len(got) == len(data)
        assert info["max_backlog_bytes"] < rec.cap / 2


def test_write_failure_is_flagged_file_kept_as_part_and_capture_stops(tmp_path):
    rec = RingRecorder(str(tmp_path / "f.u8"), BUF * 64, BUF, chunk_bytes=BUF,
                       opener=lambda p: SlowFile(p, fail_after=BUF * 5 + 10)).start()
    st = AsyncStream(FakeDev(), 5.0, recorder=rec)
    data = pattern(BUF * 20, 6)
    deliver(st, data, [BUF] * 8)
    t = time.perf_counter() + 5
    while rec.failed is None and time.perf_counter() < t:
        time.sleep(0.005)
    assert rec.failed and "No space left" in rec.failed
    assert health_stop_reason({"surv": rec}, 10 * 2**30, 0) == "writer_failed:surv"
    deliver(st, data[BUF * 8:], [BUF] * 2)                       # later buffers are rejected, never written
    assert st.overflow and st.stop_reason == "recorder" and rec.overflow["writer_failed"]
    info = rec.close()
    assert info["status"] == "failed" and not info["finalized"] and info["sha256_streamed"] is None
    assert not os.path.exists(tmp_path / "f.u8") and os.path.exists(tmp_path / "f.u8.part")
    part = (tmp_path / "f.u8.part").read_bytes()
    assert part == data[:len(part)].tobytes() and len(part) == info["bytes_written"] == BUF * 5


def test_cancellation_mid_run_finalizes_everything_accepted(tmp_path):
    """User cancellation (Ctrl+C): the capture's finally-block closes the recorder after the streams stop; every
    accepted byte reaches the file even with a large backlog at that moment."""
    rec = RingRecorder(str(tmp_path / "c.u8"), BUF * 64, BUF, opener=lambda p: SlowFile(p, delay_s=0.01)).start()
    st = AsyncStream(FakeDev(), 5.0, recorder=rec)
    data = pattern(BUF * 50, 7)
    deliver(st, data, [BUF] * 37 + [999])
    assert rec.backlog() > 0
    info = rec.close()
    assert info["status"] == "complete" and (tmp_path / "c.u8").read_bytes() == data[:BUF * 37 + 999].tobytes()


def test_hung_writer_times_out_and_is_not_renamed(tmp_path):
    gate = threading.Event()
    rec = RingRecorder(str(tmp_path / "h.u8"), BUF * 8, BUF, opener=lambda p: SlowFile(p, block=gate)).start()
    rec.put_array(pattern(BUF, 8))
    info = rec.close(timeout_s=0.3)
    assert info["writer_timed_out"] and not info["finalized"] and info["status"] == "failed"
    assert not os.path.exists(tmp_path / "h.u8")
    gate.set()


# --- long duration -------------------------------------------------------------------------------------------------
def test_simulated_ten_minutes_of_one_stream_bounded_memory_and_exact_counters(tmp_path, no_fsync):
    """600 s at 1.024 MS/s (1.2288 GB) through the real callback path at true buffer granularity, into a discarding
    sink: counters, buffer table, sample indices and the streamed hash are exact; process memory does not grow."""
    import psutil
    proc = psutil.Process()
    n_buf = 600 * 2 * RATE // BUF
    base = pattern(BUF, 9)
    sink = {}

    def opener(p):
        sink["f"] = NullFile(p)
        return sink["f"]
    rec = RingRecorder(str(tmp_path / "long.u8"), int(30 * 2 * RATE), BUF, opener=opener).start()
    st = AsyncStream(FakeDev(), 602.0, recorder=rec)
    ref = hashlib.sha256()
    rss0 = proc.memory_info().rss
    buf = base.copy()
    p = ptr(buf)
    for k in range(n_buf):
        buf[:8] = np.frombuffer(np.int64(k).tobytes(), np.uint8)   # every buffer distinct (order-sensitive hash)
        ref.update(buf)
        while rec.backlog() > rec.cap // 2:
            time.sleep(0.001)
        st._callback(p, BUF, None)
    info = rec.close()
    rss1 = proc.memory_info().rss
    total = 600 * 2 * RATE
    assert st.bytes == info["bytes_written"] == sink["f"].n == total == 1_228_800_000
    assert info["sha256_streamed"] == ref.hexdigest() and info["status"] == "complete"
    b, t = st.timeline()
    rows = DF.buffer_table(b, t, 0.0)
    assert len(rows) == n_buf and rows[-1]["sample_end"] == 600 * RATE == 614_400_000
    assert all(rows[i]["byte_start"] == rows[i - 1]["byte_end"] for i in (1, n_buf // 2, n_buf - 1))
    assert rss1 - rss0 < 64 * 2**20                               # ring is pre-committed; nothing else grows
    assert info["max_backlog_bytes"] <= rec.cap // 2 + BUF


def test_tracker_history_trim_is_exact():
    """Tracker keeps only the newest entries it ever reads: predictions over 3000 admitted blocks (with steps and
    epochs) are bit-identical to an untrimmed tracker, and the stored history stays bounded."""
    acq = {"t": 0.0, "D": 2478.3, "cfo": 30.0, "Phi": 0.4}
    a, b = CS.Tracker(acq), CS.Tracker(acq)
    b.trim = False                                                  # reference: full history kept
    rng = np.random.default_rng(0)
    for k in range(3000):
        t = (k + 0.5) * 0.05
        for trk in (a, b):
            if k in (700, 1900):
                trk.step(47.0, k - 1, k)
        pa, pb = a.predict(k, t), b.predict(k, t)
        assert pa == pb
        if k % 97 == 0:
            assert a.predict_clean(k, t, k - 2) == b.predict_clean(k, t, k - 2)
        D = 2478.3 + 0.05 * t + rng.normal(0, 0.003) + 47.0 * ((k >= 700) + (k >= 1900))
        Phi = 2 * np.pi * 30.0 * t + rng.normal(0, 0.01)
        a.admit(k, t, D, Phi)
        b.admit(k, t, D, Phi)
    assert len(a.D) <= 2 * a.KEEP and len(b.D) == 3000 and a.n_admitted == b.n_admitted == 3000


def test_tracker_view_window_unchanged_by_trim():
    """... and with b reading the same 600 newest entries the windows themselves are identical."""
    acq = {"t": 0.0, "D": 10.0, "cfo": 5.0, "Phi": 0.0}
    a = CS.Tracker(acq)
    full = []
    for k in range(2500):
        a.admit(k, k * 0.05, 10.0 + k * 1e-4, 0.1 * k)
        full.append((k, k * 0.05, 10.0 + k * 1e-4))
        Dp, _ = a._views(k, [], 0)
        assert Dp == full[-600:]


# --- live monitor fed from the recorder ring ---------------------------------------------------------------------
def test_monitor_producer_from_recorder_equals_array_source_and_detects_overwritten_source(tmp_path, no_fsync):
    cap_ring = BUF * 16                     # larger than the recorder ring: only intact_from() can stop the copy
    data = pattern(BUF * 40, 10)
    rec = RingRecorder(str(tmp_path / "m.u8"), BUF * 8, BUF, opener=NullFile).start()
    ring_a, ring_b = np.zeros(cap_ring, np.uint8), np.zeros(cap_ring, np.uint8)
    ctrl_a, ctrl_b = LM.new_control(), LM.new_control()
    rd_a = LM.RingReader({"ref": ring_a, "surv": np.zeros(cap_ring, np.uint8)}, ctrl_a)
    rd_b = LM.RingReader({"ref": ring_b, "surv": np.zeros(cap_ring, np.uint8)}, ctrl_b)
    got_a, got_b = [], []
    for k in range(40):
        while rec.backlog() > rec.cap - 2 * BUF:
            time.sleep(0.001)
        rec.put_array(data[k * BUF:(k + 1) * BUF])
        if k % 3 == 2:
            LM.produce(ctrl_a[:LM.STRIDE], ring_a, data, rec.head)
            LM.produce(ctrl_b[:LM.STRIDE], ring_b, rec, rec.head)
            for rd, got in ((rd_a, got_a), (rd_b, got_b)):
                got += [np.array(x[1]) for x in rd.read()["ref"]]
                rd.consumed({"ref": sum(len(g) for g in got) // 2, "surv": 0})
    assert np.array_equal(np.concatenate(got_b), np.concatenate(got_a))
    assert np.array_equal(np.concatenate(got_b), data[:len(np.concatenate(got_b))])
    # producer stalls for longer than the recorder ring: the source bytes are gone -> explicit drop + gap, no stale data
    w = int(ctrl_b[5])
    for k in range(40, 52):
        rec.put_array(pattern(BUF, 100 + k))
        t = time.perf_counter() + 2
        while rec.backlog() and time.perf_counter() < t:
            time.sleep(0.001)
    assert w < rec.intact_from()
    assert not LM.produce(ctrl_b[:LM.STRIDE], ring_b, rec, rec.head)
    assert int(ctrl_b[3]) == rec.head - w and int(ctrl_b[6]) == 1
    rec.put_array(pattern(BUF, 999))
    assert LM.produce(ctrl_b[:LM.STRIDE], ring_b, rec, rec.head)
    items = rd_b.read()["ref"]
    assert items[0] == ("gap", w // 2, (rec.head - BUF) // 2)
    assert np.array_equal(np.concatenate([np.array(x[1]) for x in items[1:]]), pattern(BUF, 999))
    rec.close()


def test_spawned_monitor_fed_from_recorders_equals_offline(tmp_path, no_fsync, raw_pair):
    """End to end without hardware: both streams pass through RingRecorders (USB-sized buffers, real time), the
    spawned monitor is fed from the recorder rings; the recorded files are byte-exact and the live rows equal the
    whole-array offline replay."""
    from test_live import OFF, RAW_FS, offline, same_rows
    raw = raw_pair
    recs = {lb: RingRecorder(str(tmp_path / f"iq_{lb}.u8"), RAW_FS, BUF).start() for lb in raw}
    cfg = {"rate": RAW_FS, "offset_hz": OFF, "block_s": 0.05, "hist_s": 0.5, "max_backlog_s": 1.0, "drain_limit_s": 60.0}
    h = LM.MonitorHandle(cfg, str(tmp_path / "live.json"), ring_s=0.5)
    n = len(raw["ref"])
    try:
        assert h.start() == 1
        t0 = time.perf_counter()
        pos, k = 0, 0
        while pos < n:
            m = min(BUF, n - pos)
            for lb in raw:
                recs[lb].put_array(raw[lb][pos:pos + m])
            pos += m
            k += 1
            if k % 2 == 0 or pos >= n:
                for lb in raw:
                    h.publish_stream(lb, recs[lb], recs[lb].head)
                due = t0 + pos / 2 / RAW_FS
                while time.perf_counter() < due:
                    time.sleep(0.0005)
        h.set_stop(n, n)
        info, res = h.finish()
    finally:
        h.close()
        stats = {lb: r.close() for lb, r in recs.items()}
    assert info["error"] is None and info["state"] == 3 and sum(info["producer_dropped_bytes"].values()) == 0
    for lb in raw:
        assert stats[lb]["status"] == "complete" and (tmp_path / f"iq_{lb}.u8").read_bytes() == raw[lb].tobytes()
    assert res["summary"]["skipped_blocks"] == 0
    same_rows(LM.load_rows(str(tmp_path / "live_rows.jsonl")), offline(raw).rows)


# --- long-run sample-index arithmetic in the live pipeline -------------------------------------------------------
def test_live_pipeline_at_absolute_indices_beyond_2_31_bytes(raw_pair):
    """The same signal arriving after 1200 s of (unmonitored) stream: absolute raw byte indices exceed 2^31 (int32
    would overflow); the pipeline reports the gap, locks, and measures the same delays/coherence as at index 0."""
    import test_live as TL
    from deltabox.dsp.live import LiveSync
    raw = raw_pair
    off_raw = 1200 * TL.RAW_FS                                   # multiple of the mixer period and decimation
    assert 2 * off_raw > 2**31

    class Src:
        def __init__(self, shift):
            self.shift, self.k, self.n = shift, 0, len(raw["ref"]) // 2

        def read(self):
            out = {}
            step = 20480
            a, b = self.k * step, min(self.n, (self.k + 1) * step)
            for lb in raw:
                items = []
                if self.k == 0 and self.shift:
                    items.append(("gap", 0, self.shift))
                if a < b:
                    items.append(("data", raw[lb][2 * a:2 * b]))
                out[lb] = items
            self.k += 1
            return out

        def consumed(self, n):
            pass
    res = {}
    for shift in (0, off_raw):
        ls, src = LiveSync(TL.RAW_FS, TL.OFF, keep_rows=True), Src(shift)
        for _ in range(200):
            ls.poll_source(src)
        while ls.can_advance() and ls.poll_source(src):
            pass
        res[shift] = ls
    a, b = res[0].cs, res[off_raw].cs
    t_shift = (off_raw // 2) / a.fs                              # 1200 s
    assert b.rows and b.rows[0]["p"] > off_raw // 2 and b.rows[-1]["t_s"] > 1200
    assert any(e["type"] == "monitor_data_gap" for e in b.events)
    sa = [e for e in a.events if e["type"] == "step"]
    sb = [e for e in b.events if e["type"] == "step"]
    assert len(sa) == len(sb) == 1
    assert sa[0]["size"] == pytest.approx(47.0, abs=0.1) and sb[0]["size"] == pytest.approx(47.0, abs=0.1)
    assert abs(sb[0]["t_first"] - t_shift - sa[0]["t_first"]) <= 0.1
    # block grids differ (acquisition starts later after the gap): compare delay against the interpolated
    # index-0 run, away from the step
    ta = np.array([r["t_s"] for r in a.rows if r["valid"]])
    da = np.array([r["D_meas"] for r in a.rows if r["valid"]])
    ts = sa[0]["t_first"]
    diffs = [r["D_meas"] - np.interp(r["t_s"] - t_shift, ta, da) for r in b.rows
             if r["valid"] and ta[0] < r["t_s"] - t_shift < ta[-1] and abs(r["t_s"] - t_shift - ts) > 0.3]
    assert len(diffs) > 20 and np.median(np.abs(diffs)) < 0.01
    assert abs(np.median([r["pred_abs"] for r in a.rows if r["valid"]])
               - np.median([r["pred_abs"] for r in b.rows if r["valid"]])) < 0.01


# --- capture envelope and health rules -----------------------------------------------------------------------------
def test_capture_request_caps_and_reserve_by_record_mode():
    plenty = 100 * 2**30
    with pytest.raises(SystemExit):
        check_capture_request(MAX_SECONDS + 1, RATE, plenty)                     # RAM mode keeps the 60 s cap
    need = check_capture_request(600, RATE, plenty, MAX_SECONDS_STREAM)
    assert need >= capture_bytes(RATE, 601) and need < capture_bytes(RATE, 601) + 30 * 2**20
    with pytest.raises(SystemExit):
        check_capture_request(601, RATE, plenty, MAX_SECONDS_STREAM)
    with pytest.raises(SystemExit):
        check_capture_request(600, RATE, MIN_FREE_BYTES + need - 1, MAX_SECONDS_STREAM)
    assert check_capture_request(600, RATE, MIN_FREE_BYTES + need, MAX_SECONDS_STREAM) == need


def test_health_stop_rules():
    class R:
        def __init__(self, backlog, cap=100, failed=None):
            self.b, self.cap, self.failed = backlog, cap, failed

        def backlog(self):
            return self.b
    ok = {"ref": R(10), "surv": R(70)}
    assert health_stop_reason(ok, 10 * 2**30, 0) is None
    assert health_stop_reason({"ref": R(76)}, 10 * 2**30, 0) == "writer_backlog:ref"
    assert health_stop_reason({"ref": R(0, failed="x")}, 10 * 2**30, 0) == "writer_failed:ref"
    assert health_stop_reason(ok, RUN_MIN_FREE_BYTES - 1, 0) == "disk_reserve"
    assert health_stop_reason(ok, 10 * 2**30, 2) is None
    assert health_stop_reason(ok, 10 * 2**30, 3) == "monitor_repeatedly_behind"
