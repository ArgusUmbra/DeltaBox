"""v5 recorder process (P1): drains the shared-memory rings into primary evidence segments.

Per receiver r, segment n (seg_bytes of IQ, a whole number of transfers; the timeline segment holds exactly the
callbacks of those bytes):
    primary/iq_r{r}_s{n:05d}.u8      raw u8 IQ, bytes [n*seg_bytes, (n+1)*seg_bytes) of the stream
    primary/tl_r{r}_s{n:05d}.bin     callback timeline records (int64 bytes_after, float64 t_host, float64 t_ideal)
plus primary/slots_s{m:05d}.jsonl and primary/windows_s{m:05d}.jsonl (engine slot and window records).
Each file is written as NAME.partial, then flush + fsync + rename + read-only, then one SEGMENT_SEALED journal entry
(sha256, bytes, ranges, write/fsync times, throughput) in journal_recorder.jsonl (fsync per entry).

Never silent:
  - the recorder's read positions gate the acquisition writer (shm.HIGH_WATER): if the recorder falls behind,
    acquisition stops under FAIL_RECORDER_BACKPRESSURE before any unrecorded byte could be overwritten
  - free-space guard: when the free space would fall below the reserve after the open segments plus one more, the
    session is stopped under FAIL_LOW_SPACE while the reserve still holds everything left in the rings
  - a write error (ENOSPC or other) stops acquisition (FAIL_DISK_FULL / FAIL_WRITE_ERROR); the open segments are
    abandoned as .partial (recover.py) and every byte range that could not be written is journalled as
    PRIMARY_NOT_RECORDED
Simulation only: sim_discard_verified deletes a sealed segment after its bytes were verified equal to the
deterministic simulated content (journalled with its sha256), two segments behind the newest, so long simulated
sessions fit the disk.  It is refused for any non-simulated source."""
import errno
import json
import os
import shutil
import time

import numpy as np

from . import shm as SH
from .journal import Journal
from .source_sim import Content
from .storage import SegmentSink

VERSION = "v5_recorder/0.1"
SLOT_FIELDS = list(SH.SLOT_DTYPE.names)
WIN_FIELDS = list(SH.WIN_DTYPE.names)


def _rows_json(arr, fields):
    out = []
    for e in arr:
        d = {}
        for f in fields:
            v = e[f].item()
            d[f] = v
        out.append(json.dumps(d))
    return "\n".join(out) + "\n" if out else ""


class _RxState:
    def __init__(self, r):
        self.r, self.seg, self.iq, self.tl = r, 0, None, None
        self.seg_byte0, self.seg_cb0 = 0, 0
        self.write_s, self.t_open = 0.0, None
        self.t_first = None


def main(cfg):
    L = SH.Layout.attach(cfg["layout"])
    st, ix = L.status, L.idx
    root = cfg["session_dir"]
    pdir = os.path.join(root, "primary")
    os.makedirs(pdir, exist_ok=True)
    J = Journal(os.path.join(root, "journal_recorder.jsonl"), "recorder")
    faults = cfg.get("faults") or {}
    budget = {}
    if faults.get("enospc_after_bytes") is not None:
        budget["enospc_after"] = faults["enospc_after_bytes"]
    if cfg.get("storage_model"):
        budget["model"] = dict(cfg["storage_model"])       # simulated removable drive (storage.device_wait)
    budget = budget or None
    delay = faults.get("recorder_write_delay_s", 0.0)
    mbps = faults.get("recorder_write_mbps")
    kill_at = faults.get("recorder_kill_after_s")
    discard = bool(cfg.get("sim_discard_verified"))
    content = Content(cfg["content"], L.buf_len, cfg.get("tile_bytes", 8 * 2**20)) if discard else None
    seg_bytes, buf_len = cfg["seg_bytes"], L.buf_len
    seg_cb = seg_bytes // buf_len
    reserve = cfg["reserve_bytes"]
    rx = [_RxState(r) for r in range(L.n_rx)]
    slot_f = win_f = None
    slot_seg = win_seg = 0
    slot_n = win_n = 0
    rec_windows = 0
    sealed_hist = {r: [] for r in range(L.n_rx)}
    failed = False
    t_start = time.perf_counter()
    _jw = J.write

    def _jsafe(event, **f):                               # the journal lives on the recording drive: if the drive is
        try:                                              # gone, the failure is kept in shared memory (journal_lost)
            return _jw(event, **f)                        # and reported by the supervisor's fallback note
        except (OSError, ValueError):
            st[ix["journal_lost"]] = 1
            return None
    J.write = _jsafe
    J.write("RECORDER_START", version=VERSION, seg_bytes=seg_bytes, reserve_bytes=reserve, sim_discard_verified=discard,
            pid=os.getpid())

    def open_seg(s):
        s.iq = SegmentSink(os.path.join(pdir, f"iq_r{s.r}_s{s.seg:05d}.u8"), delay, budget, mbps)
        s.tl = SegmentSink(os.path.join(pdir, f"tl_r{s.r}_s{s.seg:05d}.bin"), 0.0, budget)
        s.seg_byte0, s.seg_cb0 = s.seg * seg_bytes, s.seg * seg_cb
        s.write_s, s.t_open, s.t_first = 0.0, time.perf_counter(), None

    def seal_seg(s, final=False):
        a = s.iq.seal()
        b = s.tl.seal()
        st[ix[f"sealed_bytes_{s.r}"]] = s.seg_byte0 + a["bytes"]
        st[ix[f"sealed_cb_{s.r}"]] = s.seg_cb0 + b["bytes"] // SH.TL_DTYPE.itemsize
        mbps = a["bytes"] / s.write_s / 1e6 if s.write_s > 0 else None
        J.write("SEGMENT_SEALED", rx=s.r, segment=s.seg, final=final,
                iq={"file": os.path.basename(s.iq.path), "bytes": a["bytes"], "sha256": a["sha256"], "byte0": s.seg_byte0,
                    "byte1": s.seg_byte0 + a["bytes"]},
                tl={"file": os.path.basename(s.tl.path), "records": b["bytes"] // SH.TL_DTYPE.itemsize,
                    "sha256": b["sha256"], "cb0": s.seg_cb0, "cb1": s.seg_cb0 + b["bytes"] // SH.TL_DTYPE.itemsize},
                write_s=s.write_s, fsync_ms=a["fsync_ms"] + b["fsync_ms"], write_mb_per_s=mbps,
                wall_s=time.perf_counter() - s.t_open)
        st[ix["rec_segments_sealed"]] += 1
        st[ix["rec_fsync_ms_max"]] = max(st[ix["rec_fsync_ms_max"]], a["fsync_ms"] + b["fsync_ms"])
        if mbps is not None and a["bytes"] >= seg_bytes // 2:
            cur = st[ix["rec_mbps_min"]]
            st[ix["rec_mbps_min"]] = mbps if cur == 0 else min(cur, mbps)
        sealed_hist[s.r].append((s.seg, s.iq.path, s.tl.path, s.seg_byte0, a["bytes"], a["sha256"]))
        if discard:
            _discard_old(s.r)
        s.iq = s.tl = None
        s.seg += 1

    def _discard_old(r):
        while len(sealed_hist[r]) > 2:
            seg, p, ptl, b0, n, sha = sealed_hist[r].pop(0)
            data = np.fromfile(p, np.uint8)
            ok = len(data) == n and np.array_equal(data, content.span(r, b0, b0 + n))
            if ok:
                os.chmod(p, 0o666)
                os.remove(p)
                J.write("SEGMENT_DISCARDED_SIM_VERIFIED", rx=r, segment=seg, file=os.path.basename(p), sha256=sha,
                        bytes=n, note="simulation only: bytes verified equal to the deterministic content, then deleted")
            else:
                J.write("SEGMENT_DISCARD_REFUSED_MISMATCH", rx=r, segment=seg, file=os.path.basename(p))

    def rotate_slots():
        nonlocal slot_f, slot_seg, slot_n
        if slot_f is not None:
            a = slot_f.seal()
            J.write("SLOTS_SEALED", segment=slot_seg, file=os.path.basename(slot_f.path), sha256=a["sha256"], bytes=a["bytes"],
                    rows=slot_n)
            slot_seg += 1
        slot_f, slot_n = None, 0

    def rotate_wins():
        nonlocal win_f, win_seg, win_n
        if win_f is not None:
            a = win_f.seal()
            J.write("WINDOWS_SEALED", segment=win_seg, file=os.path.basename(win_f.path), sha256=a["sha256"],
                    bytes=a["bytes"], rows=win_n)
            win_seg += 1
        win_f, win_n = None, 0

    def write_err(e, where):
        nonlocal failed
        failed = True
        en, we = getattr(e, "errno", None), getattr(e, "winerror", None)
        lost = en in (errno.ENODEV, errno.ENOENT, errno.ENXIO, errno.EIO) or we in (2, 3, 21, 31, 1117, 1167)
        L.fail("FAIL_DISK_FULL" if en == errno.ENOSPC else "FAIL_STORAGE_LOST" if lost else "FAIL_WRITE_ERROR")
        J.write("WRITE_ERROR", where=where, errno=getattr(e, "errno", None), error=str(e))

    def drain(s):
        """Move [rec, written) of receiver s into its open segment(s); seal each segment once both its bytes and its
        callbacks are complete.  The writer publishes w_bytes before w_cb, so the timeline may lag by one callback."""
        r, moved = s.r, False
        w, wc = int(st[ix[f"w_bytes_{r}"]]), int(st[ix[f"w_cb_{r}"]])
        rb, rc = int(st[ix[f"rec_bytes_{r}"]]), int(st[ix[f"rec_cb_{r}"]])
        fill = (w - rb) / L.iq_cap
        if fill > st[ix["rec_fill_max"]]:
            st[ix["rec_fill_max"]] = fill
        while True:
            if s.iq is None:
                if rb >= w:
                    break
                open_seg(s)
            seg_b, seg_c = s.seg_byte0 + seg_bytes, s.seg_cb0 + seg_cb
            end = min(w, seg_b)
            if end > rb:
                data = L.iq_read(r, rb, end)
                if data is None:                          # cannot happen while the writer is gated
                    raise RuntimeError(f"IQ ring overrun rx{r} at {rb}")
                t = time.perf_counter()
                s.iq.write(data)
                dt = time.perf_counter() - t
                s.write_s += dt
                st[ix["rec_write_ms_max"]] = max(st[ix["rec_write_ms_max"]], dt * 1e3)
                rb = end
                st[ix[f"rec_bytes_{r}"]] = rb
                moved = True
            c_end = min(wc, seg_c, rb // buf_len)
            if c_end > rc:
                tl = L.tl_read(r, rc, c_end)
                if tl is None:
                    raise RuntimeError(f"timeline ring overrun rx{r} at {rc}")
                s.tl.write(tl.tobytes())
                if s.t_first is None:
                    s.t_first = float(tl["t"][0])
                rc = c_end
                st[ix[f"rec_cb_{r}"]] = rc
                moved = True
            if rb == seg_b and rc == seg_c:
                seal_seg(s)
                continue
            break
        return moved

    last_guard = 0.0
    try:
        while True:
            now = time.perf_counter()
            st[ix["rec_hb"]] = now
            if kill_at is not None and now - t_start >= kill_at:
                os._exit(7)                               # crash test: open segments stay .partial
            busy = False
            if not failed:
                # ---- free-space guard (every 0.5 s) --------------------------------------------------------
                if now - last_guard > 0.5:
                    last_guard = now
                    try:
                        free = shutil.disk_usage(root).free
                    except OSError as e:                  # the volume vanished
                        write_err(e, "free-space query")
                        continue
                    if faults.get("low_space_at_s") is not None and now - t_start >= faults["low_space_at_s"]:
                        free = 0                          # injected (tests): the volume filled by something else
                    st[ix["rec_disk_free"]] = free
                    if free < reserve + L.n_rx * seg_bytes and not st[ix["stop_request"]]:
                        J.write("LOW_SPACE_STOP", free_bytes=free, reserve_bytes=reserve)
                        L.fail("FAIL_LOW_SPACE")
                # ---- IQ + timeline ---------------------------------------------------------------------------
                for s in rx:
                    try:
                        busy |= drain(s)
                    except OSError as e:
                        write_err(e, f"iq/tl rx{s.r}")
                        break
                # ---- slot and window records ---------------------------------------------------------------
                try:
                    sw, rs = int(st[ix["slots_written"]]), int(st[ix["rec_slots"]])
                    if sw > rs:
                        if slot_f is None:
                            slot_f = SegmentSink(os.path.join(pdir, f"slots_s{slot_seg:05d}.jsonl"), 0.0, budget)
                        n = min(sw, rs + cfg.get("slot_seg_rows", 2400) - slot_n)
                        idx = np.arange(rs, n) % L.slot_cap
                        slot_f.write(_rows_json(L.slots[idx], SLOT_FIELDS).encode())
                        slot_n += n - rs
                        st[ix["rec_slots"]] = n
                        if slot_n >= cfg.get("slot_seg_rows", 2400):
                            rotate_slots()
                        busy = True
                    ww = int(st[ix["windows_written"]])
                    if ww > rec_windows:
                        if win_f is None:
                            win_f = SegmentSink(os.path.join(pdir, f"windows_s{win_seg:05d}.jsonl"), 0.0, budget)
                        n = min(ww, rec_windows + 400 - win_n)
                        win_f.write(_rows_json(L.wins[np.arange(rec_windows, n) % L.win_cap], WIN_FIELDS).encode())
                        win_n += n - rec_windows
                        rec_windows = n
                        if win_n >= 400:
                            rotate_wins()
                        busy = True
                except OSError as e:
                    write_err(e, "slots/windows")
            # ---- end of session ------------------------------------------------------------------------------
            if st[ix["acq_done"]] and (failed or (all(int(st[ix[f"rec_bytes_{s.r}"]]) == int(st[ix[f"w_bytes_{s.r}"]])
                                                      and int(st[ix[f"rec_cb_{s.r}"]]) == int(st[ix[f"w_cb_{s.r}"]])
                                                      for s in rx)
                                                  and int(st[ix["rec_slots"]]) == int(st[ix["slots_written"]])
                                                  and rec_windows == int(st[ix["windows_written"]]))):
                break
            if not busy:
                time.sleep(0.02)
        # ---- seal or abandon ---------------------------------------------------------------------------------
        if not failed:
            try:
                for s in rx:
                    if s.iq is not None and s.iq.n + s.tl.n > 0:
                        seal_seg(s, final=True)
                    elif s.iq is not None:
                        s.iq.abandon(); s.tl.abandon()
                        for p in (s.iq.partial, s.tl.partial):
                            os.remove(p)                  # empty files created by this process
                rotate_slots()
                rotate_wins()
            except OSError as e:
                write_err(e, "final seal")
        if failed:
            for s in rx:
                for k in ("iq", "tl"):
                    sink = getattr(s, k)
                    if sink is not None:
                        a = sink.abandon()
                        J.write("SEGMENT_ABANDONED", rx=s.r, segment=s.seg, kind=k, **a)
            for sink in (slot_f, win_f):
                if sink is not None:
                    J.write("SEGMENT_ABANDONED", kind="records", **sink.abandon())
            for s in rx:
                w, rb = int(st[ix[f"w_bytes_{s.r}"]]), int(st[ix[f"rec_bytes_{s.r}"]])
                J.write("PRIMARY_NOT_RECORDED", rx=s.r, byte0=rb, byte1=w, bytes=w - rb,
                        note="bytes acquired into the ring that could not be written after the write error")
        J.write("PRIMARY_SEALED" if not failed else "PRIMARY_INCOMPLETE",
                totals={str(s.r): {"bytes": int(st[ix[f"rec_bytes_{s.r}"]]), "callbacks": int(st[ix[f"rec_cb_{s.r}"]]),
                                   "acquired_bytes": int(st[ix[f"w_bytes_{s.r}"]]),
                                   "refused_transfers": int(st[ix[f"refused_transfers_{s.r}"]])} for s in rx},
                slots=int(st[ix["rec_slots"]]), windows=rec_windows, segments=int(st[ix["rec_segments_sealed"]]))
        if not failed and st[ix["fail_code"]] == 0:
            L.set("state", SH.STATES["PRIMARY_SEALED"])
        st[ix["rec_done"]] = 1
    finally:
        J.close()
        L.close()
