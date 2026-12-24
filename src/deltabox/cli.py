"""deltabox-bench: Delta Box Phase 1 hardware lab CLI.

  discover                         identify receivers by USB port, write configs/devices.json
  retune   --device RX-A ...       API retune latency, tests A-E, idle and streaming
  settle   --device RX-A ...       paced retunes with IQ capture for RF settling analysis
  analyze-settle <run_id>          settling analysis of a settle run (reads raw, writes processed)
  ctrl-latency --device RX-A       per-USB-control-transfer latency (calls with known transfer counts)
  deaf-probe --device RX-A         reproduce/characterise the deaf-receiver state (optionally --recover)
  hybrid   ...                     dual-receiver live sweep (architectures A / B / hybrid)
  render   <run_id>                WAV + frequency-event log from a hybrid run
  (reports: .venv\Scripts\python scripts\make_reports.py)
"""
import argparse
import json
import sys
import time

from .devices import rtlsdr, registry


def _lib(a):
    return rtlsdr.load_lib(a.tools)


def cmd_discover(a):
    lib = _lib(a)
    log = rtlsdr.DriverLog()
    found = registry.discover(lib)
    for d in found["devices"]:
        dev = rtlsdr.Device(lib, d["index"])
        d["opened_info"] = dev.info()
        dev.close()
    found["driver_msgs"] = log.close()
    found["dll"] = rtlsdr.dll_info(lib)
    created = registry.write_default_registry(found)
    found["registry"] = registry.load_registry()
    from .provenance.runs import Run
    run = Run("discover", {"tools": a.tools})
    run.write_json("discovery.json", found)
    run.finalize()
    by_port = {v: k for k, v in found["registry"].get("roles", {}).items()}
    for d in found["devices"]:
        oi = d["opened_info"]
        print(f"index {d['index']}: role={by_port.get(d['port_path'])} serial={d['serial']} "
              f"tuner={oi['tuner']} xtal={oi['rtl_xtal_hz']} port={d['port_path']}")
    print(f"registry {'created' if created else 'unchanged'}: {registry.REGISTRY}")
    print(f"raw: {run.dir}")


def cmd_retune(a):
    from .benchmarks import retune as R
    from .streaming.stream import AsyncStream
    from .provenance.runs import Run, processed_dir
    from .analysis.stats import group_summary
    lib = _lib(a)
    log = rtlsdr.DriverLog()
    index, port = registry.resolve(lib, a.device)
    cfg = vars(a).copy()
    cfg.pop("func", None)
    run = Run(f"retune_{a.device}_{a.rate}", cfg)
    run.note(device={"role": a.device, "index": index, "port_path": port}, dll=rtlsdr.dll_info(lib))
    print(f"{a.device} = index {index} @ {port}")

    cold = R.cold_starts(lib, index, a.rate, 98_000_000, a.cold_cycles, log) if a.cold_cycles else []
    run.write_jsonl("cold_starts.jsonl", cold)

    dev = rtlsdr.Device(lib, index)
    info = dev.info()
    dev.configure(a.rate, 98_000_000, None)
    if a.gain == "auto":
        gain, scan = R.pick_gain(lib, dev, 98_000_000, log=log)
    else:
        gain, scan = int(a.gain), []
        lib.rtlsdr_set_tuner_gain_mode(dev.h, 1)
        lib.rtlsdr_set_tuner_gain(dev.h, gain)
    run.note(device_info=info, gain_tenth_db=gain, gain_scan=scan, opened_driver_msgs=log.drain())
    print(f"gain {gain / 10:.1f} dB")

    lo, hi = (int(round(float(x) * 1e6)) for x in a.section.split("-"))
    rows, streams = [], []
    seq = 0
    for mode in a.modes.split(","):
        st = None
        if mode == "stream":
            st = AsyncStream(dev, max_seconds=4000, buf_len=a.buf_len, buf_num=a.buf_num, keep_iq=False)
            st.start()
        meta = {"mode": mode, "rate": a.rate, "role": a.device, "port_path": port, "gain_tenth_db": gain,
                "buf_len": a.buf_len if st else None}
        cur = 98_000_000
        lib.rtlsdr_set_center_freq(dev.h, cur)
        for test in a.tests.split(","):
            if test == "A":
                for step in (int(s) for s in a.steps.split(",")):
                    tg = R.pattern("A", step_hz=step, section=(lo, hi))
                    rs = R.run_sequence(dev, log, f"A{step // 1000}k", tg, cur, a.pacing, st, seq, meta)
                    rows += rs; seq += len(rs); cur = tg[-1]
            elif test == "E":
                t_end = time.perf_counter() + a.long_seconds
                tg = R.pattern("D")
                passes = 0
                while time.perf_counter() < t_end:
                    rs = R.run_sequence(dev, log, "E", tg, cur, a.pacing, st, seq, dict(meta, pass_index=passes))
                    rows += rs; seq += len(rs); cur = tg[-1]; passes += 1
            else:
                tg = R.pattern(test, repeats=a.repeats)
                rs = R.run_sequence(dev, log, test, tg, cur, a.pacing, st, seq, meta)
                rows += rs; seq += len(rs); cur = tg[-1]
            last = [r for r in rows if r["mode"] == mode][-1]
            print(f"  {mode:6s} {test}: {sum(1 for r in rows if r['mode'] == mode)} retunes so far, last {last['api_ms']:.2f} ms")
        if st:
            st.stop()
            b, t = st.timeline()
            gaps = (t[1:] - t[:-1]) * 1e3 if len(t) > 1 else []
            streams.append({"mode": mode, "callbacks": int(st.n_cb), "bytes": int(st.bytes), "rc": st.rc,
                            "throughput_ratio": st.throughput_ratio(), "max_callback_gap_ms": float(max(gaps)) if len(gaps) else None,
                            "buffer_ms": a.buf_len / 2 / a.rate * 1e3, "queue_ms": a.buf_len * a.buf_num / 2 / a.rate * 1e3})
            import numpy as np
            np.savez_compressed(run.path("stream_timeline.npz"), cb_bytes=b, cb_time=t)
    dev.close()
    run.write_jsonl("retunes.jsonl", rows)
    run.write_json("streams.json", streams)
    run.note(driver_msgs_total=log.close())
    run.finalize()
    summ = {"by_mode_test": {f"{k[0]}|{k[1]}": v for k, v in group_summary(rows, lambda r: (r["mode"], r["test"])).items()},
            "by_mode": group_summary(rows, lambda r: r["mode"]),
            "cold": cold, "streams": streams}
    with open(processed_dir(run.id) + "/summary.json", "w") as f:
        json.dump(summ, f, indent=1)
    for k, s in summ["by_mode_test"].items():
        print(f"  {k:14s} n={s['n']:5d} median={s['median']:.2f} p99={s['p99']:.2f} max={s['max']:.2f} ms  fail={s['failures']} unlock={s['pll_not_locked']}")
    for s in streams:
        print(f"  stream: throughput {s['throughput_ratio']}, max cb gap {s['max_callback_gap_ms']:.1f} ms")
    print(f"raw: {run.dir}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="deltabox-bench", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tools", default=rtlsdr.DEFAULT_TOOLS, help="folder containing rtlsdr.dll")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("discover"); p.set_defaults(func=cmd_discover)

    p = sub.add_parser("retune")
    p.add_argument("--device", required=True)
    p.add_argument("--rate", type=int, default=2_048_000)
    p.add_argument("--modes", default="idle,stream")
    p.add_argument("--tests", default="A,B,C,D,E")
    p.add_argument("--steps", default="100000,50000,20000,10000")
    p.add_argument("--section", default="88.0-90.0", help="MHz range for test A")
    p.add_argument("--repeats", type=int, default=100)
    p.add_argument("--long-seconds", type=float, default=60)
    p.add_argument("--pacing", type=float, default=0.0, help="seconds between retune starts (0 = back-to-back)")
    p.add_argument("--cold-cycles", type=int, default=5)
    p.add_argument("--gain", default="auto")
    p.add_argument("--buf-len", type=int, default=16384)
    p.add_argument("--buf-num", type=int, default=32)
    p.set_defaults(func=cmd_retune)

    from . import cli_ext
    cli_ext.register(sub)

    for name, sp in sub.choices.items():
        if name in ("retune", "settle", "hybrid"):
            sp.add_argument("--config", help="JSON file of option values (keys = option names with '_'); overrides the command line")
    a = ap.parse_args(argv)
    if getattr(a, "config", None):
        with open(a.config) as f:
            for k, v in json.load(f).items():
                if k.startswith("_"):
                    continue
                if not hasattr(a, k):
                    raise SystemExit(f"unknown option in {a.config}: {k}")
                setattr(a, k, v)
    a.func(a)


if __name__ == "__main__":
    sys.exit(main())
