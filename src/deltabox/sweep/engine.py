"""Real-time multi-receiver sweep engine (hardware timing; audio is rendered afterwards).

Timeline vocabulary (each is logged separately, never merged):
  scheduled  - nominal slot start from the plan (T0 + seq*dwell, before slips)
  selected   - actual slot start/end chosen by the engine, and the receiver/window that serves it
  ready      - receiver's window retune API returned + ready_margin elapsed (online estimate)
  valid      - verified afterwards from IQ (dsp/settle.py) - done by render, not here
  delivered  - audio samples written to the WAV - done by render
  deadline_missed - slot began before its receiver was ready

Fallback policy when a window's receiver is not ready at its first slot:
  "record": start the slot on time anyway; the slot is flagged deadline_missed
            (its audio may contain settling samples and render marks it invalid/unverified)
  "hold":   extend the previous slot until ready (+ the slip is logged); later slots shift
No policy ever skips or reorders a position.
"""
import queue
import threading
import time

from .windows import plan_windows


class ReceiverWorker(threading.Thread):
    """Executes retune commands for one receiver, in order, on its own thread."""

    def __init__(self, name, dev, log, log_lock, ready_margin_s):
        super().__init__(daemon=True, name=f"rx-{name}")
        self.rx, self.dev, self.log, self.log_lock = name, dev, log, log_lock
        self.margin = ready_margin_s
        self.q = queue.Queue()
        self.records = []
        self.ready_at = {}           # window index -> host time ready
        self.done = threading.Event()
        self.busy_since = None

    def command(self, window_index, center_hz, t_not_before=0.0):
        self.q.put((window_index, center_hz, t_not_before))

    def run(self):
        lib, h = self.dev.lib, self.dev.h
        while True:
            item = self.q.get()
            if item is None:
                break
            k, fc, tnb = item
            while time.perf_counter() < tnb:
                time.sleep(0.0005)
            t0 = time.perf_counter()
            self.busy_since = t0
            rc = lib.rtlsdr_set_center_freq(h, fc)
            t1 = time.perf_counter()
            self.busy_since = None
            with self.log_lock:
                msgs = self.log.drain()
            self.records.append({"rx": self.rx, "window": k, "to_hz": fc, "t_start": t0, "t_end": t1,
                                 "api_ms": (t1 - t0) * 1e3, "rc": rc,
                                 "readback_hz": lib.rtlsdr_get_center_freq(h),
                                 "driver_msgs_any_rx": msgs,
                                 "pll_not_locked_any_rx": any("PLL not locked" in m for m in msgs)})
            self.ready_at[k] = t1 + self.margin
        self.done.set()


def build_schedule(sequence, rate, receivers, arch, channel_half_hz, usable_fraction, dc_guard_hz):
    if arch == "hybrid":
        wins = plan_windows(sequence, rate, channel_half_hz, usable_fraction, dc_guard_hz)
    elif arch in ("alternate", "single"):
        wins = plan_windows(sequence, rate, channel_half_hz, usable_fraction, dc_guard_hz, max_positions=1)
    else:
        raise ValueError(arch)
    nrx = 1 if arch == "single" else receivers
    return wins, nrx


def run_engine(workers, windows, dwell_s, policy="record", pass_info=None, start_delay_s=1.0):
    """Drive the slot timeline.  workers: list of ReceiverWorker (window k -> workers[k % R])."""
    R = len(workers)
    slots = []
    seq_global = 0
    # prepare the first R windows
    for k in range(min(R, len(windows))):
        workers[k].command(k, windows[k].center_hz)
    t_prep = time.perf_counter()
    while any(k not in workers[k].ready_at for k in range(min(R, len(windows)))):
        if time.perf_counter() - t_prep > 10:
            raise TimeoutError("initial tuning did not complete")
        time.sleep(0.001)
    T0 = max(time.perf_counter(), max(workers[k].ready_at[k] for k in range(min(R, len(windows))))) + start_delay_s
    t_cursor = T0
    slip_total = 0.0
    for k, w in enumerate(windows):
        wk = workers[k % R]
        while time.perf_counter() < t_cursor:
            time.sleep(0.0005)
        if R == 1 and k > 0:
            wk.command(k, w.center_hz)          # single receiver: can only retune at the boundary
            time.sleep(0.001)
        # deadline check at this window's first slot
        ready = wk.ready_at.get(k)
        missed = ready is None or ready > t_cursor
        slip = 0.0
        if missed and policy == "hold":
            while wk.ready_at.get(k) is None or wk.ready_at[k] > time.perf_counter():
                time.sleep(0.0005)
            new_start = max(t_cursor, wk.ready_at[k])
            slip = new_start - t_cursor
            if slots:
                slots[-1]["t_end"] = new_start           # previous position plays longer
                slots[-1]["extended_ms"] = slip * 1e3
            t_cursor = new_start
            slip_total += slip
        if R >= 2 and k + 1 < len(windows) and k + 1 >= R:
            # the receiver that served window k+1-R has finished (after any hold): prepare window k+1
            workers[(k + 1) % R].command(k + 1, windows[k + 1].center_hz)
        for j, f in enumerate(w.positions):
            t_s = t_cursor
            t_e = t_s + dwell_s
            while time.perf_counter() < t_s:
                time.sleep(0.0005)
            pi = pass_info[seq_global] if pass_info else (0, seq_global)
            slots.append({"seq": seq_global, "pass": pi[0], "pos_index": pi[1], "freq_hz": f,
                          "window": k, "rx": wk.rx, "center_hz": w.center_hz, "offset_hz": f - w.center_hz,
                          "t_scheduled": T0 + seq_global * dwell_s, "t_start": t_s, "t_end": t_e,
                          "ready_at": wk.ready_at.get(k), "deadline_missed": bool(missed) if j == 0 else False,
                          "window_first": j == 0, "slip_ms": slip * 1e3 if j == 0 else 0.0,
                          "lateness_ms": (time.perf_counter() - t_s) * 1e3})
            seq_global += 1
            t_cursor = t_e
    while time.perf_counter() < t_cursor:
        time.sleep(0.001)
    return {"T0": T0, "t_end": t_cursor, "slots": slots, "slip_total_ms": slip_total * 1e3}
