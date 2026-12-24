"""v5 acquisition process (P0): the only owner of the receivers.  SIMULATED RECEIVERS ONLY in this version
(sim.SimLib tuners, SimUsbSource streams); the hardware source is not implemented.

What runs here, and nothing else:
  - one SimUsbSource thread per receiver: the callback body (timestamp first, backpressure check, one copy into the
    shared IQ ring, one timeline entry, counter publish), as AsyncStream._callback
  - one TunerWorkerV5 thread per receiver: TunerWorkerV2's retune attempt logic unchanged, with bounded state
  - the engine loop (this process's main thread): engine_v3's slot scheduling, continuous over cycles; per window it
    writes fixed-size structs into the slot and window rings (the only per-window work, timed as hook_ms)
  - a GIL probe thread: sleeps 1 ms and records how late it wakes (instrumentation; counters in shared memory)
No file I/O, hashing, JSON, pickling or numpy over timelines.  Receivers stay owned for the whole session.
Receiver assignment is global: window k (counted over the whole session) is executed by receiver k % 2, so the
interleave continues across cycle boundaries (57 windows per cycle)."""
import collections
import math
import os
import threading
import time

from .. import tuning as TU
from ..hybrid_v2 import plan_sweep
from .. import sim
from . import shm as SH
from .source_sim import Content

VERSION = "v5_acquisition/0.1"


class SimUsbSource(threading.Thread):
    """Simulated librtlsdr async stream: transfer k completes at its ideal time T0 + (k + 1) * buf_len / 2 / rate (plus
    injected upstream sample loss and delays); the thread sleeps with the GIL released and must re-acquire it to run
    the callback, as librtlsdr's native thread must for a ctypes callback."""

    def __init__(self, L, rx, content, rate, drops=None, delays=None, buf_num=32):
        super().__init__(daemon=True, name=f"usb-sim-{rx}")
        self.L, self.rx, self.content, self.rate = L, rx, content, rate
        self.buf_len = L.buf_len
        self.cb_s = self.buf_len / 2 / rate
        self.drops, self.delays = sorted(drops or []), sorted(delays or [])
        self.buf_num = buf_num
        self.stop_ev = threading.Event()
        self.f = {k: L.idx[f"{k}_{rx}"] for k in SH.RX_FIELDS}
        self.lost_samples = 0

    def run(self):
        L, st, f = self.L, self.L.status, self.f
        k, t0 = 0, time.perf_counter()
        drops, delays = list(self.drops), list(self.delays)
        cap, tl_cap, hw = L.iq_cap, L.tl_cap, SH.HIGH_WATER
        hard = {SH.STATES[k] for k in ("FAIL_RECORDER_BACKPRESSURE", "FAIL_DISK_FULL", "FAIL_WRITE_ERROR",
                                       "FAIL_RECORDER_DIED", "FAIL_FORCED_SHUTDOWN")}
        while not self.stop_ev.is_set():
            t_rel = k * self.cb_s
            while drops and t_rel >= drops[0][0]:
                self.lost_samples += drops.pop(0)[1]
            t_ideal = t0 + (k + 1) * self.cb_s + self.lost_samples / self.rate
            extra = 0.0
            while delays and t_rel >= delays[0][0]:
                extra += delays.pop(0)[1]
            d = t_ideal + extra - time.perf_counter()
            if d > 0:
                time.sleep(d)
            if self.stop_ev.is_set():
                break
            if time.perf_counter() - t_ideal > self.buf_num * self.cb_s:     # libusb ran out of transfers
                st[f["lost_transfers"]] += 1
                self.lost_samples += self.buf_len // 2
                k += 1
                continue
            # ---- callback body -------------------------------------------------------------------------------
            now = time.perf_counter()
            w = int(st[f["w_bytes"]])
            unread = w + self.buf_len - int(st[f["rec_bytes"]])
            ucb = int(st[f["w_cb"]]) + 1 - int(st[f["rec_cb"]])
            if unread > hw * cap or ucb > hw * tl_cap or st[L.idx["fail_code"]] in hard:
                # the recorder cannot keep up (or cannot write): never overwrite unrecorded data; stop under an
                # explicit state.  Refused transfers are counted (refused_transfers); they follow the failure point.
                if unread > hw * cap or ucb > hw * tl_cap:
                    L.fail("FAIL_RECORDER_BACKPRESSURE")
                st[f["refused_transfers"]] += 1
                k += 1
                continue
            if unread / cap > st[f["fill_max"]]:                             # accepted writes only
                st[f["fill_max"]] = unread / cap
            i = w % cap
            L.iq[self.rx][i:i + self.buf_len] = self.content.chunk(self.rx, w // self.buf_len)
            j = int(st[f["w_cb"]])
            e = L.tl[self.rx][j % tl_cap]
            e["bytes"], e["t"], e["t_ideal"] = w + self.buf_len, now, t_ideal
            st[f["w_bytes"]] = w + self.buf_len                                  # publish after the data
            st[f["w_cb"]] = j + 1
            body = (time.perf_counter() - now) * 1e3
            if body > st[f["cb_body_ms_max"]]:
                st[f["cb_body_ms_max"]] = body
            if body > 1.0:
                st[f["cb_body_over_1ms"]] += 1
            k += 1
        st[f["stopped"]] = 1


class TunerWorkerV5(threading.Thread):
    """engine_v2.TunerWorkerV2's attempt loop, unchanged in logic (tuning.attempt_allowed / driver_outcome), with
    bounded state for a continuous session: per-window results are pruned by the engine once finalized, and only
    the last attempt row per window is kept (the full attempt history goes into the window ring's facts)."""

    def __init__(self, name, dev, log, log_lock, settle_s=TU.SETTLE_S, api_budget_s=TU.API_BUDGET_S,
                 max_attempts=TU.MAX_ATTEMPTS, clock=time.perf_counter):
        super().__init__(daemon=True, name=f"rx5-{name}")
        self.rx, self.dev, self.log, self.log_lock = name, dev, log, log_lock
        self.settle_s, self.api_budget_s, self.max_attempts, self.clock = settle_s, api_budget_s, max_attempts, clock
        import queue
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.result, self.ready_at, self.last = {}, {}, {}
        self.tuning_known = True
        self.idle = threading.Event()
        self.idle.set()
        self.attempts_total = 0

    def command(self, window_index, center_hz, deadline):
        self.idle.clear()
        self.q.put((window_index, center_hz, deadline))

    def prune(self, below):
        with self.lock:
            for d in (self.result, self.ready_at, self.last):
                for k in [k for k in d if k < below]:
                    del d[k]

    def run(self):
        lib, h = self.dev.lib, self.dev.h
        while True:
            item = self.q.get()
            if item is None:
                break
            k, fc, deadline = item
            i, ok, reason, row = 0, False, None, None
            while True:
                now = self.clock()
                if not TU.attempt_allowed(now, deadline, i, self.max_attempts, self.api_budget_s, self.settle_s):
                    reason = "attempt limit reached" if i >= self.max_attempts else "deadline budget exhausted"
                    break
                t0 = self.clock()
                rc = lib.rtlsdr_set_center_freq(h, fc)
                t1 = self.clock()
                with self.log_lock:
                    msgs = self.log.drain()
                rb = lib.rtlsdr_get_center_freq(h)
                out = TU.driver_outcome(rc, fc, rb, msgs)
                row = {"attempt": i, "rc": rc, "readback_hz": rb, "outcome": out, "t_end": t1}
                i += 1
                self.attempts_total += 1
                if out in TU.DRIVER_OK:
                    ok = True
                    break
            with self.lock:
                self.last[k] = row
                if ok:
                    self.ready_at[k] = row["t_end"] + self.settle_s
                    self.result[k] = {"status": "OK", "attempts": i, "ready_at": self.ready_at[k]}
                    self.tuning_known = True
                else:
                    self.result[k] = {"status": "FAILED", "attempts": i, "reason": reason}
                    self.tuning_known = False
            if self.q.empty():
                self.idle.set()


class Probe(threading.Thread):
    def __init__(self, L):
        super().__init__(daemon=True, name="gil-probe")
        self.L, self.stop_ev = L, threading.Event()

    def run(self):
        L = self.L
        ix = {k: L.idx[k] for k in ("probe_n", "probe_max_ms", "probe_over_1ms", "probe_over_2ms", "probe_over_5ms",
                                    "probe_over_10ms")}
        st = L.status
        while not self.stop_ev.is_set():
            t = time.perf_counter()
            time.sleep(0.001)
            late = (time.perf_counter() - t - 0.001) * 1e3
            st[ix["probe_n"]] += 1
            if late > st[ix["probe_max_ms"]]:
                st[ix["probe_max_ms"]] = late
            for thr, key in ((1, "probe_over_1ms"), (2, "probe_over_2ms"), (5, "probe_over_5ms"), (10, "probe_over_10ms")):
                if late > thr:
                    st[ix[key]] += 1


def _sleep_until(t, clock=time.perf_counter):
    while True:
        d = t - clock()
        if d <= 0:
            return
        time.sleep(min(d, 0.0005) if d < 0.002 else d - 0.0015)


def main(cfg):
    """cfg: layout, rate, dwell, cycles (planned; the session may stop earlier), content, drops, delays, faults,
    start_delay_s, abort limits."""
    L = SH.Layout.attach(cfg["layout"])
    rate, dwell = cfg["rate"], cfg["dwell"]
    R = L.n_rx
    backend = None
    try:
        _, seq, wins = plan_sweep(rate=rate)
        W = len(wins)
        first_seq = [0] * W
        for w in range(1, W):
            first_seq[w] = first_seq[w - 1] + len(wins[w - 1].positions)
        per_cycle = first_seq[-1] + len(wins[-1].positions)
        content = Content(cfg["content"], L.buf_len, cfg.get("tile_bytes", 8 * 2**20))
        kind = cfg.get("source", "sim")
        rfaults = {tuple(map(int, k.split(","))): v for k, v in (cfg.get("retune_faults") or {}).items()}
        if kind == "sim":
            lib = sim.SimLib(faults=rfaults)
            log = sim.SimLog(lib)
            devs = [sim.SimDev(lib, r) for r in range(R)]
        else:
            from . import rtl_source as RS
            if kind == "mock-rtlsdr":
                backend = RS.MockBackend(content, rate, rfaults, cfg.get("mock_stall_at"), end_at=cfg.get("mock_end_at"),
                                         gains=cfg.get("mock_gains"), expected_gains=cfg.get("expected_gains"))
            elif kind == "rtlsdr":                        # pragma: no cover - hardware, refused without authorisation
                backend = RS.RtlBackend(rate, expected_gains=cfg.get("expected_gains"))   # authorisation: supervisor
            else:
                raise ValueError(f"unknown source {kind}")
            info = backend.open()                         # receivers opened ONCE, owned until session end
            _write_json(cfg, "acquisition_start.json", info)
            lib, log, devs = backend.lib, backend.log, backend.devs
        lock = threading.Lock()
        workers = [TunerWorkerV5(r, d, log, lock) for r, d in zip(range(R), devs)]
        for wk in workers:
            wk.start()
        probe = Probe(L)
        probe.start()
        if backend is None:
            srcs = [SimUsbSource(L, r, content, rate, (cfg.get("drops") or {}).get(str(r)), (cfg.get("delays") or {}).get(str(r)))
                    for r in range(R)]
        else:
            srcs = [RS.RtlUsbSource(L, r, lib, devs[r].h, L.buf_len) for r in range(R)]
        for s in srcs:
            s.start()
        L.set("acq_started", 1)
        L.set("state", SH.STATES["RUNNING"])
        planned = cfg["cycles"] * W
        kill_at = (cfg.get("faults") or {}).get("acq_kill_at_window")
        t_init = time.perf_counter()
        for k in range(min(R, planned)):
            workers[k % R].command(k, wins[k % W].center_hz, t_init + 10.0)
        while any(k not in workers[k % R].result for k in range(min(R, planned))):
            if time.perf_counter() - t_init > 11.0:
                raise TimeoutError("initial tuning did not complete")
            time.sleep(0.001)
        time.sleep(0.3)                                   # streams running before the first slot
        T0 = max(time.perf_counter(), max(workers[k % R].ready_at.get(k, 0.0) for k in range(min(R, planned)))) \
            + cfg.get("start_delay_s", 0.5)
        L.set("t0_engine", T0)
        t_cursor, seq_global = T0, 0
        pending = collections.deque()
        recent = collections.deque(maxlen=cfg.get("abort_window", 570))
        consecutive = 0
        st, ix = L.status, L.idx
        k = 0
        while k < planned:
            c, w = divmod(k, W)
            win, wk = wins[w], workers[k % R]
            _sleep_until(t_cursor)
            now_w = time.perf_counter()
            st[ix["acq_hb"]] = now_w
            if st[ix["stop_request"]]:
                break
            for r in range(R):                            # stream watchdog: a receiver that stops delivering
                wc_r = int(st[ix[f"w_cb_{r}"]])           # callbacks (wedged USB, removed device) stops the session
                if wc_r:
                    age = now_w - float(L.tl[r][(wc_r - 1) % L.tl_cap]["t"])
                    if age > st[ix["stall_watchdog_s_max"]]:
                        st[ix["stall_watchdog_s_max"]] = age
                    if age > cfg.get("stream_stall_s", 1.0):
                        L.fail("FAIL_RECEIVER_STALLED")
            if st[ix["stop_request"]]:
                break
            if kill_at is not None and k == kill_at:
                os._exit(9)
            with wk.lock:
                res = wk.result.get(k)
            if res is not None and res["status"] == "FAILED":
                consecutive += 1
                recent.append(1)
                st[ix["failed_windows"]] += 1
            elif res is not None:
                consecutive = 0
                recent.append(0)
            if consecutive >= cfg.get("abort_consecutive", 3) or (len(recent) >= 57 and sum(recent) >= 0.1 * len(recent)):
                st[ix["abort_code"]] = 1 if consecutive >= 3 else 2
                L.fail("FAIL_ENGINE_ABORT")
                break
            if R >= 2 and k + 1 < planned and k + 1 >= R:
                deadline = t_cursor + len(win.positions) * dwell
                workers[(k + 1) % R].command(k + 1, wins[(k + 1) % W].center_hz, deadline)
            rows = []
            for j, f in enumerate(win.positions):
                t_s, t_e = t_cursor, t_cursor + dwell
                _sleep_until(t_s)
                lat = (time.perf_counter() - t_s) * 1e3
                p, pos = seq[first_seq[w] + j][1], seq[first_seq[w] + j][2]
                rows.append((seq_global, c, first_seq[w] + j, p, pos, k, w, k % R, f, win.center_hz, f - win.center_hz,
                             T0 + seq_global * dwell, t_s, t_e, lat, j == 0))
                if lat > st[ix["lateness_ms_max"]]:
                    st[ix["lateness_ms_max"]] = lat
                if lat > 2:
                    st[ix["lateness_over_2ms"]] += 1
                if lat > 5:
                    st[ix["lateness_over_5ms"]] += 1
                if lat > 10:
                    st[ix["lateness_over_10ms"]] += 1
                seq_global += 1
                t_cursor = t_e
            # ---- per-window hook: finalize what can be finalized, write fixed-size structs ------------------
            h0 = time.perf_counter()
            pending.append((k, rows, t_cursor))
            _finalize(L, pending, workers, R, k, force=False)
            hk = (time.perf_counter() - h0) * 1e3
            st[ix["hook_ms_sum"]] += hk
            if hk > st[ix["hook_ms_max"]]:
                st[ix["hook_ms_max"]] = hk
            k += 1
        _sleep_until(t_cursor)
        for wk in workers:
            wk.idle.wait(2.0)
        _finalize(L, pending, workers, R, k, force=True)
        L.set("end_windows", L.get("windows_written"))
        L.set("end_slots", L.get("slots_written"))
        L.set("state", SH.STATES["ACQ_STOPPED"])
        time.sleep(cfg.get("tail_s", 0.6))                # streams cover the last slot's lookahead
        for s in srcs:
            if hasattr(s, "stop_ev"):
                s.stop_ev.set()
            else:
                s.stop(5.0)                               # rtlsdr_cancel_async, then join the stream thread
        for s in srcs:
            s.join(2.0)
        if backend is not None:
            _write_json(cfg, "acquisition_end.json", {"reference_end": backend.reference("end"),
                                                      "read_async_rc": [getattr(s, "rc", None) for s in srcs]})
            backend.close()
        probe.stop_ev.set()
        probe.join(2.0)
        for wk in workers:
            wk.q.put(None)
        for wk in workers:
            wk.join(2.0)
        L.set("acq_done", 1)
    except BaseException:
        if backend is not None:                           # receivers never stay open after a failure
            try:
                backend.close()
            except Exception:
                pass
        raise
    finally:
        # every thread that writes shared memory has been joined above; closing earlier would unmap live views
        alive = [t.name for t in threading.enumerate() if t is not threading.main_thread() and t.is_alive()]
        if not alive:
            L.close()


def _write_json(cfg, name, obj):
    """Session start/end records of the receiver backend (outside the acquisition-critical period)."""
    import json
    with open(os.path.join(cfg["session_dir"], name), "x", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, default=str)


def _finalize(L, pending, workers, R, k_now, force):
    """Write pending windows (in order) whose retune result is known, or which are 2+ windows old, or all (force)."""
    st, ix = L.status, L.idx
    while pending:
        k, rows, t_end = pending[0]
        wk = workers[k % R]
        with wk.lock:
            res = wk.result.get(k)
            last = wk.last.get(k)
        if res is None and not force and k > k_now - 2:
            return
        pending.popleft()
        n0 = int(st[ix["slots_written"]])
        if n0 + len(rows) - int(st[ix["rec_slots"]]) > SH.HIGH_WATER * L.slot_cap:
            L.fail("FAIL_RECORDER_BACKPRESSURE")             # counted, never silently dropped
            st[ix["slots_refused"]] += len(rows)
            continue
        for r in rows:
            L.slots[r[0] % L.slot_cap] = r
        wi = int(st[ix["windows_written"]])
        e = L.wins[wi % L.win_cap]
        e["window"], e["cycle"], e["window_in_cycle"], e["rx"] = k, rows[0][1], rows[0][6], k % R
        e["center_hz"], e["first_seq"], e["n_slots"] = rows[0][9], rows[0][0], len(rows)
        e["driver_status"] = SH.DRIVER_CODES[res["status"]] if res else SH.DRIVER_CODES["NEVER_COMPLETED"]
        e["attempts"] = res.get("attempts", 0) if res else 0
        e["ready_at"] = res.get("ready_at", math.nan) if res else math.nan
        e["readback_hz"] = last["readback_hz"] if last else -1
        e["t_window_end"] = t_end
        st[ix["slots_written"]] = n0 + len(rows)                # publish after the structs
        st[ix["windows_written"]] = wi + 1
        wk.prune(k - 2 * R)
