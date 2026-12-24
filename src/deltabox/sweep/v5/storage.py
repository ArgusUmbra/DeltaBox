"""Evidence storage for v5 sessions: destination rules, free-space preflight, reserve, throughput test, and the
segment sink with fault injection (simulation and tests only).

Destination rules (validate_destination):
  - the evidence root is REQUIRED; there is no default
  - refused: any path under a configured backup root (default X:\\Backup, the evidence archive)
  - refused: the system drive (the drive holding Windows, normally C:) unless allow_system_drive=True is passed
    explicitly (simulation and tests only; recorded in the session config)
Preflight: free space >= planned bytes + reserve, reserve = max(reserve_floor (3.5 GiB), reserve_fraction (10 %) of
the volume) unless overridden (recorded); a write/fsync throughput test of a file the preflight creates and deletes."""
import errno
import hashlib
import os
import shutil
import time

DEFAULT_BACKUP_ROOTS = (r"X:\Backup",)
RESERVE_FLOOR = int(3.5 * 2**30)
RESERVE_FRACTION = 0.10
MIN_THROUGHPUT_FACTOR = 3.0


class StorageError(Exception):
    pass


def _norm(p):
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def system_drive():
    return os.environ.get("SystemDrive", "C:").upper()


def validate_destination(root, backup_roots=DEFAULT_BACKUP_ROOTS, allow_system_drive=False):
    if not root:
        raise StorageError("evidence root is required (no default destination)")
    r = _norm(root)
    for b in backup_roots:
        nb = _norm(b)
        if r == nb or r.startswith(nb + os.sep):
            raise StorageError(f"refused: {root} is under the backup/evidence archive {b}")
    drive = os.path.splitdrive(os.path.abspath(root))[0].upper()
    if drive == system_drive() and not allow_system_drive:
        raise StorageError(f"refused: {root} is on the system drive {drive}; pass allow_system_drive for simulation only")
    return {"root": os.path.abspath(root), "drive": drive, "system_drive": drive == system_drive(),
            "allow_system_drive": bool(allow_system_drive), "backup_roots": list(backup_roots)}


def reserve_bytes(root, floor=RESERVE_FLOOR, fraction=RESERVE_FRACTION, override=None):
    if override is not None:
        return int(override)
    total = shutil.disk_usage(_existing(root)).total
    return int(max(floor, fraction * total))


def _existing(p):
    p = os.path.abspath(p)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    return p


def throughput_test(root, nbytes=256 * 2**20, block=4 * 2**20):
    """Write nbytes (fsync) to a file this test creates, then delete only that file.  Returns MB/s and worst block."""
    os.makedirs(root, exist_ok=True)
    p = os.path.join(root, f".v5_preflight_{os.getpid()}_{time.time_ns()}.bin")
    buf = os.urandom(block)
    worst, t0 = 0.0, time.perf_counter()
    try:
        with open(p, "xb") as f:
            done = 0
            while done < nbytes:
                t = time.perf_counter()
                f.write(buf[:min(block, nbytes - done)])
                done += min(block, nbytes - done)
                worst = max(worst, time.perf_counter() - t)
            f.flush()
            t = time.perf_counter()
            os.fsync(f.fileno())
            fs = time.perf_counter() - t
        dt = time.perf_counter() - t0
    finally:
        if os.path.exists(p):
            os.remove(p)
    return {"bytes": nbytes, "seconds": dt, "mb_per_s": nbytes / dt / 1e6, "worst_block_s": worst, "fsync_s": fs}


def preflight(root, planned_bytes, data_rate_bps, reserve_override=None, test_bytes=256 * 2**20):
    free = shutil.disk_usage(_existing(root)).free
    res = reserve_bytes(root, override=reserve_override)
    tp = throughput_test(root, test_bytes) if test_bytes else None
    need_mbps = MIN_THROUGHPUT_FACTOR * data_rate_bps / 1e6
    out = {"free_bytes": free, "reserve_bytes": res, "reserve_override": reserve_override, "planned_bytes": int(planned_bytes),
           "space_ok": free >= planned_bytes + res, "throughput": tp, "required_mb_per_s": need_mbps,
           "throughput_ok": tp is None or tp["mb_per_s"] >= need_mbps}
    out["ok"] = out["space_ok"] and out["throughput_ok"]
    return out


def device_wait(budget, n):
    """Simulated removable-drive model shared by every sink of one recorder (budget["model"]): a sustained write
    rate for the whole device (dev_mbps), periodic flash-management stalls (stall_every_s / stall_s), and a removal
    at disconnect_after_s (every later open/write raises OSError ENODEV, as a vanished volume does).  Simulation and
    tests only; returns the seconds slept."""
    m = budget.get("model") if budget else None
    if not m:
        return 0.0
    now = time.perf_counter()
    t0 = m.setdefault("_t0", now)
    if m.get("disconnect_after_s") is not None and (m.get("_gone") or now - t0 >= m["disconnect_after_s"]):
        m["_gone"] = True
        raise OSError(errno.ENODEV, "recording drive removed (simulated)")
    slept = 0.0
    if m.get("stall_every_s"):
        nxt = m.setdefault("_next_stall", t0 + m["stall_every_s"])
        if now >= nxt:
            time.sleep(m["stall_s"])
            slept += m["stall_s"]
            m["_next_stall"] = time.perf_counter() + m["stall_every_s"]
    if m.get("dev_mbps"):
        busy = max(time.perf_counter(), m.get("_busy_until", 0.0)) + n / (m["dev_mbps"] * 1e6)
        m["_busy_until"] = busy
        d = busy - time.perf_counter()
        if d > 0:
            time.sleep(d)
            slept += d
    return slept


class SegmentSink:
    """One open segment file: written as NAME.partial, sealed by flush + fsync + rename + read-only.
    Fault injection (simulation/tests only): delay_s per write, or mbps (a sustained write-throughput cap: each write
    takes at least len / mbps) for slow storage; enospc_after total bytes across all sinks sharing the same `budget`
    dict (raises OSError ENOSPC like a full volume)."""

    def __init__(self, path, delay_s=0.0, budget=None, mbps=None):
        self.path, self.partial = path, path + ".partial"
        self.delay_s, self.budget, self.mbps = delay_s, budget, mbps
        if budget and (budget.get("model") or {}).get("_gone"):
            raise OSError(errno.ENODEV, "recording drive removed (simulated)")
        self.f = open(self.partial, "xb")
        self.h = hashlib.sha256()
        self.n = 0

    def write(self, data):
        mv = memoryview(data)
        if self.budget is not None and self.budget.get("enospc_after") is not None:
            left = self.budget["enospc_after"] - self.budget.get("written", 0)
            if len(mv) > left:
                if left > 0:
                    self._write(mv[:left])
                raise OSError(errno.ENOSPC, "No space left on device (injected)")
        self._write(mv)

    def _write(self, mv):
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.mbps:
            time.sleep(len(mv) / (self.mbps * 1e6))
        device_wait(self.budget, len(mv))
        self.f.write(mv)
        self.h.update(mv)
        self.n += len(mv)
        if self.budget is not None:
            self.budget["written"] = self.budget.get("written", 0) + len(mv)

    def seal(self):
        self.f.flush()
        t = time.perf_counter()
        os.fsync(self.f.fileno())
        fs = time.perf_counter() - t
        self.f.close()
        os.replace(self.partial, self.path)
        os.chmod(self.path, 0o444)
        return {"sha256": self.h.hexdigest(), "bytes": self.n, "fsync_ms": fs * 1e3}

    def abandon(self):
        """Close without sealing (crash-like stop): the .partial file stays for recover.py."""
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
        except OSError:
            pass
        try:
            self.f.close()
        except OSError:
            pass
        return {"partial": self.partial, "bytes": self.n, "sha256_so_far": self.h.hexdigest()}
