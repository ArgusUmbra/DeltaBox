"""Continuous async IQ capture with a per-callback arrival timeline.

Every completed USB transfer records (cumulative_bytes_at_end, perf_counter()).
That timeline is what lets later analysis map a sample index to host time
(see dsp/settle.py: sample_time_model).  IQ is kept in RAM for the whole
capture (bounded by max_seconds) and written out by the caller - or, with a
recorder (streaming/recorder.RingRecorder, Task 002F), copied into a bounded
ring that a writer thread streams to disk; the callback never does I/O.

Concurrency: rtlsdr_read_async runs on a dedicated thread; other threads may
call rtlsdr_set_center_freq on the same handle.  librtlsdr has no internal lock;
libusb permits control transfers concurrent with bulk transfers.  Delta Box
issues control calls for one device from one thread only.
"""
import ctypes as C
import threading
import time

import numpy as np

from ..devices.rtlsdr import CB_TYPE


class AsyncStream:
    def __init__(self, dev, max_seconds, buf_len=16384, buf_num=32, keep_iq=True, recorder=None):
        self.dev, self.lib = dev, dev.lib
        self.rate = self.lib.rtlsdr_get_sample_rate(dev.h)
        self.buf_len, self.buf_num = buf_len, buf_num
        self.capacity = int(self.rate * 2 * max_seconds) // buf_len * buf_len + buf_len
        self.keep_iq = keep_iq
        self.rec = recorder
        self.iq = np.empty(self.capacity if keep_iq and recorder is None else 0, np.uint8)
        self.stop_reason = None             # why the callback ended the stream ('capacity', 'recorder')
        self.cb_max_s, self.cb_over_1ms = 0.0, 0
        nmax = self.capacity // buf_len + 16
        self.cb_bytes = np.zeros(nmax, np.int64)
        self.cb_time = np.zeros(nmax, np.float64)
        self.n_cb = 0
        self.bytes = 0
        self.overflow = False
        self.rc = None
        self._cb = CB_TYPE(self._callback)
        self._thread = None
        self.t_start = None

    def _callback(self, buf, length, ctx):
        now = time.perf_counter()
        b = self.bytes
        if b + length > self.capacity or self.n_cb >= len(self.cb_time):
            self.overflow = True
            self.stop_reason = self.stop_reason or "capacity"
            self.lib.rtlsdr_cancel_async(self.dev.h)
            return
        if self.rec is not None:
            if not self.rec.put(buf, length):       # ring full or writer failed: rejected, never padded
                self.overflow = True
                if self.stop_reason is None:
                    self.stop_reason = "recorder"
                    self.lib.rtlsdr_cancel_async(self.dev.h)
                return
        elif self.keep_iq:
            C.memmove(self.iq.ctypes.data + b, buf, length)
        self.bytes = b + length
        self.cb_bytes[self.n_cb] = self.bytes
        self.cb_time[self.n_cb] = now
        self.n_cb += 1
        d = time.perf_counter() - now
        if d > self.cb_max_s:
            self.cb_max_s = d
        if d > 1e-3:
            self.cb_over_1ms += 1

    def _run(self):
        self.rc = self.lib.rtlsdr_read_async(self.dev.h, self._cb, None, self.buf_num, self.buf_len)

    def start(self, wait_first=True, timeout=3.0):
        self.lib.rtlsdr_reset_buffer(self.dev.h)
        self.t_start = time.perf_counter()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if wait_first:
            t_end = time.perf_counter() + timeout
            while self.n_cb == 0 and time.perf_counter() < t_end:
                time.sleep(0.001)
            if self.n_cb == 0:
                raise TimeoutError("no IQ data within timeout")

    def stop(self, timeout=5.0):
        self.lib.rtlsdr_cancel_async(self.dev.h)
        if self._thread:
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError("read_async did not return after cancel")

    def timeline(self):
        n = self.n_cb
        return self.cb_bytes[:n].copy(), self.cb_time[:n].copy()

    def iq_bytes(self):
        return self.iq[:self.bytes]

    def throughput_ratio(self, skip_s=0.5):
        """Delivered/expected bytes from a least-squares fit (DualRTLDiagnostic method)."""
        b, t = self.timeline()
        m = t > t[0] + skip_s if len(t) else t
        if m.sum() < 10:
            return None
        slope = np.polyfit(t[m] - t[m][0], b[m].astype(float), 1)[0]
        return float(slope / (self.rate * 2))
