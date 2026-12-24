"""Phase 3 Task 002A: fixed-frequency, same-station dual-receiver IQ capture (reference + surveillance).

Acquisition only: no correlation, synchronisation or loss repair.  Both receivers are tuned once to
the same centre frequency before streaming and never retuned.  Each stream is an independent
AsyncStream (own read_async thread, own bounded pre-allocated RAM buffer); the two are started
back-to-back without waiting for each other's first callback, and cancelled back-to-back.

USB callback times are host ARRIVAL times, not ADC sampling times; the receivers have independent
clocks.  Nothing here claims hardware synchronisation or phase coherence.
"""
import ctypes as C
import datetime as dt
import json
import os
import shutil
import time

import numpy as np

from .devices import rtlsdr, registry

OSMOCOM_SHA256 = "7f61e3b5e949781c19d6c82432ad35503fa2e9df5e5968ecf2fc339c0b4af3d3"
MAX_SECONDS = 60.0                  # hard cap for whole-capture RAM recording (--record ram)
MAX_SECONDS_STREAM = 600.0          # hard cap with the bounded streaming writer (--record stream, Task 002F)
MIN_FREE_BYTES = 3 * 2**30          # keep >= 3 GiB free after the capture (drive C: filled once in Phase 1)
RUN_MIN_FREE_BYTES = 2 * 2**30      # during a capture: stop early if free space falls below 2 GiB
OUTPUT_BYTES_PER_S = 40_000         # non-IQ run files (buffer tables, live rows, telemetry), generous estimate


def capture_bytes(rate, seconds, receivers=2):
    return int(rate * 2 * seconds * receivers)


def check_capture_request(seconds, rate, free_bytes, max_seconds=MAX_SECONDS):
    """Refuse requests outside the bounded-capture envelope.  Returns the projected bytes (IQ incl. the ~0.5 s
    post-cancel tail, plus the other run files)."""
    if not 0 < seconds <= max_seconds:
        raise SystemExit(f"--seconds must be in (0, {max_seconds:g}]")
    need = capture_bytes(rate, seconds + 1.0) + int(OUTPUT_BYTES_PER_S * (seconds + 1.0))
    if free_bytes - need < MIN_FREE_BYTES:
        raise SystemExit(f"disk: {free_bytes / 2**30:.1f} GiB free, capture needs {need / 2**20:.0f} MiB "
                         f"and {MIN_FREE_BYTES / 2**30:.0f} GiB must remain")
    return need


def health_stop_reason(recs, free_bytes, mon_lapses, max_backlog_frac=0.75, max_mon_lapses=3,
                       min_free=RUN_MIN_FREE_BYTES):
    """Early-termination rule evaluated by the capture loop (Task 002F).  recs: {label: RingRecorder}.  Returns a
    reason string or None.  mon_lapses: times the monitor was seen falling behind (new skips or producer drops)."""
    for lb, r in recs.items():
        if r.failed is not None:
            return f"writer_failed:{lb}"
        if r.backlog() > max_backlog_frac * r.cap:
            return f"writer_backlog:{lb}"
    if free_bytes is not None and free_bytes < min_free:
        return "disk_reserve"
    if mon_lapses >= max_mon_lapses:
        return "monitor_repeatedly_behind"
    return None


def configure_logged(lib, dev, log, rate, freq, gain_tenth_db):
    """Same call sequence as Device.configure (manual gain, AGC off, tune, reset), but the driver log is
    drained after every call so each stderr message is attributed to the call that printed it."""
    h, steps = dev.h, []

    def step(name, fn):
        rc = fn()
        steps.append({"call": name, "rc": rc, "driver_msgs": log.drain()})
        return rc
    if step("set_sample_rate", lambda: lib.rtlsdr_set_sample_rate(h, rate)) != 0:
        raise OSError(f"sample rate {rate} rejected")
    step("set_tuner_gain_mode(1)", lambda: lib.rtlsdr_set_tuner_gain_mode(h, 1))
    step("set_tuner_gain", lambda: lib.rtlsdr_set_tuner_gain(h, gain_tenth_db))
    step("set_agc_mode(0)", lambda: lib.rtlsdr_set_agc_mode(h, 0))
    rc = step("set_center_freq", lambda: lib.rtlsdr_set_center_freq(h, freq))
    step("reset_buffer", lambda: lib.rtlsdr_reset_buffer(h))
    return {"actual_rate": lib.rtlsdr_get_sample_rate(h), "set_freq_rc": rc, "center_freq": lib.rtlsdr_get_center_freq(h),
            "gain_tenth_db": lib.rtlsdr_get_tuner_gain(h), "steps": steps,
            "tune_pll_not_locked": any("PLL not locked" in m for m in steps[4]["driver_msgs"])}


MAX_WARMUP_S = 900.0


def warm_up(lib, devs, log, seconds, rate, buf_len, buf_num):
    """Both receivers stream at the capture configuration for `seconds`, IQ discarded (no disk use), so the
    tuners/oscillators run under the same conditions as the capture before it starts.  Returns elapsed
    time, driver messages and per-stream host-timing health; ok=False if either stream failed."""
    from .capture import dualfile as DF
    from .streaming.stream import AsyncStream
    sts = {lb: AsyncStream(d, max_seconds=seconds + 30.0, buf_len=buf_len, buf_num=buf_num, keep_iq=False)
           for lb, d in devs.items()}
    wall = dt.datetime.now().isoformat(timespec="milliseconds")
    t0 = time.perf_counter()
    early = None
    try:
        for st in sts.values():
            st.start(wait_first=False)
        while time.perf_counter() - t0 < seconds:
            dead = [lb for lb, st in sts.items() if not st._thread.is_alive() or st.overflow]
            if dead:
                early = dead
                break
            time.sleep(0.05)
    finally:                    # also on Ctrl+C (Task 003C): both streams cancelled and joined before devices close
        t_cancel = time.perf_counter() - t0
        for st in sts.values():
            lib.rtlsdr_cancel_async(st.dev.h)
        for st in sts.values():
            st.stop()
    out = {"requested_s": seconds, "started_wall": wall, "elapsed_s": time.perf_counter() - t0, "early_stop": early,
           "driver_msgs": log.drain(), "streams": {}}
    for lb, st in sts.items():
        b, t = st.timeline()
        tm = DF.timeline_stats(DF.buffer_table(b, t, t0), rate, buf_len, buf_num, cancel_s=t_cancel)
        out["streams"][lb] = {"read_async_rc": st.rc, "overflow": st.overflow, "bytes": int(st.bytes),
                              **{k: tm.get(k) for k in ("callbacks", "throughput_ratio", "envelope_deficit_ms",
                                                         "gaps_over_queue", "odd_lengths")},
                              "abnormal_lengths": len(tm.get("abnormal_lengths", [])),
                              "suspected_interruptions_before_cancel": sum(
                                  1 for x in tm.get("suspected_interruptions", []) if x["host_time_s"] <= t_cancel)}
    out["ok"] = (early is None and all(w["read_async_rc"] == 0 and not w["overflow"] and w["gaps_over_queue"] == 0
                                       for w in out["streams"].values()))
    return out


PRECHECK_BYTES = 163840


def precheck_snapshot(lib, dev, nbytes=PRECHECK_BYTES, flush_bytes=65536):
    """Pre-stream read_sync snapshot (after a flush), as benchmarks/trigger.RtlDevice.snapshot."""
    h = dev.h
    lib.rtlsdr_reset_buffer(h)
    got = C.c_int()
    flush = (C.c_ubyte * flush_bytes)()
    lib.rtlsdr_read_sync(h, flush, flush_bytes, C.byref(got))
    buf = (C.c_ubyte * nbytes)()
    lib.rtlsdr_read_sync(h, buf, nbytes, C.byref(got))
    return np.frombuffer(bytes(buf)[:got.value], np.uint8)


def snapshot_health(snap, rate, offset):
    """(stats, carrier dB, ADC-floor 'pinned', station present) of a pre-capture snapshot."""
    from .benchmarks import trigger as T
    from .capture import dualfile as DF
    st = T.snapshot_stats(snap, rate)
    car = T.carrier_check(snap, rate, offset)
    pinned = (st["rms"] < DF.PINNED_RMS and st["pct_iq_both_127_128"] >= DF.PINNED_MID_PCT
              and st["unique_values"] <= DF.PINNED_UNIQUE)
    station = T.ref_healthy(car, st["rms"], None)          # strict reference-station rule (>= 20 dB)
    return st, car, pinned, station


def low_input_conditions(st, snap_bytes, requested_bytes, policy):
    """Sample-validity conditions a terminated receiver at the ADC floor must still meet (Task 003C-A, protocol /2).
    {name: {value, limit, ok}}; every one must hold for the EXPECTED_LOW_INPUT_LEVEL exception."""
    mid, off = policy["midscale_lsb"], policy["max_mean_offset_lsb"]
    c = {"unique_values": {"value": st["unique_values"], "limit": f">= {policy['min_unique_values']}",
                           "ok": st["unique_values"] >= policy["min_unique_values"]},
         "clip_frac": {"value": st["clip_frac"], "limit": f"<= {policy['max_clip_fraction']}",
                       "ok": st["clip_frac"] <= policy["max_clip_fraction"]}}
    for k in ("mean_i", "mean_q"):
        c[k] = {"value": st[k], "limit": f"{mid} +- {off}", "ok": abs(st[k] - mid) <= off}
    if policy["require_full_snapshot"]:
        c["snapshot_bytes"] = {"value": int(snap_bytes), "limit": f"== {requested_bytes}",
                               "ok": int(snap_bytes) == int(requested_bytes)}
    return c


def precheck_decision(conf, st, station, pinned, rate, freq, gain, gain_now, freq_now, input_kind="antenna",
                      policy=None, snap_bytes=0, requested_bytes=0):
    """Pre-capture verdict of one receiver: (ok, health label, terminated-input exception record or None).

    Settings (rate, frequency, gain, readbacks, PLL lock on the final tune) gate every receiver.  An antenna receiver
    also needs the station (>= 20 dB) and must not be at the ADC floor.  A receiver declared terminated needs no
    station (Task 003C); at the ADC floor it passes only under a protocol low-input policy (protocol /2) AND when
    every sample-validity condition holds; the ADC-floor result itself is kept."""
    from .capture import dualfile as DF
    terminated = input_kind == "terminator"
    settings_ok = (conf["set_freq_rc"] == 0 and conf["center_freq"] == freq and conf["actual_rate"] == rate
                   and conf["gain_tenth_db"] == gain and gain_now == gain and freq_now == freq
                   and not conf["tune_pll_not_locked"])
    exc = None
    floor_ok = not pinned
    if terminated and policy is not None:              # sample validity gates every terminated receiver, pinned or not
        cond = low_input_conditions(st, snap_bytes, requested_bytes, policy)
        valid = all(v["ok"] for v in cond.values())
        exc = {"protocol_id": policy["protocol_id"], "classification": policy["classification"] if pinned else None,
               "applied": pinned and valid, "sample_validity_ok": valid,
               "reason": "input declared 'terminator' by the configuration: at the protocol gain the input lies "
                         "below one ADC LSB, so the ADC-floor reading is the expected experimental condition",
               "adc_floor_rule": {"pinned": bool(pinned), "rms": st["rms"], "rms_limit": DF.PINNED_RMS,
                                  "mid_pct": st["pct_iq_both_127_128"], "mid_pct_limit": DF.PINNED_MID_PCT,
                                  "unique_values": st["unique_values"], "unique_limit": DF.PINNED_UNIQUE},
               "conditions": cond, "failed_conditions": [k for k, v in cond.items() if not v["ok"]],
               "deaf_state_excluded": False if pinned else None, "signal_class": "EXPECTED_EXPERIMENTAL_CONDITION",
               "healthy_antenna_signal": False}
        floor_ok = valid
    ok = settings_ok and floor_ok and (station or terminated)
    label = "ADC_FLOOR" if pinned else ("STATION_OK" if station else "STATION_WEAK_OR_ABSENT")
    if exc is not None and not exc["sample_validity_ok"]:
        label = "TERMINATED_ADC_FLOOR_INVALID" if pinned else "TERMINATED_SAMPLES_INVALID"
    elif exc is not None and pinned:
        label = "TERMINATED_EXPECTED_LOW_INPUT_LEVEL"
    elif terminated and not pinned:
        label = "TERMINATED_STATION_VISIBLE" if station else "TERMINATED_OK"
    return ok, label, exc


def cmd_dual_capture(a):
    from .capture import dualfile as DF
    from .cli_hybrid import ResourceSampler
    from .provenance.runs import ROOT, Run
    from .streaming.stream import AsyncStream
    tools = os.path.abspath(a.tools)
    stream_rec = a.record == "stream"
    need = check_capture_request(a.seconds, a.rate, shutil.disk_usage(ROOT).free,
                                 MAX_SECONDS_STREAM if stream_rec else MAX_SECONDS)
    if not 0 <= a.warmup_s <= MAX_WARMUP_S:
        raise SystemExit(f"--warmup-s must be in [0, {MAX_WARMUP_S:g}]")
    offset = a.station_hz - a.freq
    if abs(offset) > 0.4 * a.rate:
        raise SystemExit("station is outside the usable band at this centre frequency/rate")
    lib = rtlsdr.load_lib(tools)
    dll = rtlsdr.dll_info(lib)
    if not dll["isolated"] or (a.expect_sha256 and dll["sha256"] != a.expect_sha256):
        raise SystemExit(f"driver identity check failed: sha {dll['sha256']}, isolated {dll['isolated']}")
    log = rtlsdr.DriverLog()
    streams_cfg = [("ref", a.ref_role, a.ref_gain, "reference"), ("surv", a.surv_role, a.surv_gain, "surveillance")]
    resolved = registry.resolve_many(lib, [s[1] for s in streams_cfg])       # one port probe, before any open
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    cfg["tools"] = tools
    run = Run(f"dual_capture_{int(a.seconds)}s_{a.rate}", cfg)
    a._run_id, a._run_dir = run.id, run.dir                       # for callers (Task 003C control workflow)
    inputs = getattr(a, "inputs", None) or {}                     # Task 003C: {"ref"|"surv": "antenna"|"terminator"}
    print(f"dual-capture {a.seconds:g} s @ {a.rate} S/s, centre {a.freq} Hz, station offset {offset:+d} Hz, "
          f"~{need / 2**20:.0f} MB; dll {dll['sha256'][:8]}")
    devs, info, health_ok = {}, {}, True
    mon, mon_ps, mon_cfg, mon_ready_s = None, [], None, None
    recs, rec_stats, sts, tel = {}, {}, {}, None
    try:
        opened = {}
        for label, role, gain, func in streams_cfg:
            idx, port = resolved[role]
            probe_msgs = log.drain()                               # port probe / earlier opens
            d = rtlsdr.Device(lib, idx)
            devs[label] = d
            open_msgs = log.drain()
            di = d.info()
            if gain not in di["gains_tenth_db"]:
                raise SystemExit(f"{role}: gain {gain} not in tuner table {di['gains_tenth_db']}")
            conf = configure_logged(lib, d, log, a.rate, a.freq, gain)   # manual gain, tuner AGC off, RTL AGC off
            opened[label] = (role, gain, func, idx, port, di, conf, probe_msgs, open_msgs)
        warm = None
        if a.warmup_s > 0:                                         # devices stay open from here into the capture
            print(f"  warm-up: both receivers streaming (IQ discarded) for {a.warmup_s:g} s ...")
            warm = warm_up(lib, devs, log, a.warmup_s, a.rate, a.buf_len, a.buf_num)
            health_ok &= warm["ok"]
            print(f"  warm-up done: {warm['elapsed_s']:.1f} s, ok {warm['ok']}, "
                  + ", ".join(f"{lb} thr {w['throughput_ratio']:.5f} rc {w['read_async_rc']}"
                              for lb, w in warm["streams"].items()))
        for label, (role, gain, func, idx, port, di, conf, probe_msgs, open_msgs) in opened.items():
            d = devs[label]
            msgs = probe_msgs + open_msgs + [m for s in conf["steps"] for m in s["driver_msgs"]]
            snap = precheck_snapshot(lib, d)
            st, car, pinned, station = snapshot_health(snap, a.rate, offset)
            terminated = inputs.get(label) == "terminator"         # 003C control: no station is expected
            policy = (getattr(a, "low_input_policy", None) or {}).get(label)    # 003C-A: protocol /2 only
            gain_now = lib.rtlsdr_get_tuner_gain(d.h)
            freq_now = lib.rtlsdr_get_center_freq(d.h)
            # PLL warnings from earlier setup calls (seen once per open in every Task 6C osmocom run) are kept
            # as warnings; only a lock failure on the final tune to the capture frequency fails the precheck
            ok, label_h, low_exc = precheck_decision(conf, st, station, pinned, a.rate, a.freq, gain, gain_now,
                                                     freq_now, inputs.get(label, "antenna"), policy, len(snap),
                                                     PRECHECK_BYTES)
            health_ok &= ok
            info[label] = {"label": label, "function": func, "role": role, "device_index": idx, "usb_port_path": port,
                           "input": inputs.get(label, "antenna"), "station_required": not terminated,
                           "device_info": di, "configured": conf, "requested_gain_tenth_db": gain,
                           "tuner_agc": "off (manual gain mode)", "rtl_agc": "off", "setup_driver_msgs": msgs,
                           "probe_driver_msgs": probe_msgs, "open_driver_msgs": open_msgs,
                           "setup_warnings": [m for m in msgs if "PLL not locked" in m],
                           "precheck": {"ok": ok, "health": label_h, "pinned": pinned, "carrier_db": car,
                                        "unique_values": st["unique_values"], "gain_readback_tenth_db": gain_now,
                                        "freq_readback_hz": freq_now, "after_warmup": warm is not None,
                                        "rms": st["rms"], "clip_frac": st["clip_frac"],
                                        "mid_pct": st["pct_iq_both_127_128"], "snapshot_bytes": int(len(snap)),
                                        "mean_i": st["mean_i"], "mean_q": st["mean_q"],
                                        "terminated_input_exception": low_exc}}
            print(f"  {label} ({func}) {role} idx {idx}: gain {gain_now / 10:.1f} dB, "
                  f"precheck {label_h} carrier {car:.1f} dB rms {st['rms']:.1f} clip {st['clip_frac']:.4f} -> "
                  f"{'ok' if ok else 'FAIL'}")
        if not health_ok:
            run.note(streams=info, dll=dll, warmup=warm, aborted="pre-capture health check failed",
                     driver_msgs_total=log.close())
            run.finalize()
            raise SystemExit(f"pre-capture health check failed; nothing streamed. raw: {run.dir}")

        # --- streaming: both started back-to-back, neither waits for the other's first callback ---
        if stream_rec:                                  # bounded RAM: ring + writer thread per stream (Task 002F)
            from .streaming.recorder import RingRecorder
            recs = {lb: RingRecorder(run.path(f"iq_{lb}.u8"), int(a.writer_buffer_s * a.rate * 2), a.buf_len).start()
                    for lb in devs}
        sts = {lb: AsyncStream(devs[lb], max_seconds=a.seconds + 2.0, buf_len=a.buf_len, buf_num=a.buf_num,
                               recorder=recs.get(lb)) for lb in devs}
        src = {lb: (recs[lb] if stream_rec else sts[lb].iq) for lb in sts}
        if a.live_monitor:
            # capture buffers move to shared memory (same size, same callback); the monitor process only reads them
            from .analysis.live_monitor import MonitorHandle
            from .provenance.runs import code_fingerprint
            mon_cfg = {"rate": a.rate, "offset_hz": offset, "block_s": a.monitor_block_s, "hist_s": a.monitor_hist_s,
                       "buffer_s": a.monitor_buffer_s,
                       "max_backlog_s": a.monitor_max_backlog_s, "drain_limit_s": 60.0,
                       "algorithm": "dsp.live.LiveSync -> dsp.causal.CausalSync", "code_fingerprint": code_fingerprint()}
            # bounded ring transport (Task 002E): capture buffers stay private; the parent copies new bytes into
            # small shared rings and never waits for the monitor
            mon = MonitorHandle(mon_cfg, run.path("live_sync.json"), run.path("live_sync_rows.jsonl"),
                                ring_s=a.monitor_ring_s)
            t_m = time.perf_counter()
            if mon.start() != 1:
                info_m, _ = mon.finish(10)
                mon.close()
                raise SystemExit(f"live monitor failed to start: {info_m}")
            mon_ready_s = time.perf_counter() - t_m
            import psutil
            child_ps = psutil.Process(mon.proc.pid)
            child_ps.cpu_percent(None)
            print(f"  live monitor ready in {mon_ready_s:.1f} s (pid {mon.proc.pid}, below-normal priority)")
        sampler = ResourceSampler(0.5)
        sampler.start()
        wall0 = dt.datetime.now().isoformat(timespec="milliseconds")
        epoch = time.perf_counter()
        for st in sts.values():
            st.start(wait_first=False)
        t_lim = time.perf_counter() + 3.0
        while any(st.n_cb == 0 for st in sts.values()) and time.perf_counter() < t_lim:
            time.sleep(0.001)
            if mon:
                for lb in ("ref", "surv"):
                    mon.publish_stream(lb, src[lb], sts[lb].bytes)
        if any(st.n_cb == 0 for st in sts.values()):
            for st in sts.values():
                lib.rtlsdr_cancel_async(st.dev.h)
            for st in sts.values():
                st.stop()
            raise SystemExit("a stream delivered no data within 3 s (run left unfinalized)")
        t_both = time.perf_counter()
        early = None
        t_next_ps = time.perf_counter() + 0.5
        t_next_h = time.perf_counter() + 1.0
        tel = open(run.path("telemetry.jsonl"), "w", buffering=1)    # streamed, 1 row/s: nothing grows in RAM
        mon_seen, mon_lapses, stop_reason, disk_min = (0, 0), 0, None, None
        import psutil
        me = psutil.Process()
        me.cpu_percent(None)
        while time.perf_counter() - t_both < a.seconds:
            dead = [lb for lb, st in sts.items() if not st._thread.is_alive() or st.overflow]
            if dead:
                early = dead
                stop_reason = "stream_ended:" + ",".join(f"{lb}({sts[lb].stop_reason or 'read_async returned'})"
                                                         for lb in dead)
                break
            if time.perf_counter() >= t_next_h:                       # health + telemetry, every second
                t_next_h += 1.0
                free = shutil.disk_usage(ROOT).free
                disk_min = free if disk_min is None else min(disk_min, free)
                row = {"t": time.perf_counter() - epoch, "disk_free": free, "rss_mb": me.memory_info().rss / 2**20,
                       "cpu_pct": me.cpu_percent(None),
                       "streams": {lb: {"bytes": int(st.bytes), "n_cb": int(st.n_cb), "cb_max_ms": st.cb_max_s * 1e3,
                                        "cb_over_1ms": int(st.cb_over_1ms)} for lb, st in sts.items()}}
                for lb, r in recs.items():
                    row["streams"][lb].update(written=int(r.tail), backlog=int(r.backlog()),
                                              max_backlog=int(r.max_backlog), max_write_ms=r.max_write_ms)
                if mon:
                    pc = mon.producer_counts()
                    seen = (mon.skipped(), sum(v["gap_entries"] + v["in_gap"] for v in pc.values()))
                    if seen[0] > mon_seen[0] or seen[1] > mon_seen[1]:
                        mon_lapses += 1
                    mon_seen = seen
                    row["monitor"] = {"blocks": mon.blocks(), "skipped": seen[0], "producer": pc,
                                      "alive": mon.proc.is_alive(), "lapses": mon_lapses}
                    if not mon.proc.is_alive():
                        stop_reason = "monitor_died"
                tel.write(json.dumps(row) + "\n")
                stop_reason = stop_reason or health_stop_reason(recs, free, mon_lapses,
                                                                max_mon_lapses=a.abort_monitor_lapses)
                if stop_reason:
                    early = ["health:" + stop_reason]
                    print(f"  EARLY STOP: {stop_reason}")
                    break
            time.sleep(0.02)
            if mon:
                for lb in ("ref", "surv"):
                    mon.publish_stream(lb, src[lb], sts[lb].bytes)
                if time.perf_counter() >= t_next_ps:
                    t_next_ps += 0.5
                    try:
                        mon_ps.append({"t": time.perf_counter() - epoch, "cpu_pct": child_ps.cpu_percent(None),
                                       "rss_mb": child_ps.memory_info().rss / 2**20, "blocks": mon.blocks()})
                    except Exception:
                        pass
        t_cancel = {}
        if mon:                                          # pre-cancel boundary for the monitor
            for lb in ("ref", "surv"):
                mon.publish_stream(lb, src[lb], sts[lb].bytes)
            mon.set_stop(sts["ref"].bytes, sts["surv"].bytes)
        for lb, st in sts.items():                       # cancel back-to-back, then join
            t_cancel[lb] = time.perf_counter() - epoch
            lib.rtlsdr_cancel_async(st.dev.h)
        for st in sts.values():
            st.stop()
        t_end = time.perf_counter()
        sampler.stop_ev.set()
        run_msgs = log.drain()
    except BaseException:                              # interrupted or failed (Task 003C): stop the monitor process
        if mon is not None:
            try:
                mon.finish(timeout_s=10.0)
                mon.close()
            except Exception:
                pass
        raise
    finally:
        for st in sts.values():                        # Ctrl+C mid-capture: cancel and join streams before closing
            if st._thread is not None and st._thread.is_alive():
                lib.rtlsdr_cancel_async(st.dev.h)
        for st in sts.values():
            if st._thread is not None and st._thread.is_alive():
                try:
                    st.stop()
                except TimeoutError:
                    pass
        for d in devs.values():
            d.close()
        for lb, r in recs.items():                          # streams stopped: drain, fsync, close, rename
            rec_stats[lb] = r.close()
        if tel is not None:
            tel.close()
    count_after = lib.rtlsdr_get_device_count()
    live = None
    if mon:
        t_f = time.perf_counter()
        mon_info, mon_res = mon.finish(timeout_s=180.0)
        live = {"config": mon_cfg, "ready_s": mon_ready_s, "finish_wait_s": time.perf_counter() - t_f,
                "process": mon_info, "pre_cancel_stop_bytes": mon.stop_bytes(),
                "rows_file": "live_sync_rows.jsonl",
                "child_resources": mon_ps,
                "output_file": "live_sync.json" if mon_res is not None else None,
                "summary": mon_res["summary"] if mon_res else None,
                "child_process_totals": mon_res.get("process") if mon_res else None,
                "drain_s": mon_res.get("drain_s") if mon_res else None,
                "unfinished_after_drain_limit": mon_res.get("unfinished_after_drain_limit") if mon_res else None}

    stream_meta = []
    for lb, st in sts.items():
        b, t = st.timeline()
        rows = DF.buffer_table(b, t, epoch)
        DF.write_buffer_csv(run.path(f"buffers_{lb}.csv"), rows)
        np.savez_compressed(run.path(f"timeline_{lb}.npz"), cb_bytes=b, cb_time=t - epoch)
        if stream_rec:
            recording = dict(rec_stats[lb], bytes_counted_by_stream=int(st.bytes),
                             counters_agree=rec_stats[lb]["bytes_accepted"] == int(st.bytes))
        else:
            st.iq_bytes().tofile(run.path(f"iq_{lb}.u8"))       # whole-capture RAM buffer (--record ram)
            recording = {"mode": "ram", "status": "incomplete" if st.overflow else "complete"}
        m = dict(info[lb], sample_rate=a.rate, center_freq_hz=a.freq, station_hz=a.station_hz, station_offset_hz=offset,
                 buf_len=a.buf_len, buf_num=a.buf_num, start_call_s=st.t_start - epoch, cancel_call_s=t_cancel[lb],
                 read_async_rc=st.rc, ram_overflow=st.overflow and not stream_rec, stop_reason=st.stop_reason,
                 recording=recording, callback_max_ms=st.cb_max_s * 1e3, callbacks_over_1ms=int(st.cb_over_1ms),
                 bytes=int(st.bytes), samples=int(st.bytes // 2),
                 timing=DF.timeline_stats(rows, a.rate, a.buf_len, a.buf_num, cancel_s=t_cancel[lb]),
                 transfer_errors="not exposed by librtlsdr; on Windows any failed transfer ends the stream "
                                 "(dev_lost, 'cb transfer status' on stderr, see run driver messages)")
        stream_meta.append(m)
    first = {m["label"]: m["timing"].get("first_callback_s") for m in stream_meta}
    capture = {"run_id": run.id, "started_wall": wall0, "epoch": "host perf_counter at stream start (seconds; times are relative)",
               "requested_seconds": a.seconds, "both_streaming_s": t_both - epoch, "stopped_s": t_end - epoch,
               "early_stop": early, "early_stop_reason": stop_reason, "disk_free_min_during": disk_min,
               "recording_status": ("complete" if early is None and all(m["recording"]["status"] == "complete"
                                                                       for m in stream_meta) else "incomplete"),
               "driver_msgs_during_capture": run_msgs, "device_count_after": count_after,
               "warmup": warm, "live_monitor": live,
               "first_callback_skew_ms": (first["surv"] - first["ref"]) * 1e3,
               "timing_caveat": "callback times are USB arrival times on the host clock, not ADC sample times; "
                                "receivers have independent clocks; no synchronisation or coherence is implied",
               "streams": stream_meta}
    if getattr(a, "control_experiment", None):        # Task 003C: configuration, connections, setup, operator notes
        capture["control_experiment"] = a.control_experiment
    DF.write_capture_json(run.path("capture.json"), capture)
    run.write_jsonl("resources.jsonl", sampler.rows)
    if mon:
        mon.close()                                      # release the monitoring rings
    run.note(dll=dll, streams={m["label"]: {k: m[k] for k in ("role", "usb_port_path", "device_index", "bytes",
                                                             "read_async_rc", "ram_overflow", "stop_reason")}
                               for m in stream_meta},
             early_stop=early, recording_status=capture["recording_status"], driver_msgs_total=log.close())
    run.finalize()
    for m in stream_meta:
        tm = m["timing"]
        print(f"  {m['label']}: {m['samples']} samples, {tm['callbacks']} buffers, throughput "
              f"{tm.get('throughput_ratio', float('nan')):.5f}, max gap {tm.get('gap_ms', {}).get('max', float('nan')):.1f} ms, "
              f"suspected interruptions {len(tm.get('suspected_interruptions', []))}, rc {m['read_async_rc']}")
    print(f"first-callback skew surv-ref {capture['first_callback_skew_ms']:+.2f} ms; early stop {early}; "
          f"driver msgs {len(run_msgs)}; recording {capture['recording_status']}")
    for m in stream_meta:
        r = m["recording"]
        if r["mode"] == "stream":
            print(f"  writer {m['label']}: {r['status']}, written {r['bytes_written']} B, max backlog "
                  f"{r['max_backlog_bytes'] / (2 * a.rate):.3f} s of {r['ring_bytes'] / (2 * a.rate):.0f} s, max write "
                  f"{r['max_write_ms']:.1f} ms, callback max {m['callback_max_ms']:.2f} ms")
    if live:
        sm = live["summary"] or {}
        print(f"live monitor: exit {live['process']['exitcode']} state {live['process']['state']}, blocks {sm.get('blocks')} "
              f"(valid {sm.get('valid_blocks')}, skipped {sm.get('skipped_blocks')}), max backlog "
              f"{sm.get('max_backlog_s')} s, events {sm.get('events')}, drain {live['drain_s']} s")
    print(f"raw: {run.dir}")
    verify(run.id)


def verify(run_id):
    """Offline verification of a dual capture (raw untouched; results to results/processed/<run_id>/)."""
    from .capture import dualfile as DF
    from .provenance.runs import RAW, processed_dir
    d = os.path.join(RAW, run_id)
    with open(os.path.join(d, "manifest.json")) as f:
        man = json.load(f)
    meta, _ = DF.load_capture(d)
    res = {"run_id": run_id, "streams": {}}
    for s in meta["streams"]:
        v = DF.verify_stream(d, s, s["sample_rate"], s["station_offset_hz"], s["buf_len"], manifest_files=man["files"])
        rec = s.get("recording") or {}
        if rec.get("mode") == "stream":                     # Task 002F writer: independent hash taken while writing
            v["recording_status"] = rec.get("status")
            v["sha256_matches_streamed"] = rec.get("sha256_streamed") == v["sha256"]
            v["size_matches_writer"] = rec.get("bytes_written") == v["file_bytes"]
        res["streams"][s["label"]] = v
    se = {lb: v["start_estimate"] for lb, v in res["streams"].items()}
    res["start_offset_estimate"] = {
        "surv_minus_ref_ms": (se["surv"]["t0_plus_lmin_s"] - se["ref"]["t0_plus_lmin_s"]) * 1e3,
        "uncertainty": "each estimate is late by its own unknown USB latency floor L_min; the difference is "
                       "uncertain by |L_min,surv - L_min,ref| (not measured) plus the delivery-jitter spreads",
        "spread_ms": {lb: e["spread_ms"] for lb, e in se.items()}}
    out = processed_dir(run_id)
    with open(os.path.join(out, "verification.json"), "w") as f:
        json.dump(res, f, indent=1)
    for lb, v in res["streams"].items():
        sm = v.get("summary", {})
        print(f"verify {lb}: {v['file_bytes']} B, pairs {v['complete_iq_pairs']}, whole buffers {v['whole_buffers']}, "
              f"table {v['file_matches_table']}, sha {v.get('sha256_matches_manifest')}, streamed sha "
              f"{v.get('sha256_matches_streamed', 'n/a')}; rms {sm.get('rms_min', 0):.1f}-"
              f"{sm.get('rms_max', 0):.1f}, clip max {sm.get('clip_frac_max', 0):.4f}, carrier min "
              f"{sm.get('carrier_db_min', 0):.1f} dB at {sm.get('carrier_peak_offset_hz', 0):+.0f} Hz, pinned {sm.get('pinned_segments')}")
    print(f"start offset estimate surv-ref {res['start_offset_estimate']['surv_minus_ref_ms']:+.3f} ms (unverified)")
    print(f"verification: {os.path.join(out, 'verification.json')}")
    return res


def cmd_verify_dual(a):
    verify(a.run_id)


def cmd_align_dual(a):
    """Phase 3 Task 002B: offline delay / CFO / drift measurement (raw untouched)."""
    from .analysis import dual_align
    s = dual_align.analyze(a.run_id)
    o = s["observations"]
    print(json.dumps({k: o[k] for k in ("coarse", "clock", "cfo") if k in o}, indent=1, default=str)[:4000])
    print(s.get("stopped", "analysis complete"))


def cmd_exp_002d(a):
    from .analysis import live_compare
    r = live_compare.compare(a.run_id)
    print(json.dumps({k: r[k] for k in ("C1_exact_replay", "processing", "clock")}, indent=1, default=str))
    c2 = r["C2_vs_established_offline"]
    print(json.dumps({k: c2[k] for k in c2 if k not in ("acquisition",)}, indent=1, default=str)[:5000])
    print(json.dumps(r["C3_vs_noncausal_002B"], indent=1, default=str))


def cmd_exp_002c(a):
    """Task 002C steps; compact outputs under results/processed/phase3_task002c/."""
    import csv
    from .analysis import sync_repeat as SR
    from .provenance.runs import PROCESSED
    out = os.path.join(PROCESSED, SR.OUT)
    os.makedirs(out, exist_ok=True)
    if a.step == "align":
        s = SR.dual_align.analyze(a.run_id, out_name=f"{SR.OUT}/{a.run_id}")
        o = s["observations"]
        print(json.dumps({k: o[k] for k in ("clock",) if k in o}, indent=1, default=str), s.get("stopped", ""))
    elif a.step == "causal":
        L = SR.load(a.run_id)
        res, rows = SR.causal_benchmark(L)
        SR._json(os.path.join(out, f"causal_{a.run_id}.json"), {"run_id": a.run_id, "grid": res})
        if rows:
            keys = [k for k in rows[0] if not isinstance(rows[0][k], (list, dict))]
            with open(os.path.join(out, f"causal_rows_50ms_{a.run_id}.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=keys + ["interp_abs", "interp_phase_err"], extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)
        for x in res:
            c = x.get("causal") or {}
            print(f"U {x['block_s'] * 1e3:4.0f} ms H {x['hist_s']:.2f} s lat {x['latency_blocks']}: causal |rho| "
                  f"{c.get('median', float('nan')):.4f} cg {c.get('coherent_gain', float('nan')):.4f} "
                  f"ph rms {c.get('phase_rms_rad', float('nan')):.3f} | steps {sum(e['type'] == 'step' for e in x['events'])}"
                  f" | proc {x['proc_ms']['median']:.1f} ms")
    elif a.step == "survey":
        sv = SR.spectrum_survey(a.run_id)
        SR._json(os.path.join(out, f"spectrum_{a.run_id}.json"),
                 {lb: {"freq_hz": v["freq_hz"][::4].tolist(), "db": v["db"][::4].tolist()} for lb, v in sv.items()})
        for lb in ("ref", "surv"):
            print(lb, [SR.channel_power(sv, lb, o) for o in range(-400_000, 400_001, 100_000)])
    elif a.step == "controls":
        L = SR.load(a.run_id)
        Lo = SR.load(a.other_run) if a.other_run else None
        res = SR.negative_controls(L, Lo, a.empty_offset, a.other_offset)
        SR._json(os.path.join(out, f"controls_{a.run_id}.json"), res)
        print(json.dumps(res, indent=1))
    elif a.step == "floor":
        d = os.path.join(out, a.run_id)                              # requires the 'align' step first
        sm = json.load(open(os.path.join(d, "summary.json")))
        rows = [x for x in csv.DictReader(open(os.path.join(d, "fine_50ms.csv"))) if x["status"] == "confident"]
        ph = [{"t_s": float(x["t_s"]), "rho_phase": float(x["rho_phase"])} for x in rows]
        t = np.array([float(x["t_s"]) for x in rows])
        dd = np.array([float(x["delay"]) for x in rows])
        L = SR.load(a.run_id)
        res = SR.floor_study(L, sm["observations"]["cfo"]["coarse_median_hz"], np.polyfit(t, dd, 2), ph)
        SR._json(os.path.join(out, f"floor_{a.run_id}.json"), res)
        print(json.dumps({k: v for k, v in res.items() if k != "relative_response"}, indent=1, default=str)[:6000])
    elif a.step == "compare":                                       # run_id = comma-separated run ids
        for row in SR.compare(a.run_id.split(","), out):
            print(json.dumps({k: v for k, v in row.items() if k not in ("interleaved", "post_cancel_tail")}, default=str))
    elif a.step == "plots":                                         # run_id = runs;floor_runs (comma lists)
        runs, floors = a.run_id.split(";")
        SR.plot_causal_and_floor(out, runs.split(","), floors.split(","))
    elif a.step == "synthetic-floor":
        res = SR.synthetic_floor()
        print(json.dumps(res, indent=1))                            # simulated: printed, never stored as results


def register(sub):
    p = sub.add_parser("dual-capture", help="Phase 3 Task 002A: same-frequency reference/surveillance IQ capture")
    p.add_argument("--ref-role", default="USB-HUBA-P1", help="registry role (USB port) of the reference receiver (RX-A)")
    p.add_argument("--surv-role", default="USB-HUBA-OUTER-P2", help="registry role of the surveillance receiver (RX-B)")
    p.add_argument("--rate", type=int, default=1_024_000)
    p.add_argument("--freq", type=int, default=99_800_000, help="centre frequency, Hz (both receivers)")
    p.add_argument("--station-hz", type=int, default=100_000_000, help="target FM broadcast, Hz")
    p.add_argument("--ref-gain", type=int, default=77, help="tenths of dB")
    p.add_argument("--surv-gain", type=int, default=125, help="tenths of dB")
    p.add_argument("--seconds", type=float, default=5.0)
    p.add_argument("--buf-len", type=int, default=16384)
    p.add_argument("--buf-num", type=int, default=32)
    p.add_argument("--expect-sha256", default=OSMOCOM_SHA256, help="required driver DLL sha256 ('' to skip)")
    p.add_argument("--live-monitor", action="store_true",
                   help="run the causal synchroniser live in a separate process (Task 002D); writes live_sync.json")
    p.add_argument("--monitor-block-s", type=float, default=0.05)
    p.add_argument("--monitor-hist-s", type=float, default=0.5)
    p.add_argument("--monitor-max-backlog-s", type=float, default=1.0)
    p.add_argument("--monitor-buffer-s", type=float, default=4.0, help="monitor channel sliding-buffer length")
    p.add_argument("--monitor-ring-s", type=float, default=2.0, help="shared raw ring length per stream")
    p.add_argument("--record", choices=["stream", "ram"], default="stream",
                   help="stream: bounded ring + writer thread (Task 002F, up to 600 s); ram: whole-capture RAM buffer "
                        "written after cancel (Tasks 002A-002E, up to 60 s)")
    p.add_argument("--writer-buffer-s", type=float, default=30.0, help="streaming writer ring length per stream")
    p.add_argument("--abort-monitor-lapses", type=int, default=3,
                   help="stop the capture early once the live monitor has fallen behind this many times")
    p.add_argument("--warmup-s", type=float, default=0.0,
                   help="stream both receivers (IQ discarded) this long before the pre-check and capture; "
                        "devices stay open")
    p.set_defaults(func=cmd_dual_capture)

    p = sub.add_parser("verify-dual", help="offline verification of a dual-capture run")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_verify_dual)

    p = sub.add_parser("exp-002d", help="Phase 3 Task 002D: live-vs-offline comparison of a --live-monitor capture")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_exp_002d)

    p = sub.add_parser("exp-002c", help="Phase 3 Task 002C analysis steps (offline; raw untouched)")
    p.add_argument("step", choices=["align", "causal", "survey", "controls", "floor", "synthetic-floor", "compare", "plots"])
    p.add_argument("run_id", nargs="?")
    p.add_argument("--other-run", help="controls: run whose reference is paired with run_id's surveillance")
    p.add_argument("--empty-offset", type=int, help="controls: observed empty channel offset from centre, Hz")
    p.add_argument("--other-offset", type=int, help="controls: another observed station offset from centre, Hz")
    p.set_defaults(func=cmd_exp_002c)

    p = sub.add_parser("align-dual", help="Phase 3 Task 002B: offline delay/CFO/drift measurement of a dual capture")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_align_dual)
