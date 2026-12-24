"""Phase 2 Task 6C: continuous-streaming reliability check without storing IQ.

Two modes on the same AsyncStream plumbing (same buffer size/queue as every earlier Delta Box stream):
  rf       real reception (reference station).  Loss is ESTIMATED from the delivered-bytes vs host-time
           deficit; host starvation is inferred from callback gaps longer than the queued buffer time.
  counter  RTL2832U test mode: each byte is an 8-bit counter, so a discontinuity is a MEASURED gap in
           the device's data.  Inside a 512-byte USB packet -> device FIFO overrun (data not fetched in
           time); on a packet boundary -> whole USB packet(s) missing.  Same method as DualRTLDiagnostic.
Per-second aggregates and the callback timeline are kept; no IQ is written.
"""
import time

import numpy as np

from ..streaming.stream import AsyncStream

USB_PACKET = 512


def counter_breaks(buf, expected):
    """Positions in buf where the 8-bit counter breaks, given the value expected at buf[0].
    Returns (positions, next_expected)."""
    a = np.frombuffer(buf, np.uint8)
    pred = np.empty(len(a), np.uint8)
    pred[0] = expected if expected is not None else a[0]
    pred[1:] = a[:-1] + np.uint8(1)
    bad = np.nonzero(a != pred)[0]
    return bad, np.uint8((int(a[-1]) + 1) & 0xFF)


def buffer_stats(buf, carrier_offset_hz, rate, want_carrier):
    a = np.frombuffer(buf, np.uint8)
    i, q = a[0::2].astype(np.float32) - 127.4, a[1::2].astype(np.float32) - 127.4
    mid = np.isin(a[0::2], (127, 128)) & np.isin(a[1::2], (127, 128))
    out = {"rms": float(np.sqrt((i.var() + q.var()) / 2)), "mid_pct": float(100 * mid.mean()),
           "clip_frac": float(np.mean((a == 0) | (a == 255)))}
    if want_carrier:
        x = (i + 1j * q)
        n = 1024
        m = len(x) // n
        s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * n].reshape(m, n) * np.hanning(n), axis=1), axes=1)) ** 2
        p = 10 * np.log10(s.mean(0) + 1e-12)
        f = np.fft.fftshift(np.fft.fftfreq(n, 1 / rate))
        keep = (np.abs(f) > 3_000) & (np.abs(f) < 0.4 * rate)
        win = np.abs(f - carrier_offset_hz) <= 25_000
        out["carrier_db"] = float(p[win].max() - np.median(p[keep]))
    return out


class StatsStream(AsyncStream):
    """AsyncStream that analyses each buffer in the callback instead of keeping it."""

    def __init__(self, dev, max_seconds, mode, carrier_offset_hz=200_000, **kw):
        super().__init__(dev, max_seconds, keep_iq=False, **kw)
        self.mode, self.carrier_offset_hz = mode, carrier_offset_hz
        self.expected = None
        self.breaks = []                 # (buffer index, offset in buffer, absolute byte offset)
        self.per_buf = []                # compact per-buffer stats (rf mode, every RF_EVERY-th buffer)
        self.proc_ms = []                # time spent analysing inside the callback (harness cost)

    RF_EVERY = 4

    def _callback(self, buf, length, ctx):
        k, b0 = self.n_cb, self.bytes
        super()._callback(buf, length, ctx)
        if self.n_cb == k or self.overflow:
            return
        if self.mode != "counter" and k % self.RF_EVERY:
            return
        tp = time.perf_counter()
        import ctypes as C
        raw = C.string_at(buf, length)
        if self.mode == "counter":
            bad, self.expected = counter_breaks(raw, self.expected)
            for off in bad[:64]:
                self.breaks.append((k, int(off), int(b0 + off)))
            if len(bad) > 64:
                self.breaks.append((k, -1, int(len(bad) - 64)))      # overflow marker: count only
        else:
            # every buffer: level stats; one buffer in 32 (~0.13 s at 2.048 MS/s, 16 KiB) also gets the carrier FFT
            self.per_buf.append(dict(buffer_stats(raw, self.carrier_offset_hz, self.rate, want_carrier=(k % 32 == 0)), k=k))
        self.proc_ms.append((time.perf_counter() - tp) * 1e3)


def summarise(st, requested_s, t_start, t_stop, rate, buf_len, buf_num):
    b, t = st.timeline()
    out = {"mode": st.mode, "requested_s": requested_s, "callbacks": int(len(b)), "rc": st.rc, "overflow": st.overflow,
           "wall_s": t_stop - t_start, "bytes": int(st.bytes), "queue_ms": buf_num * buf_len / 2 / rate * 1e3,
           "buffer_ms": buf_len / 2 / rate * 1e3}
    if len(t) > 10:
        span = float(t[-1] - t[0])
        out["first_cb_delay_ms"] = float((t[0] - t_start) * 1e3)
        out["stream_span_s"] = span
        out["expected_bytes_over_span"] = float(span * rate * 2)
        out["delivered_bytes_over_span"] = int(b[-1] - b[0])
        out["count_ratio"] = float((b[-1] - b[0]) / (span * rate * 2))
        out["throughput_ratio_fit"] = st.throughput_ratio()
        gaps = np.diff(t) * 1e3
        out["gap_ms"] = {"median": float(np.median(gaps)), "p99": float(np.percentile(gaps, 99)), "max": float(gaps.max()),
                         "over_2x_buffer": int((gaps > 2 * out["buffer_ms"]).sum()),
                         "over_queue": int((gaps > out["queue_ms"]).sum())}
        out["uniform_buffer_sizes"] = bool(np.all(np.diff(np.concatenate([[0], b])) == buf_len))
    if st.proc_ms:
        out["callback_analysis_ms"] = {"median": float(np.median(st.proc_ms)), "p99": float(np.percentile(st.proc_ms, 99)),
                                       "max": float(max(st.proc_ms)), "analysed_buffers": len(st.proc_ms)}
    if st.mode == "counter":
        inside = [x for x in st.breaks if x[1] > 0 and x[1] % USB_PACKET != 0]
        boundary = [x for x in st.breaks if x[1] >= 0 and x[1] % USB_PACKET == 0]
        extra = sum(x[2] for x in st.breaks if x[1] == -1)
        out["counter"] = {"breaks": len([x for x in st.breaks if x[1] >= 0]) + extra, "inside_packet": len(inside),
                          "packet_boundary": len(boundary), "buffers_with_breaks": len({x[0] for x in st.breaks}),
                          "break_ppm_of_bytes": 1e6 * (len(st.breaks) + extra) / max(st.bytes, 1)}
    else:
        pb = st.per_buf
        if pb:
            rms = np.array([x["rms"] for x in pb])
            car = np.array([x["carrier_db"] for x in pb if "carrier_db" in x])
            out["rf"] = {"rms_median": float(np.median(rms)), "rms_p1": float(np.percentile(rms, 1)),
                         "rms_min": float(rms.min()), "mid_pct_max": float(max(x["mid_pct"] for x in pb)),
                         "pinned_buffers": int(sum(1 for x in pb if x["rms"] < 0.75 and x["mid_pct"] >= 90)),
                         "clip_frac_median": float(np.median([x["clip_frac"] for x in pb])),
                         "carrier_db_median": float(np.median(car)) if len(car) else None,
                         "carrier_db_min": float(car.min()) if len(car) else None,
                         "carrier_checks": int(len(car)), "carrier_below_15db": int((car < 15).sum()) if len(car) else None}
    return out


def per_second(st, t_start):
    """Compact per-second series (bytes per second, rf level) for plots/inspection."""
    b, t = st.timeline()
    if not len(t):
        return []
    sec = ((t - t_start)).astype(int)
    out = []
    for s in range(sec.max() + 1):
        m = sec == s
        row = {"s": s, "callbacks": int(m.sum())}
        if st.mode != "counter" and st.per_buf:
            ks = set(np.nonzero(m)[0].tolist())
            sel = [x for x in st.per_buf if x["k"] in ks]
            if sel:
                row["rms"] = float(np.mean([x["rms"] for x in sel]))
                car = [x["carrier_db"] for x in sel if "carrier_db" in x]
                if car:
                    row["carrier_db"] = float(np.mean(car))
        out.append(row)
    return out


def pick_gain(rows, clip_max=1e-3, tie_db=1.0):
    """Rule fixed BEFORE measuring (Task 6C): among gains whose clip fraction is <= clip_max at every
    measured frequency and that are never pinned, take the one with the highest WORST-CASE
    carrier-to-floor ratio across the reference stations; within tie_db of that, prefer the LOWER gain
    (less overload risk).  rows: [{gain_tenth_db, clip_max, pinned, cfr_min}].  Returns (gain or None, reason)."""
    ok = [r for r in rows if r["clip_max"] <= clip_max and not r["pinned"]]
    if not ok:
        return None, "no gain met the clipping/ADC-floor limits"
    best = max(r["cfr_min"] for r in ok)
    cands = sorted((r for r in ok if r["cfr_min"] >= best - tie_db), key=lambda r: r["gain_tenth_db"])
    return cands[0]["gain_tenth_db"], f"best worst-case CFR {best:.1f} dB; lowest gain within {tie_db} dB of it"
