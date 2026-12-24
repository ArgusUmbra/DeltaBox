"""v5 monitoring process (P2): provisional live measurements per window, in its own process (own GIL).

Per window, in order, bounded work only (no whole-recording pass):
  - the window's slot and driver records from the shared slot / window rings
  - the callback timeline slice from SLICE_BACK callbacks before the window to the current end (copied from the
    timeline ring); slot sample ranges with spool_v3.slot_ranges (the v4 function) on that slice
  - provisional sample loss with loss_bounded.bounded_steps (the v4 certified bounded detector, unchanged)
  - the window's IQ bytes copied from the shared IQ ring (checked not overwritten after the copy); per-slot sha256
  - classification and measurement: live_monitor.classify_live and obs_stream.measure_fast (unchanged)
Records (schema live_obs/2) are provisional and never verified here; reconcile.py verifies them after the run
against the sealed primary segments.  Ledger (ledger.jsonl): START / DONE per window, SKIPPED with a reason (data no
longer resident: the monitor fell behind), RES resource events, DRAIN_ACK at shutdown after the last window.
Restart: a new incarnation resumes after the last DONE window; a window STARTed but not DONE by the dead
incarnation is processed again (its partial records are superseded: only records of the incarnation that wrote DONE
for that window count).
Optional extract spool (mode "extract"): one file per window, capacity-bounded; an extract is reclaimed (deleted)
only after the primary segment holding its bytes is sealed and the extract's bytes are verified equal to that
segment's bytes; every reclaim is in the ledger.  Mode "reference" (default) keeps no copies."""
import hashlib
import json
import os
import time

import numpy as np
import psutil

from .. import live_monitor as LM
from .. import loss_bounded as LB
from .. import obs_stream as OS
from .. import spool_v3 as SP3
from . import LIVE_SCHEMA
from . import shm as SH

VERSION = "v5_monitor/0.1"
SLICE_BACK = 512
TL_COPY = 8192
LOOKAHEAD_S = 0.5


def _last_done(ledger_path):
    last, started = -1, set()
    if os.path.exists(ledger_path):
        for line in open(ledger_path, encoding="utf-8"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "DONE" or e.get("event") == "SKIPPED":
                last = max(last, e["window"])
    return last


class Spool:
    def __init__(self, d, cap_bytes, seg_bytes, pdir, led):
        self.d, self.cap, self.seg_bytes, self.pdir, self.led = d, cap_bytes, seg_bytes, pdir, led
        os.makedirs(d, exist_ok=True)
        self.items, self.bytes, self.full_refusals, self.reclaimed, self.reclaim_mismatch = [], 0, 0, 0, 0
        self.reclaimed_bytes, self.peak = 0, 0

    def adopt(self, ledger_path):
        """A restarted monitor takes over the extracts its predecessors left (their in-memory index died with them):
        files whose window has a DONE entry (byte offset known) are re-indexed with the sha256 of the file; a file
        without DONE belongs to a window that will be processed again and rewritten."""
        b0 = {}
        if os.path.exists(ledger_path):
            for line in open(ledger_path, encoding="utf-8"):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "DONE" and e.get("spool") == "SPOOLED":
                    b0[(e["rx"], e["window"])] = e["data"]["byte0"]
                elif e.get("event") == "SPOOL_RECLAIMED":
                    b0.pop((e["rx"], e["window"]), None)
        n = 0
        for f in sorted(os.listdir(self.d)):
            if not (f.startswith("r") and f.endswith(".u8")):
                continue
            rx, k = int(f[1:f.index("_w")]), int(f[f.index("_w") + 2:-3])
            if (rx, k) in b0:
                p = os.path.join(self.d, f)
                data = open(p, "rb").read()
                self.items.append((rx, k, b0[(rx, k)], len(data), hashlib.sha256(data).hexdigest(), p))
                self.bytes += len(data)
                n += 1
        self.peak = max(self.peak, self.bytes)
        return n

    def add(self, rx, k, b0, data, sha):
        if self.bytes + len(data) > self.cap:
            self.full_refusals += 1
            return "SPOOL_FULL"
        p = os.path.join(self.d, f"r{rx}_w{k:08d}.u8")
        with open(p, "wb") as f:
            f.write(data.tobytes())
        self.items.append((rx, k, b0, len(data), sha, p))
        self.bytes += len(data)
        self.peak = max(self.peak, self.bytes)
        return "SPOOLED"

    def reclaim(self, L):
        keep = []
        for it in self.items:
            rx, k, b0, n, sha, p = it
            if b0 + n > int(L.get(f"sealed_bytes_{rx}")):
                keep.append(it)
                continue
            got = self._primary(rx, b0, b0 + n)
            if got is None:
                keep.append(it)
                self.led("SPOOL_RECLAIM_SOURCE_GONE", window=k, rx=rx)
                continue
            if hashlib.sha256(got).hexdigest() == sha and hashlib.sha256(open(p, "rb").read()).hexdigest() == sha:
                os.remove(p)
                self.bytes -= n
                self.reclaimed += 1
                self.reclaimed_bytes += n
                self.led("SPOOL_RECLAIMED", window=k, rx=rx, sha256=sha, bytes=n)
            else:
                keep.append(it)
                self.reclaim_mismatch += 1
                self.led("SPOOL_RECLAIM_MISMATCH", window=k, rx=rx)
        self.items = keep

    def _primary(self, rx, b0, b1):
        out = b""
        while b0 < b1:
            seg = b0 // self.seg_bytes
            p = os.path.join(self.pdir, f"iq_r{rx}_s{seg:05d}.u8")
            if not os.path.exists(p):
                return None
            o = b0 - seg * self.seg_bytes
            n = min(b1, (seg + 1) * self.seg_bytes) - b0
            with open(p, "rb") as f:
                f.seek(o)
                out += f.read(n)
            b0 += n
        return out


def main(cfg):
    L = SH.Layout.attach(cfg["layout"])
    st, ix = L.status, L.idx
    root = cfg["session_dir"]
    ldir = os.path.join(root, "live")
    os.makedirs(ldir, exist_ok=True)
    inc = cfg["incarnation"]
    rate = cfg["rate"]
    faults = cfg.get("faults") or {}
    crash_at = faults.get("monitor_crash_at_window") if inc == 1 else None
    crash_mode = faults.get("monitor_crash_mode", "before_write")
    delay_s = faults.get("monitor_delay_s", 0.0)
    obs_p, led_p = os.path.join(ldir, "live_obs.jsonl"), os.path.join(ldir, "ledger.jsonl")
    for p in (obs_p, led_p):
        LM._terminate_partial_line(p)
    k = _last_done(led_p) + 1
    obs = open(obs_p, "a", encoding="utf-8", newline="\n")
    ledf = open(led_p, "a", encoding="utf-8", newline="\n")
    proc = psutil.Process()
    try:
        proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass

    def led(event, **f):
        ledf.write(json.dumps({"event": event, "incarnation": inc, "t": time.perf_counter(), **f}) + "\n")
        ledf.flush()

    led("MONITOR_START", pid=os.getpid(), resume_window=k, version=VERSION)
    spool = Spool(os.path.join(root, "spool"), cfg.get("spool_cap_bytes", 64 * 2**20), cfg["seg_bytes"],
                  os.path.join(root, "primary"), led) if cfg.get("spool_mode") == "extract" else None
    if spool is not None and inc > 1:
        led("SPOOL_ADOPTED", extracts=spool.adopt(led_p))
    t_res = t_recl = 0.0
    work_max = 0.0
    try:
        while True:
            now = time.perf_counter()
            st[ix["mon_hb"]] = now
            if now - t_res > 5.0:
                t_res = now
                ct = proc.cpu_times()
                led("RES", cpu_s=ct.user + ct.system, rss=proc.memory_info().rss,
                    spool_bytes=spool.bytes if spool else 0, work_ms_max=work_max)
            if spool is not None and now - t_recl > 2.0:
                t_recl = now
                spool.reclaim(L)
            ww = int(st[ix["windows_written"]])
            ended = st[ix["state"]] >= SH.STATES["ACQ_STOPPED"] or st[ix["acq_done"]]
            if k >= ww:
                if ended and k >= int(st[ix["end_windows"]]) and st[ix["acq_done"]]:
                    break
                time.sleep(0.01)
                continue
            st[ix["mon_lag_windows_max"]] = max(st[ix["mon_lag_windows_max"]], ww - k)
            e = L.wins[k % L.win_cap].copy()
            if int(e["window"]) != k:
                led("SKIPPED", window=k, reason="WINDOW_RECORD_OVERWRITTEN")
                k += 1
                continue
            first, n = int(e["first_seq"]), int(e["n_slots"])
            srows = L.slots[np.arange(first, first + n) % L.slot_cap].copy()
            if int(srows["seq"][0]) != first:
                led("SKIPPED", window=k, reason="SLOT_RECORDS_OVERWRITTEN")
                k += 1
                continue
            r = int(e["rx"])
            # coverage: the stream must extend LOOKAHEAD_S past the window (or the stream has stopped)
            t_need = float(srows["t_end"].max()) + LOOKAHEAD_S
            t_lim = time.perf_counter() + 5.0
            while True:
                wc = int(st[ix[f"w_cb_{r}"]])
                last_t = float(L.tl[r][(wc - 1) % L.tl_cap]["t"]) if wc else 0.0
                if last_t >= t_need or st[ix[f"stopped_{r}"]] or time.perf_counter() > t_lim:
                    break
                time.sleep(0.005)
            p0 = time.perf_counter()
            led("START", window=k, rx=r)
            if crash_at is not None and k == crash_at and crash_mode == "before_write":
                os._exit(3)
            wc = int(st[ix[f"w_cb_{r}"]])
            c0 = max(0, wc - TL_COPY, wc - L.tl_cap + 64)
            tl = L.tl_read(r, c0, wc)
            if tl is None or len(tl) < 4:
                led("SKIPPED", window=k, reason="TIMELINE_NOT_RESIDENT")
                k += 1
                continue
            t_first = float(srows["t_start"].min())
            j = int(np.searchsorted(tl["t"], t_first - 0.25, "left"))      # TimeModel window (spool_v4)
            s0 = max(0, j - SLICE_BACK)
            cb_b, cb_t = tl["bytes"][s0:].astype(np.int64), tl["t"][s0:].astype(float)
            i0 = c0 + s0
            slots = [{"seq": int(x["seq"]), "t_start": float(x["t_start"]), "t_end": float(x["t_end"])} for x in srows]
            ranges = SP3.slot_ranges(cb_b, cb_t, rate, slots)
            flags, cert, _, diag = LB.bounded_steps(cb_b, cb_t, rate, i0, slots)
            good = [v for v in ranges.values() if v is not None]
            data, b0 = None, None
            if good:
                n0, n1 = min(v[0] for v in good), max(v[1] for v in good)
                b0 = 2 * n0
                data = L.iq_read(r, 2 * n0, 2 * n1)
                if data is None:
                    beyond = 2 * n1 > int(st[ix[f"w_bytes_{r}"]]) and st[ix[f"stopped_{r}"]]
                    led("SKIPPED", window=k, reason="STREAM_ENDED_BEFORE_SLOT_DATA" if beyond else "IQ_NOT_RESIDENT")
                    k += 1
                    continue
            if delay_s:
                time.sleep(delay_s)
            drv = {"status": SH.DRIVER_NAMES[int(e["driver_status"])], "ready_at": None if np.isnan(e["ready_at"]) else float(e["ready_at"])}
            recs = []
            for x in srows:
                q = int(x["seq"])
                rng = ranges.get(q)
                raw = None
                if data is not None and rng is not None:
                    lo, hi = 2 * rng[0] - b0, 2 * rng[1] - b0
                    raw = data[lo:hi] if 0 <= lo and hi <= len(data) else None
                loss = flags.get(q, [])
                sd = {"t_start": float(x["t_start"]), "offset_hz": int(x["offset_hz"])}
                state, ql, stt = LM.classify_live(sd, drv, rng, raw, loss)
                if not cert[q] and ql in ("LIVE_MEASURED", "LIVE_DC", "LIVE_SAMPLE_LOSS"):
                    ql = "LIVE_LOSS_UNCERTIFIED"
                m = OS.measure_fast(raw, int(x["offset_hz"]), rate, q) if ql in ("LIVE_MEASURED", "LIVE_DC") else None
                recs.append({"schema": LIVE_SCHEMA, "cycle": int(x["cycle"]), "seq": q, "seq_in_cycle": int(x["seq_in_cycle"]),
                             "window": k, "window_in_cycle": int(x["window_in_cycle"]), "rx": r,
                             "requested_hz": int(x["freq_hz"]), "center_hz": int(x["center_hz"]),
                             "offset_hz": int(x["offset_hz"]), "pass_index": int(x["pass"]), "pos_index": int(x["pos_index"]),
                             "readback_hz": int(e["readback_hz"]), "driver_status": drv["status"], "state_live": state,
                             "quality_live": ql, "sample_range": list(rng) if rng is not None else None,
                             "provisional_loss_ms": loss, "provisional_loss_certified": bool(cert[q]),
                             "loss_detection": {"version": LB.VERSION, "slice_i0": int(diag["i0"]),
                                                "slice_len": int(diag["slice_len"]), "certification": diag["reason"][q]},
                             "raw_sha256": hashlib.sha256(raw.tobytes()).hexdigest() if raw is not None else None,
                             "adc": ({kk: stt[kk] for kk in ("rms", "clip_frac", "mid_pct", "unique_values")} if stt else None),
                             "measurement": m, "verified": False, "baseline_eligible": False, "provisional": True,
                             "delivery": {"t_window_end": float(e["t_window_end"]), "t_done": None, "incarnation": inc}})
            sp_status = None
            if spool is not None and data is not None:
                sp_status = spool.add(r, k, b0, data, hashlib.sha256(data.tobytes()).hexdigest())
            t_done = time.perf_counter()
            for rec in recs:
                rec["delivery"]["t_done"] = t_done
                rec["delivery"]["latency_s"] = t_done - rec["delivery"]["t_window_end"]
            payload = "".join(json.dumps(rec) + "\n" for rec in recs)
            if crash_at is not None and k == crash_at and crash_mode == "mid_write":
                obs.write(payload[:len(payload) // 2])
                obs.flush()
                os._exit(4)
            obs.write(payload)
            obs.flush()
            work = time.perf_counter() - p0
            work_max = max(work_max, work * 1e3)
            led("DONE", window=k, rx=r, n=len(recs), work_s=work, spool=sp_status,
                data={"byte0": b0, "byte1": None if data is None else b0 + len(data)})
            st[ix["mon_windows_done"]] = k + 1
            k += 1
        if spool is not None:
            t_lim = time.perf_counter() + cfg.get("spool_final_reclaim_s", 10.0)
            while spool.items and time.perf_counter() < t_lim and not st[ix["rec_done"]]:
                time.sleep(0.2)
            spool.reclaim(L)
        ct = proc.cpu_times()
        led("RES", cpu_s=ct.user + ct.system, rss=proc.memory_info().rss, spool_bytes=spool.bytes if spool else 0,
            work_ms_max=work_max)
        if spool is not None:
            led("SPOOL_SUMMARY", reclaimed=spool.reclaimed, reclaimed_bytes=spool.reclaimed_bytes, left=len(spool.items),
                left_bytes=spool.bytes, peak_bytes=spool.peak, full_refusals=spool.full_refusals,
                reclaim_mismatch=spool.reclaim_mismatch, cap_bytes=spool.cap)
        led("DRAIN_ACK", last_window=k - 1, end_windows=int(st[ix["end_windows"]]))
        st[ix["mon_drain_ack"]] = inc
    finally:
        obs.close()
        ledf.close()
        L.close()
