"""Deterministic simulated IQ content for v5 sessions (no receiver).  Every transfer's bytes are a pure function of
(kind, receiver, transfer index), so a recording can be regenerated exactly for verification:
  tiled:<path>  the bytes of an immutable recorded IQ file (opened read-only, first `tile_bytes`), tiled: byte p of
                the stream is src[p mod N] (N a multiple of the transfer size)
  noise:<seed>  uint8 noise from numpy's PCG64 seeded with (seed, receiver, transfer index)"""
import hashlib

import numpy as np


class Content:
    def __init__(self, spec, buf_len=16384, tile_bytes=8 * 2**20):
        self.spec, self.buf_len = spec, buf_len
        kind, _, arg = spec.partition(":")
        self.kind = kind
        if kind == "tiled":
            n = tile_bytes // buf_len * buf_len
            self.src = np.fromfile(arg, np.uint8, count=n)
            if len(self.src) < n:
                n = len(self.src) // buf_len * buf_len
                self.src = self.src[:n]
            self.src.setflags(write=False)
            self.src_sha256 = hashlib.sha256(self.src.tobytes()).hexdigest()
            self.n = n
        elif kind == "noise":
            self.seed = int(arg or 0)
            self.src_sha256 = None
        else:
            raise ValueError(f"unknown content spec {spec}")

    def chunk(self, rx, k):
        """Bytes of transfer k (absolute bytes [k*buf_len, (k+1)*buf_len)) of receiver rx."""
        if self.kind == "tiled":
            off = (k * self.buf_len) % self.n
            return self.src[off:off + self.buf_len]
        return np.random.default_rng((self.seed, rx, k)).integers(0, 256, self.buf_len, dtype=np.uint8)

    def span(self, rx, b0, b1):
        """Expected bytes [b0, b1) of receiver rx (for verification)."""
        if self.kind == "tiled":
            out = np.empty(b1 - b0, np.uint8)
            pos, o = b0, 0
            while pos < b1:
                i = pos % self.n
                n = min(self.n - i, b1 - pos)
                out[o:o + n] = self.src[i:i + n]
                pos, o = pos + n, o + n
            return out
        k0, k1 = b0 // self.buf_len, (b1 - 1) // self.buf_len
        parts = [self.chunk(rx, k) for k in range(k0, k1 + 1)]
        a = np.concatenate(parts) if len(parts) > 1 else parts[0]
        s = b0 - k0 * self.buf_len
        return a[s:s + (b1 - b0)]

    def describe(self):
        return {"spec": self.spec, "kind": self.kind, "buf_len": self.buf_len,
                "tile_bytes": getattr(self, "n", None), "tile_sha256": self.src_sha256}
