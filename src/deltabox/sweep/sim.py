"""SIMULATION ONLY (Phase 008J): a synthetic FM band and fake receivers for deterministic tests of the v2 engine.
No hardware is touched and nothing here is evidence about real receivers.

SimLib emulates the two librtlsdr calls the engines use (rtlsdr_set_center_freq / rtlsdr_get_center_freq) with an
injectable fault plan per device and call number:
  "rc_fail"         rc -9 after 15 ms, readback 0, tuner stays on its previous frequency, i2c fault messages
                    (the 008H pattern)
  "stale_silent"    rc 0 and readback = requested, but the tuner stays on its previous frequency
  "readback_wrong"  rc 0, readback = requested + 100 kHz, tuner stays on its previous frequency
  "slow"            the call takes slow_s (default 0.25 s), then succeeds
  "settle_late"     the call succeeds but the RF switches only settle_late_s after it returns
  "deaf"            the call succeeds and the receiver delivers ADC-idle samples from then on
SimStream produces 8-bit IQ in real time for the device's ACTUAL tuning, records the callback timeline like
streaming.AsyncStream, and can drop samples upstream of the counter (host time advances, sample count does not)."""
import threading
import time

import numpy as np

STATIONS = (  # (frequency Hz, amplitude in LSB, FM tone Hz) - a fixed synthetic band
    (88_100_000, 30.0, 700.0), (88_500_000, 9.0, 1100.0), (88_900_000, 22.0, 400.0), (89_300_000, 14.0, 900.0),
    (89_700_000, 26.0, 1300.0), (90_100_000, 11.0, 500.0), (90_500_000, 18.0, 800.0), (90_900_000, 7.0, 1500.0))


class SimLib:
    def __init__(self, faults=None, api_s=0.030, slow_s=0.25, settle_late_s=0.060, start_hz=98_000_000):
        self.faults = faults or {}           # {(h, call_index): kind}
        self.api_s, self.slow_s, self.settle_late_s = api_s, slow_s, settle_late_s
        self.lock = threading.Lock()
        self.calls, self.actual, self.reported, self.switch_at, self.pending = {}, {}, {}, {}, {}
        self.deaf_from, self.start_hz = {}, start_hz
        self.msgs = []

    def tuned(self, h, t):
        with self.lock:
            if h in self.pending and t >= self.switch_at[h]:
                self.actual[h] = self.pending.pop(h)
            return self.actual.get(h, self.start_hz)

    def is_deaf(self, h, t):
        return h in self.deaf_from and t >= self.deaf_from[h]

    def rtlsdr_set_center_freq(self, h, f):
        with self.lock:
            n = self.calls.get(h, 0)
            self.calls[h] = n + 1
            kind = self.faults.get((h, n))
        if kind == "rc_fail":
            time.sleep(0.015)
            with self.lock:
                self.reported[h] = 0
                self.msgs += ["rtlsdr_demod_write_reg failed with -9", "r82xx_write: i2c wr failed=-9 reg=1a len=1",
                              "r82xx_set_freq: failed=-9"]
            return -9
        time.sleep(self.slow_s if kind == "slow" else self.api_s)
        now = time.perf_counter()
        with self.lock:
            if kind == "stale_silent":
                self.reported[h] = f
            elif kind == "readback_wrong":
                self.reported[h] = f + 100_000
            else:
                self.reported[h] = f
                self.pending[h] = f
                self.switch_at[h] = now + (self.settle_late_s if kind == "settle_late" else 0.0)
                if kind == "deaf":
                    self.deaf_from[h] = now
        if kind not in ("stale_silent", "readback_wrong") and kind != "settle_late":
            self.tuned(h, now)
        return 0

    def rtlsdr_get_center_freq(self, h):
        with self.lock:
            return self.reported.get(h, 0)


class SimLog:
    def __init__(self, lib):
        self.lib = lib

    def drain(self):
        with self.lib.lock:
            m, self.lib.msgs = self.lib.msgs, []
        return m


class SimDev:
    def __init__(self, lib, h):
        self.lib, self.h = lib, h


class SimStream:
    """Real-time synthetic IQ for one SimDev, with an AsyncStream-like interface."""

    def __init__(self, dev, rate=1_024_000, buf_len=16384, max_seconds=30.0, noise=2.0, seed=0,
                 drop=None):
        self.dev, self.rate, self.buf_len = dev, rate, buf_len
        self.noise, self.rng = noise, np.random.default_rng(seed)
        self.drop = sorted(drop or [])        # [(stream time s, samples lost upstream)]
        self.max_bytes = int(max_seconds * rate * 2)
        self.chunks, self.cb_bytes, self.cb_time = [], [], []
        self.bytes, self.n_cb, self.overflow, self.rc = 0, 0, False, 0
        self._stop = threading.Event()
        self._t = None
        self.lost_samples = 0

    def _block(self, n0, n, t_host):
        lib, h = self.dev.lib, self.dev.h
        t = (n0 + np.arange(n)) / self.rate
        if lib.is_deaf(h, t_host):
            v = self.rng.choice(np.array([127, 128], np.uint8), 2 * n)
            return v
        fc = lib.tuned(h, t_host)
        x = self.noise * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))
        for fs, amp, tone in STATIONS:
            off = fs - fc
            if abs(off) < 0.45 * self.rate:
                beta = 50_000 / tone
                x += amp * np.exp(1j * (2 * np.pi * off * t + beta * np.sin(2 * np.pi * tone * t)))
        out = np.empty(2 * n, np.uint8)
        out[0::2] = np.clip(np.round(127.5 + x.real), 0, 255)
        out[1::2] = np.clip(np.round(127.5 + x.imag), 0, 255)
        return out

    def _run(self):
        n_s = self.buf_len // 2
        t0 = time.perf_counter() + 0.002
        n = 0
        drops = list(self.drop)
        while not self._stop.is_set() and self.bytes + self.buf_len <= self.max_bytes:
            while drops and (n / self.rate) >= drops[0][0]:
                self.lost_samples += drops.pop(0)[1]
            t_due = t0 + (n + n_s + self.lost_samples) / self.rate
            d = t_due - time.perf_counter()
            if d > 0:
                time.sleep(d)
            blk = self._block(n, n_s, time.perf_counter())
            self.chunks.append(blk)
            n += n_s
            self.bytes += self.buf_len
            self.n_cb += 1
            self.cb_bytes.append(self.bytes)
            self.cb_time.append(t_due + 0.0005)        # ideal USB delivery: no host scheduling jitter in the record
        if self.bytes + self.buf_len > self.max_bytes:
            self.overflow = True

    def start(self):
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        while self.n_cb == 0:
            time.sleep(0.001)

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(5)

    def timeline(self):
        return np.array(self.cb_bytes, np.int64), np.array(self.cb_time, np.float64)

    def iq_bytes(self):
        return np.concatenate(self.chunks) if self.chunks else np.zeros(0, np.uint8)

    def throughput_ratio(self, skip_s=0.5):
        b, t = self.timeline()
        m = t > t[0] + skip_s
        if m.sum() < 2:
            return None
        return float((b[m][-1] - b[m][0]) / 2 / self.rate / (t[m][-1] - t[m][0]))
