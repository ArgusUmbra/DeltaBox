"""Dual-receiver / hybrid sweep commands: live capture (hybrid) and offline rendering (render)."""
import csv
import json
import os
import threading
import time

import numpy as np

from .devices import rtlsdr, registry


class ResourceSampler(threading.Thread):
    def __init__(self, period=0.1):
        super().__init__(daemon=True)
        import psutil
        self.p, self.psutil, self.period = psutil.Process(), psutil, period
        self.rows, self.stop_ev = [], threading.Event()

    def run(self):
        self.p.cpu_percent(None); self.psutil.cpu_percent(None)
        while not self.stop_ev.wait(self.period):
            self.rows.append({"t": time.perf_counter(), "proc_cpu_pct": self.p.cpu_percent(None),
                              "sys_cpu_pct": self.psutil.cpu_percent(None), "rss_mb": self.p.memory_info().rss / 2**20})


def cmd_hybrid(a):
    from .benchmarks import retune as R
    from .streaming.stream import AsyncStream
    from .sweep.engine import ReceiverWorker, build_schedule, run_engine
    from .sweep.plan import SweepPlan, flatten
    from .sweep.windows import lead_times
    from .provenance.runs import Run
    plan = SweepPlan.from_mhz(a.start, a.stop, a.step_khz, a.direction)
    passes = plan.passes(a.passes)
    seq = flatten(passes)
    freqs = [s[3] for s in seq]
    roles = a.receivers.split(",")
    wins, nrx = build_schedule(freqs, a.rate, len(roles), a.arch, a.channel_half_khz * 1000,
                               a.usable_fraction, int(a.dc_guard_khz * 1000))
    roles = roles[:nrx]
    lt = lead_times(wins, a.dwell, nrx)
    print(f"{a.arch}: {len(freqs)} slots, {len(wins)} windows, positions/window "
          f"{min(len(w.positions) for w in wins)}-{max(len(w.positions) for w in wins)}, "
          f"min lead {min([x for x in lt if x is not None], default=0) * 1e3:.0f} ms, receivers {roles}")
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"hybrid_{a.arch}_{int(a.dwell * 1000)}ms_{a.step_khz}k_{a.rate}", cfg)
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    devs, streams, workers, devinfo = [], [], [], {}
    lock = threading.Lock()
    secs = len(freqs) * a.dwell * (3 if a.policy == "hold" else 1) + 8
    try:
        resolved = registry.resolve_many(lib, roles)
        for role in roles:
            idx, port = resolved[role]
            d = rtlsdr.Device(lib, idx)
            d.configure(a.rate, wins[0].center_hz, None)
            gscan = None
            if a.gain == "auto":
                gain, gscan = R.pick_gain_band(lib, d, log=log)
            else:
                gain = int(a.gain); lib.rtlsdr_set_tuner_gain_mode(d.h, 1); lib.rtlsdr_set_tuner_gain(d.h, gain)
            lib.rtlsdr_set_center_freq(d.h, 98_000_000)
            devinfo[role] = {"index": idx, "port_path": port, "gain_tenth_db": gain, "gain_selection": gscan,
                             "gain_method": "band worst-case (8 probe frequencies)" if gscan else "fixed", "info": d.info()}
            print(f"  {role}: gain {gain / 10:.1f} dB")
            devs.append(d)
        log.drain()
        for role, d in zip(roles, devs):
            st = AsyncStream(d, max_seconds=secs, buf_len=a.buf_len, buf_num=a.buf_num, keep_iq=True)
            st.start()
            streams.append(st)
            w = ReceiverWorker(role, d, log, lock, a.ready_margin_ms / 1e3)
            w.start()
            workers.append(w)
        time.sleep(0.5)
        sampler = ResourceSampler(); sampler.start()
        res = run_engine(workers, wins, a.dwell, a.policy, pass_info=[(s[1], s[2]) for s in seq])
        time.sleep(0.3)
        sampler.stop_ev.set()
    finally:
        for w in workers:
            w.q.put(None)
        for w in workers:
            w.done.wait(5)
        for st in streams:
            st.stop()
        for d in devs:
            d.close()
    run.write_json("windows.json", [{"index": w.index, "center_hz": w.center_hz, "positions": w.positions,
                                     "lead_s": l} for w, l in zip(wins, lt)])
    run.write_jsonl("slots.jsonl", res["slots"])
    run.write_jsonl("resources.jsonl", sampler.rows)
    stream_meta = {}
    for role, st, w in zip(roles, streams, workers):
        b, t = st.timeline()
        np.savez_compressed(run.path(f"timeline_{role}.npz"), cb_bytes=b, cb_time=t)
        st.iq_bytes().tofile(run.path(f"iq_{role}.u8"))
        run.write_jsonl(f"commands_{role}.jsonl", w.records)
        stream_meta[role] = {"throughput_ratio": st.throughput_ratio(), "bytes": int(st.bytes),
                             "callbacks": int(st.n_cb), "overflow": st.overflow, "rc": st.rc}
    run.note(devices=devinfo, streams=stream_meta, dll=rtlsdr.dll_info(lib), T0=res["T0"], t_end=res["t_end"],
             slip_total_ms=res["slip_total_ms"], driver_msgs_total=log.close(), plan={
                 "start_hz": plan.start_hz, "stop_hz": plan.stop_hz, "step_hz": plan.step_hz,
                 "direction": plan.direction, "passes": a.passes, "count_per_pass": plan.count})
    run.finalize()
    sl = res["slots"]
    missed = sum(s["deadline_missed"] for s in sl)
    print(f"slots {len(sl)}, window deadlines missed {missed}/{len(wins)}, slip {res['slip_total_ms']:.0f} ms, "
          f"wall {res['t_end'] - res['T0']:.2f} s (nominal {len(sl) * a.dwell:.2f} s)")
    for role, m in stream_meta.items():
        print(f"  {role}: throughput {m['throughput_ratio']:.5f}")
    print(f"raw: {run.dir}")
    if a.render:
        render(run.id)


TIMING_EVIDENCE_S = 0.100
NO_SIGNAL_RMS = 0.62     # ADC idle floor ~0.45-0.6 (8-bit IQ, offset 127.4); ambiguous with very low gain in empty windows


def render(run_id, out_name="sweep.wav"):
    from scipy.io import wavfile
    from .provenance.runs import RAW, load_jsonl, processed_dir
    from .dsp import fm
    from .dsp.settle import TimeModel, analyze_retunes, u8_to_complex
    d = os.path.join(RAW, run_id)
    man = json.load(open(os.path.join(d, "manifest.json")))
    rate = man["config"]["rate"]
    slots = load_jsonl(os.path.join(d, "slots.jsonl"))
    T0 = man["T0"]
    design = fm.design(rate)
    roles = list(man["devices"])
    data = {}
    t_cpu0 = time.process_time()
    for role in roles:
        tl = np.load(os.path.join(d, f"timeline_{role}.npz"))
        raw = np.fromfile(os.path.join(d, f"iq_{role}.u8"), np.uint8)
        cmds = load_jsonl(os.path.join(d, f"commands_{role}.jsonl"))
        rows = []
        for i, c in enumerate(cmds):
            rows.append({"seq": c["window"], "test": "window", "from_hz": cmds[i - 1]["to_hz"] if i else 98_000_000,
                         "to_hz": c["to_hz"], "step_hz": c["to_hz"] - (cmds[i - 1]["to_hz"] if i else 98_000_000),
                         "api_ms": c["api_ms"], "pll_not_locked": c["pll_not_locked_any_rx"],
                         "t_start": c["t_start"], "t_end": c["t_end"], "window": c["window"]})
        t_first, t_last = float(tl["cb_time"][0]), float(tl["cb_time"][-1])
        guard = [{"seq": -1, "test": "guard", "from_hz": 0, "to_hz": 98_000_000, "step_hz": 0, "api_ms": 0,
                  "pll_not_locked": False, "t_start": t_first + 0.05, "t_end": t_first + 0.051}]
        tail = [{"seq": -2, "test": "guard", "from_hz": 0, "to_hz": 0, "step_hz": 0, "api_ms": 0,
                 "pll_not_locked": False, "t_start": t_last - 0.01, "t_end": t_last}]
        settle = analyze_retunes(raw, tl["cb_bytes"], tl["cb_time"], rate, guard + rows + tail)
        by_window = {}
        for r, s in zip(rows, settle):
            by_window[r["window"]] = s
        data[role] = {"x": u8_to_complex(raw), "tm": TimeModel(tl["cb_bytes"].astype(float), tl["cb_time"], rate),
                      "settle": by_window, "cmds": {c["window"]: c for c in cmds}}
    total = int(round((slots[-1]["t_end"] - T0) * fm.AUDIO_RATE))
    audio = np.zeros(total, np.float32)
    events = []
    demod_cpu = 0.0
    verify_cpu = time.process_time() - t_cpu0
    pre = int(0.003 * rate)
    post = int(0.003 * rate)
    blur = design.impulse_span_s
    for s in slots:
        D = data[s["rx"]]
        loc = D["tm"].local(s["t_start"])
        t0, drift, _ = loc
        n0 = int(round((s["t_start"] - t0) * rate)); n1 = int(round((s["t_end"] - t0) * rate))
        a0 = int(round((s["t_start"] - T0) * fm.AUDIO_RATE)); a1 = int(round((s["t_end"] - T0) * fm.AUDIO_RATE))
        st = D["settle"].get(s["window"], {})
        cmd = D["cmds"].get(s["window"], {})
        status = st.get("status")
        if status == "ok":
            t_valid = cmd["t_start"] + st["valid_from_start_ms"] / 1e3
            usable = max(0.0, s["t_end"] - max(s["t_start"] + blur, t_valid))
            dur = s["t_end"] - s["t_start"]
            verdict = "valid" if t_valid <= s["t_start"] - blur else ("invalid" if usable <= 0 else "partial")
        else:
            t_valid, usable, verdict = None, None, "unverified"
            # timing-only evidence: retune returned long before use (worst IQ-verified settle
            # observed in Phase 1 was +28.3 ms after return); NOT counted as IQ-verified
            if cmd and s["t_start"] - cmd["t_end"] >= TIMING_EVIDENCE_S:
                verdict = "valid_by_timing"
        # receiver health: IQ power at the ADC idle floor means no RF reached the ADC (the
        # "deaf receiver" state found in Phase 1) - this overrides every other verdict
        iq_rms = float(np.sqrt(np.mean(np.abs(D["x"][max(n0, 0):max(n1, 1)]) ** 2) / 2)) if n1 > n0 else None   # per I/Q component
        if iq_rms is not None and iq_rms < NO_SIGNAL_RMS:
            verdict = "no_signal"
        seg = None
        if n0 - pre >= 0 and n1 + post <= len(D["x"]):
            x = D["x"][n0 - pre:n1 + post]
            td = time.process_time()
            seg = fm.demod_aligned(x, design, s["offset_hz"], n0 - pre, n0, n1)
            demod_cpu += time.process_time() - td
            m = min(len(seg), a1 - a0)
            audio[a0:a0 + m] = seg[:m]
        events.append({
            "seq": s["seq"], "pass": s["pass"], "pos_index": s["pos_index"], "freq_hz": s["freq_hz"],
            "rx": s["rx"], "window": s["window"], "center_hz": s["center_hz"], "offset_hz": s["offset_hz"],
            "audio_start_sample": a0, "audio_end_sample": a1,
            "audio_start_s": a0 / fm.AUDIO_RATE, "audio_end_s": a1 / fm.AUDIO_RATE,
            "rf_host_start": s["t_start"] - T0, "rf_host_end": s["t_end"] - T0,
            "rf_sample_start": n0, "rf_sample_end": n1,
            "t_scheduled_rel": s["t_scheduled"] - T0, "slot_lateness_ms": s["lateness_ms"],
            "deadline_missed": s["deadline_missed"], "extended_ms": s.get("extended_ms", 0.0),
            "window_retune_settle_status": status,
            "valid_from_rel": (t_valid - T0) if t_valid else None,
            "usable_ms": usable * 1e3 if usable is not None else None,
            "slot_ms": (s["t_end"] - s["t_start"]) * 1e3, "verdict": verdict, "iq_rms": iq_rms,
            "timemodel_drift_ms": drift * 1e3, "rendered": seg is not None,
            "dsp_delay_compensated_ms": design.group_delay_s * 1e3, "boundary_blur_ms": blur * 1e3})
    cpu = time.process_time() - t_cpu0
    out = processed_dir(run_id)
    pk = np.abs(audio).max() or 1
    wavfile.write(os.path.join(out, out_name), fm.AUDIO_RATE, (audio / max(pk, 1.0) * 0.9 * 32767).astype(np.int16))
    with open(os.path.join(out, "events.jsonl"), "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    with open(os.path.join(out, "events.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(events[0]))
        w.writeheader(); w.writerows(events)
    verdicts = {v: sum(1 for e in events if e["verdict"] == v)
                for v in ("valid", "valid_by_timing", "partial", "invalid", "unverified", "no_signal")}
    us = [e["usable_ms"] for e in events if e["usable_ms"] is not None]
    summary = {"run_id": run_id, "slots": len(events), "verdicts": verdicts,
               "deadline_missed_windows": sum(e["deadline_missed"] for e in events),
               "usable_ms_min": min(us) if us else None, "usable_ms_median": float(np.median(us)) if us else None,
               "render_cpu_s": cpu, "audio_s": total / fm.AUDIO_RATE, "render_cpu_per_audio_s": cpu / (total / fm.AUDIO_RATE),
               "verify_cpu_s": verify_cpu, "demod_cpu_s": demod_cpu,
               "demod_cpu_per_audio_s": demod_cpu / (total / fm.AUDIO_RATE),
               "settle_status": {role: {k: v.get("status") for k, v in D["settle"].items()} for role, D in data.items()},
               "dsp": {"decim": design.decim, "ch_rate": design.ch_rate, "ch_taps": len(design.ch_taps),
                       "group_delay_ms": design.group_delay_s * 1e3, "blur_ms": blur * 1e3}}
    with open(os.path.join(out, "render_summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print(f"render: {len(events)} slots {verdicts}; usable ms min {summary['usable_ms_min']} median "
          f"{summary['usable_ms_median']}; demod {summary['demod_cpu_per_audio_s']:.3f} CPU-s per audio-s "
          f"(verification analysis {verify_cpu:.1f} CPU-s)")
    print(f"wav: {os.path.join(out, out_name)}")
    return summary


def cmd_render(a):
    render(a.run_id)


def register(sub):
    p = sub.add_parser("hybrid", help="live multi-receiver sequential sweep")
    p.add_argument("--arch", choices=["hybrid", "alternate", "single"], default="hybrid")
    p.add_argument("--receivers", default="RX-A,RX-B")
    p.add_argument("--rate", type=int, default=1_024_000)
    p.add_argument("--start", default="88.0"); p.add_argument("--stop", default="108.0")
    p.add_argument("--step-khz", default="100")
    p.add_argument("--direction", default="bounce", choices=["ascending", "descending", "bounce"])
    p.add_argument("--passes", type=int, default=2)
    p.add_argument("--dwell", type=float, default=0.05)
    p.add_argument("--policy", choices=["record", "hold"], default="record")
    p.add_argument("--ready-margin-ms", type=float, default=5.0,
                   help="online readiness margin after API return (set from measured settle p99)")
    p.add_argument("--channel-half-khz", type=float, default=100)
    p.add_argument("--usable-fraction", type=float, default=0.8)
    p.add_argument("--dc-guard-khz", type=float, default=0)
    p.add_argument("--gain", default="auto")
    p.add_argument("--buf-len", type=int, default=16384)
    p.add_argument("--buf-num", type=int, default=32)
    p.add_argument("--no-render", dest="render", action="store_false")
    p.set_defaults(func=cmd_hybrid)

    p = sub.add_parser("render", help="WAV + frequency-event log from a hybrid run")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_render)
