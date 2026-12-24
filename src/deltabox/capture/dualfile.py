"""Dual-receiver IQ capture: on-disk format, per-buffer tables and offline verification.

Portable by design: numpy + the standard library only (no ctypes, no Windows APIs), so a later
DSP/synchronisation engine on any platform can read a capture from its files alone.

Files in results/raw/<run_id>/ (all written once, then made read-only by Run.finalize):
  capture.json          format description + per-stream acquisition metadata (this module's schema)
  iq_<label>.u8         raw RTL2832U output exactly as delivered: uint8, interleaved I,Q,I,Q,...
                        (offset binary, mid-scale ~127.4); never trimmed, padded or repaired
  buffers_<label>.csv   one row per delivered USB buffer, in delivery order:
                        seq, host_time_s, bytes, byte_start, byte_end, sample_start, sample_end
  manifest.json         run provenance (config, argv, DLL identity, sha256 of every file)

Sample indices are LOGICAL: the count of samples delivered to the host.  Samples the dongle
dropped before USB (FIFO overrun) are invisible here, so sample_start is not an ADC sample
counter.  host_time_s is the host's monotonic clock (perf_counter) at the callback, relative to
the capture epoch; it is a USB *arrival* time, not an ADC sampling time.
"""
import csv
import hashlib
import json
import os

import numpy as np

FORMAT = "deltabox-dual-iq/1"
BUFFER_FIELDS = ("seq", "host_time_s", "bytes", "byte_start", "byte_end", "sample_start", "sample_end")
PINNED_RMS, PINNED_MID_PCT, PINNED_UNIQUE = 0.75, 90.0, 6         # ADC-floor rule, as benchmarks/trigger.health
STATION_MIN_DB = 15.0                                              # Task 6C: reference carrier never below 15 dB


def buffer_table(cb_bytes, cb_time, epoch):
    """Per-buffer rows from an AsyncStream timeline (cumulative bytes at end of each callback, arrival time)."""
    cb_bytes = np.asarray(cb_bytes, np.int64)
    starts = np.concatenate([[0], cb_bytes[:-1]])
    return [{"seq": k, "host_time_s": float(t - epoch), "bytes": int(e - s), "byte_start": int(s), "byte_end": int(e),
             "sample_start": int(s // 2), "sample_end": int(e // 2)}
            for k, (s, e, t) in enumerate(zip(starts, cb_bytes, cb_time))]


def write_buffer_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BUFFER_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: (f"{r[k]:.9f}" if k == "host_time_s" else r[k]) for k in BUFFER_FIELDS})


def read_buffer_csv(path):
    with open(path, newline="") as f:
        return [{k: (float(v) if k == "host_time_s" else int(v)) for k, v in r.items()} for r in csv.DictReader(f)]


def timeline_stats(rows, rate, buf_len, buf_num, cancel_s=None, skip_s=0.5):
    """Host-timing diagnostics of one stream.  Gaps are SUSPECTED interruptions only: host timing
    cannot prove or size sample loss (the dongle can drop data without any host-visible gap).
    Throughput is the least-squares slope of delivered bytes vs arrival time after skip_s (as
    AsyncStream.throughput_ratio), up to cancel_s if given; first-to-last-callback ratios are biased by
    single late callbacks at either end and are reported only as 'throughput_ratio_endpoints'.
    envelope_deficit_ms: rise of the minimum-latency envelope (arrival - sample_end/rate) from the first
    to the last skip_s of the stream - a host-timing ESTIMATE of samples not delivered, +- delivery jitter."""
    n = len(rows)
    out = {"callbacks": n, "bytes": rows[-1]["byte_end"] if n else 0, "buffer_ms": buf_len / 2 / rate * 1e3,
           "queue_ms": buf_num * buf_len / 2 / rate * 1e3}
    if not n:
        return out
    lens = np.array([r["bytes"] for r in rows])
    t = np.array([r["host_time_s"] for r in rows])
    out["abnormal_lengths"] = [{"seq": int(k), "bytes": int(lens[k])} for k in np.nonzero(lens != buf_len)[0][:100]]
    out["odd_lengths"] = int((lens % 2).sum())
    out["monotonic_time"] = bool(np.all(np.diff(t) >= 0))
    out["first_callback_s"], out["last_callback_s"] = float(t[0]), float(t[-1])
    if n > 10:
        span = float(t[-1] - t[0])
        delivered = int(rows[-1]["byte_end"] - rows[0]["byte_end"])
        out["callback_span_s"] = span
        out["throughput_ratio_endpoints"] = delivered / (span * rate * 2)
        out["expected_samples_over_span"] = span * rate
        out["delivered_samples_over_span"] = delivered // 2
        b = np.array([r["byte_end"] for r in rows], float)
        m = (t > t[0] + skip_s) & ((t <= cancel_s) if cancel_s is not None else True)
        out["throughput_ratio"] = (float(np.polyfit(t[m] - t[m][0], b[m], 1)[0] / (rate * 2))
                                   if m.sum() >= 10 else None)                 # host-clock ESTIMATE
        off = t - b / 2 / rate
        head, tail = off[t <= t[0] + skip_s], off[t >= t[-1] - skip_s]
        out["envelope_deficit_ms"] = float((tail.min() - head.min()) * 1e3)
        out["envelope_deficit_samples_est"] = int(round((tail.min() - head.min()) * rate))
        out["envelope_jitter_ms"] = float((np.median(off) - off.min()) * 1e3)
        if cancel_s is not None:
            after = t > cancel_s
            out["buffers_after_cancel"] = int(after.sum())
            out["data_after_cancel_s"] = float(after.sum() * buf_len / 2 / rate)
        gaps = np.diff(t) * 1e3
        out["gap_ms"] = {"median": float(np.median(gaps)), "p99": float(np.percentile(gaps, 99)), "max": float(gaps.max())}
        big = np.nonzero(gaps > 2 * out["buffer_ms"])[0]
        out["suspected_interruptions"] = [{"after_seq": int(k), "gap_ms": float(gaps[k]),
                                           "host_time_s": float(t[k])} for k in big[:100]]
        out["gaps_over_queue"] = int((gaps > out["queue_ms"]).sum())
    return out


def start_estimate(rows, rate):
    """Estimated host time at which logical sample 0 was produced, from the minimum-latency envelope
    (as dsp/settle.TimeModel): min over buffers of (arrival - sample_end/rate) = t0 + L_min.
    L_min (USB/driver latency, >= 0) is unknown, so the estimate is LATE by L_min; 'spread_ms' is
    how far typical buffers sit above the envelope (delivery jitter)."""
    t = np.array([r["host_time_s"] for r in rows])
    n_end = np.array([r["sample_end"] for r in rows], float)
    off = t - n_end / rate
    return {"t0_plus_lmin_s": float(off.min()), "spread_ms": float((np.median(off) - off.min()) * 1e3),
            "envelope_drift_ms": float((off[len(off) // 2:].min() - off[:len(off) // 2].min()) * 1e3) if len(off) > 20 else None}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def spectrum_db(raw, rate, nfft=1024):
    a = np.asarray(raw).astype(np.float32) - 127.4
    x = a[0::2] + 1j * a[1::2]
    m = len(x) // nfft
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    return np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate)), 10 * np.log10(s.mean(0) + 1e-12)


def segment_stats(raw, rate, station_offset_hz, tol_hz=25_000):
    """Gross level/health of one IQ segment: RMS per component, clipping, mid-scale pinning, and the
    station carrier (strongest bin within +-tol of the expected offset, dB over the spectral median)."""
    a = np.asarray(raw)
    i, q = a[0::2].astype(np.float64), a[1::2].astype(np.float64)
    mid = np.isin(a[0::2], (127, 128)) & np.isin(a[1::2], (127, 128))
    rms = float((i.std() + q.std()) / 2)
    f, p = spectrum_db(a, rate)
    win = np.abs(f - station_offset_hz) <= tol_hz
    keep = (np.abs(f) > 3_000) & (np.abs(f) < 0.4 * rate)
    k = np.argmax(np.where(win, p, -np.inf))
    out = {"samples": int(len(i)), "mean_i": float(i.mean()), "mean_q": float(q.mean()), "rms": rms,
           "clip_frac": float(np.mean((a == 0) | (a == 255))), "mid_pct": float(100 * mid.mean()),
           "unique_values": int(len(np.unique(a))),
           "carrier_db": float(p[k] - np.median(p[keep])), "carrier_peak_offset_hz": float(f[k])}
    out["pinned"] = bool(rms < PINNED_RMS and out["mid_pct"] >= PINNED_MID_PCT and out["unique_values"] <= PINNED_UNIQUE)
    return out


def verify_stream(run_dir, stream, rate, station_offset_hz, buf_len, segment_s=1.0, manifest_files=None):
    """Offline checks of one recorded stream against its own buffer table and the manifest."""
    label = stream["label"]
    iq_path = os.path.join(run_dir, f"iq_{label}.u8")
    rows = read_buffer_csv(os.path.join(run_dir, f"buffers_{label}.csv"))
    size = os.path.getsize(iq_path)
    out = {"label": label, "file_bytes": size, "complete_iq_pairs": size % 2 == 0,
           "whole_buffers": size % buf_len == 0, "samples": size // 2,
           "table_bytes": rows[-1]["byte_end"] if rows else 0,
           "table_contiguous": all(r["byte_start"] == (rows[k - 1]["byte_end"] if k else 0) for k, r in enumerate(rows)),
           "table_seq_ordered": [r["seq"] for r in rows] == list(range(len(rows))),
           "sha256": sha256_file(iq_path)}
    out["file_matches_table"] = out["table_bytes"] == size
    if manifest_files is not None:
        rec = manifest_files.get(f"iq_{label}.u8", {})
        out["sha256_matches_manifest"] = rec.get("sha256") == out["sha256"]
        out["size_matches_manifest"] = rec.get("bytes") == size
    out["timing"] = timeline_stats(rows, rate, buf_len, stream.get("buf_num", 32), cancel_s=stream.get("cancel_call_s"))
    out["start_estimate"] = start_estimate(rows, rate) if rows else None
    raw = np.memmap(iq_path, np.uint8, "r")
    seg = int(segment_s * rate) * 2
    starts = list(range(0, size - seg + 1, seg))
    tail0 = starts[-1] + seg if starts else 0
    if size - tail0 >= seg // 10:                          # trailing partial segment >= 0.1 x segment_s
        starts.append(tail0)
    segs = [dict(segment_stats(raw[s:s + seg], rate, station_offset_hz), start_sample=s // 2) for s in starts]
    out["segments"] = segs
    if segs:
        out["summary"] = {"rms_min": min(s["rms"] for s in segs), "rms_max": max(s["rms"] for s in segs),
                          "clip_frac_max": max(s["clip_frac"] for s in segs),
                          "carrier_db_min": min(s["carrier_db"] for s in segs),
                          "carrier_peak_offset_hz": sorted(s["carrier_peak_offset_hz"] for s in segs)[len(segs) // 2],
                          "pinned_segments": sum(s["pinned"] for s in segs),
                          "station_present_all_segments": all(s["carrier_db"] >= STATION_MIN_DB for s in segs)}
    del raw
    return out


def write_capture_json(path, meta):
    meta = dict(meta, format=FORMAT, iq_format={
        "dtype": "uint8", "layout": "interleaved I,Q", "offset": 127.4,
        "note": "raw RTL2832U samples as delivered; no trimming, padding, resampling or loss repair"})
    with open(path, "w") as f:
        json.dump(meta, f, indent=1, default=str)


def load_capture(run_dir):
    """Portable reader: capture metadata, plus per-stream memmapped IQ and buffer table."""
    with open(os.path.join(run_dir, "capture.json")) as f:
        meta = json.load(f)
    if meta.get("format") != FORMAT:
        raise ValueError(f"unexpected capture format {meta.get('format')!r}")
    streams = {}
    for s in meta["streams"]:
        lb = s["label"]
        streams[lb] = {"meta": s, "iq": np.memmap(os.path.join(run_dir, f"iq_{lb}.u8"), np.uint8, "r"),
                       "buffers": read_buffer_csv(os.path.join(run_dir, f"buffers_{lb}.csv"))}
    return meta, streams
