"""Retune benchmark: API latency of rtlsdr_set_center_freq() on real hardware.

What this measures: wall-clock duration of the API call (host perf_counter
before/after) plus driver messages attributable to that call.  It does NOT by
itself measure RF settling; settle.py does that from the IQ stream.

Tests (spec section 4):
  A adjacent stepping (forward + reverse, configurable step/section)
  B wide jumps 88<->108, 90<->105
  C alternating 99.1 <-> 99.2
  D full-band 88.0..108.0 sweep up then down
  E long-duration repetition of D (time-bounded)
  S settling run: paced retunes with IQ kept for settle analysis
"""
import ctypes as C
import time

import numpy as np

from ..sweep.plan import SweepPlan

FM_LO, FM_HI = 88_000_000, 108_000_000


def pattern(test, step_hz=100_000, section=(88_000_000, 90_000_000), repeats=50):
    if test == "A":
        p = SweepPlan(section[0], section[1], step_hz)
        up = p.positions()
        return up + up[::-1][1:]
    if test == "B":
        seq = []
        for _ in range(repeats):
            seq += [88_000_000, 108_000_000]
        for _ in range(repeats):
            seq += [90_000_000, 105_000_000]
        return seq
    if test == "C":
        return [99_100_000, 99_200_000] * repeats
    if test == "D":
        up = SweepPlan(FM_LO, FM_HI, step_hz).positions()
        return up + up[::-1][1:]
    raise ValueError(test)


def clip_stats(lib, dev, nbytes=262144):
    buf = (C.c_ubyte * nbytes)()
    got = C.c_int()
    lib.rtlsdr_reset_buffer(dev.h)
    for _ in range(2):  # first read may hold pre-change samples
        lib.rtlsdr_read_sync(dev.h, buf, nbytes, C.byref(got))
    a = np.frombuffer(buf, np.uint8)[:got.value]
    x = a.astype(np.float32) - 127.4
    return {"clip_frac": float(np.mean((a == 0) | (a == 255))), "rms": float(np.sqrt(np.mean(x * x)))}


def pick_gain(lib, dev, freq_hz, max_clip=1e-4, max_rms=30.0, log=None):
    """Highest manual gain whose IQ is unclipped and well below full scale at freq_hz.

    The first tune after open always reports PLL-not-locked and in some sessions
    the tuner was observed deaf (~-23 dB) right after open, so we first re-tune
    away and back and record any driver messages seen during the scan."""
    info = dev.info()
    lib.rtlsdr_set_tuner_gain_mode(dev.h, 1)
    msgs = log.drain() if log else []
    lib.rtlsdr_set_center_freq(dev.h, freq_hz + 1_000_000)
    lib.rtlsdr_set_center_freq(dev.h, freq_hz)
    scan = []
    chosen = info["gains_tenth_db"][0]
    for g in info["gains_tenth_db"]:
        lib.rtlsdr_set_tuner_gain(dev.h, g)
        s = clip_stats(lib, dev)
        s["gain_tenth_db"] = g
        scan.append(s)
        if s["clip_frac"] <= max_clip and s["rms"] <= max_rms:
            chosen = g
        if s["rms"] > 2 * max_rms:
            break
    lib.rtlsdr_set_tuner_gain(dev.h, chosen)
    if log:
        msgs += log.drain()
    scan.append({"driver_msgs_during_scan": msgs, "rms_at_min_gain": scan[0]["rms"]})
    return chosen, scan


BAND_PROBE_HZ = (89_000_000, 92_000_000, 95_000_000, 98_000_000, 100_000_000, 102_000_000, 105_000_000, 107_000_000)


def pick_gain_band(lib, dev, freqs=BAND_PROBE_HZ, max_clip=1e-4, max_rms=30.0, log=None):
    """Worst case over the band: the highest gain that satisfies pick_gain at EVERY probe frequency.

    Phase 1 lesson: choosing at one frequency (98 MHz) gave max gain at 1.024 MSPS because
    the strongest local station fell outside that window; sweeps then clipped 1-2 % of samples."""
    per = {}
    for f in freqs:
        g, scan = pick_gain(lib, dev, f, max_clip, max_rms, log)
        per[f] = {"gain_tenth_db": g, "rms_at_chosen": next((s["rms"] for s in scan if s.get("gain_tenth_db") == g), None)}
    chosen = min(v["gain_tenth_db"] for v in per.values())
    lib.rtlsdr_set_tuner_gain(dev.h, chosen)
    check = {f: clip_stats(lib, dev) for f in freqs if lib.rtlsdr_set_center_freq(dev.h, f) == 0}
    return chosen, {"per_frequency": per, "verify_at_chosen": check}


def _wait_until(t):
    while True:
        d = t - time.perf_counter()
        if d <= 0:
            return
        if d > 0.002:
            time.sleep(d - 0.0015)


def run_sequence(dev, log, test, targets, start_freq, pacing_s=0.0, stream=None, seq0=0, meta=None):
    """Retune through targets; returns one record per call.  meta is copied into each record."""
    lib, h = dev.lib, dev.h
    rows = []
    prev = start_freq
    t_base = time.perf_counter() + 0.01
    log.drain()
    for k, f in enumerate(targets):
        t_sched = t_base + k * pacing_s if pacing_s else None
        if t_sched:
            _wait_until(t_sched)
        b0 = stream.bytes if stream else None
        t0 = time.perf_counter()
        rc = lib.rtlsdr_set_center_freq(h, f)
        t1 = time.perf_counter()
        b1 = stream.bytes if stream else None
        msgs = log.drain()
        got = lib.rtlsdr_get_center_freq(h)
        r = {"seq": seq0 + k, "test": test, "k": k, "from_hz": prev, "to_hz": f, "step_hz": f - prev,
             "direction": "up" if f > prev else ("down" if f < prev else "same"),
             "t_sched": t_sched, "t_start": t0, "t_end": t1, "api_ms": (t1 - t0) * 1e3,
             "late_ms": (t0 - t_sched) * 1e3 if t_sched else None,
             "rc": rc, "readback_hz": got, "ok": rc == 0 and got == f,
             "pll_not_locked": any("PLL not locked" in m for m in msgs), "driver_msgs": msgs,
             "stream_bytes_start": b0, "stream_bytes_end": b1}
        if meta:
            r.update(meta)
        rows.append(r)
        prev = f
    return rows


def cold_starts(lib, index, rate, freq, cycles, log):
    """open -> configure -> first retune, repeated.  Cold = first tuning after open."""
    from ..devices.rtlsdr import Device
    out = []
    for c in range(cycles):
        log.drain()
        t0 = time.perf_counter()
        dev = Device(lib, index)
        t1 = time.perf_counter()
        m_open = log.drain()
        lib.rtlsdr_set_sample_rate(dev.h, rate)
        lib.rtlsdr_set_tuner_gain_mode(dev.h, 1)
        t2 = time.perf_counter()
        m_cfg = log.drain()
        rc = lib.rtlsdr_set_center_freq(dev.h, freq)
        t3 = time.perf_counter()
        m_first = log.drain()
        rc2 = lib.rtlsdr_set_center_freq(dev.h, freq + 100_000)
        t4 = time.perf_counter()
        m_second = log.drain()
        dev.close()
        t5 = time.perf_counter()
        unl = lambda ms: any("PLL not locked" in m for m in ms)
        out.append({"cycle": c, "open_ms": (t1 - t0) * 1e3, "config_ms": (t2 - t1) * 1e3,
                    "first_tune_ms": (t3 - t2) * 1e3, "first_tune_rc": rc, "first_tune_unlocked": unl(m_first),
                    "second_tune_ms": (t4 - t3) * 1e3, "second_tune_rc": rc2, "second_tune_unlocked": unl(m_second),
                    "close_ms": (t5 - t4) * 1e3, "open_unlocked": unl(m_open),
                    "driver_msgs": {"open": m_open, "config": m_cfg, "first": m_first, "second": m_second,
                                    "close": log.drain()}})
        time.sleep(0.3)
    return out
