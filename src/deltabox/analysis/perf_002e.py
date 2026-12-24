"""Phase 3 Task 002E: reproducible performance benchmark of the live synchronisation monitor.

All measurements use an immutable recording (read-only memmap) - by default the Task 002D 60 s capture.
  bench_channelizer   per-component cost of raw -> channel conversion (uint8->complex, mixing, FIR+decimate)
                      for the frozen 002D implementation ("legacy") and the current one, fed in the same
                      20 ms publication chunks the live system uses
  bench_sync          profiled synchroniser run over pre-extracted channels: acquisition, correlation,
                      fractional delay, prediction/state updates, baselines; per-block latency distribution
  bench_realtime      the real monitor process fed from the recording at the true data rate by a producer that
                      mimics the acquisition side; backlog, skipped blocks, CPU and memory over time
Legacy copies below are the exact 002D code paths, kept ONLY as benchmark / equivalence references.
"""
import cProfile
import json
import os
import pstats
import threading
import time

import numpy as np
from scipy import fft as sfft, signal

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import causal as C
from ..dsp import fm

OUT = "phase3_task002e"
PUBLISH_S = 0.020


# --- frozen 002D reference implementations ---------------------------------------------------------------
def legacy_extract_channel(x, d, offset_hz, n_abs0):
    n = np.arange(len(x), dtype=np.float64) + n_abs0
    lo = np.exp(-2j * np.pi * ((offset_hz * n) % d.rate) / d.rate).astype(np.complex64)
    y = signal.upfirdn(d.ch_taps, x * lo, up=1, down=d.decim)
    return y.astype(np.complex64)


def legacy_frac_delay(a, b, fs, band_hz=A.BAND_HZ, span=1.5):
    from scipy.optimize import minimize_scalar
    N = len(a)
    Cc = sfft.fft(a) * np.conj(sfft.fft(b))
    f = sfft.fftfreq(N, 1 / fs)
    sel = np.abs(f) < band_hz
    Cs, ws = Cc[sel], 2 * np.pi * f[sel] / fs
    norm = N * np.sqrt(np.sum(np.abs(a).astype(np.float64) ** 2) * np.sum(np.abs(b).astype(np.float64) ** 2))

    def rho(t):
        return np.sum(Cs * np.exp(-1j * ws * t)) / norm
    grid = np.arange(-span, span + 1e-9, 0.05)
    g = grid[int(np.argmax([abs(rho(t)) for t in grid]))]
    opt = minimize_scalar(lambda t: -abs(rho(t)), bounds=(g - 0.05, g + 0.05), method="bounded",
                          options={"xatol": 1e-4})
    tau = float(opt.x)
    return tau, complex(rho(tau))


class LegacyChannelizer:
    """002D IncrementalChannelizer (whole-capture output array), instrumented per component."""

    def __init__(self, rate, offset_hz, capacity_raw, dc=127.4):
        self.d = A.channel_design(rate)
        self.offset, self.dc, self.dec = offset_hz, dc, self.d.decim
        self.pad = -(-len(self.d.ch_taps) // self.dec) * self.dec
        self.out = np.zeros(capacity_raw // self.dec + 1, np.complex64)
        self.n_raw = self.n_out = 0
        self.t = {"convert": 0.0, "mix": 0.0, "fir": 0.0}

    def feed(self, raw, n_raw_avail, max_chunk=1 << 18):
        end = n_raw_avail - n_raw_avail % self.dec
        d = self.d
        while self.n_raw < end:
            a = self.n_raw
            b = min(end, a + max_chunk)
            s0 = max(0, a - self.pad)
            t0 = time.process_time()
            seg = np.asarray(raw[2 * s0:2 * b]).astype(np.float32)
            x = ((seg[0::2] - self.dc) + 1j * (seg[1::2] - self.dc)).astype(np.complex64)
            t1 = time.process_time()
            n = np.arange(len(x), dtype=np.float64) + s0
            lo = np.exp(-2j * np.pi * ((self.offset * n) % d.rate) / d.rate).astype(np.complex64)
            xm = x * lo
            t2 = time.process_time()
            y = signal.upfirdn(d.ch_taps, xm, up=1, down=d.decim).astype(np.complex64)
            t3 = time.process_time()
            k0 = (a - s0) // self.dec
            m = (b - a) // self.dec
            self.out[a // self.dec:a // self.dec + m] = y[k0:k0 + m]
            self.n_raw, self.n_out = b, b // self.dec
            self.t["convert"] += t1 - t0
            self.t["mix"] += t2 - t1
            self.t["fir"] += t3 - t2


def _recording(run_id, raw_root=None):
    from ..provenance.runs import RAW
    d = os.path.join(raw_root or RAW, run_id)
    meta, st = DF.load_capture(d)
    cap = json.load(open(os.path.join(d, "capture.json")))
    stop = (cap.get("live_monitor") or {}).get("pre_cancel_stop_bytes")
    if not stop:
        stop = {lb: max(b["byte_end"] for b in st[lb]["buffers"] if b["host_time_s"] <= st[lb]["meta"]["cancel_call_s"])
                for lb in ("ref", "surv")}
    m = st["ref"]["meta"]
    return {lb: st[lb]["iq"] for lb in ("ref", "surv")}, stop, m["sample_rate"], m["station_offset_hz"]


def bench_channelizer(run_id, seconds=60.0, impl="legacy", raw_root=None):
    """Feed one stream in 20 ms publication chunks; CPU per second of data, split by component."""
    from ..dsp.live import IncrementalChannelizer
    raw, stop, rate, off = _recording(run_id, raw_root)
    n_total = min(stop["ref"] // 2, int(seconds * rate))
    step = int(PUBLISH_S * rate)
    ch = LegacyChannelizer(rate, off, n_total) if impl == "legacy" else IncrementalChannelizer(rate, off, capacity_s=4.0)
    c0, w0 = time.process_time(), time.perf_counter()
    per_call = []
    for e in range(step, n_total + step, step):
        t = time.process_time()
        if impl == "legacy":
            ch.feed(raw["ref"], min(e, n_total))
        else:
            ch.feed_from(raw["ref"], min(e, n_total))
        per_call.append(time.process_time() - t)
    cpu, wall = time.process_time() - c0, time.perf_counter() - w0
    secs = n_total / rate
    out = {"impl": impl, "data_s": secs, "cpu_s": cpu, "wall_s": wall, "cpu_per_data_s": cpu / secs,
           "per_publish_ms": {"median": 1e3 * float(np.median(per_call)), "p99": 1e3 * float(np.percentile(per_call, 99)),
                              "max": 1e3 * float(np.max(per_call))}}
    if impl == "legacy":
        out["components_cpu_per_data_s"] = {k: v / secs for k, v in ch.t.items()}
    elif hasattr(ch, "t"):
        out["components_cpu_per_data_s"] = {k: v / secs for k, v in ch.t.items()}
    return out, ch


def bench_sync(run_id, seconds=60.0, diagnostics=True, raw_root=None, legacy_frac=False):
    """Profiled CausalSync run over pre-extracted channels of the recording (as the live engine processes them)."""
    from ..dsp.live import DC
    raw, stop, rate, off = _recording(run_id, raw_root)
    n = min(stop["ref"] // 2, stop["surv"] // 2, int(seconds * rate))
    xs, des = A.extract_stream(raw["surv"], 0, n, rate, off, dc=DC)
    xr, _ = A.extract_stream(raw["ref"], 0, n, rate, off, dc=DC)
    fs = des.ch_rate
    warm = len(des.ch_taps) // des.decim + 64
    kw = {} if diagnostics is None else {"diagnostics": diagnostics}
    try:
        cs = C.CausalSync(fs, 0.05, warm, warm, hist_s=0.5, raw_per_ch=des.decim, mix_cycles_per_ch=off / fs, **kw)
    except TypeError:
        cs = C.CausalSync(fs, 0.05, warm, warm, hist_s=0.5, raw_per_ch=des.decim, mix_cycles_per_ch=off / fs)
    disc_cache = {}

    def disc(*args):
        if "d" not in disc_cache:
            ds, dr = A.discriminator(xs, fs), A.discriminator(xr, fs)
            disc_cache["d"] = (ds, dr, A.highpass(ds, fs), A.highpass(dr, fs))
        return disc_cache["d"]
    saved = A.frac_delay
    if legacy_frac:
        A.frac_delay = legacy_frac_delay
    prof = cProfile.Profile()
    lat = []
    c0, w0 = time.process_time(), time.perf_counter()
    try:
        prof.enable()
        while True:
            t = time.perf_counter()
            if not cs.step(xs, xr, len(xs), len(xr), disc):
                break
            lat.append((time.perf_counter() - t) * 1e3)
        prof.disable()
    finally:
        A.frac_delay = saved
    cpu, wall = time.process_time() - c0, time.perf_counter() - w0
    st = pstats.Stats(prof)
    fn = {}
    for (file, line, name), v in st.stats.items():
        key = f"{os.path.basename(file)}:{name}"
        fn[key] = fn.get(key, 0.0) + v[3]
    top = dict(sorted(((k, v) for k, v in fn.items() if any(s in k for s in (
        "causal.py", "align.py", "fft", "minimize_scalar", "polyfit", "_fit", "live.py"))), key=lambda kv: -kv[1])[:30])
    rows = cs.rows
    blk = np.array(lat[1:]) if len(lat) > 1 else np.array(lat)
    t_ser = time.perf_counter()
    blob = json.dumps(rows, default=float)
    ser_s = time.perf_counter() - t_ser
    return {"data_s": n / rate, "blocks": len(rows), "cpu_s": cpu, "wall_s": wall, "cpu_per_data_s": cpu / (n / rate),
            "block_latency_ms": {"mean": float(blk.mean()), "median": float(np.median(blk)), "p99": float(np.percentile(blk, 99)),
                                 "max": float(blk.max())},
            "acquisition_ms": lat[0] if lat else None, "profile_cumulative_s": top,
            "serialization": {"json_bytes": len(blob), "s": ser_s, "per_block_us": 1e6 * ser_s / max(len(rows), 1)},
            "diagnostics": diagnostics, "legacy_frac": legacy_frac}, cs


def bench_realtime(run_id, handle_factory, publish, seconds=60.0, raw_root=None, burners=0, burner_s=None):
    """Feed the recording into a monitor at the true data rate (20 ms publications) and collect its output.
    handle_factory(capacity_bytes_per_stream, cfg) -> handle with start()/finish()/close();
    publish(handle, raw, abs_end_bytes) delivers recorded bytes up to abs_end.  Optional CPU burner processes
    simulate host contention."""
    import multiprocessing as mp
    import psutil
    raw, stop, rate, off = _recording(run_id, raw_root)
    nbytes = {lb: min(stop[lb], int(seconds * rate) * 2) for lb in ("ref", "surv")}
    cfg = {"rate": rate, "offset_hz": off, "block_s": 0.05, "hist_s": 0.5, "max_backlog_s": 1.0, "drain_limit_s": 60.0}
    h = handle_factory(max(nbytes.values()), cfg)
    procs = []
    try:
        assert h.start() == 1
        child = psutil.Process(h.proc.pid)
        child.cpu_percent(None)
        if burners:
            ctx = mp.get_context("spawn")
            stop_b = ctx.Event()
            procs = [ctx.Process(target=_burn, args=(stop_b,), daemon=True) for _ in range(burners)]
            for p in procs:
                p.start()
        samples, late = [], []
        t0 = time.perf_counter()
        t_next = t0
        k = 0
        while True:
            k += 1
            e = {lb: min(nbytes[lb], int(k * PUBLISH_S * rate) // 8192 * 8192 * 2) for lb in nbytes}
            due = t0 + k * PUBLISH_S
            while time.perf_counter() < due:
                time.sleep(0.001)
            late.append(time.perf_counter() - due)
            publish(h, raw, e)
            if time.perf_counter() >= t_next:
                t_next += 0.5
                try:
                    samples.append({"t": time.perf_counter() - t0, "cpu_pct": child.cpu_percent(None),
                                    "rss_mb": child.memory_info().rss / 2**20})
                except Exception:
                    pass
                if burners and burner_s and time.perf_counter() - t0 > burner_s and procs:
                    stop_b.set()
            if all(e[lb] >= nbytes[lb] for lb in nbytes):
                break
        h.set_stop(nbytes["ref"], nbytes["surv"])
        info, res = h.finish()
    finally:
        if procs:
            stop_b.set()
            for p in procs:
                p.join(5)
        h.close()
    return {"info": info, "summary": res and res["summary"], "process": res and res.get("process"),
            "child_samples": samples, "producer_lateness_ms_max": 1e3 * max(late), "burners": burners,
            "events": res and [e for e in res["events"] if e["type"] in ("invalid_interval", "unlock", "lock", "step")],
            "timeline": res and res.get("timeline")}, res


def _burn(stop_evt):
    x = 0.0
    while not stop_evt.is_set():
        for i in range(20000):
            x += i * 1e-9
