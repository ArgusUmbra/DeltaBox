"""Shared-memory layout of a v5 session: one status block, per receiver an IQ byte ring and a callback timeline ring,
a slot ring and a window ring.  All sizes are fixed at session start, so memory does not grow with session length.

Single writer per ring (the acquisition process).  Readers keep their own positions; the RECORDER's positions are
published in the status block and gate the writer: a write that would bring unread data above HIGH_WATER of a ring's
capacity is refused and the acquisition stops under an explicit failure state (never an overwrite of unrecorded
data).  The monitor is not a gating reader: it checks after each copy that what it read was not overwritten, and
reports a window it could not read in time (never silently).

Counters are float64 in the status block (exact for integers below 2**53, i.e. far beyond any session).  Writers
store data first and publish the counter after it."""
import numpy as np
from multiprocessing import shared_memory

HIGH_WATER = 0.90

TL_DTYPE = np.dtype([("bytes", "<i8"), ("t", "<f8"), ("t_ideal", "<f8")])
SLOT_DTYPE = np.dtype([("seq", "<i8"), ("cycle", "<i8"), ("seq_in_cycle", "<i4"), ("pass", "<i4"), ("pos_index", "<i4"),
                       ("window", "<i8"), ("window_in_cycle", "<i4"), ("rx", "<i4"), ("freq_hz", "<i8"),
                       ("center_hz", "<i8"), ("offset_hz", "<i8"), ("t_sched", "<f8"), ("t_start", "<f8"),
                       ("t_end", "<f8"), ("lateness_ms", "<f8"), ("window_first", "<i1")])
WIN_DTYPE = np.dtype([("window", "<i8"), ("cycle", "<i8"), ("window_in_cycle", "<i4"), ("rx", "<i4"),
                      ("center_hz", "<i8"), ("first_seq", "<i8"), ("n_slots", "<i4"), ("driver_status", "<i4"),
                      ("attempts", "<i4"), ("ready_at", "<f8"), ("readback_hz", "<i8"), ("t_window_end", "<f8"),
                      ("finalize_ms", "<f8")])
DRIVER_CODES = {"OK": 0, "FAILED": 1, "NEVER_COMPLETED": 2}
DRIVER_NAMES = {v: k for k, v in DRIVER_CODES.items()}

# session states (status["state"]); >= 100 are failure states
STATES = {"INIT": 0, "RUNNING": 1, "STOPPING": 2, "ACQ_STOPPED": 3, "PRIMARY_SEALED": 4, "DONE": 5,
          "FAIL_RECORDER_BACKPRESSURE": 101, "FAIL_DISK_FULL": 102, "FAIL_LOW_SPACE": 103, "FAIL_RECORDER_DIED": 104,
          "FAIL_ACQUISITION_DIED": 105, "FAIL_ENGINE_ABORT": 106, "FAIL_FORCED_SHUTDOWN": 107, "FAIL_WRITE_ERROR": 108,
          "FAIL_STORAGE_LOST": 109, "FAIL_RECEIVER_LOST": 110, "FAIL_RECEIVER_STALLED": 111,
          "FAIL_RECORDER_DRAIN_TIMEOUT": 112}
STATE_NAMES = {v: k for k, v in STATES.items()}

GLOBAL_FIELDS = ["state", "fail_code", "stop_request", "acq_started", "acq_done", "windows_written", "slots_written",
                 "end_windows", "end_slots", "acq_hb", "rec_hb", "mon_hb", "sup_hb", "rec_slots", "rec_done",
                 "mon_windows_done", "mon_drain_ack", "mon_incarnation", "t0_engine",
                 # acquisition-process instrumentation (P0)
                 "probe_n", "probe_max_ms", "probe_over_1ms", "probe_over_2ms", "probe_over_5ms", "probe_over_10ms",
                 "hook_ms_max", "hook_ms_sum", "lateness_ms_max", "lateness_over_2ms", "lateness_over_5ms",
                 "lateness_over_10ms", "failed_windows", "abort_code", "slots_refused",
                 # recorder instrumentation (P1)
                 "rec_segments_sealed", "rec_write_ms_max", "rec_fsync_ms_max", "rec_fill_max", "rec_mbps_min",
                 "rec_disk_free", "mon_lag_windows_max", "journal_lost", "stall_watchdog_s_max"]
RX_FIELDS = ["w_bytes", "w_cb", "rec_bytes", "rec_cb", "sealed_bytes", "sealed_cb", "cb_body_ms_max", "cb_body_over_1ms",
             "lost_transfers", "refused_transfers", "fill_max", "stopped", "stream_rc", "stream_ended_unexpectedly"]


def status_index(n_rx):
    idx = {f: i for i, f in enumerate(GLOBAL_FIELDS)}
    base = len(GLOBAL_FIELDS)
    for r in range(n_rx):
        for j, f in enumerate(RX_FIELDS):
            idx[f"{f}_{r}"] = base + r * len(RX_FIELDS) + j
    return idx, base + n_rx * len(RX_FIELDS)


class Layout:
    """Creates (create=True, supervisor) or attaches (children) every block of a session."""

    def __init__(self, prefix, n_rx=2, iq_ring_bytes=64 * 2**20, buf_len=16384, tl_ring=2**18, slot_ring=2**14,
                 win_ring=2**12, create=False):
        assert iq_ring_bytes % buf_len == 0, "IQ ring must hold whole transfers"
        self.prefix, self.n_rx, self.buf_len = prefix, n_rx, buf_len
        self.iq_cap, self.tl_cap, self.slot_cap, self.win_cap = iq_ring_bytes, tl_ring, slot_ring, win_ring
        self.idx, n_status = status_index(n_rx)
        self._blocks = []

        def block(name, nbytes):
            if create:                                     # new blocks are zero-filled by the OS
                b = shared_memory.SharedMemory(name=f"{prefix}_{name}", create=True, size=nbytes)
            else:
                b = shared_memory.SharedMemory(name=f"{prefix}_{name}")
            self._blocks.append(b)
            return b

        s = block("status", 8 * n_status)
        self.status = np.ndarray((n_status,), np.float64, s.buf)
        if create:
            self.status[:] = 0.0
        self.iq, self.tl = [], []
        for r in range(n_rx):
            self.iq.append(np.ndarray((iq_ring_bytes,), np.uint8, block(f"iq{r}", iq_ring_bytes).buf))
            self.tl.append(np.ndarray((tl_ring,), TL_DTYPE, block(f"tl{r}", tl_ring * TL_DTYPE.itemsize).buf))
        self.slots = np.ndarray((slot_ring,), SLOT_DTYPE, block("slots", slot_ring * SLOT_DTYPE.itemsize).buf)
        self.wins = np.ndarray((win_ring,), WIN_DTYPE, block("wins", win_ring * WIN_DTYPE.itemsize).buf)

    def config(self):
        return {"prefix": self.prefix, "n_rx": self.n_rx, "iq_ring_bytes": self.iq_cap, "buf_len": self.buf_len,
                "tl_ring": self.tl_cap, "slot_ring": self.slot_cap, "win_ring": self.win_cap}

    @classmethod
    def attach(cls, cfg):
        return cls(cfg["prefix"], cfg["n_rx"], cfg["iq_ring_bytes"], cfg["buf_len"], cfg["tl_ring"], cfg["slot_ring"],
                   cfg["win_ring"], create=False)

    # ------------------------------------------------------------------ status helpers
    def get(self, f):
        return self.status[self.idx[f]]

    def set(self, f, v):
        self.status[self.idx[f]] = v

    def add(self, f, v=1.0):
        self.status[self.idx[f]] += v

    def maxset(self, f, v):
        i = self.idx[f]
        if v > self.status[i]:
            self.status[i] = v

    def fail(self, state):
        """First failure wins; also requests the stop."""
        if self.get("fail_code") == 0:
            self.set("fail_code", STATES[state])
        self.set("stop_request", 1)

    # ------------------------------------------------------------------ ring reads (copies)
    def iq_read(self, r, b0, b1):
        """Copy of absolute bytes [b0, b1) of receiver r's stream, or None if not (or no longer) resident."""
        cap = self.iq_cap
        w = int(self.get(f"w_bytes_{r}"))
        if b0 < 0 or b1 > w or b0 < w - cap or b1 - b0 > cap:
            return None
        i = b0 % cap
        n = b1 - b0
        out = self.iq[r][i:i + n].copy() if i + n <= cap else np.concatenate([self.iq[r][i:], self.iq[r][:n - (cap - i)]])
        if b0 < int(self.get(f"w_bytes_{r}")) - cap:          # overwritten while copying
            return None
        return out

    def tl_read(self, r, c0, c1):
        """Copy of callbacks [c0, c1) of receiver r's timeline (absolute indices), or None if not resident."""
        cap = self.tl_cap
        w = int(self.get(f"w_cb_{r}"))
        if c0 < 0 or c1 > w or c0 < w - cap:
            return None
        i, n = c0 % cap, c1 - c0
        out = self.tl[r][i:i + n].copy() if i + n <= cap else np.concatenate([self.tl[r][i:], self.tl[r][:n - (cap - i)]])
        if c0 < int(self.get(f"w_cb_{r}")) - cap:
            return None
        return out

    def close(self, unlink=False):
        self.status = self.slots = self.wins = None          # drop the numpy views before closing the buffers
        self.iq, self.tl = [], []
        for b in self._blocks:
            try:
                b.close()
                if unlink:
                    b.unlink()
            except Exception:
                pass
        self._blocks = []
