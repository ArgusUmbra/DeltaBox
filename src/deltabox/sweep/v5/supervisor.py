"""v5 supervisor (P3): storage preflight, process lifecycle, heartbeats, restarts, ordered and forced shutdown,
host-to-UTC clock anchors with explicit uncertainty, session summary and file manifest.  No RF, no numpy work.

Ordered shutdown (fixes the v4 near-shutdown blind spot): acquisition stops at a window boundary and publishes
end_windows; the recorder drains and seals; the monitor must process every window up to end_windows and then write
DRAIN_ACK.  The supervisor decides from DRAIN_ACK and exit codes, not from noticing a death in time:
  - DRAIN_ACK received                         -> monitoring complete
  - monitor dead (non-zero exit) before ACK    -> restarted (budget permitting) to finish the drain; if the budget is
                                                  exhausted: MONITOR_DIED_AT_SHUTDOWN, unprocessed windows listed
  - monitor alive, no ACK by the deadline      -> terminated: MONITOR_TERMINATED_AT_SHUTDOWN (not labelled a crash)
Restart budget: monitor max_restarts_per_hour (default 6) with backoff 0.5 / 2 / 8 s; recorder and acquisition are
never restarted (a recorder or acquisition death ends the session under an explicit failure state)."""
import datetime as dt
import hashlib
import json
import multiprocessing as mp
import os
import re
import subprocess
import time
import uuid

import psutil

from .. import clock_anchor as CA
from . import RUN_SCHEMA, VERSION
from . import acquisition, monitor, recorder
from . import shm as SH
from . import storage as STO
from .journal import Journal

BACKOFF_S = (0.5, 2.0, 8.0)


def w32tm_status():
    try:
        out = subprocess.run(["w32tm", "/query", "/status"], capture_output=True, text=True, timeout=10)
        txt = out.stdout
    except Exception as e:
        return {"error": str(e)}
    def num(label):
        m = re.search(label + r":\s*([-0-9.]+)s", txt)
        return float(m.group(1)) if m else None
    m = re.search(r"Stratum:\s*(\d+)", txt)
    return {"stratum": int(m.group(1)) if m else None, "root_delay_s": num("Root Delay"),
            "root_dispersion_s": num("Root Dispersion"), "rc": out.returncode}


def utc_uncertainty(anchors, ntp):
    a = CA.assess(anchors) if anchors else {}
    hw = a.get("half_width_s_max") or 0.0
    drift = max((abs(x) for x in a.get("drift_ppm") or [0.0]), default=0.0)
    interp = drift * 1e-6 * 5.0                         # anchor period 5 s
    disp = (ntp or {}).get("root_dispersion_s")
    delay = (ntp or {}).get("root_delay_s")
    absolute = None if disp is None else disp + (delay or 0.0) / 2 + hw + interp
    return {"anchor_half_width_s_max": hw, "drift_ppm_max_abs": drift, "interpolation_bound_s": interp,
            "ntp_root_dispersion_s": disp, "ntp_root_delay_s": delay,
            "relative_timing": "QPC (perf_counter), sub-microsecond anchor half-width",
            "absolute_utc_uncertainty_s": absolute,
            "note": "absolute UTC uncertainty = NTP root dispersion + root delay / 2 + anchor half-width + interpolation"}


def _file_sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def run_session(evidence_root, cycles, label="sim", content="noise:1", rate=1_024_000, dwell=0.025, seg_s=60.0,
                allow_system_drive=False, reserve_override=None, preflight_test_bytes=64 * 2**20, spool_mode="reference",
                spool_cap_bytes=250 * 2**20, sim_discard_verified=False, faults=None, drops=None, delays=None,
                retune_faults=None, max_restarts_per_hour=6, force_stop_after_s=None, stop_after_s=None,
                drain_timeout_s=30.0, iq_ring_bytes=64 * 2**20, backup_roots=STO.DEFAULT_BACKUP_ROOTS, quiet=False,
                source="sim", hardware_authorisation=None, storage_model=None, stop_file=None, volume_watch=None,
                fallback_dir=None, preflight_cycles=None, write_test=None, mock_stall_at=None,
                recorder_drain_timeout_s=120.0, stream_stall_s=1.0, spool_rate_bps=2.03e6, mock_end_at=None,
                expected_gains=None, mock_gains=None):
    """Run one continuous session; returns the summary dict (also written to SESSION/summary.json).
    source: "sim" (SimUsbSource), "mock-rtlsdr" (rtl_source.MockBackend through the hardware stream path) or
    "rtlsdr" (refused unless hardware_authorisation names a frozen v5 hardware protocol; none exists).
    spool_cap_bytes default 250 MB (008Z: 64 MB was exhausted because extracts wait for their 60 s segment).
    stop_file: a graceful stop is requested when this file appears (app stop).  volume_watch {"root", "serial"}:
    the recording volume is checked every second; if it vanishes -> FAIL_STORAGE_LOST.  fallback_dir: a small
    session note on another drive (normally the system drive) so a failure is recorded even if the recording
    drive is gone.  preflight_cycles: the space preflight plans for min(cycles, preflight_cycles) (open-ended
    sessions are bounded by the free-space guard)."""
    if source == "rtlsdr":
        from .rtl_source import check_authorisation
        check_authorisation(hardware_authorisation)       # before anything is created; marks the run as attempted
    elif source not in ("sim", "mock-rtlsdr"):
        raise ValueError(f"unknown source {source}")
    if not content.startswith(("noise:", "tiled:")):
        raise NotImplementedError("simulated / mock content must be noise:<seed> or tiled:<file>")
    dest = STO.validate_destination(evidence_root, backup_roots, allow_system_drive)
    faults = faults or {}
    buf_len = 16384
    seg_bytes = int(seg_s * rate * 2) // buf_len * buf_len
    per_cycle_s = 402 * dwell
    data_rate = 2 * rate * 2                                  # bytes/s, two receivers
    pc = min(cycles, preflight_cycles or cycles)
    planned = data_rate * pc * per_cycle_s * (0 if sim_discard_verified else 1) + 3 * 2 * seg_bytes + 50e6 * pc / 360
    pre = STO.preflight(evidence_root, planned, data_rate * (1.5 if spool_mode == "extract" else 1.0), reserve_override,
                        preflight_test_bytes)
    if not pre["ok"]:
        raise STO.StorageError(f"preflight failed: {pre}")
    sid = f"v5_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{label}"
    sdir = os.path.join(evidence_root, sid)
    os.makedirs(sdir, exist_ok=False)
    J = Journal(os.path.join(sdir, "journal_supervisor.jsonl"), "supervisor")
    _jw = J.write
    note_p = os.path.join(fallback_dir, f"{sid}.jsonl") if fallback_dir else None
    if note_p:
        os.makedirs(fallback_dir, exist_ok=True)

    def note(event, **f):                                 # fallback session note on another drive
        if note_p:
            with open(note_p, "a", encoding="utf-8") as fo:
                fo.write(json.dumps({"event": event, "utc": dt.datetime.now(dt.timezone.utc).isoformat(), **f},
                                    default=str) + "\n")

    def jsafe(event, **f):
        try:
            return _jw(event, **f)
        except (OSError, ValueError):
            note("SUPERVISOR_JOURNAL_WRITE_FAILED", journal_event=event)
            return None
    J.write = jsafe
    note("SESSION_START", session_dir=sdir, source=source)
    L = SH.Layout(f"dbx5_{os.getpid()}_{uuid.uuid4().hex[:8]}", n_rx=2, iq_ring_bytes=iq_ring_bytes, buf_len=buf_len,
                  create=True)
    base = {"layout": L.config(), "session_dir": sdir, "rate": rate, "dwell": dwell, "content": content,
            "seg_bytes": seg_bytes, "faults": faults}
    spool_required = int(spool_rate_bps * (seg_s + 2.0 + 0.5 + 0.2) * 1.25) if spool_mode == "extract" else 0
    cfg = {"schema": RUN_SCHEMA, "version": VERSION, "session_id": sid, "label": label, "cycles_planned": cycles,
           "spool_required_bytes": spool_required,
           "spool_cap_below_required": spool_mode == "extract" and spool_cap_bytes < spool_required,
           "recorder_drain_timeout_s": recorder_drain_timeout_s, "stream_stall_s": stream_stall_s,
           "rate": rate, "dwell": dwell, "seg_s": seg_s, "seg_bytes": seg_bytes, "content": content,
           "destination": dest, "preflight": pre, "reserve_bytes": pre["reserve_bytes"], "spool_mode": spool_mode,
           "spool_cap_bytes": spool_cap_bytes, "sim_discard_verified": sim_discard_verified, "faults": faults,
           "drops": drops, "delays": delays, "retune_faults": retune_faults, "layout": L.config(),
           "max_restarts_per_hour": max_restarts_per_hour, "force_stop_after_s": force_stop_after_s,
           "stop_after_s": stop_after_s, "storage_model": storage_model, "write_test": write_test,
           "volume_watch": {k: v for k, v in (volume_watch or {}).items() if k != "provider"}, "preflight_cycles": pc,
           "source": source if source != "sim" else "SIMULATED (no receiver)",
           "receivers_opened": source == "rtlsdr"}
    with open(os.path.join(sdir, "config.json"), "x", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    ctx = mp.get_context("spawn")
    anchors = CA.AnchorLog(5.0).start()
    ntp0 = w32tm_status()
    J.write("SESSION_START", session_id=sid, config="config.json", w32tm=ntp0, pid=os.getpid())
    rec_cfg = dict(base, reserve_bytes=pre["reserve_bytes"], sim_discard_verified=sim_discard_verified,
                   slot_seg_rows=2400, storage_model=storage_model)
    mon_cfg = dict(base, spool_mode=spool_mode, spool_cap_bytes=spool_cap_bytes)
    acq_cfg = dict(base, cycles=cycles, drops=drops, delays=delays, retune_faults=retune_faults, source=source,
                   hardware_authorisation=None, mock_stall_at=mock_stall_at, stream_stall_s=stream_stall_s,
                   mock_end_at=mock_end_at, expected_gains=expected_gains, mock_gains=mock_gains)
    procs = {"recorder": ctx.Process(target=recorder.main, args=(rec_cfg,), name="v5-recorder", daemon=False)}
    procs["recorder"].start()
    mon_events, restarts, restart_times = [], 0, []

    def start_monitor(inc):
        p = ctx.Process(target=monitor.main, args=(dict(mon_cfg, incarnation=inc),), name=f"v5-monitor-{inc}", daemon=False)
        p.start()
        L.set("mon_incarnation", inc)
        mon_events.append({"event": "monitor_started", "incarnation": inc, "pid": p.pid, "t": time.perf_counter()})
        J.write("MONITOR_STARTED", incarnation=inc, pid=p.pid)
        return p

    inc = 1
    procs["monitor"] = start_monitor(inc)
    procs["acquisition"] = ctx.Process(target=acquisition.main, args=(acq_cfg,), name="v5-acquisition", daemon=False)
    procs["acquisition"].start()
    J.write("PROCESSES_STARTED", pids={k: p.pid for k, p in procs.items()})
    t_start = time.perf_counter()
    res_rows = open(os.path.join(sdir, "resources.jsonl"), "x", encoding="utf-8", newline="\n")
    ps = {}
    res_peak = {}
    t_res = t_ntp = t_vol = 0.0
    watch = None
    if volume_watch:
        from .removable import VolumeWatch
        watch = VolumeWatch(volume_watch["root"], volume_watch.get("serial"), volume_watch.get("provider"))
    outcome = {"acquisition": None, "recorder": None, "monitor": None}
    drain_deadline = None
    forced = False
    st, ix = L.status, L.idx
    ntp_samples = [ntp0]
    try:
        while True:
            now = time.perf_counter()
            st[ix["sup_hb"]] = now
            el = now - t_start
            # ---- resources (every 5 s), all four processes --------------------------------------------------
            if now - t_res >= 5.0:
                t_res = now
                row = {"t": now, "elapsed_s": el}
                for name, p in list(procs.items()) + [("supervisor", None)]:
                    pid = os.getpid() if p is None else p.pid
                    try:
                        if pid not in ps:
                            ps[pid] = psutil.Process(pid)
                        q = ps[pid]
                        ct = q.cpu_times()
                        rss = q.memory_info().rss
                        row[name] = {"pid": pid, "cpu_s": ct.user + ct.system, "rss": rss}
                        res_peak[name] = max(res_peak.get(name, 0), rss)
                    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                        pass
                row["status"] = {k: float(st[ix[k]]) for k in ("windows_written", "mon_windows_done", "rec_fill_max",
                                                                 "probe_over_5ms", "lateness_ms_max", "rec_disk_free")}
                row["status"]["fill_now"] = [(int(st[ix[f"w_bytes_{r}"]]) - int(st[ix[f"rec_bytes_{r}"]])) / L.iq_cap
                                             for r in range(L.n_rx)]
                res_rows.write(json.dumps(row) + "\n")
                res_rows.flush()
            if now - t_ntp >= 600.0:
                t_ntp = now
                if el > 1:
                    ntp_samples.append(w32tm_status())
            # ---- recording volume still there? -------------------------------------------------------------------
            if watch is not None and now - t_vol >= 1.0:
                t_vol = now
                if not watch.present() and L.get("fail_code") == 0:
                    L.fail("FAIL_STORAGE_LOST")
                    J.write("STORAGE_LOST", root=volume_watch["root"], elapsed_s=el)
                    note("STORAGE_LOST", root=volume_watch["root"], elapsed_s=el,
                         recorded_bytes={str(r): int(L.get(f"rec_bytes_{r}")) for r in range(L.n_rx)})
            if stop_file and not st[ix["stop_request"]] and os.path.exists(stop_file):
                st[ix["stop_request"]] = 1
                J.write("STOP_REQUESTED", reason="stop_file", elapsed_s=el)
            # ---- requested stops -----------------------------------------------------------------------------
            if stop_after_s is not None and el >= stop_after_s and not st[ix["stop_request"]]:
                st[ix["stop_request"]] = 1
                J.write("STOP_REQUESTED", reason="stop_after_s", elapsed_s=el)
            if force_stop_after_s is not None and el >= force_stop_after_s:
                forced = True
                J.write("FORCED_SHUTDOWN", reason="force_stop_after_s", elapsed_s=el)
                for name, p in procs.items():
                    if p.is_alive():
                        p.terminate()
                for p in procs.values():
                    p.join(10)
                L.fail("FAIL_FORCED_SHUTDOWN")
                break
            # ---- acquisition ---------------------------------------------------------------------------------
            pa = procs["acquisition"]
            if outcome["acquisition"] is None and not pa.is_alive():
                outcome["acquisition"] = pa.exitcode
                if pa.exitcode != 0:
                    L.fail("FAIL_ACQUISITION_DIED")
                    L.set("end_windows", L.get("windows_written"))
                    L.set("end_slots", L.get("slots_written"))
                    for r in range(L.n_rx):
                        L.set(f"stopped_{r}", 1)
                    L.set("acq_done", 1)
                    J.write("ACQUISITION_DIED", exitcode=pa.exitcode, windows_written=int(L.get("windows_written")))
                else:
                    J.write("ACQUISITION_STOPPED", windows=int(L.get("end_windows")), slots=int(L.get("end_slots")))
                drain_deadline = now + drain_timeout_s + 30.0
            # ---- recorder ------------------------------------------------------------------------------------
            pr = procs["recorder"]
            if outcome["recorder"] is None and not pr.is_alive():
                outcome["recorder"] = pr.exitcode
                if pr.exitcode != 0:
                    L.fail("FAIL_RECORDER_DIED")
                    J.write("RECORDER_DIED", exitcode=pr.exitcode,
                            recorded_bytes={str(r): int(L.get(f"rec_bytes_{r}")) for r in range(L.n_rx)})
                    L.set("rec_done", 1)
                else:
                    J.write("RECORDER_DONE")
            # ---- monitor -------------------------------------------------------------------------------------
            pm = procs["monitor"]
            if not pm.is_alive() and outcome["monitor"] is None:
                code = pm.exitcode
                if L.get("mon_drain_ack") == inc and code == 0:
                    outcome["monitor"] = "DRAIN_ACK"
                    J.write("MONITOR_DRAIN_ACK", incarnation=inc)
                else:
                    mon_events.append({"event": "monitor_died", "incarnation": inc, "exitcode": code, "t": now,
                                       "during_shutdown": bool(L.get("state") >= SH.STATES["ACQ_STOPPED"] or L.get("acq_done"))})
                    J.write("MONITOR_DIED", incarnation=inc, exitcode=code,
                            windows_done=int(L.get("mon_windows_done")), windows_written=int(L.get("windows_written")))
                    restart_times = [t for t in restart_times if now - t < 3600]
                    if len(restart_times) < max_restarts_per_hour:
                        time.sleep(BACKOFF_S[min(len(restart_times), len(BACKOFF_S) - 1)])
                        restart_times.append(time.perf_counter())
                        restarts += 1
                        inc += 1
                        procs["monitor"] = start_monitor(inc)
                    else:
                        outcome["monitor"] = "DIED_RESTART_BUDGET_EXHAUSTED"
                        J.write("MONITOR_RESTART_BUDGET_EXHAUSTED", restarts_last_hour=len(restart_times))
            # ---- recorder drain deadline -----------------------------------------------------------------------
            if outcome["acquisition"] is not None and pr.is_alive() and drain_deadline is not None \
                    and now > drain_deadline + recorder_drain_timeout_s:
                L.fail("FAIL_RECORDER_DRAIN_TIMEOUT")     # the drive stopped accepting data after acquisition ended
                J.write("RECORDER_DRAIN_TIMEOUT", timeout_s=recorder_drain_timeout_s,
                        recorded_bytes={str(r): int(L.get(f"rec_bytes_{r}")) for r in range(L.n_rx)})
                pr.terminate()
                pr.join(10)
                outcome["recorder"] = pr.exitcode
                L.set("rec_done", 1)
            # ---- completion ----------------------------------------------------------------------------------
            if outcome["acquisition"] is not None and L.get("rec_done") and not pr.is_alive():
                if outcome["monitor"] is not None:
                    break
                if drain_deadline is not None and now > drain_deadline and procs["monitor"].is_alive():
                    procs["monitor"].terminate()
                    procs["monitor"].join(5)
                    outcome["monitor"] = "TERMINATED_AT_SHUTDOWN_NO_ACK"
                    J.write("MONITOR_TERMINATED_AT_SHUTDOWN", incarnation=inc,
                            windows_done=int(L.get("mon_windows_done")), end_windows=int(L.get("end_windows")))
                    break
            time.sleep(0.1)
    finally:
        res_rows.close()
        anc = anchors.stop()
        ntp_samples.append(w32tm_status())
        status = {k: float(st[ix[k]]) for k in ix}
        for r in range(L.n_rx):
            w, rb = int(status[f"w_bytes_{r}"]), int(status[f"rec_bytes_{r}"])
            if w > rb:                                    # acquired into the ring, never handed to a segment file
                J.write("PRIMARY_NOT_RECORDED", rx=r, byte0=rb, byte1=w, bytes=w - rb,
                        reason=SH.STATE_NAMES.get(int(status["fail_code"])), source="supervisor final counters")
        L.close(unlink=True)
    worst_ntp = max((n for n in ntp_samples if n.get("root_dispersion_s") is not None),
                    key=lambda n: n["root_dispersion_s"], default=None)
    summary = {"schema": RUN_SCHEMA, "version": VERSION, "session_id": sid, "session_dir": sdir,
               "state": SH.STATE_NAMES.get(int(status["state"])), "fail": SH.STATE_NAMES.get(int(status["fail_code"])) if status["fail_code"] else None,
               "forced": forced, "outcome": outcome, "monitor_restarts": restarts, "monitor_events": mon_events,
               "elapsed_s": time.perf_counter() - t_start,
               "simulated_slot_time_s": status["end_slots"] * dwell, "windows": status["end_windows"],
               "slots": status["end_slots"], "status": status, "resource_peak_rss": res_peak,
               "clock_anchors": {"n": len(anc), "assessment": CA.assess(anc) if anc else None},
               "utc_uncertainty": utc_uncertainty(anc, worst_ntp), "w32tm": ntp_samples}
    note("SESSION_END", state=summary["state"], fail=summary["fail"], outcome=outcome,
         recorded_bytes={str(r): int(status[f"rec_bytes_{r}"]) for r in range(2)},
         journal_lost=bool(status.get("journal_lost")))
    try:
        with open(os.path.join(sdir, "clock_anchors.json"), "x", encoding="utf-8") as f:
            json.dump(anc, f)
        J.write("SESSION_END", state=summary["state"], fail=summary["fail"], outcome=outcome)
        J.close()
        with open(os.path.join(sdir, "summary.json"), "x", encoding="utf-8") as f:
            json.dump(summary, f, indent=1, default=str)
        write_manifest(sdir)
    except OSError as e:                                  # the recording drive is gone: the note above remains
        summary["summary_write_error"] = str(e)
        note("SUMMARY_NOT_WRITTEN", error=str(e), summary=summary)
    if not quiet:
        print(json.dumps({k: summary[k] for k in ("session_id", "state", "fail", "outcome", "monitor_restarts",
                                                  "elapsed_s", "simulated_slot_time_s")}, default=str))
    return summary


def finalize_and_verify(sdir):
    """Stop-time verification: every sealed primary file is read back from the drive and its sha256 compared with
    the recorder journal; writes VERIFIED.json (mode "x").  Discarded simulation segments are counted, not read."""
    from .journal import read_journal
    jr, torn = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    disc = {e["file"] for e in jr if e["event"] == "SEGMENT_DISCARDED_SIM_VERIFIED"}
    items = []
    for e in jr:
        if e["event"] == "SEGMENT_SEALED":
            items += [(e["iq"]["file"], e["iq"]["sha256"]), (e["tl"]["file"], e["tl"]["sha256"])]
        elif e["event"] in ("SLOTS_SEALED", "WINDOWS_SEALED"):
            items.append((e["file"], e["sha256"]))
    ok, problems, nbytes, skipped = 0, [], 0, 0
    for f, h in items:
        p = os.path.join(sdir, "primary", f)
        if f in disc:
            skipped += 1
            continue
        try:
            if _file_sha(p) == h:
                ok += 1
                nbytes += os.path.getsize(p)
            else:
                problems.append({"file": f, "problem": "HASH_MISMATCH"})
        except OSError as e:
            problems.append({"file": f, "problem": f"UNREADABLE: {e}"})
    sealed = any(e["event"] == "PRIMARY_SEALED" for e in jr)
    out = {"session": os.path.basename(sdir), "files_listed": len(items), "files_verified": ok, "bytes": nbytes,
           "discarded_sim_segments": skipped, "problems": problems, "journal_torn_lines": torn,
           "primary_sealed": sealed, "verified": sealed and not problems and ok + skipped == len(items),
           "utc": dt.datetime.now(dt.timezone.utc).isoformat()}
    try:
        with open(os.path.join(sdir, "VERIFIED.json"), "x", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
    except OSError as e:
        out["write_error"] = str(e)
    return out


def write_manifest(sdir):
    """manifest.json: sha256 and bytes of every file in the session (primary hashes taken from the recorder journal
    when present and re-checked by reconcile; everything else hashed here)."""
    from .journal import read_journal
    jr, _ = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    known = {}
    for e in jr:
        if e["event"] == "SEGMENT_SEALED":
            for k in ("iq", "tl"):
                known[os.path.join("primary", e[k]["file"])] = (e[k]["sha256"], None)
        elif e["event"] in ("SLOTS_SEALED", "WINDOWS_SEALED"):
            known[os.path.join("primary", e["file"])] = (e["sha256"], e["bytes"])
    files = {}
    for a, _, fs in os.walk(sdir):
        for f in fs:
            p = os.path.join(a, f)
            rel = os.path.relpath(p, sdir).replace("\\", "/")
            if rel == "manifest.json":
                continue
            kk = os.path.relpath(p, sdir)
            files[rel] = {"bytes": os.path.getsize(p),
                          "sha256": known[kk][0] if kk in known else _file_sha(p),
                          "from_journal": kk in known}
    with open(os.path.join(sdir, "manifest.json"), "x", encoding="utf-8") as f:
        json.dump({"session": os.path.basename(sdir), "files": files}, f, indent=1)
