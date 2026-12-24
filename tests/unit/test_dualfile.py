"""SIMULATED data only: Phase 3 Task 002A dual-capture file format, buffer tables and offline verification."""
import json
import os

import numpy as np
import pytest

from deltabox.capture import dualfile as DF
from deltabox.cli_dual import MAX_SECONDS, MIN_FREE_BYTES, OUTPUT_BYTES_PER_S, capture_bytes, check_capture_request

RATE = 1_024_000
BUF = 16384


def fm_iq(n, offset_hz, amp=40.0, seed=0):
    """uint8 interleaved IQ: an FM-modulated carrier at offset_hz plus noise (synthetic)."""
    rng = np.random.default_rng(seed)
    t = np.arange(n) / RATE
    phase = 2 * np.pi * offset_hz * t + 5.0 * np.sin(2 * np.pi * 1000 * t)
    x = amp * np.exp(1j * phase) + rng.normal(0, 3, n) + 1j * rng.normal(0, 3, n)
    out = np.empty(2 * n, np.uint8)
    out[0::2] = np.clip(np.round(x.real + 127.4), 0, 255)
    out[1::2] = np.clip(np.round(x.imag + 127.4), 0, 255)
    return out


def timeline(nbuf, buf=BUF, t0=0.010, gap_at=None, gap_s=0.0):
    b = np.arange(1, nbuf + 1, dtype=np.int64) * buf
    t = t0 + (np.arange(nbuf) + 1) * buf / 2 / RATE      # arrival after the buffer is complete
    if gap_at is not None:
        t[gap_at:] += gap_s
    return b, t


def write_run(tmp_path, label, raw, b, t):
    rows = DF.buffer_table(b, t, 0.0)
    DF.write_buffer_csv(os.path.join(tmp_path, f"buffers_{label}.csv"), rows)
    raw.tofile(os.path.join(tmp_path, f"iq_{label}.u8"))
    return rows


def test_buffer_table_rows_are_contiguous_with_logical_sample_indices():
    b, t = timeline(5)
    rows = DF.buffer_table(b, t, epoch=0.005)
    assert [r["seq"] for r in rows] == list(range(5))
    assert rows[0]["byte_start"] == 0 and rows[-1]["byte_end"] == 5 * BUF
    assert all(r["sample_end"] - r["sample_start"] == BUF // 2 for r in rows)
    assert rows[1]["byte_start"] == rows[0]["byte_end"]
    assert rows[0]["host_time_s"] == pytest.approx(0.013)


def test_csv_round_trip(tmp_path):
    b, t = timeline(3)
    rows = DF.buffer_table(b, t, 0.0)
    p = os.path.join(tmp_path, "buffers_x.csv")
    DF.write_buffer_csv(p, rows)
    back = DF.read_buffer_csv(p)
    assert [r["byte_end"] for r in back] == [r["byte_end"] for r in rows]
    assert back[2]["host_time_s"] == pytest.approx(rows[2]["host_time_s"], abs=1e-9)


def test_timeline_stats_flags_gap_and_abnormal_lengths_without_sizing_loss():
    b, t = timeline(200, gap_at=100, gap_s=0.050)
    b[150:] -= 100                                         # one short buffer (abnormal, even length)
    rows = DF.buffer_table(b, t, 0.0)
    s = DF.timeline_stats(rows, RATE, BUF, 32)
    assert s["abnormal_lengths"] == [{"seq": 150, "bytes": BUF - 100}]
    assert s["odd_lengths"] == 0 and s["monotonic_time"]
    assert [x["after_seq"] for x in s["suspected_interruptions"]] == [99]
    assert s["gaps_over_queue"] == 0                       # 58 ms gap < 256 ms queue
    assert s["throughput_ratio"] < 1.0
    assert s["envelope_deficit_ms"] == pytest.approx(50.0, abs=0.1)      # host-timing estimate only
    assert s["envelope_deficit_samples_est"] == pytest.approx(51200, abs=100)


def test_timeline_stats_counts_data_after_cancel():
    b, t = timeline(100)                                   # arrivals up to 0.81 s
    s = DF.timeline_stats(DF.buffer_table(b, t, 0.0), RATE, BUF, 32, cancel_s=0.7)
    assert s["buffers_after_cancel"] == int((t > 0.7).sum()) > 0
    assert s["data_after_cancel_s"] == pytest.approx(s["buffers_after_cancel"] * 0.008)
    assert s["throughput_ratio"] == pytest.approx(1.0, abs=1e-9)
    assert s["envelope_deficit_ms"] == pytest.approx(0.0, abs=1e-9)


def test_timeline_stats_counts_odd_lengths():
    b, t = timeline(20)
    b[5:] += 1
    s = DF.timeline_stats(DF.buffer_table(b, t, 0.0), RATE, BUF, 32)
    assert s["odd_lengths"] == 1


def test_start_estimate_recovers_envelope_and_spread():
    b, t = timeline(400)
    rng = np.random.default_rng(1)
    t = t + 0.002 + rng.uniform(0, 0.0006, len(t))         # latency floor 2 ms, jitter <= 0.6 ms
    rows = DF.buffer_table(b, t, 0.0)
    e = DF.start_estimate(rows, RATE)
    assert e["t0_plus_lmin_s"] == pytest.approx(0.010 + 0.002, abs=5e-5)
    assert 0.1 < e["spread_ms"] < 0.6


def test_segment_stats_find_station_and_flag_pinned():
    raw = fm_iq(RATE // 4, 200_000)
    s = DF.segment_stats(raw, RATE, 200_000)
    assert s["carrier_db"] > 20 and abs(s["carrier_peak_offset_hz"] - 200_000) < 25_000
    assert not s["pinned"] and s["clip_frac"] == 0
    pinned = np.full(RATE // 2, 127, np.uint8)
    pinned[1::7] = 128
    assert DF.segment_stats(pinned, RATE, 200_000)["pinned"]


def test_verify_stream_checks_files_hashes_and_station(tmp_path):
    nbuf = 275                                             # 2.2 s at 1.024 MS/s (8 ms buffers)
    raw = fm_iq(nbuf * BUF // 2, 200_000)
    b, t = timeline(nbuf)
    write_run(tmp_path, "ref", raw, b, t)
    sha = DF.sha256_file(os.path.join(tmp_path, "iq_ref.u8"))
    files = {"iq_ref.u8": {"sha256": sha, "bytes": raw.size}}
    v = DF.verify_stream(str(tmp_path), {"label": "ref", "buf_num": 32}, RATE, 200_000, BUF, manifest_files=files)
    assert v["complete_iq_pairs"] and v["whole_buffers"] and v["file_matches_table"]
    assert v["table_contiguous"] and v["table_seq_ordered"]
    assert v["sha256_matches_manifest"] and v["size_matches_manifest"]
    assert len(v["segments"]) == 3 and v["segments"][-1]["samples"] == 204800 and v["summary"]["station_present_all_segments"]
    assert v["summary"]["pinned_segments"] == 0


def test_verify_stream_detects_truncated_file(tmp_path):
    raw = fm_iq(10 * BUF // 2, 200_000)
    b, t = timeline(10)
    write_run(tmp_path, "surv", raw[:-1], b, t)            # one byte missing: incomplete IQ pair
    v = DF.verify_stream(str(tmp_path), {"label": "surv"}, RATE, 200_000, BUF)
    assert not v["complete_iq_pairs"] and not v["file_matches_table"] and not v["whole_buffers"]


def test_load_capture_reads_metadata_and_streams(tmp_path):
    raw = fm_iq(4 * BUF // 2, 200_000)
    b, t = timeline(4)
    write_run(tmp_path, "ref", raw, b, t)
    DF.write_capture_json(os.path.join(tmp_path, "capture.json"), {"streams": [{"label": "ref"}]})
    meta, streams = DF.load_capture(str(tmp_path))
    assert meta["format"] == DF.FORMAT and meta["iq_format"]["dtype"] == "uint8"
    assert streams["ref"]["iq"].size == raw.size and len(streams["ref"]["buffers"]) == 4
    with open(os.path.join(tmp_path, "capture.json"), "w") as f:
        json.dump({"format": "other"}, f)
    with pytest.raises(ValueError):
        DF.load_capture(str(tmp_path))


def test_capture_request_is_bounded():
    assert capture_bytes(RATE, 5) == 2 * 2 * RATE * 5
    plenty = 100 * 2**30
    assert check_capture_request(5, RATE, plenty) == capture_bytes(RATE, 6) + OUTPUT_BYTES_PER_S * 6   # IQ + run files
    for bad in (0, -1, MAX_SECONDS + 1):
        with pytest.raises(SystemExit):
            check_capture_request(bad, RATE, plenty)
    with pytest.raises(SystemExit):
        check_capture_request(15, RATE, MIN_FREE_BYTES + capture_bytes(RATE, 16) + OUTPUT_BYTES_PER_S * 16 - 1)
