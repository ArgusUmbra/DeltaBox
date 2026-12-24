"""Slot scheduling for the v5 acquisition engine, scheduler_v4 (Phase 009T; the Windows fallback path).  scheduler_v3
and acquisition.v1 are unchanged.

wait_until is scheduler_v3.wait_until itself (re-exported, not copied): one coarse sleep to 1.5 ms before the slot,
then time.sleep(0) until the slot; lateness is measured by the caller exactly as before.
New: the scheduling thread's priority, per session config "scheduler_priority":
  "above_normal"  (default, candidate B) THREAD_PRIORITY_ABOVE_NORMAL (+1) on the CALLING thread only
  "normal"        (candidate A fallback) THREAD_PRIORITY_NORMAL - nothing is changed
apply() reads the priority before, sets it, and reads it back; a failed call or a read-back mismatch raises (fail
closed: the session does not run with an unknown priority).  restore() puts the original value back and verifies
it; it is idempotent, so callers may run it on every exit path.  The process priority class is never touched and
REALTIME / TIME_CRITICAL levels are not available here.
009R.1 / 009S evidence (software only): B had no slot over 1.5 ms up to ~84 % CPU utilisation with >= 1 idle core;
under full CPU oversubscription (more CPU-bound threads than logical CPUs) both A and B failed the timing criteria.
Extreme CPU contention is NOT supported: check headroom first (scripts/cpu_headroom.py, advisory)."""
import ctypes
import os
import threading
from ctypes import wintypes

from .scheduler_v3 import FINAL_S, wait_until  # noqa: F401  (the unchanged scheduler_v3/1 wait)

VERSION = "scheduler_v4/1"
WAIT = "scheduler_v3/1"
MODES = {"above_normal": 1, "normal": 0}
DEFAULT = "above_normal"
THREAD_PRIORITY_ERROR_RETURN = 0x7FFFFFFF
_state = threading.local()


class _K32:
    def __init__(self):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentThread.argtypes, k.GetCurrentThread.restype = [], wintypes.HANDLE
        k.GetThreadPriority.argtypes, k.GetThreadPriority.restype = [wintypes.HANDLE], ctypes.c_int
        k.SetThreadPriority.argtypes, k.SetThreadPriority.restype = [wintypes.HANDLE, ctypes.c_int], wintypes.BOOL
        self.k = k

    def get(self):
        p = self.k.GetThreadPriority(self.k.GetCurrentThread())
        if p == THREAD_PRIORITY_ERROR_RETURN:
            raise OSError(ctypes.get_last_error(), "GetThreadPriority failed")
        return p

    def set(self, prio):
        if not self.k.SetThreadPriority(self.k.GetCurrentThread(), prio):
            raise OSError(ctypes.get_last_error(), f"SetThreadPriority({prio}) failed")
        got = self.get()
        if got != prio:
            raise OSError(0, f"SetThreadPriority({prio}) read back {got}")
        return got


def apply(mode=DEFAULT):
    """Set the calling thread's scheduling priority for `mode`; -> record {mode, before, applied, ...}."""
    if mode not in MODES:
        raise ValueError(f"scheduler_priority must be one of {sorted(MODES)}, not {mode!r}")
    if getattr(_state, "rec", None) is not None:
        raise RuntimeError("scheduler priority already applied on this thread")
    rec = {"scheduler": VERSION, "wait": WAIT, "mode": mode, "thread": threading.current_thread().name}
    if os.name != "nt":
        if mode != "normal":
            raise OSError(0, "thread priority elevation is implemented for Windows only")
        rec.update(before=None, applied=None, platform=os.name)
        _state.rec = rec
        return dict(rec)
    k = _K32()
    rec["before"] = k.get()
    target = MODES[mode]
    rec["applied"] = k.set(target) if rec["before"] != target else k.get()
    _state.rec, _state.k = rec, k
    return dict(rec)


def restore():
    """Restore the calling thread's priority if apply() changed it; -> record, or None if nothing to restore."""
    rec = getattr(_state, "rec", None)
    if rec is None:
        return None
    _state.rec = None
    if rec.get("before") is not None and rec["applied"] != rec["before"]:
        rec["restored"] = _state.k.set(rec["before"])
    else:
        rec["restored"] = rec.get("before")
    return dict(rec)
