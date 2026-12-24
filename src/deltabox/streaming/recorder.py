"""Bounded-memory streaming IQ recorder (Phase 3 Task 002F).

Replaces the whole-capture RAM buffer for long captures.  The USB callback only copies the delivered bytes into a
fixed, pre-committed ring (one or two memmoves, no allocation, no I/O, no locks) and publishes the new head; a
dedicated writer thread appends ring contents to the file in order, hashing them as they are written.

Absolute byte counters (never ring positions) define everything:
  head  bytes accepted from the callback (written only by the callback thread, published after the copy)
  tail  bytes handed to the OS by the writer (written only by the writer thread, published after the write)
The callback accepts a buffer only if  head + n - tail <= capacity,  so it never overwrites bytes not yet written.
If it would, the buffer is REJECTED (not written, not padded, not replaced): the recording is a contiguous prefix of
the delivered stream, `overflow` records where it stopped, and the caller ends the capture.  A failed write stops the
writer; `failed` records the error and the bytes confirmed written.  Nothing is ever fabricated.

The file is written as <path>.part and renamed to <path> only after a clean drain, flush and fsync with no write
error, so an interrupted recording can never be mistaken for a finished one.
"""
import ctypes as C
import hashlib
import os
import threading
import time

import numpy as np


class RingRecorder:
    def __init__(self, path, capacity_bytes, buf_len=16384, chunk_bytes=1 << 20, poll_s=0.005, opener=None):
        self.cap = -(-int(capacity_bytes) // buf_len) * buf_len       # whole buffers: normal callbacks never wrap
        self.buf_len, self.chunk, self.poll_s = buf_len, chunk_bytes, poll_s
        self.ring = np.zeros(self.cap, np.uint8)
        self.ring.fill(0)                                              # commit every page before streaming
        self.addr = self.ring.ctypes.data
        self.path, self.part = path, path + ".part"
        self.opener = opener or (lambda p: open(p, "wb", buffering=0))
        self.head = 0
        self.tail = 0
        self.max_backlog = 0
        self.overflow = None             # {"at_byte", "length", "backlog"}: first rejected buffer
        self.rejected_bytes = 0
        self.rejected_buffers = 0
        self.failed = None               # writer error text
        self.sha = hashlib.sha256()
        self.writes, self.write_s, self.max_write_ms = 0, 0.0, 0.0
        self.finalized = False
        self._closing = threading.Event()
        self._f = None
        self._thread = None

    # --- producer (USB callback thread) ------------------------------------------------------------------------
    def put(self, buf, n):
        """Copy n bytes from a ctypes pointer into the ring.  Never blocks.  False = rejected (recording ends)."""
        h = self.head
        backlog = h + n - self.tail
        if self.failed is not None or self.overflow is not None or backlog > self.cap:
            if self.overflow is None:
                self.overflow = {"at_byte": int(h), "length": int(n), "backlog": int(backlog),
                                 "writer_failed": self.failed is not None}
            self.rejected_bytes += n
            self.rejected_buffers += 1
            return False
        a = h % self.cap
        k = min(n, self.cap - a)
        src = C.cast(buf, C.c_void_p).value
        C.memmove(self.addr + a, src, k)
        if n > k:
            C.memmove(self.addr, src + k, n - k)
        self.head = h + n                                              # publish only after the copy
        if backlog > self.max_backlog:
            self.max_backlog = backlog
        return True

    def put_array(self, arr):
        """Test/simulation helper: offer a contiguous uint8 array as one callback buffer."""
        a = np.ascontiguousarray(arr, np.uint8)
        return self.put(a.ctypes.data_as(C.POINTER(C.c_ubyte)), len(a))

    # --- absolute-index access for the live monitor producer (same process) ------------------------------------
    def segments(self, w, e):
        """Views of absolute bytes [w, e) (at most two, ring order).  Check intact_from() after copying them."""
        a, n = w % self.cap, e - w
        if a + n <= self.cap:
            return [self.ring[a:a + n]]
        return [self.ring[a:], self.ring[:n - (self.cap - a)]]

    def intact_from(self):
        """Oldest absolute byte guaranteed not overwritten, including by a callback copy in progress (<= buf_len)."""
        return self.head + self.buf_len - self.cap

    # --- writer thread ------------------------------------------------------------------------------------------
    def start(self):
        self._f = self.opener(self.part)
        self._thread = threading.Thread(target=self._run, name=f"writer:{os.path.basename(self.path)}", daemon=True)
        self._thread.start()
        return self

    def _write_all(self, mv):
        done = 0
        while done < len(mv):
            k = self._f.write(mv[done:])
            if not k:
                raise OSError("write returned 0 bytes")
            done += k

    def _run(self):
        try:
            while True:
                h = self.head
                if h > self.tail:
                    a = self.tail % self.cap
                    n = min(h - self.tail, self.cap - a, self.chunk)
                    mv = memoryview(self.ring[a:a + n])
                    t0 = time.perf_counter()
                    self._write_all(mv)
                    dt = time.perf_counter() - t0
                    self.sha.update(mv)
                    self.tail += n                                     # release ring space only after the write
                    self.writes += 1
                    self.write_s += dt
                    if dt * 1e3 > self.max_write_ms:
                        self.max_write_ms = dt * 1e3
                elif self._closing.is_set():
                    break
                else:
                    time.sleep(self.poll_s)
            self._f.flush()
            os.fsync(self._f.fileno())
        except Exception as e:                                         # noqa: BLE001 - recorded, never hidden
            self.failed = f"{type(e).__name__}: {e} (bytes confirmed written: {self.tail})"

    def backlog(self):
        return self.head - self.tail

    def close(self, timeout_s=120.0):
        """Call after the stream has stopped (no further put()).  Drains, fsyncs, closes, renames on success."""
        self._closing.set()
        timed_out = False
        if self._thread is not None:
            self._thread.join(timeout_s)
            timed_out = self._thread.is_alive()
        if not timed_out and self._f is not None:
            try:
                self._f.close()
            except Exception as e:                                     # noqa: BLE001
                self.failed = self.failed or f"close: {type(e).__name__}: {e}"
        clean = not timed_out and self.failed is None and self.tail == self.head
        if clean:
            try:
                os.replace(self.part, self.path)
                self.finalized = True
            except OSError as e:
                self.failed = f"rename: {type(e).__name__}: {e}"
        return dict(self.stats(), writer_timed_out=timed_out)

    def stats(self):
        incomplete = []
        if self.overflow is not None:
            incomplete.append("writer_overflow" if not self.overflow.get("writer_failed") else "writer_failed")
        if self.failed is not None:
            incomplete.append("write_error")
        return {"mode": "stream", "ring_bytes": self.cap, "bytes_accepted": int(self.head),
                "bytes_written": int(self.tail), "unwritten_bytes": int(self.head - self.tail),
                "max_backlog_bytes": int(self.max_backlog), "overflow": self.overflow,
                "rejected_bytes": int(self.rejected_bytes), "rejected_buffers": int(self.rejected_buffers),
                "write_error": self.failed, "writes": self.writes, "write_s_total": self.write_s,
                "max_write_ms": self.max_write_ms,
                "sha256_streamed": self.sha.hexdigest() if self.failed is None else None,
                "file": os.path.basename(self.path if self.finalized else self.part), "finalized": self.finalized,
                "status": "complete" if not incomplete and self.finalized else
                          ("incomplete" if self.failed is None and self.finalized else "failed"),
                "incomplete_reasons": incomplete}
