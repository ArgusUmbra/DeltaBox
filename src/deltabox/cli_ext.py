"""Additional deltabox-bench subcommands (settling, dual/hybrid, rendering, reports)."""
import json
import os

import numpy as np

from .devices import rtlsdr, registry


def settle_targets(names, reps):
    from .sweep.plan import SweepPlan
    seq = []
    for name in names:
        if name == "adj100":
            up = SweepPlan(88_000_000, 92_000_000, 100_000).positions()
            seq += [(name, f) for f in up + up[::-1][1:]]
        elif name == "adj10":
            up = SweepPlan(99_000_000, 99_400_000, 10_000).positions()
            seq += [(name, f) for f in up + up[::-1][1:]]
        elif name == "wide":
            seq += [(name, f) for _ in range(reps) for f in (88_000_000, 108_000_000)]
            seq += [(name, f) for _ in range(reps) for f in (90_000_000, 105_000_000)]
        elif name == "alt":
            seq += [(name, f) for _ in range(reps) for f in (99_100_000, 99_200_000)]
        elif name == "divider":   # mix_div 32 <-> 16 boundary at RF ~107.055 MHz (LO = RF + 3.57 MHz)
            seq += [(name, f) for _ in range(reps) for f in (107_000_000, 107_100_000)]
        elif name == "t88_98":    # Phase 2 Task 6B transitions (each also yields the reverse step)
            seq += [(name, f) for _ in range(reps) for f in (88_000_000, 98_000_000)]
        elif name == "t88_881":
            seq += [(name, f) for _ in range(reps) for f in (88_000_000, 88_100_000)]
        elif name == "c89_98":
            seq += [(name, f) for _ in range(reps) for f in (89_000_000, 98_000_000)]
        elif name == "same":      # re-program the current frequency: glitch check only
            seq += [(name, 98_000_000) for _ in range(reps)]
        else:
            raise ValueError(name)
    return seq


def cmd_settle(a):
    from .benchmarks import retune as R
    from .streaming.stream import AsyncStream
    from .provenance.runs import Run
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    targets = settle_targets(a.patterns.split(","), a.repeats)
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"settle_{a.device}_{a.rate}", cfg)
    dev = rtlsdr.Device(lib, index)
    info = dev.info()
    dev.configure(a.rate, 98_000_000, None)
    gain, scan = R.pick_gain(lib, dev, 98_000_000, log=log) if a.gain == "auto" else (int(a.gain), [])
    if a.gain != "auto":
        lib.rtlsdr_set_tuner_gain_mode(dev.h, 1); lib.rtlsdr_set_tuner_gain(dev.h, gain)
    lib.rtlsdr_set_center_freq(dev.h, 98_000_000)
    level = R.clip_stats(lib, dev)
    run.note(device={"role": a.device, "index": index, "port_path": port}, device_info=info,
             dll=rtlsdr.dll_info(lib), gain_tenth_db=gain, gain_scan=scan, level_at_98mhz=level)
    print(f"level at 98 MHz: rms {level['rms']:.1f}, clipped {level['clip_frac']:.2e}")
    seconds = len(targets) * a.dwell + 3
    print(f"{a.device}: {len(targets)} retunes, dwell {a.dwell * 1e3:.0f} ms, ~{seconds:.0f} s, "
          f"{seconds * a.rate * 2 / 1e6:.0f} MB IQ, gain {gain / 10} dB")
    st = AsyncStream(dev, max_seconds=seconds + 5, buf_len=a.buf_len, buf_num=a.buf_num, keep_iq=True)
    st.start()
    import time
    time.sleep(0.5)
    rows, cur, seq = [], 98_000_000, 0
    meta = {"mode": "stream", "rate": a.rate, "role": a.device, "gain_tenth_db": gain}
    for name in dict.fromkeys(t[0] for t in targets):
        tg = [f for n, f in targets if n == name]
        rs = R.run_sequence(dev, log, name, tg, cur, a.dwell, st, seq, meta)
        rows += rs; seq += len(rs); cur = tg[-1]
    # closing marker so the last retune has a full dwell after it
    time.sleep(a.dwell)
    rows += R.run_sequence(dev, log, "end", [cur], cur, 0, st, seq, meta)
    time.sleep(0.3)
    st.stop()
    dev.close()
    b, t = st.timeline()
    np.savez_compressed(run.path("stream_timeline.npz"), cb_bytes=b, cb_time=t)
    st.iq_bytes().tofile(run.path("iq.u8"))
    run.write_jsonl("retunes.jsonl", rows)
    run.note(stream={"callbacks": int(st.n_cb), "bytes": int(st.bytes), "overflow": st.overflow,
                     "throughput_ratio": st.throughput_ratio(), "rc": st.rc,
                     "buf_len": a.buf_len, "buf_num": a.buf_num},
             driver_msgs_total=log.close())
    run.finalize()
    print(f"throughput {st.throughput_ratio():.5f}; unlock reports {sum(r['pll_not_locked'] for r in rows)}/{len(rows)}")
    print(f"raw: {run.dir}")
    if a.analyze:
        analyze_settle(run.id)


HC_MIN_SEP_DB = 6.0
NO_SIGNAL_RMS = 0.62   # ADC idle floor: a reference at this level is a deaf receiver, not RF


def is_high_confidence(r):
    """Reference spectra differ by >= 6 dB rms and every reference frame classifies to its own side."""
    return (r.get("status") == "ok" and r["ref_sep_db"] >= HC_MIN_SEP_DB
            and r["ref_a_correct"] == 1.0 and r["ref_b_correct"] == 1.0
            and r.get("a_rms", 0) >= NO_SIGNAL_RMS and r.get("b_rms", 0) >= NO_SIGNAL_RMS)


def analyze_settle(run_id, out_dir=None, resolver=None):
    """out_dir: write there instead of results/processed/<run_id>; resolver: a provenance.evidence.Resolver."""
    from .provenance.runs import load_jsonl, processed_dir
    from .provenance.evidence import run_dir
    from .dsp.settle import analyze_retunes
    from .analysis.stats import summarize
    d = run_dir(run_id, resolver)                         # registered runs: verified local original or archive copy
    man = json.load(open(os.path.join(d, "manifest.json")))
    rate = man["config"]["rate"]
    rows = load_jsonl(os.path.join(d, "retunes.jsonl"))
    tl = np.load(os.path.join(d, "stream_timeline.npz"))
    raw = np.fromfile(os.path.join(d, "iq.u8"), np.uint8)
    res = analyze_retunes(raw, tl["cb_bytes"], tl["cb_time"], rate, rows)
    out = processed_dir(run_id) if out_dir is None else out_dir
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "settle.jsonl"), "w") as f:
        for r in res:
            f.write(json.dumps(r) + "\n")
    summ = {}
    for test in dict.fromkeys(r["test"] for r in res):
        rs = [r for r in res if r["test"] == test]
        ok = [r for r in rs if r["status"] == "ok"]
        hc = [r for r in ok if is_high_confidence(r)]
        summ[test] = {"n": len(rs), "ok": len(ok), "high_confidence": len(hc),
                      "deaf_b": sum(1 for r in rs if r.get("b_rms", 99) < NO_SIGNAL_RMS),
                      "hc_valid_from_start_ms": summarize([r["valid_from_start_ms"] for r in hc]),
                      "hc_valid_from_end_ms": summarize([r["valid_from_end_ms"] for r in hc]),
                      "hc_glitch_span_ms": summarize([r["glitch_span_ms"] for r in hc]),
                      "status_counts": {s: sum(1 for r in rs if r["status"] == s) for s in dict.fromkeys(r["status"] for r in rs)},
                      "valid_from_start_ms": summarize([r["valid_from_start_ms"] for r in ok]),
                      "valid_from_end_ms": summarize([r["valid_from_end_ms"] for r in ok]),
                      "old_last_from_start_ms": summarize([r["old_last_from_start_ms"] for r in ok]),
                      "gap_ms": summarize([r["gap_ms"] for r in ok]),
                      "freq_aligned_from_start_ms": summarize([r["freq_aligned_from_start_ms"] for r in ok]),
                      "freq_aligned_from_end_ms": summarize([r["freq_aligned_from_end_ms"] for r in ok]),
                      "freq_tol_hz": summarize([r["freq_tol_hz"] for r in ok]),
                      "glitch_span_ms": summarize([r["glitch_span_ms"] for r in ok]),
                      "api_ms": summarize([r["api_ms"] for r in rs]),
                      "unlock_reports": sum(1 for r in rs if r["pll_not_locked"]),
                      "unlock_ok_valid_from_end_ms": summarize([r["valid_from_end_ms"] for r in ok if r["pll_not_locked"]]),
                      "drift_ms_absmax": float(np.nanmax(np.abs([r.get("drift_ms", np.nan) for r in rs]))) if rs else None}
    with open(os.path.join(out, "settle_summary.json"), "w") as f:
        json.dump(summ, f, indent=1)
    for test, s in summ.items():
        v, e, g = s["valid_from_start_ms"], s["valid_from_end_ms"], s["gap_ms"]
        print(f"{test:8s} ok {s['ok']}/{s['n']} high-confidence {s['high_confidence']} {s['status_counts']}")
        h = s["hc_valid_from_end_ms"]
        if h.get("n"):
            print(f"   [HC]  valid-from-return median {h['median']:.1f} p95 {h['p95']:.1f} p99 {h['p99']:.1f} max {h['max']:.1f} ms; "
                  f"from-start median {s['hc_valid_from_start_ms']['median']:.1f} max {s['hc_valid_from_start_ms']['max']:.1f}; "
                  f"glitch max {s['hc_glitch_span_ms']['max']:.1f} ms")
        if v.get("n"):
            print(f"         valid-from-start median {v['median']:.1f} p99 {v['p99']:.1f} max {v['max']:.1f} | "
                  f"from-return median {e['median']:.1f} p99 {e['p99']:.1f} max {e['max']:.1f} | "
                  f"gap median {g.get('median', float('nan')):.1f} max {g.get('max', float('nan')):.1f} ms | unlock {s['unlock_reports']}")
            fa = s["freq_aligned_from_end_ms"]
            if fa.get("n"):
                print(f"         freq-aligned from-return median {fa['median']:.1f} p95 {fa['p95']:.1f} max {fa['max']:.1f} ms "
                      f"(tol median {s['freq_tol_hz']['median'] / 1e3:.1f} kHz)")
    return summ


def cmd_analyze_settle(a):
    analyze_settle(a.run_id)


def cmd_ctrl_latency(a):
    """Time API calls whose USB control-transfer count is known from source (2 each), idle and streaming."""
    import time
    from .streaming.stream import AsyncStream
    from .provenance.runs import Run
    from .analysis.stats import summarize
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    run = Run(f"ctrl_latency_{a.device}_{a.rate}", {k: v for k, v in vars(a).items() if k != "func"})
    dev = rtlsdr.Device(lib, index)
    dev.configure(a.rate, 98_000_000, 166)
    lib.rtlsdr_set_center_freq(dev.h, 98_100_000)
    calls = {  # name: (callable, control transfers per call per B:librtlsdr.c)
        "set_agc_mode(0)": (lambda: lib.rtlsdr_set_agc_mode(dev.h, 0), 2),      # demod_write_reg: OUT + dummy IN
        "set_testmode(0)": (lambda: lib.rtlsdr_set_testmode(dev.h, 0), 2),      # demod_write_reg: OUT + dummy IN
        "set_center_freq(adjacent)": (None, 22),
    }
    rows = []
    for mode in ("idle", "stream"):
        st = None
        if mode == "stream":
            st = AsyncStream(dev, max_seconds=600, keep_iq=False); st.start()
        for name, (fn, n_xfer) in calls.items():
            for k in range(a.n):
                if fn is None:
                    f = 98_000_000 + (k % 2) * 100_000
                    t0 = time.perf_counter(); rc = lib.rtlsdr_set_center_freq(dev.h, f); t1 = time.perf_counter()
                else:
                    t0 = time.perf_counter(); rc = fn(); t1 = time.perf_counter()
                rows.append({"mode": mode, "call": name, "transfers": n_xfer, "ms": (t1 - t0) * 1e3, "rc": rc,
                             "unlock": any("PLL not locked" in m for m in log.drain())})
        if st:
            st.stop()
    dev.close()
    run.write_jsonl("ctrl_latency.jsonl", rows)
    run.note(device={"role": a.device, "index": index, "port_path": port}, dll=rtlsdr.dll_info(lib))
    run.finalize()
    for mode in ("idle", "stream"):
        for name, (_, n_xfer) in calls.items():
            s = summarize([r["ms"] for r in rows if r["mode"] == mode and r["call"] == name])
            print(f"{mode:6s} {name:28s} n={s['n']} median {s['median']:.3f} ms  p99 {s['p99']:.3f}  "
                  f"=> {s['median'] / n_xfer:.3f} ms per control transfer")
    print(f"raw: {run.dir}")


def cmd_deaf_probe(a):
    """Controlled reproduction of the 'deaf receiver' state: repeated jumps at fixed gains,
    IQ RMS measured after each retune (read_sync, stream stopped).  RMS ~0.5-0.7 = ADC floor."""
    import ctypes as C
    import time
    from .benchmarks import retune as R
    from .provenance.runs import Run
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    run = Run(f"deaf_probe_{a.device}", {k: v for k, v in vars(a).items() if k != "func"})
    dev = rtlsdr.Device(lib, index)
    dev.configure(a.rate, 98_000_000, None)
    lib.rtlsdr_set_tuner_gain_mode(dev.h, 1)
    seq = [int(round(float(f) * 1e6)) for f in a.sequence.split(",")]
    rows = []
    for g in (int(x) for x in a.gains.split(",")):
        lib.rtlsdr_set_tuner_gain(dev.h, g)
        lib.rtlsdr_set_center_freq(dev.h, 98_000_000)
        for rep in range(a.repeats):
            for f in seq:
                t0 = time.perf_counter(); rc = lib.rtlsdr_set_center_freq(dev.h, f); t1 = time.perf_counter()
                msgs = log.drain()
                lv = R.clip_stats(lib, dev, 65536)
                row = {"gain_tenth_db": g, "rep": rep, "to_hz": f, "rc": rc, "api_ms": (t1 - t0) * 1e3,
                       "rms": lv["rms"], "clip_frac": lv["clip_frac"], "deaf": lv["rms"] < 0.8,
                       "pll_not_locked": any("PLL not locked" in m for m in msgs), "driver_msgs": msgs}
                if a.recover and row["deaf"]:
                    # recovery attempt 1: re-program the same frequency; attempt 2: approach via f + 1 MHz
                    lib.rtlsdr_set_center_freq(dev.h, f)
                    r1 = R.clip_stats(lib, dev, 65536)["rms"]
                    r2 = None
                    if r1 < 0.8:
                        lib.rtlsdr_set_center_freq(dev.h, f + 1_000_000); lib.rtlsdr_set_center_freq(dev.h, f)
                        r2 = R.clip_stats(lib, dev, 65536)["rms"]
                    row.update(recover_same_rms=r1, recover_via_rms=r2, recovered_by=(
                        "same" if r1 >= 0.8 else ("via+1MHz" if r2 is not None and r2 >= 0.8 else "none")))
                    log.drain()
                rows.append(row)
    dev.close()
    run.write_jsonl("deaf_probe.jsonl", rows)
    run.note(device={"role": a.device, "index": index, "port_path": port}, dll=rtlsdr.dll_info(lib))
    run.finalize()
    for g in dict.fromkeys(r["gain_tenth_db"] for r in rows):
        for f in seq:
            rs = [r for r in rows if r["gain_tenth_db"] == g and r["to_hz"] == f]
            print(f"{a.device} gain {g / 10:5.1f} dB  -> {f / 1e6:6.1f} MHz: deaf {sum(r['deaf'] for r in rs):3d}/{len(rs)}  "
                  f"unlock-msg {sum(r['pll_not_locked'] for r in rs):3d}  rms median {np.median([r['rms'] for r in rs]):.1f}"
                  + (f"  recovered same/via/none {sum(r.get('recovered_by') == 'same' for r in rs)}/"
                     f"{sum(r.get('recovered_by') == 'via+1MHz' for r in rs)}/{sum(r.get('recovered_by') == 'none' for r in rs)}"
                     if a.recover else ""))
    print(f"raw: {run.dir}")


TRIGGER_TESTS = {"A": (88_000_000, 98_000_000), "B": (88_000_000, 108_000_000), "C": (107_000_000, 108_000_000),
                 "D": (108_000_000, 88_000_000), "E": (98_000_000, 89_000_000)}
# Phase 2 Task 3: start-frequency sweep to one destination across the tracking-filter boundary (RF 88.375 MHz
# at 2.048 MSPS / IF 1.625 MHz), plus the 90 -> 105 MHz link to the Phase 1 settle-run onsets
TASK3_TESTS = {f"S{f / 1e6:.1f}": (f, 98_000_000) for f in
               (88_000_000, 88_100_000, 88_200_000, 88_300_000, 88_400_000, 88_500_000, 89_000_000, 90_000_000)}
TASK3_TESTS["C90-105"] = (90_000_000, 105_000_000)
# the most informative Task-3 contrasts, for the second receiver: the effect (88.0), the last start inside the
# lowest tracking-filter range (88.3) and the first outside it (88.4)
TASK3_CONTRAST = {k: TASK3_TESTS[k] for k in ("S88.0", "S88.3", "S88.4")}
# Phase 2 Task 4 Test B: the 88.0 MHz transition in isolation (B1 is a 3-step chain)
TASK4B_TESTS = {"B1": (87_800_000, 88_000_000, 88_100_000, 88_200_000), "B2": (88_000_000, 98_000_000),
                "B3": (87_900_000, 98_000_000), "B4": (88_100_000, 98_000_000)}
# Phase 2 Task 5: USB-topology comparison (per-test repetition counts)
TASK5_TESTS = {"T88-98": (88_000_000, 98_000_000), "T88-88.1": (88_000_000, 88_100_000), "C89-98": (89_000_000, 98_000_000)}
TRIGGER_PRESETS = {"task2": TRIGGER_TESTS, "task3": TASK3_TESTS, "task3-contrast": TASK3_CONTRAST, "task4b": TASK4B_TESTS,
                   "task5": TASK5_TESTS}
PRESET_REPEATS = {"task5": {"T88-98": 30, "T88-88.1": 15, "C89-98": 15}}
# Phase 2 Task 6B: one balanced A/B block (two blocks per driver -> 30 / 16 / 16 attempts per driver)
TRIGGER_PRESETS["task6b-block"] = TASK5_TESTS
PRESET_REPEATS["task6b-block"] = {"T88-98": 15, "T88-88.1": 8, "C89-98": 8}
# Phase 2 Task 6C: retune confirmation at the selected osmocom gain
TRIGGER_PRESETS["task6c"] = TASK5_TESTS
PRESET_REPEATS["task6c"] = {"T88-98": 20, "T88-88.1": 10, "C89-98": 10}


def cmd_trigger_matrix(a):
    """Phase 2 Task 2: shuffled retune-trigger trials with healthy-start verification and recovery logging."""
    import shutil
    from .benchmarks import trigger as T
    from .provenance.runs import Run, ROOT
    free_gb = shutil.disk_usage(ROOT).free / 2**30
    if free_gb < 1.0:
        raise SystemExit(f"only {free_gb:.2f} GB free - refusing to capture")
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    if_hz = T.r82xx_if_hz(a.rate)
    tests = TRIGGER_PRESETS[a.preset]
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"trigger_matrix_{a.preset}_{a.device}_{a.rate}" if a.preset != "task2" else f"trigger_matrix_{a.device}_{a.rate}", cfg)
    snap_path = run.path("snapshots.u8")
    fh = open(snap_path, "wb")

    def saver(i, raw):
        off = fh.tell()
        fh.write(raw.tobytes())
        return {"offset": off, "bytes": int(len(raw))}

    dev = T.RtlDevice(lib, log, index, a.rate, a.gain)
    meta = {"device": {"role": a.device, "index": index, "port_path": port}, "dll": rtlsdr.dll_info(lib),
            "device_info": dev.info(), "free_gb_at_start": free_gb,
            "tuner_plan_from_source": {"if_hz": if_hz, "divider_boundary_rf_hz": T.divider_boundary_rf_hz(if_hz),
                                       "note": "IF from r82xx_set_bandwidth(bw = sample rate); not read back from hardware"},
            "tests": {k: list(v) for k, v in tests.items()}, "preset": a.preset,
            "mux_range_mhz": {str(f): T.mux_range(f, if_hz) for p in tests.values() for f in p},
            "reference": {"hz": a.ref_hz, "carrier_offset_hz": a.ref_offset_hz}}
    run.note(**meta)
    print(f"{a.device}: rate {meta['device_info']['actual_rate']} gain {meta['device_info']['gain_tenth_db'] / 10} dB, "
          f"IF {if_hz} Hz (source), divider boundary {T.divider_boundary_rf_hz(if_hz) / 1e6:.3f} MHz, free {free_gb:.1f} GB")
    ex = T.Experiment(dev, a.rate, if_hz, a.ref_hz, a.ref_offset_hz, saver=saver)
    freqs = sorted({f for p in tests.values() for f in p})
    results = []
    try:
        if ex.calibrate(freqs, reps=3):
            print("baseline:", {f / 1e6: round(b["rms"], 1) for f, b in ex.baseline.items()})
            reps = a.repeats if a.repeats else PRESET_REPEATS.get(a.preset, 30)
            run.note(repeats_used=reps)
            results = ex.run_trials(tests, reps, a.seed)
    finally:
        dev.close()
        fh.close()
    run.write_jsonl("events.jsonl", ex.events)
    run.write_jsonl("trials.jsonl", results)
    run.note(baseline={str(k): v for k, v in ex.baseline.items()}, quiet_rms=ex.quiet_rms, aborted=ex.aborted,
             driver_msgs_total=log.close())
    run.finalize()
    for name in tests:
        rs = [r for r in results if r["test"] == name]
        done = [r for r in rs if r["status"] == "done"]
        lab = {k: sum(1 for r in done if r["dest_label"] == k) for k in ("HEALTHY", "ADC_FLOOR", "AMBIGUOUS", "STALE_OR_MISSING")}
        print(f"  {name} {'->'.join(f'{f / 1e6:.1f}' for f in tests[name])}: healthy-start {len(done)}/{len(rs)} "
              f"dest {lab} recoveries {dict(__import__('collections').Counter(r.get('recovery') for r in done if not str(r.get('recovery')).startswith('immediate')))}")
    if ex.aborted:
        print("ABORTED:", ex.aborted)
    print(f"raw: {run.dir}")


def cmd_physical_sweep(a):
    """Phase 2 Task 4 Test A: physical retune through every position (no channelization), short snapshots."""
    import shutil
    from .benchmarks import trigger as T
    from .provenance.runs import Run, ROOT
    from .sweep.plan import SweepPlan
    free_gb = shutil.disk_usage(ROOT).free / 2**30
    if free_gb < 1.0:
        raise SystemExit(f"only {free_gb:.2f} GB free - refusing to capture")
    plan = SweepPlan.from_mhz(a.start, a.stop, a.step_khz, "ascending")
    freqs = plan.positions()
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    if_hz = T.r82xx_if_hz(a.rate)
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"physical_sweep_{a.device}_{a.rate}", cfg)
    fh = open(run.path("snapshots.u8"), "wb")

    def saver(i, raw):
        off = fh.tell()
        fh.write(raw.tobytes())
        return {"offset": off, "bytes": int(len(raw))}

    snap = int(a.rate * 2 * a.snap_ms / 1000) // 512 * 512
    dev = T.RtlDevice(lib, log, index, a.rate, a.gain, snap_bytes=snap, flush_bytes=int(a.rate * 2 * 0.016) // 512 * 512)
    checks = [(90_000_000, 100_000)]          # a second station at +100 kHz, in addition to the reference
    run.note(device={"role": a.device, "index": index, "port_path": port}, dll=rtlsdr.dll_info(lib), device_info=dev.info(),
             free_gb_at_start=free_gb, plan={"start_hz": plan.start_hz, "stop_hz": plan.stop_hz, "step_hz": plan.step_hz,
                                             "positions": plan.count},
             tuner_plan_from_source={"if_hz": if_hz, "divider_boundary_rf_hz": T.divider_boundary_rf_hz(if_hz)},
             reference={"hz": a.ref_hz, "carrier_offset_hz": a.ref_offset_hz},
             extra_station_checks=[list(c) for c in checks], snapshot_bytes=snap, dwell_target_ms=a.snap_ms)
    print(f"{a.device}: {plan.count} positions {plan.start_hz / 1e6}-{plan.stop_hz / 1e6} MHz, {a.sweeps} sweeps, "
          f"snapshot {snap} B ({snap / 2 / a.rate * 1e3:.1f} ms), free {free_gb:.1f} GB")
    ex = T.Experiment(dev, a.rate, if_hz, a.ref_hz, a.ref_offset_hz, saver=saver)
    sweeps = []
    try:
        for k in range(a.sweeps):
            out = ex.physical_sweep(freqs, k, checks)
            sweeps.append(out)
            sw = [ex.events[i] for i in out.get("events", []) if ex.events[i].get("role") == "sweep"]
            if sw:
                print(f"  sweep {k}: {out['status']}, {len(sw)} positions, wall {out['sweep_wall_s']:.1f} s, "
                      f"cycle median {np.median([e['cycle_ms'] for e in sw]):.1f} ms (api {np.median([e['api_ms'] for e in sw]):.1f}), "
                      f"pinned {sum(1 for e in sw if e['rms'] < 0.75 and e['pct_iq_both_127_128'] >= 90)}, "
                      f"pre {out['pre_health']} post {out.get('post_health')} rec {out.get('post_recovery')}")
            else:
                print(f"  sweep {k}: {out['status']}")
    finally:
        dev.close()
        fh.close()
    run.write_jsonl("events.jsonl", ex.events)
    run.write_jsonl("sweeps.jsonl", sweeps)
    run.note(aborted=ex.aborted, driver_msgs_total=log.close())
    run.finalize()
    print(f"raw: {run.dir}")


def cmd_stream_check(a):
    """Phase 2 Task 6C: one continuous stream (rf or counter mode); compact statistics only, no IQ."""
    import shutil
    import time
    from .benchmarks import streamcheck as S
    from .cli_hybrid import ResourceSampler
    from .provenance.runs import Run, ROOT
    if shutil.disk_usage(ROOT).free < 2**30:
        raise SystemExit("less than 1 GB free")
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"stream_check_{a.mode}_{a.device}", cfg)
    dev = rtlsdr.Device(lib, index)
    info = dev.info()
    conf = dev.configure(a.rate, a.freq, a.gain)
    if a.mode == "counter":
        lib.rtlsdr_set_testmode(dev.h, 1)
    msgs_setup = log.drain()
    st = S.StatsStream(dev, max_seconds=a.seconds + 30, mode=a.mode, carrier_offset_hz=a.carrier_offset,
                       buf_len=a.buf_len, buf_num=a.buf_num)
    sampler = ResourceSampler(0.5)
    sampler.start()
    t0 = time.perf_counter()
    st.start()
    while time.perf_counter() - t0 < a.seconds and st._thread.is_alive():
        time.sleep(0.05)
    early_exit = not st._thread.is_alive()
    st.stop()
    t1 = time.perf_counter()
    sampler.stop_ev.set()
    if a.mode == "counter":
        lib.rtlsdr_set_testmode(dev.h, 0)
    dev.close()
    count_after = lib.rtlsdr_get_device_count()
    summ = S.summarise(st, a.seconds, t0, t1, a.rate, a.buf_len, a.buf_num)
    summ.update(early_exit=early_exit, device_count_after=count_after, configured=conf,
                cpu_proc_pct_median=float(np.median([r["proc_cpu_pct"] for r in sampler.rows])) if sampler.rows else None,
                cpu_sys_pct_median=float(np.median([r["sys_cpu_pct"] for r in sampler.rows])) if sampler.rows else None)
    summ["driver_msgs_setup"], summ["driver_msgs_run"] = msgs_setup, log.close()
    b, t = st.timeline()
    np.savez_compressed(run.path("timeline.npz"), cb_bytes=b, cb_time=t - t0)
    run.write_json("summary.json", summ)
    run.write_jsonl("per_second.jsonl", S.per_second(st, t0))
    if a.mode == "counter":
        run.write_jsonl("counter_breaks.jsonl", [{"buffer": k, "offset": o, "abs": ab} for k, o, ab in st.breaks[:5000]])
    run.note(device={"role": a.device, "index": index, "port_path": port}, device_info=info, dll=rtlsdr.dll_info(lib))
    run.finalize()
    c = summ.get("counter", {})
    g = summ.get("gap_ms", {})
    print(f"{a.device} {a.mode} {summ['wall_s']:.1f}s: count_ratio {summ.get('count_ratio', float('nan')):.5f} "
          f"fit {summ.get('throughput_ratio_fit') or float('nan'):.5f} gap max {g.get('max', float('nan')):.1f} ms "
          f">queue {g.get('over_queue')} | counter breaks {c.get('breaks')} (in-packet {c.get('inside_packet')}, "
          f"boundary {c.get('packet_boundary')}) | rf {summ.get('rf')} | cb {summ.get('callback_analysis_ms')} | rc {summ['rc']} "
          f"early {early_exit} devices {count_after} | dll {run.manifest['dll']['sha256'][:8]} isolated {run.manifest['dll']['isolated']}")
    print(f"raw: {run.dir}")


def cmd_gain_scan(a):
    """Phase 2 Task 6C: bounded manual-gain scan at fixed reference points; compact statistics only."""
    import random
    from .benchmarks import trigger as T
    from .provenance.runs import Run
    lib = rtlsdr.load_lib(a.tools)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    points = []
    for p in a.points.split(","):
        f, _, off = p.partition(":")
        points.append((int(f), int(off) if off else None))
    gains = [int(g) for g in a.gains.split(",")]
    cfg = {k: v for k, v in vars(a).items() if k != "func"}
    run = Run(f"gain_scan_{a.device}", cfg)
    dev = T.RtlDevice(lib, log, index, a.rate, gains[0])
    table = dev.dev.info()["gains_tenth_db"]
    unsupported = [g for g in gains if g not in table]
    if unsupported:
        dev.close()
        raise SystemExit(f"gains not in tuner table: {unsupported}")
    rows = []
    rng = random.Random(a.seed)
    for p in range(a.passes):
        order = gains[:]
        rng.shuffle(order)
        for g in order:
            lib.rtlsdr_set_tuner_gain(dev.dev.h, g)
            for f, off in points:
                t = dev.tune(f)
                for k in range(a.snaps):
                    raw = dev.snapshot()
                    rows.append(dict(gain_point_stats(raw, a.rate, off, T), **{
                        "pass": p, "gain_tenth_db": g, "freq_hz": f, "snap": k, "api_ms": t["api_ms"],
                        "pll_not_locked": t["pll_not_locked"]}))
            dev.tune(a.ref_hz)
            rr = dev.snapshot()
            rows.append({"pass": p, "gain_tenth_db": g, "health_check": True,
                         "ref_carrier_db": T.carrier_check(rr, a.rate, a.ref_offset_hz),
                         "ref_rms": T.snapshot_stats(rr, a.rate)["rms"]})
    dev.close()
    run.write_jsonl("gain_scan.jsonl", rows)
    run.note(device={"role": a.device, "index": index, "port_path": port}, dll=rtlsdr.dll_info(lib), gain_table=table,
             driver_msgs_total=log.close())
    run.finalize()
    print(f"raw: {run.dir}")


def gain_point_stats(raw, rate, carrier_offset_hz, T, n=1024):
    """Level, clipping, mid-scale and spectral metrics of one snapshot.
    floor = median per-bin power (dBFS-relative) over the central 80 % of the band, DC excluded;
    cfr   = strongest bin within +-25 kHz of the station offset minus that floor (carrier-to-floor ratio)."""
    st = T.snapshot_stats(raw, rate)
    a8 = np.asarray(raw).astype(np.float32) - 127.5
    x = a8[0::2] + 1j * a8[1::2]
    m = len(x) // n
    pw = np.abs(np.fft.fftshift(np.fft.fft(x[:m * n].reshape(m, n) * np.hanning(n), axis=1), axes=1)) ** 2
    pdb = 10 * np.log10(pw.mean(0) / (n * 127.5 ** 2) + 1e-15)
    fr = np.fft.fftshift(np.fft.fftfreq(n, 1 / rate))
    keep = (np.abs(fr) > 3_000) & (np.abs(fr) < 0.4 * rate)
    floor = float(np.median(pdb[keep]))
    row = {"rms": st["rms"], "clip_frac": st["clip_frac"], "mid_pct": st["pct_iq_both_127_128"], "unique": st["unique_values"],
           "power_dbfs": st["power_dbfs"], "floor_dbfs_per_bin": floor,
           "pinned": bool(st["rms"] < 0.75 and st["pct_iq_both_127_128"] >= 90 and st["unique_values"] <= 6)}
    if carrier_offset_hz is not None:
        win = np.abs(fr - carrier_offset_hz) <= 25_000
        row["carrier_dbfs_per_bin"] = float(pdb[win].max())
        row["cfr_db"] = row["carrier_dbfs_per_bin"] - floor
    return row


def register(sub):
    p = sub.add_parser("stream-check", help="Phase 2 Task 6C: continuous stream reliability (rf/counter), no IQ kept")
    p.add_argument("--device", required=True)
    p.add_argument("--mode", choices=["rf", "counter"], default="rf")
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--gain", type=int, default=166)
    p.add_argument("--freq", type=int, default=99_800_000)
    p.add_argument("--carrier-offset", type=int, default=200_000)
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--buf-len", type=int, default=16384)
    p.add_argument("--buf-num", type=int, default=32)
    p.set_defaults(func=cmd_stream_check)

    p = sub.add_parser("gain-scan", help="Phase 2 Task 6C: bounded manual-gain scan, compact stats")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--gains", default="77,125,166,207,254")
    p.add_argument("--points", default="99800000:200000,90000000:100000,86000000")
    p.add_argument("--snaps", type=int, default=3)
    p.add_argument("--passes", type=int, default=2)
    p.add_argument("--seed", type=int, default=6300)
    p.add_argument("--ref-hz", type=int, default=99_800_000)
    p.add_argument("--ref-offset-hz", type=int, default=200_000)
    p.set_defaults(func=cmd_gain_scan)
    register_previous(sub)


def register_previous(sub):
    p = sub.add_parser("physical-sweep", help="Phase 2 Task 4: physical retune sweep with per-position snapshots")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--gain", type=int, default=166)
    p.add_argument("--start", default="76.0"); p.add_argument("--stop", default="108.0")
    p.add_argument("--step-khz", default="100")
    p.add_argument("--sweeps", type=int, default=3)
    p.add_argument("--snap-ms", type=float, default=50.0, help="IQ captured per position after a 16 ms flush")
    p.add_argument("--ref-hz", type=int, default=99_800_000)
    p.add_argument("--ref-offset-hz", type=int, default=200_000)
    p.set_defaults(func=cmd_physical_sweep)

    p = sub.add_parser("trigger-matrix", help="Phase 2 Task 2: retune-trigger experiment (shuffled, healthy-start verified)")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--gain", type=int, default=166, help="fixed manual gain, tenths of dB")
    p.add_argument("--repeats", type=int, default=None, help="trials per transition (default: preset's own counts, else 30)")
    p.add_argument("--preset", choices=sorted(TRIGGER_PRESETS), default="task2", help="transition set")
    p.add_argument("--seed", type=int, default=20261018)
    p.add_argument("--ref-hz", type=int, default=99_800_000, help="reference tuning (100.0 MHz station at +200 kHz)")
    p.add_argument("--ref-offset-hz", type=int, default=200_000)
    p.set_defaults(func=cmd_trigger_matrix)

    p = sub.add_parser("deaf-probe", help="reproduce/characterise the deaf-receiver state")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=1_024_000)
    p.add_argument("--gains", default="37,166,496")
    p.add_argument("--sequence", default="88.0,108.0")
    p.add_argument("--repeats", type=int, default=30)
    p.add_argument("--recover", action="store_true", help="when deaf, try same-frequency and via-intermediate retunes")
    p.set_defaults(func=cmd_deaf_probe)

    p = sub.add_parser("ctrl-latency", help="per-USB-control-transfer latency from calls with known transfer counts")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--n", type=int, default=300)
    p.set_defaults(func=cmd_ctrl_latency)

    p = sub.add_parser("settle", help="paced retunes with IQ capture for RF settling analysis")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--dwell", type=float, default=0.15, help="seconds between retune starts")
    p.add_argument("--patterns", default="adj100,adj10,wide,alt,divider,same")
    p.add_argument("--repeats", type=int, default=20)
    p.add_argument("--gain", default="auto")
    p.add_argument("--buf-len", type=int, default=16384)
    p.add_argument("--buf-num", type=int, default=32)
    p.add_argument("--no-analyze", dest="analyze", action="store_false")
    p.set_defaults(func=cmd_settle)

    p = sub.add_parser("analyze-settle")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_analyze_settle)

    from . import cli_hybrid
    cli_hybrid.register(sub)
    from . import cli_dual
    cli_dual.register(sub)
    from .control import workflow
    workflow.register(sub)
    from .analysis import sync_diag                       # Phase 5 Task 005A-2: offline, read-only diagnostics
    sync_diag.register(sub)
