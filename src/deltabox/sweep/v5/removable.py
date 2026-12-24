"""Removable recording storage for v5: ordinary USB thumb drives and microSD cards in USB readers (an external SSD
is not required).  The user never has to type a drive letter or a path.

discover()            every mounted volume, described (letter, label, filesystem, serial, size, free, drive type, bus)
                      and classified compatible / not, with reasons.  Never compatible: the system drive; any volume
                      holding a configured evidence archive (X:\\Backup); read-only, network, optical or RAM drives;
                      filesystems other than exFAT / NTFS / FAT32 (FAT32 is accepted: v5 segment files are ~123 MB,
                      far below its 4 GiB file limit)
choose()              one compatible volume -> it; the remembered preferred volume (matched by volume serial, not by
                      letter) if present; otherwise the caller's chooser (e.g. a numbered prompt) picks one
Preferences           the remembered choice (serial + label), a small JSON in the user's profile; optional
sustained_write_test  writes at least `seconds` of data in 1 MiB blocks with an fsync every 8 MiB, deletes its own file,
                      and reports sustained MB/s, p99 and worst single-call latency ("stalls"); judged against the
                      session's data rate and the shared-memory ring's headroom (how long a stall the recorder can
                      absorb without stopping acquisition)
VolumeWatch           is the recording volume still there (path exists, same serial)?  A missing volume ->
                      FAIL_STORAGE_LOST (recorder and supervisor); a fallback note goes to the system drive
session_folder()      <volume>\\DeltaBox\\sessions\\<YYYY-MM-DD>\\ (the session directory is created inside it)
All Windows calls are read-only queries (GetLogicalDriveStringsW, GetDriveTypeW, GetVolumeInformationW,
GetDiskFreeSpaceExW, IOCTL_STORAGE_QUERY_PROPERTY with zero access rights).  A provider can be injected for tests."""
import ctypes as C
import datetime as dt
import json
import os
import time

DRIVE_TYPES = {0: "UNKNOWN", 1: "NO_ROOT", 2: "REMOVABLE", 3: "FIXED", 4: "REMOTE", 5: "CDROM", 6: "RAMDISK"}
BUS_TYPES = {0: "Unknown", 1: "Scsi", 2: "Atapi", 3: "Ata", 4: "1394", 5: "Ssa", 6: "Fibre", 7: "Usb", 8: "RAID",
             9: "iScsi", 10: "Sas", 11: "Sata", 12: "Sd", 13: "Mmc", 14: "Virtual", 15: "FileBackedVirtual",
             16: "Spaces", 17: "Nvme", 18: "SCM", 19: "Ufs"}
FILESYSTEMS = ("EXFAT", "NTFS", "FAT32")
EVIDENCE_ARCHIVES = (r"X:\Backup",)
MIN_FREE_BYTES = 2 * 2**30


def _windows_volumes():                                   # pragma: no cover - exercised on Windows hosts only
    k = C.windll.kernel32
    buf = C.create_unicode_buffer(512)
    k.GetLogicalDriveStringsW(512, buf)
    roots = [r for r in buf[:].split("\x00") if r]
    out = []
    for root in roots:
        dtype = DRIVE_TYPES.get(k.GetDriveTypeW(root), "UNKNOWN")
        label, fsname = C.create_unicode_buffer(261), C.create_unicode_buffer(261)
        serial, maxlen, flags = C.c_uint32(), C.c_uint32(), C.c_uint32()
        ok = k.GetVolumeInformationW(root, label, 261, C.byref(serial), C.byref(maxlen), C.byref(flags), fsname, 261)
        free, total, tfree = C.c_ulonglong(), C.c_ulonglong(), C.c_ulonglong()
        k.GetDiskFreeSpaceExW(root, C.byref(free), C.byref(total), C.byref(tfree))
        out.append({"root": root, "letter": root[:2].upper(), "drive_type": dtype, "label": label.value if ok else "",
                    "filesystem": fsname.value.upper() if ok else "", "serial": f"{serial.value:08X}" if ok else None,
                    "read_only": bool(ok and flags.value & 0x00080000), "total_bytes": total.value,
                    "free_bytes": free.value, "bus": _bus_type(root[:2]), "mounted": bool(ok)})
    return out


def _bus_type(letter):                                    # pragma: no cover - Windows only
    """IOCTL_STORAGE_QUERY_PROPERTY (StorageDeviceProperty) on \\\\.\\X: opened with zero access rights."""
    k = C.windll.kernel32
    k.CreateFileW.restype = C.c_void_p                    # a HANDLE is pointer-sized
    k.DeviceIoControl.argtypes = [C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32,
                                  C.POINTER(C.c_uint32), C.c_void_p]
    k.CloseHandle.argtypes = [C.c_void_p]
    h = k.CreateFileW(f"\\\\.\\{letter}", 0, 3, None, 3, 0, None)
    if h is None or h == C.c_void_p(-1).value:
        return "Unknown"
    try:
        query = (C.c_uint32 * 3)(0, 0, 0)                 # PropertyId=StorageDeviceProperty, QueryType=Standard
        out = (C.c_ubyte * 1024)()
        got = C.c_uint32()
        if not k.DeviceIoControl(h, 0x002D1400, C.byref(query), 12, C.byref(out), 1024, C.byref(got), None):
            return "Unknown"
        bus = int.from_bytes(bytes(out[28:32]), "little")  # STORAGE_DEVICE_DESCRIPTOR.BusType
        return BUS_TYPES.get(bus, f"Bus{bus}")
    finally:
        k.CloseHandle(h)


def _system_letter():
    return os.environ.get("SystemDrive", "C:").upper()


def classify(v, evidence_archives=EVIDENCE_ARCHIVES, min_free=MIN_FREE_BYTES):
    reasons = []
    if not v.get("mounted", True):
        reasons.append("not mounted / not ready")
    if v["letter"] == _system_letter():
        reasons.append("system drive")
    for a in evidence_archives:
        if os.path.splitdrive(a)[0].upper() == v["letter"] and v.get("archive_present", os.path.isdir(a)):
            reasons.append(f"holds the evidence archive {a}")
    if v["drive_type"] not in ("REMOVABLE", "FIXED"):
        reasons.append(f"drive type {v['drive_type']}")
    if v["drive_type"] == "FIXED" and v.get("bus") not in ("Usb", "Sd", "Mmc"):
        reasons.append(f"internal fixed disk (bus {v.get('bus')})")
    if v.get("read_only"):
        reasons.append("read-only")
    if v.get("filesystem") not in FILESYSTEMS:
        reasons.append(f"filesystem {v.get('filesystem') or 'unknown'}")
    if v.get("free_bytes", 0) < min_free:
        reasons.append(f"free {v.get('free_bytes', 0) / 2**30:.2f} GiB < {min_free / 2**30:.0f} GiB")
    return dict(v, compatible=not reasons, reasons=reasons,
                kind=("microSD/SD" if v.get("bus") in ("Sd", "Mmc") else "USB removable" if v["drive_type"] == "REMOVABLE"
                      else "USB disk" if v.get("bus") == "Usb" else "internal or other disk"))


def discover(provider=None, evidence_archives=EVIDENCE_ARCHIVES, min_free=MIN_FREE_BYTES):
    vols = (provider or _windows_volumes)()
    return [classify(v, evidence_archives, min_free) for v in vols]


class Preferences:
    def __init__(self, path=None):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        self.path = path or os.path.join(base, "DeltaBox", "v5_storage.json")

    def load(self):
        try:
            return json.load(open(self.path, encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def remember(self, v):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        d = self.load()
        d["preferred"] = {"serial": v["serial"], "label": v["label"], "remembered_utc": dt.datetime.now(dt.timezone.utc).isoformat()}
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(self.path + ".tmp", self.path)


def choose(volumes, prefs=None, chooser=None):
    """-> (volume, how).  how: ONLY_ONE | PREFERRED | CHOSEN.  Raises LookupError if nothing compatible."""
    ok = [v for v in volumes if v["compatible"]]
    if not ok:
        raise LookupError("no compatible recording drive: insert a USB thumb drive or microSD card reader "
                          "(the system drive and the evidence archive are never used)")
    pref = (prefs.load().get("preferred") if prefs else None) or {}
    for v in ok:
        if pref.get("serial") and v["serial"] == pref["serial"]:
            return v, "PREFERRED"
    if len(ok) == 1:
        return ok[0], "ONLY_ONE"
    if chooser is None:
        raise LookupError("several compatible drives; a choice is needed: " + ", ".join(f"{v['label'] or '(no label)'} "
                                                                                       f"({v['letter']})" for v in ok))
    return chooser(ok), "CHOSEN"


def session_folder(volume_root, now=None):
    d = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%d")
    return os.path.join(volume_root, "DeltaBox", "sessions", d)


def sustained_write_test(folder, seconds=20.0, block=2**20, fsync_every=8, max_bytes=None, sink_factory=None):
    """Write for `seconds` (or max_bytes), fsync every `fsync_every` blocks; one test file, deleted afterwards."""
    os.makedirs(folder, exist_ok=True)
    p = os.path.join(folder, f".dbx_write_test_{os.getpid()}_{time.time_ns()}.bin")
    data = os.urandom(block)
    lat, n, t0 = [], 0, time.perf_counter()
    try:
        with open(p, "xb") as f:
            w = sink_factory(f) if sink_factory else f
            i = 0
            while time.perf_counter() - t0 < seconds and (max_bytes is None or n < max_bytes):
                t = time.perf_counter()
                w.write(data)
                i += 1
                if i % fsync_every == 0:
                    f.flush()
                    os.fsync(f.fileno())
                lat.append(time.perf_counter() - t)
                n += block
            f.flush()
            os.fsync(f.fileno())
        dt_s = time.perf_counter() - t0
    finally:
        if os.path.exists(p):
            os.remove(p)
    lat.sort()
    return {"bytes": n, "seconds": dt_s, "mb_per_s": n / dt_s / 1e6, "calls": len(lat),
            "p50_ms": 1e3 * lat[len(lat) // 2] if lat else None, "p99_ms": 1e3 * lat[int(0.99 * (len(lat) - 1))] if lat else None,
            "max_stall_ms": 1e3 * lat[-1] if lat else None, "stalls_over_250ms": sum(1 for x in lat if x > 0.25)}


def judge_write_test(t, data_rate_bps, ring_headroom_s, factor=1.25):
    """Sustained rate >= factor x the session's write rate AND the worst stall < half the ring headroom.
    factor 1.25 (advanced setting): an ordinary USB 2.0 thumb drive (~6 MB/s) must qualify for the ~4.5 MB/s write
    load; stalls are absorbed by the shared-memory ring, so the rate margin only has to keep the backlog draining."""
    need = factor * data_rate_bps / 1e6
    ok_rate = t["mb_per_s"] >= need
    ok_stall = t["max_stall_ms"] is not None and t["max_stall_ms"] / 1e3 < ring_headroom_s / 2
    return {"required_mb_per_s": need, "rate_ok": ok_rate, "stall_ok": ok_stall,
            "ring_headroom_s": ring_headroom_s, "ok": ok_rate and ok_stall,
            "verdict": "OK" if ok_rate and ok_stall else ("TOO_SLOW" if not ok_rate else "STALLS_TOO_LONG")}


class VolumeWatch:
    """Is the recording volume still present with the same serial?  provider(letter) -> serial or None."""

    def __init__(self, root, serial, provider=None):
        self.root, self.serial = root, serial
        self.provider = provider or _serial_of

    def present(self):
        if not os.path.exists(self.root):
            return False
        if self.serial is None:
            return True
        return self.provider(os.path.splitdrive(os.path.abspath(self.root))[0] + "\\") == self.serial


def _serial_of(root):                                     # pragma: no cover - Windows only
    k = C.windll.kernel32
    serial = C.c_uint32()
    ok = k.GetVolumeInformationW(root, None, 0, C.byref(serial), None, None, None, 0)
    return f"{serial.value:08X}" if ok else None


# representative removable-media write profiles for simulation (storage.SegmentSink device model); NOT measurements
PROFILES = {
    "usb2_thumb_slow": {"dev_mbps": 6.0, "stall_every_s": 15.0, "stall_s": 0.75,
                        "note": "cheap USB 2.0 thumb drive: ~6 MB/s sustained, periodic 0.75 s flash-management stalls"},
    "microsd_uhs1_reader": {"dev_mbps": 12.0, "stall_every_s": 20.0, "stall_s": 1.5,
                            "note": "microSD (UHS-I, class 10) in a USB reader: ~12 MB/s, 1.5 s stalls"},
    "usb3_thumb": {"dev_mbps": 40.0, "stall_every_s": 30.0, "stall_s": 0.4,
                   "note": "USB 3 thumb drive: ~40 MB/s, short stalls"},
    "too_slow_card": {"dev_mbps": 3.0, "stall_every_s": 10.0, "stall_s": 2.0,
                      "note": "worn / slow card: below the 4.1 MB/s IQ rate -> must fail explicitly"},
    "long_stall": {"dev_mbps": 12.0, "stall_every_s": 40.0, "stall_s": 45.0,
                   "note": "a 45 s stall: longer than the 32 s ring headroom -> backpressure stop, nothing lost"},
}


# ---------------------------------------------------------------------------------------------- drive qualification
def qualify_drive(volume_root, test_bytes=None, seg_bytes=122_880_000, block=2**20, fsync_every=8,
                  reserve_bytes=512 * 2**20, write_rate_bps=4.55e6, ring_headroom_s=29.5, sink_factory=None,
                  window_s=5.0, seed=20261104, volume_serial=None):
    """Non-destructive qualification of a recording volume (009A).  Writes ONLY inside a new, uniquely named folder
    <volume>/DeltaBox/_qualification/<utc>_<pid>/ that it creates (refuses if it exists), never touches anything
    else, and removes exactly the files it created.
      1 space: test size = test_bytes or min(4 GiB, 25 % of free); refused (nothing written) unless
        free - test size >= reserve_bytes
      2 write: recorder-like files of seg_bytes, 1 MiB writes, fsync every 8 MiB; per-call latency; throughput per
        window_s window (thermal throttling); content = seeded pseudo-random blocks (not compressible, position-unique)
      3 read back: every file re-read and compared with its sha256 and with the regenerated pattern (detects a drive
        that acknowledges more capacity than it stores, within the tested size)
      4 clean up: delete the files it created (by recorded name), then its folder and the _qualification folder if
        empty; the volume's top-level entries (name, size, mtime) must be unchanged apart from DeltaBox
    Judgement (thresholds are advanced settings): sustained rate INCLUDING stalls >= 1.25 x write_rate_bps (minimum)
    and >= 1.5 x recommended; longest stall <= min(10 s, ring_headroom_s / 2); read-back exact; slowest window >= 0.8
    x first-third median (throttling).  Disconnect detection cannot be automated non-destructively: it is a separate
    operator step (procedure in the 009A storage audit)."""
    import hashlib
    import shutil
    import numpy as np
    vr = os.path.abspath(volume_root)
    top_before = _top_listing(vr)
    free0 = shutil.disk_usage(vr).free
    size = int(test_bytes if test_bytes is not None else min(4 * 2**30, 0.25 * free0))
    size = max(block, size // block * block)
    res = {"volume_root": vr, "volume_serial": volume_serial, "free_before": free0, "test_bytes": size,
           "reserve_bytes": reserve_bytes}
    if free0 - size < reserve_bytes:
        res.update(verdict="REFUSED_INSUFFICIENT_SPACE", written=0)
        return res
    base = os.path.join(vr, "DeltaBox", "_qualification")
    d = os.path.join(base, dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"_{os.getpid()}")
    os.makedirs(d, exist_ok=False)
    res["test_dir"] = d
    rng_block = lambda i: np.random.default_rng((seed, i)).integers(0, 256, block, dtype=np.uint8).tobytes()
    created, lat, win, shas = [], [], [], {}
    t0 = time.perf_counter()
    w_t, w_b, n, i = t0, 0, 0, 0
    try:
        while n < size:
            name = f"qual_{len(created):04d}.bin"
            p = os.path.join(d, name)
            created.append(p)
            h = hashlib.sha256()
            with open(p, "xb") as f:
                sink = sink_factory(f) if sink_factory else f
                k = 0
                while k < seg_bytes and n < size:
                    data = rng_block(i)
                    t = time.perf_counter()
                    sink.write(data)
                    if (i + 1) % fsync_every == 0:
                        f.flush()
                        os.fsync(f.fileno())
                    lat.append(time.perf_counter() - t)
                    h.update(data)
                    n += block
                    k += block
                    i += 1
                    w_b += block
                    if time.perf_counter() - w_t >= window_s:
                        win.append(w_b / (time.perf_counter() - w_t) / 1e6)
                        w_t, w_b = time.perf_counter(), 0
                f.flush()
                os.fsync(f.fileno())
            shas[p] = h.hexdigest()
        t_w = time.perf_counter() - t0
        # read back (OS cache may serve recent blocks; the files are larger than typical caches only when big
        # enough, so the read-back is reported with its cache caveat)
        rb_ok, j = True, 0
        for p in created:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(block), b""):
                    if chunk != rng_block(j):
                        rb_ok = False
                    h.update(chunk)
                    j += 1
            rb_ok &= h.hexdigest() == shas[p]
    finally:
        for p in created:
            if os.path.exists(p):
                os.remove(p)
        for q in (d, base, os.path.join(vr, "DeltaBox")):
            try:
                os.rmdir(q)                               # only if empty: never removes anything else
            except OSError:
                pass
    lat.sort()
    first = sorted(win[: max(1, len(win) // 3)])
    res.update({
        "written": n, "write_seconds": t_w, "mb_per_s_including_stalls": n / t_w / 1e6,
        "latency_ms": {"p50": 1e3 * lat[len(lat) // 2], "p99": 1e3 * lat[int(0.99 * (len(lat) - 1))],
                       "p999": 1e3 * lat[int(0.999 * (len(lat) - 1))], "max": 1e3 * lat[-1]},
        "stalls": {"over_250ms": sum(x > 0.25 for x in lat), "over_1s": sum(x > 1 for x in lat), "over_5s": sum(x > 5 for x in lat)},
        "window_mb_per_s": {"n": len(win), "min": min(win) if win else None, "first_third_median": first[len(first) // 2] if win else None},
        "readback_exact": rb_ok, "files_created": len(created), "files_left": sum(os.path.exists(p) for p in created),
        "test_dir_removed": not os.path.exists(d), "top_level_unchanged": _top_listing(vr) == top_before})
    need, rec = 1.25 * write_rate_bps / 1e6, 1.5 * write_rate_bps / 1e6
    stall_lim = min(10.0, ring_headroom_s / 2)
    thr = res["window_mb_per_s"]
    throttle_ok = not win or thr["min"] >= 0.8 * thr["first_third_median"]
    checks = {"rate_minimum": res["mb_per_s_including_stalls"] >= need, "rate_recommended": res["mb_per_s_including_stalls"] >= rec,
              "stall": res["latency_ms"]["max"] / 1e3 <= stall_lim, "readback": rb_ok, "throttling": throttle_ok,
              "cleanup": res["files_left"] == 0 and res["top_level_unchanged"]}
    res["thresholds"] = {"rate_minimum_mb_per_s": need, "rate_recommended_mb_per_s": rec, "stall_limit_s": stall_lim}
    res["checks"] = checks
    ok = all(v for k, v in checks.items() if k != "rate_recommended")
    res["verdict"] = ("QUALIFIED" if ok and checks["rate_recommended"] else "QUALIFIED_MARGINAL" if ok else "NOT_QUALIFIED")
    return res


def _top_listing(root):
    out = {}
    for e in os.scandir(root):
        if e.name == "DeltaBox":
            continue
        try:
            stt = e.stat()
            out[e.name] = (e.is_dir(), stt.st_size if not e.is_dir() else None, int(stt.st_mtime))
        except OSError:
            out[e.name] = None
    return out
