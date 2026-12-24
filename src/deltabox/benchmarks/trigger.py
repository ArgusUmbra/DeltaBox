"""Phase 2 Task 2: controlled retune-trigger experiment for the ADC-floor ("deaf") state.

Each trial:
  1. tune the reference station; verify it ABSOLUTELY (known carrier at its expected offset)
  2. tune the start frequency; verify against this receiver's calibrated baseline -> healthy start?
  3. TEST transition start -> destination (timed, driver messages captured); snapshot
  4. tune the reference station again -> recovered?
Failures trigger a fixed recovery ladder (reference retune, downward large jump, close+reopen).
Every retune and snapshot is logged, including the approach/recovery transitions.

Hardware access goes through a small device interface so the state machine is testable offline.
"""
import hashlib
import random
import time

import numpy as np

from ..analysis import deaf

# --- tuner frequency plan, derived from the installed driver source (rtl-sdr-blog aed0ea1) -------------
IF_LOWPASS_TABLE = (1700000, 1600000, 1550000, 1450000, 1200000, 900000, 700000, 550000, 450000, 350000)
FILT_HP_BW1, FILT_HP_BW2 = 350000, 380000
VCO_MIN_KHZ, VCO_MAX_KHZ = 1770000, 3540000
MUX_RANGE_MHZ = (0, 50, 55, 60, 65, 70, 75, 80, 90, 100, 110, 140, 180, 220, 250, 280, 310, 450, 588, 650)


def r82xx_if_hz(bw_hz):
    """int_freq chosen by r82xx_set_bandwidth(bw) (tuner_r82xx.c:1064); bw = sample rate unless set explicitly."""
    if bw_hz > 6_000_000:
        return 4_570_000
    if bw_hz > IF_LOWPASS_TABLE[0] + FILT_HP_BW1 + FILT_HP_BW2:
        return 3_570_000
    f, real, bw = 2_300_000, 0, bw_hz
    if bw > IF_LOWPASS_TABLE[0] + FILT_HP_BW1:
        bw -= FILT_HP_BW2; f += FILT_HP_BW2; real += FILT_HP_BW2
    if bw > IF_LOWPASS_TABLE[0]:
        bw -= FILT_HP_BW1; f += FILT_HP_BW1; real += FILT_HP_BW1
    i = 0
    while i < len(IF_LOWPASS_TABLE) and not bw > IF_LOWPASS_TABLE[i]:
        i += 1
    real += IF_LOWPASS_TABLE[i - 1]
    return f - real // 2


def mix_div(rf_hz, if_hz):
    lo_khz = (rf_hz + if_hz + 500) // 1000
    d = 2
    while d <= 64:
        if VCO_MIN_KHZ <= lo_khz * d < VCO_MAX_KHZ:
            return d
        d <<= 1
    return None


def mux_range(rf_hz, if_hz):
    lo_mhz = (rf_hz + if_hz) // 1_000_000
    r = 0
    for k in range(len(MUX_RANGE_MHZ) - 1):
        if lo_mhz < MUX_RANGE_MHZ[k + 1]:
            break
        r = k + 1
    return MUX_RANGE_MHZ[r]


def divider_boundary_rf_hz(if_hz, div=32):
    """Lowest RF using mix_div//2 above the mix_div range (LO = VCO_MAX/div)."""
    return VCO_MAX_KHZ * 1000 // div - if_hz


def transition_meta(f0, f1, if_hz):
    return {"jump_hz": f1 - f0, "direction": "up" if f1 > f0 else ("down" if f1 < f0 else "same"),
            "mix_div_from": mix_div(f0, if_hz), "mix_div_to": mix_div(f1, if_hz),
            "crosses_divider": mix_div(f0, if_hz) != mix_div(f1, if_hz),
            "mux_from_mhz": mux_range(f0, if_hz), "mux_to_mhz": mux_range(f1, if_hz),
            "crosses_mux_range": mux_range(f0, if_hz) != mux_range(f1, if_hz),
            "dest_upper_band": f1 >= 104_000_000}


# --- snapshot evaluation --------------------------------------------------------------------------------
def carrier_check(raw, rate, offset_hz, tol_hz=25_000, nfft=1024):
    """Absolute station check: strongest bin within +-tol of offset, dB above the spectral median."""
    a = np.asarray(raw).astype(np.float32) - 127.5
    x = a[0::2] + 1j * a[1::2]
    m = len(x) // nfft
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    p = 10 * np.log10(s.mean(0) + 1e-12)
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
    win = np.abs(f - offset_hz) <= tol_hz
    keep = (np.abs(f) > 3_000) & (np.abs(f) < 0.4 * rate)
    return float(p[win].max() - np.median(p[keep]))


def snapshot_stats(raw, rate):
    s = deaf.component_stats(raw)
    s["clip_frac"] = float(np.mean((np.asarray(raw) == 0) | (np.asarray(raw) == 255)))
    s["station_excess_db"] = deaf.station_excess_db(raw)
    s["rms"] = (s["rms_i"] + s["rms_q"]) / 2
    s.pop("top_values", None)
    return s


def health(stats, baseline=None, quiet_rms=None, stale=False, margin_db=10.0):
    """HEALTHY / ADC_FLOOR / AMBIGUOUS / STALE_OR_MISSING for one snapshot.

    HEALTHY needs a same-frequency baseline from a verified-healthy calibration: not pinned at
    mid-scale and within margin_db of that baseline.  Otherwise the Task-1 classifier decides."""
    if stale:
        return "STALE_OR_MISSING", ["snapshot byte-identical to an earlier snapshot"]
    pinned = stats["rms"] < 0.75 and stats["pct_iq_both_127_128"] >= 90 and stats["unique_values"] <= 6
    if baseline is not None and not pinned:
        below = 20 * np.log10(baseline["rms"] / max(stats["rms"], 1e-6))
        if below <= margin_db:
            return "HEALTHY", [f"{below:+.1f} dB vs healthy baseline at this frequency (rms {baseline['rms']:.1f})"]
    cont = {"buffers": 0}
    label, why = deaf.classify(stats, cont, 0, 0.0, 1.0, quiet_rms, baseline)
    if label == "NORMAL_NO_STATION" and baseline is not None:
        label = "AMBIGUOUS"         # without a matching baseline level we do not call it healthy
    return label, why


def subtype(stats, label, baseline, low_db=15.0, absent_db=8.0, min_baseline_n=2):
    """Sub-type for AMBIGUOUS snapshots, decided ONLY against a verified same-frequency baseline
    (calibration snapshots bracketed by healthy reference checks, same session/gain/rate):
    'abnormal_low_no_rf' = not pinned, >= low_db below that baseline, and no station peak.
    An empty channel cannot qualify: its own baseline would be equally low."""
    if label != "AMBIGUOUS" or baseline is None or baseline.get("n", min_baseline_n) < min_baseline_n:
        return None
    pinned = stats["rms"] < 0.75 and stats["pct_iq_both_127_128"] >= 90 and stats["unique_values"] <= 6
    below = 20 * np.log10(baseline["rms"] / max(stats["rms"], 1e-6))
    if not pinned and below >= low_db and (stats.get("station_excess_db") or 0) < absent_db:
        return "abnormal_low_no_rf"
    return None


def ref_healthy(carrier_db, rms, ref_level_rms, strict_db=20.0, relaxed_db=15.0, level_tol_db=6.0):
    """Reference-station check.  Overloaded receivers compress the carrier-over-floor ratio, so a
    carrier >= relaxed_db is also accepted when the level matches this receiver's verified reference level."""
    if carrier_db >= strict_db:
        return True
    if ref_level_rms and carrier_db >= relaxed_db:
        return 20 * np.log10(max(rms, 1e-6) / ref_level_rms) >= -level_tol_db
    return False


# --- device interface + experiment state machine -----------------------------------------------------------
class RtlDevice:
    """Real hardware wrapper: fixed manual gain, stream stopped, read_sync snapshots."""

    def __init__(self, lib, log, index, rate, gain, snap_bytes=163840, flush_bytes=65536):
        import ctypes as C
        from ..devices.rtlsdr import Device
        self.C, self.Device = C, Device
        self.lib, self.log, self.index, self.rate, self.gain = lib, log, index, rate, gain
        self.snap_bytes, self.flush_bytes = snap_bytes, flush_bytes
        self.dev = None
        self.open()

    def open(self):
        self.dev = self.Device(self.lib, self.index)
        self.dev.configure(self.rate, 99_800_000, self.gain)
        self.log.drain()

    def close(self):
        if self.dev:
            self.dev.close()
            self.dev = None

    def reopen(self):
        self.close()
        time.sleep(0.3)
        self.open()

    def tune(self, f):
        t0 = time.perf_counter()
        rc = self.lib.rtlsdr_set_center_freq(self.dev.h, f)
        t1 = time.perf_counter()
        msgs = self.log.drain()
        return {"rc": rc, "api_ms": (t1 - t0) * 1e3, "driver_msgs": msgs,
                "pll_not_locked": any("PLL not locked" in m for m in msgs),
                "readback_hz": self.lib.rtlsdr_get_center_freq(self.dev.h)}

    def snapshot(self):
        C, lib, h = self.C, self.lib, self.dev.h
        lib.rtlsdr_reset_buffer(h)
        got = C.c_int()
        flush = (C.c_ubyte * self.flush_bytes)()
        lib.rtlsdr_read_sync(h, flush, self.flush_bytes, C.byref(got))       # discard: pre-reset/FIFO data
        buf = (C.c_ubyte * self.snap_bytes)()
        lib.rtlsdr_read_sync(h, buf, self.snap_bytes, C.byref(got))
        return np.frombuffer(bytes(buf)[:got.value], np.uint8)

    def info(self):
        return {"actual_rate": self.lib.rtlsdr_get_sample_rate(self.dev.h),
                "gain_tenth_db": self.lib.rtlsdr_get_tuner_gain(self.dev.h)}


class Experiment:
    def __init__(self, dev, rate, if_hz, ref_hz, ref_offset_hz, saver=None, ref_min_db=20.0,
                 max_reopen_per_condition=3, keep_bytes=40960):
        self.dev, self.rate, self.if_hz = dev, rate, if_hz
        self.ref_hz, self.ref_offset_hz, self.ref_min_db = ref_hz, ref_offset_hz, ref_min_db
        self.saver = saver
        self.keep_bytes = keep_bytes
        self.events = []
        self.baseline = {}
        self.quiet_rms = None
        self.cur = None
        self.hashes = set()
        self.max_reopen = max_reopen_per_condition
        self.ref_levels = []          # rms of strictly verified reference snapshots
        self.aborted = None

    # one retune + snapshot, always logged
    def step(self, f, role, trial=None, test=None, baseline_key=None, carrier_offset_hz=None):
        prev = self.cur
        tc0 = time.perf_counter()
        t = self.dev.tune(f)
        self.cur = f
        ts0 = time.perf_counter()
        raw = self.dev.snapshot()
        tc1 = time.perf_counter()
        h = hashlib.blake2b(raw.tobytes(), digest_size=12).hexdigest()
        stale = h in self.hashes
        self.hashes.add(h)
        st = snapshot_stats(raw, self.rate)
        ev = {"i": len(self.events), "t": time.time(), "role": role, "trial": trial, "test": test,
              "from_hz": prev, "to_hz": f, **(transition_meta(prev, f, self.if_hz) if prev else {}),
              **t, **st, "snapshot_bytes": int(len(raw)), "fresh": not stale,
              "snapshot_ms": (tc1 - ts0) * 1e3, "cycle_ms": (tc1 - tc0) * 1e3, "t_cycle_start": tc0}
        if f == self.ref_hz:
            # the reference is judged ABSOLUTELY: its known carrier must be present at the expected offset
            ev["ref_carrier_db"] = carrier_check(raw, self.rate, self.ref_offset_hz)
            ref_level = float(np.median(self.ref_levels)) if len(self.ref_levels) >= 3 else None
            if ref_healthy(ev["ref_carrier_db"], st["rms"], ref_level, self.ref_min_db) and not stale:
                ev["label"] = "HEALTHY"
                ev["why"] = [f"reference carrier {ev['ref_carrier_db']:.1f} dB over median, level {st['rms']:.1f} rms"]
                if ev["ref_carrier_db"] >= self.ref_min_db:
                    self.ref_levels.append(st["rms"])
            else:
                lab, why = health(st, None, self.quiet_rms, stale)
                ev["label"] = "AMBIGUOUS" if lab in ("HEALTHY", "NORMAL_NO_STATION") else lab
                ev["why"] = [f"reference carrier only {ev['ref_carrier_db']:.1f} dB (need >= {self.ref_min_db})"] + why
        else:
            ev["label"], ev["why"] = health(st, self.baseline.get(baseline_key or f), self.quiet_rms, stale)
        ev["subtype"] = subtype(st, ev["label"], self.baseline.get(baseline_key or f))
        if carrier_offset_hz is not None:
            ev["station_check_db"] = carrier_check(raw, self.rate, carrier_offset_hz)
        if self.saver:
            ev["snapshot_file"] = self.saver(ev["i"], raw[:self.keep_bytes])
        self.events.append(ev)
        return ev

    def ref_ok(self, role, trial=None, test=None):
        return self.step(self.ref_hz, role, trial, test)["label"] == "HEALTHY"

    def recover(self, trial=None, test=None):
        """Recovery ladder; returns the step that restored a healthy reference, or None."""
        if self.ref_ok("recover:ref", trial, test):
            return "ref_retune"
        self.step(88_000_000, "recover:down_jump", trial, test)
        if self.ref_ok("recover:ref_after_down", trial, test):
            return "down_jump_then_ref"
        self.dev.reopen()
        self.cur = None
        self.events.append({"i": len(self.events), "t": time.time(), "role": "recover:reopen", "trial": trial, "test": test})
        if self.ref_ok("recover:ref_after_reopen", trial, test):
            return "reopen"
        return None

    def calibrate(self, freqs, reps=3):
        """Baseline per frequency from snapshots bracketed by HEALTHY reference checks."""
        samples = {f: [] for f in freqs}
        if not self.ref_ok("calib:ref") and self.recover() is None:
            self.aborted = "reference never healthy during calibration"
            return False
        for _ in range(reps):
            for f in freqs:
                ev = self.step(f, "calib:target")
                if self.ref_ok("calib:ref"):
                    pinned = ev["rms"] < 0.75 and ev["pct_iq_both_127_128"] >= 90 and ev["unique_values"] <= 6
                    if not pinned:
                        samples[f].append(ev)
                elif self.recover() is None:
                    self.aborted = "unrecoverable during calibration"
                    return False
        for f, evs in samples.items():
            if evs:
                self.baseline[f] = {"rms": float(np.median([e["rms"] for e in evs])),
                                    "station_excess_db": float(np.median([e["station_excess_db"] for e in evs])),
                                    "n": len(evs)}
        if self.baseline:
            self.quiet_rms = min(b["rms"] for b in self.baseline.values())
        return True

    def station_ok(self, f, offset_hz, role, min_db=20.0):
        """Absolute known-station check at an arbitrary tuning (carrier at offset)."""
        ev = self.step(f, role, carrier_offset_hz=offset_hz)
        ok = ev["station_check_db"] >= min_db
        ev["station_check_ok"] = ok
        return ok

    def physical_sweep(self, freqs, sweep_id, checks, stop_pinned=5):
        """Retune through freqs in the given order (one physical retune per position, never skipped).

        checks: list of (tune_hz, carrier_offset_hz) known stations verified before and after.
        Stops only if stop_pinned consecutive positions are pinned at mid-scale (persistent ADC floor),
        then records the last non-pinned position and runs the recovery ladder."""
        out = {"sweep": sweep_id, "positions_planned": len(freqs)}
        pre_ref = self.ref_ok("sweep:pre_ref", sweep_id)
        pre = [self.station_ok(f, off, "sweep:pre_station") for f, off in checks]
        out["pre_health"] = {"reference": pre_ref, "stations": pre}
        if not (pre_ref and all(pre)):
            rec = self.recover(sweep_id)
            out["pre_recovery"] = rec
            if rec is None:
                out["status"] = "receiver_unhealthy_before_sweep"
                return out
        pinned_run, last_ok, first_event = 0, None, len(self.events)
        t0 = time.perf_counter()
        for k, f in enumerate(freqs):
            ev = self.step(f, "sweep", sweep_id, f"pos{k}")
            ev["sweep"], ev["pos"] = sweep_id, k
            pinned = ev["rms"] < 0.75 and ev["pct_iq_both_127_128"] >= 90 and ev["unique_values"] <= 6
            if pinned:
                pinned_run += 1
                if pinned_run >= stop_pinned:
                    out.update(status="stopped_persistent_floor", stopped_at_hz=f, last_unpinned_hz=last_ok,
                               positions_done=k + 1)
                    break
            else:
                pinned_run, last_ok = 0, f
        else:
            out.update(status="complete", positions_done=len(freqs))
        out["sweep_wall_s"] = time.perf_counter() - t0
        out["events"] = list(range(first_event, len(self.events)))
        post_ref = self.ref_ok("sweep:post_ref", sweep_id)
        post = [self.station_ok(f, off, "sweep:post_station") for f, off in checks]
        out["post_health"] = {"reference": post_ref, "stations": post}
        if not (post_ref and all(post)):
            out["post_recovery"] = self.recover(sweep_id)
        return out

    def run_trials(self, tests, repeats, seed):
        """repeats: int for every test, or {test_name: count}."""
        order = [name for name in tests for _ in range(repeats[name] if isinstance(repeats, dict) else repeats)]
        random.Random(seed).shuffle(order)
        reopen_count = {name: 0 for name in tests}
        stopped = set()
        results = []
        for n, name in enumerate(order):
            if self.aborted:
                break
            path = list(tests[name])
            f0 = path[0]
            if name in stopped:
                results.append({"trial": n, "test": name, "status": "condition_stopped"})
                continue
            r = {"trial": n, "test": name, "from_hz": f0, "to_hz": path[-1], "path": path}
            if not self.ref_ok("pre_ref", n, name):
                rec = self.recover(n, name)
                if rec is None:
                    self.aborted = f"receiver did not recover before trial {n}"
                    r["status"] = "aborted"; results.append(r); break
            start = self.step(f0, "start", n, name)
            r["start_label"] = start["label"]
            if start["label"] != "HEALTHY":
                r["status"] = "no_healthy_start"
                r["approach_failure"] = start["label"]
                rec = self.recover(n, name)
                r["recovery"] = rec
                if rec is None:
                    self.aborted = f"no recovery after approach failure, trial {n}"
                    r["status"] = "aborted"
                results.append(r)
                continue
            # every step after the start is a test transition; the chain continues so recovery at later
            # positions is observed (a 2-element path is exactly the Task 2/3 behaviour)
            steps = [self.step(fk, "test", n, name) for fk in path[1:]]
            dest = steps[-1]
            r.update(status="done", dest_label=dest["label"], api_ms=dest["api_ms"],
                     pll_not_locked=dest["pll_not_locked"], dest_rms=dest["rms"], dest_event=dest["i"],
                     steps=[{"to_hz": e["to_hz"], "event": e["i"], "label": e["label"]} for e in steps])
            post = self.step(self.ref_hz, "post_ref", n, name)
            r["post_ref_label"] = post["label"]
            if post["label"] == "HEALTHY":
                r["recovery"] = "immediate (return to reference)"
            else:
                rec = self.recover(n, name)
                r["recovery"] = rec
                if rec == "reopen":
                    reopen_count[name] += 1
                    if reopen_count[name] >= self.max_reopen:
                        stopped.add(name)
                        r["condition_stopped_after"] = True
                if rec is None:
                    self.aborted = f"no recovery after trial {n} ({name})"
                    r["status"] = "aborted"
            results.append(r)
        return results
