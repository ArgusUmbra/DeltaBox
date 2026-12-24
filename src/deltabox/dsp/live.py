"""Live synchronisation monitor DSP (Phase 3 Tasks 002D/002E) - portable, data-source agnostic, bounded memory.

IncrementalChannelizer turns raw interleaved uint8 IQ arriving in arbitrary contiguous pieces into channel samples
identical to align.extract_stream(..., dc=DC) over the whole stream: the same float32 conversion (256-entry table),
the same mixer values (the oscillator is periodic in exactly P = rate / gcd(offset, rate) samples, so a P-entry
table reproduces the per-sample formula bit for bit), the same FIR + decimation, with the FIR history carried
internally so raw input need not stay available.  Output goes to a ChanBuf: a bounded sliding buffer addressed
by ABSOLUTE channel-sample index (index 0 = the stream's first sample), so ring-buffer positions never leak into
the synchroniser.  A read below a buffer's valid range raises - stale or missing data are never used silently.

LiveSync feeds two channelizers and drives dsp.causal.CausalSync (the engine the offline replay uses).
Bounded backlog: if the next block is more than max_backlog_s behind the newest common sample, blocks are
abandoned (invalid interval, unlock, forced re-acquisition).  Raw data the source could not deliver (a gap from a
full ring) resets the affected channelizer, is recorded as an event, and the synchroniser skips past it.
"""
import math
import time

import numpy as np
from scipy import signal

from . import align as A, causal as C

DC = 127.4


class ChanBuf:
    """Bounded sliding buffer of channel samples addressed by absolute index."""

    def __init__(self, capacity, dtype=np.complex64):
        self.arr = np.zeros(capacity, dtype)
        self.cap = capacity
        self.base = 0              # absolute index of arr[0]
        self.n = 0                 # absolute index one past the newest sample
        self.valid_from = 0        # oldest absolute index whose content is valid
        self.dropped_protected = 0

    def append(self, y, protect_from=None):
        """Append the next samples.  If the buffer is full the oldest samples are displaced - by default down to
        half capacity, but never past protect_from unless the data cannot fit (then counted in dropped_protected)."""
        m = len(y)
        end = self.n + m
        if end - self.base > self.cap:
            keep_from = end - self.cap // 2
            if protect_from is not None and protect_from < keep_from:
                keep_from = max(protect_from, end - self.cap)
            if protect_from is not None and keep_from > protect_from:
                self.dropped_protected += keep_from - protect_from
            if keep_from >= self.n:                  # nothing old survives; keep the tail of y
                y = y[keep_from - self.n:]
                self.base = self.n = keep_from
                m = len(y)
            else:
                k = keep_from - self.base
                self.arr[:self.n - keep_from] = self.arr[k:self.n - self.base]
                self.base = keep_from
            self.valid_from = max(self.valid_from, keep_from)
        o = self.n - self.base
        self.arr[o:o + m] = y
        self.n += m

    def jump_to(self, abs_index, warmup):
        """Discontinuity: discard buffered content; new samples start at abs_index, valid from abs_index+warmup."""
        self.base = self.n = abs_index
        self.valid_from = abs_index + warmup

    def __len__(self):
        return self.n

    def __getitem__(self, sl):
        a, b = sl.start, sl.stop
        if a < self.valid_from or b > self.n or a > b:
            raise IndexError(f"ChanBuf read [{a},{b}) outside valid [{self.valid_from},{self.n})")
        return self.arr[a - self.base:b - self.base]


class AbsView:
    """Absolute-index view of an array that starts at absolute index `base`."""

    def __init__(self, base, arr):
        self.base, self.arr = base, arr

    def __getitem__(self, sl):
        if sl.start < self.base or sl.stop > self.base + len(self.arr):
            raise IndexError("AbsView read outside window")
        return self.arr[sl.start - self.base:sl.stop - self.base]


def windowed_disc(sbuf, rbuf, fs):
    """Acquisition inputs over [lo, hi) only (bounded): discriminators and their high-passed versions, as
    absolute-index views.  For lo = 0 identical to computing them over the whole stream (causal filters)."""
    def disc(lo, hi):
        out = []
        for buf in (sbuf, rbuf):
            # each stream over the samples it holds in [lo, hi) (the acquisition reads the surveillance
            # discriminator only up to the window end, the reference one up to +search)
            d = A.discriminator(np.asarray(buf[lo:min(hi, buf.n)]), fs)
            out.append((AbsView(lo, d), AbsView(lo, A.highpass(d, fs))))
        (ds, dsh), (dr, drh) = out
        return ds, dr, dsh, drh
    return disc


class IncrementalChannelizer:
    def __init__(self, rate, offset_hz, capacity_s=4.0, dc=DC, max_chunk=1 << 16):
        self.d = A.channel_design(rate)
        self.rate, self.offset, self.dc = rate, offset_hz, dc
        self.dec = self.d.decim
        self.pad = -(-len(self.d.ch_taps) // self.dec) * self.dec
        self.warm_out = len(self.d.ch_taps) // self.dec + 1
        self.lut = (np.arange(256, dtype=np.float32) - np.float32(dc)).astype(np.float32)
        P = rate // math.gcd(int(offset_hz), int(rate)) if float(offset_hz).is_integer() else 0
        self.P = P if 0 < P <= (1 << 20) else 0
        self.max_chunk = max_chunk
        if self.P:
            k = np.arange(self.P, dtype=np.float64)
            tab = np.exp(-2j * np.pi * ((offset_hz * k) % rate) / rate).astype(np.complex64)
            reps = -(-(max_chunk + self.pad + self.P) // self.P) + 1
            self.lo_tiled = np.tile(tab, reps)
        self.buf = ChanBuf(int(capacity_s * self.d.ch_rate))
        self.hist = np.zeros(0, np.uint8)      # last `pad` raw samples (2*pad bytes) before n_raw
        self.n_raw = 0                         # absolute raw sample index of the next input sample
        self.t = {"convert": 0.0, "mix": 0.0, "fir": 0.0}

    def _process(self, raw_bytes, protect_from=None):
        """raw_bytes: contiguous interleaved uint8 continuing at self.n_raw (even length, whole outputs only)."""
        d = self.d
        n_new = len(raw_bytes) // 2
        a = self.n_raw
        s0 = a - len(self.hist) // 2
        t0 = time.perf_counter()
        seg = np.concatenate([self.hist, raw_bytes]) if len(self.hist) else raw_bytes
        x = self.lut[seg].view(np.complex64)
        t1 = time.perf_counter()
        if self.P:
            o = s0 % self.P
            xm = x * self.lo_tiled[o:o + len(x)]
        else:
            n = np.arange(len(x), dtype=np.float64) + s0
            xm = x * np.exp(-2j * np.pi * ((self.offset * n) % d.rate) / d.rate).astype(np.complex64)
        t2 = time.perf_counter()
        y = signal.upfirdn(d.ch_taps, xm, up=1, down=d.decim).astype(np.complex64)
        t3 = time.perf_counter()
        k0 = (a - s0) // self.dec
        m = n_new // self.dec
        self.buf.append(y[k0:k0 + m], protect_from)
        self.n_raw = a + n_new
        keep = min(self.pad, self.n_raw - 0) * 2
        self.hist = seg[len(seg) - keep:].copy() if keep else np.zeros(0, np.uint8)
        self.t["convert"] += t1 - t0
        self.t["mix"] += t2 - t1
        self.t["fir"] += t3 - t2
        return m

    def feed_bytes(self, raw_bytes, protect_from=None):
        """Contiguous continuation (interleaved uint8).  Only whole output samples are consumed; returns the
        number of raw samples consumed (the caller re-offers the remainder)."""
        usable = (len(raw_bytes) // 2) // self.dec * self.dec
        done = 0
        while done < usable:
            n = min(self.max_chunk, usable - done)
            self._process(raw_bytes[2 * done:2 * (done + n)], protect_from)
            done += n
        return done

    def feed_from(self, raw, n_raw_avail, protect_from=None):
        """Convenience for a complete interleaved array: consume raw samples [n_raw, n_raw_avail)."""
        if n_raw_avail > self.n_raw:
            self.feed_bytes(raw[2 * self.n_raw:2 * n_raw_avail], protect_from)

    def reset(self, abs_raw):
        """Raw data missing before abs_raw: restart there (aligned up to whole outputs); no history; the first
        warm_out outputs are filter warm-up and are marked invalid."""
        a = -(-abs_raw // self.dec) * self.dec
        self.n_raw = a
        self.hist = np.zeros(0, np.uint8)
        self.buf.jump_to(a // self.dec, self.warm_out)
        return a


class Hist:
    """Fixed-bin histogram (bounded memory) with max and approximate quantiles."""

    def __init__(self, hi, bins):
        self.edges = np.linspace(0, hi, bins + 1)
        self.c = np.zeros(bins + 1, np.int64)
        self.max, self.n, self.sum = 0.0, 0, 0.0

    def add(self, v):
        self.c[min(int(np.searchsorted(self.edges, v, side="right")) - 1, len(self.c) - 1) if v >= 0 else 0] += 1
        self.max, self.n, self.sum = max(self.max, v), self.n + 1, self.sum + v

    def q(self, p):
        if not self.n:
            return None
        k = int(np.searchsorted(np.cumsum(self.c), p * self.n))
        return float(self.edges[min(k + 1, len(self.edges) - 1)])

    def summary(self):
        return {"n": self.n, "mean": self.sum / self.n if self.n else None, "p50": self.q(0.5), "p99": self.q(0.99),
                "max": self.max if self.n else None}


class LiveSync:
    def __init__(self, rate, offset_hz, block_s=0.05, hist_s=0.5, max_backlog_s=1.0, keep_s=0.2,
                 max_blocks_per_poll=8, buffer_s=4.0, row_sink=None, keep_rows=False, diagnostics=False, **cs_kw):
        self.ch = {lb: IncrementalChannelizer(rate, offset_hz, capacity_s=buffer_s) for lb in ("ref", "surv")}
        d = self.ch["ref"].d
        self.fs = d.ch_rate
        self.warm = len(d.ch_taps) // d.decim + 64
        ext = row_sink

        def sink(row):
            self.record_row(row)
            if ext is not None:
                ext(row)
        self.cs = C.CausalSync(self.fs, block_s, self.warm, self.warm, hist_s=hist_s, raw_per_ch=d.decim,
                               mix_cycles_per_ch=offset_hz / self.fs, diagnostics=diagnostics, row_sink=sink,
                               keep_rows=keep_rows, **cs_kw)
        if max_backlog_s >= buffer_s - 1.0:
            raise ValueError("max_backlog_s must leave >= 1 s of buffer margin (bounded buffers)")
        self.max_backlog, self.keep, self.max_blocks = max_backlog_s, keep_s, max_blocks_per_poll
        self.stop_raw = {"ref": None, "surv": None}
        self.disc = windowed_disc(self.ch["surv"].buf, self.ch["ref"].buf, self.fs)
        self.h_proc, self.h_backlog, self.h_feed = Hist(500.0, 1000), Hist(10.0, 2000), Hist(500.0, 1000)
        self.counts = {"polls": 0, "valid": 0, "skipped_blocks": 0, "gaps": 0, "gap_raw_samples": 0}
        self.gaps = []

    # --- protection of data the synchroniser may still read -------------------------------------------------
    def _protect(self):
        cs = self.cs
        if cs.acq is None:
            lo = cs.disc_window()[0] - 1024
            return lo, lo
        ns, nr, _ = cs.need()
        D = nr - cs.N - cs.M - 256 - cs.p
        return cs.p - 1024, cs.p + D - cs.M - 1024

    def _feed(self, lb, pieces):
        ps, pr = self._protect()
        prot = ps if lb == "surv" else pr
        ch = self.ch[lb]
        for raw in pieces:
            if self.stop_raw[lb] is not None:
                lim = self.stop_raw[lb] - ch.n_raw
                if lim <= 0:
                    break
                raw = raw[:2 * lim]
            ch.feed_bytes(raw, prot)

    def on_gap(self, lb, abs_from, abs_to):
        """Raw samples [abs_from, abs_to) of stream lb were never delivered to the monitor."""
        a = self.ch[lb].reset(abs_to)
        self.counts["gaps"] += 1
        self.counts["gap_raw_samples"] += a - abs_from
        ev = {"type": "monitor_data_gap", "stream": lb, "raw_from": int(abs_from), "raw_to": int(a),
              "raw_samples_not_monitored": int(a - abs_from)}
        self.cs.events.append(ev)
        self.gaps.append(ev)
        cs = self.cs
        sv, rv = self.ch["surv"].buf.valid_from, self.ch["ref"].buf.valid_from
        if cs.acq is None:
            target = max(sv, rv) + cs.M + int(cs.ACQ_PREROLL_S * self.fs) + 64
            cs.skip_to(target, "monitor_data_gap")
        else:
            ns, nr, _ = cs.need()
            D = nr - cs.N - cs.M - 256 - cs.p
            target = max(sv, rv - D + cs.M + 300, cs.p)
            self.counts["skipped_blocks"] += cs.skip_to(target + cs.N - 1, "monitor_data_gap")

    def _guard_overflow(self):
        """Never let the synchroniser read displaced or invalid samples: skip past them, explicitly."""
        cs = self.cs
        sv, rv = self.ch["surv"].buf.valid_from, self.ch["ref"].buf.valid_from
        if cs.acq is None:
            lo = cs.disc_window()[0]
            if lo < max(sv, rv) and cs.pa > 0:
                cs.skip_to(max(sv, rv) + cs.M + int(cs.ACQ_PREROLL_S * self.fs) + 64, "monitor_buffer_overflow")
            return
        ns, nr, _ = cs.need()
        D = nr - cs.N - cs.M - 256 - cs.p
        if cs.p < sv or cs.p + D - cs.M - 300 < rv:
            target = max(sv, rv - D + cs.M + 300)
            self.counts["skipped_blocks"] += cs.skip_to(target + cs.N - 1, "monitor_buffer_overflow")

    def _step_all(self):
        cs = self.cs
        self._guard_overflow()
        s_av, r_av = self.ch["surv"].buf.n, self.ch["ref"].buf.n
        if cs.p is not None:
            backlog = (min(s_av, r_av) - cs.p) / self.fs
            self.h_backlog.add(max(backlog, 0.0))
            if backlog > self.max_backlog:
                self.counts["skipped_blocks"] += cs.skip_to(min(s_av, r_av) - int(self.keep * self.fs), "monitor_backlog")
        steps = 0
        sbuf, rbuf = self.ch["surv"].buf, self.ch["ref"].buf
        while steps < self.max_blocks and cs.step(sbuf, rbuf, s_av, r_av, self.disc):
            steps += 1
        return steps

    def poll_source(self, source):
        """source.read() -> {lb: [("data", bytes_view, ...) | ("gap", abs_from, abs_to), ...]} in order."""
        t0 = time.perf_counter()
        for lb, items in source.read().items():
            for it in items:
                if it[0] == "gap":
                    self.on_gap(lb, it[1], it[2])
                else:
                    self._feed(lb, [it[1]])
        self.h_feed.add((time.perf_counter() - t0) * 1e3)
        source.consumed({lb: self.ch[lb].n_raw for lb in self.ch})
        self.counts["polls"] += 1
        return self._step_all()

    def poll(self, raw, n_raw):
        """Complete-array source (tests, benchmarks): raw {lb: interleaved uint8}, n_raw {lb: samples available}."""
        t0 = time.perf_counter()
        for lb in ("ref", "surv"):
            ch = self.ch[lb]
            lim = n_raw[lb] if self.stop_raw[lb] is None else min(n_raw[lb], self.stop_raw[lb])
            if lim > ch.n_raw:
                self._feed(lb, [raw[lb][2 * ch.n_raw:2 * lim]])
        self.h_feed.add((time.perf_counter() - t0) * 1e3)
        self.counts["polls"] += 1
        return self._step_all()

    def record_row(self, row):
        self.h_proc.add(row["proc_ms"])
        self.counts["valid"] += int(row["valid"])

    def can_advance(self):
        ns, nr, _ = self.cs.need()
        return self.ch["surv"].buf.n >= ns and self.ch["ref"].buf.n >= nr

    def summary(self):
        ev = self.cs.events
        return {"blocks": self.cs.n_rows, "valid_blocks": self.counts["valid"],
                "skipped_blocks": self.counts["skipped_blocks"], "polls": self.counts["polls"],
                "monitor_data_gaps": self.counts["gaps"], "gap_raw_samples": self.counts["gap_raw_samples"],
                "max_backlog_s": self.h_backlog.max, "backlog_s": self.h_backlog.summary(),
                "proc_ms": self.h_proc.summary(), "feed_ms": self.h_feed.summary(),
                "proc_ms_median": self.h_proc.q(0.5), "proc_ms_p99": self.h_proc.q(0.99),
                "buffer_dropped_protected": {lb: self.ch[lb].buf.dropped_protected for lb in self.ch},
                "events": {t: sum(e["type"] == t for e in ev) for t in
                           ("lock", "unlock", "step", "transient", "acquisition_failed", "invalid_interval",
                            "monitor_data_gap")}}
