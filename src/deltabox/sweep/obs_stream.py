"""PROTOTYPE (Phase 008Q): offline streaming simulation of frequency-tagged spectral observations.  Not connected to
the live hybrid sweep; no hardware is touched; the sweep engine, attribution and spectral_obs v1 are imported, not
changed.

A Producer replays a COMPLETED v2 run (plus its attribution) as if each sweep window became available at the
moment its last slot ended (perf_counter pacing, optionally repeated for sustained load).  Each available window is
offered to a bounded multiprocessing queue with put_nowait: the producer never waits for the consumer.  A refused
offer (queue full, or no live worker) is written to the producer log with every slot's identity and attribution
state - the evidence-quality information is kept even though no measurement is made.

A separate worker PROCESS (spawned; may be started, crashed and restarted) takes windows, reads the slot IQ itself
from the read-only memory-mapped RAW file, classifies each slot with spectral_obs.quality and measures valid slots
with either spectral_obs.measure (the v1 reference) or measure_fast (identical definitions and identical bootstrap
resamples, vectorised; see below).  Per window it appends a ledger START line, then all of the window's records in a
single write, then DONE.  The Supervisor restarts a dead worker (bounded) and, at shutdown, reconciles every
scheduled slot of every replay cycle into exactly one delivery status:
  OBSERVED                 a record was written
  DROPPED_QUEUE_FULL       the producer's offer was refused because the queue was full
  DROPPED_WORKER_DOWN      the producer's offer was refused because no worker was alive
  INTERRUPTED_WORKER_CRASH the worker took the window (START) but died before DONE
  UNDELIVERED_AT_SHUTDOWN  still queued when the shutdown deadline expired
Records keep requested and verified frequency apart; baseline_eligible is True only for MEASURED_VERIFIED slots of a
complete configuration key - UNCONFIRMED, DC, failed and unavailable slots can never enter a frequency baseline.

measure_fast: the same frames, the same channel/floor/occupancy definitions and the same RNG draws as
spectral_obs.measure.  The bootstrap resample means are computed as multinomial-count weighted means
(counts @ frame_values / n, one matrix product) and the percentiles row-wise (np.percentile(axis=1)); the arithmetic
is reordered, so results equal the reference to floating-point rounding, not bit for bit."""
import json
import multiprocessing as mp
import os
import queue
import threading
import time

import numpy as np

from . import spectral_obs as SO

SCHEMA = "deltabox.sweep.obs_stream/0-prototype"
DELAY_REPORT_S = 1.0                 # a record whose latency exceeds this is labelled delayed (reporting only)


def measure_fast(raw_u8, offset_hz, rate, seed):
    """spectral_obs.measure with a vectorised bootstrap (same resamples; see the module docstring)."""
    s = SO.frame_power(raw_u8)
    if s is None:
        return None
    n = len(s)
    f = np.fft.fftshift(np.fft.fftfreq(SO.NFFT, 1 / rate))
    band = (np.abs(f) > SO.BAND_INNER_HZ) & (np.abs(f) < SO.BAND_FRACTION * rate)
    ch = np.abs(f - offset_hz) <= SO.CHANNEL_HALF_HZ
    per_hz = SO.ENBW_BINS * rate / SO.NFFT
    tot = s[:, ch].sum(1) / SO.ENBW_BINS
    mean = s.mean(0)
    floor_bin = np.percentile(mean[band], SO.FLOOR_QUANTILE)
    idx = np.random.default_rng(SO.BOOT_SEED + int(seed)).integers(0, n, (SO.BOOT_N, n))
    cnt = np.zeros((SO.BOOT_N, n))
    np.add.at(cnt, (np.repeat(np.arange(SO.BOOT_N), n), idx.ravel()), 1.0)
    bc = 10 * np.log10(cnt @ tot / n)
    bf = 10 * np.log10(np.percentile((cnt @ s[:, band]) / n, SO.FLOOR_QUANTILE, axis=1) / per_hz)
    hw = lambda b: float((np.percentile(b, 84) - np.percentile(b, 16)) / 2)
    over = mean > floor_bin * 10 ** (SO.OCCUPANCY_MARGIN_DB / 10)
    return {"frames": int(n),
            "channel_dbfs": {"value": SO._db(tot.mean()), "ci68_halfwidth_db": hw(bc), "bandwidth_hz": 2 * SO.CHANNEL_HALF_HZ,
                             "unit": "dBFS (0 dBFS = complex tone of amplitude 127.5 LSB)"},
            "floor_dbfs_hz": {"value": SO._db(floor_bin / per_hz), "ci68_halfwidth_db": hw(bf),
                              "method": f"p{SO.FLOOR_QUANTILE} of mean-PSD bins, |f| {SO.BAND_INNER_HZ}..{SO.BAND_FRACTION} rate",
                              "unit": "dBFS/Hz"},
            "occupancy": {"band_fraction": float(over[band].mean()), "channel_fraction": float(over[ch].mean()),
                          "margin_db": SO.OCCUPANCY_MARGIN_DB},
            "peak_over_floor_db": SO._db(mean[ch].max() / floor_bin)}


MEASURES = {"reference": SO.measure, "fast": measure_fast}


# ---------------------------------------------------------------------------------------------- window messages
def build_messages(run_dir, att_dir, wrapper_record=None, setup_id=None):
    """One message per scheduled window: slot identities, attribution evidence, availability time (relative to the
    first slot) and the receiver's configuration key.  Inputs are hash-checked by spectral_obs.load_inputs."""
    I = SO.load_inputs(run_dir, att_dir)
    meta = I["meta"]
    wrapper = SO._load(wrapper_record) if wrapper_record else None
    ident = SO._identity(I, wrapper, setup_id)
    keys = {r: SO.config_key(r, ident, meta["gains_tenth_db"].get(r), meta["rate"], meta["dwell"]) for r in meta["roles"]}
    by_seq = {e["seq"]: e for e in I["events"]}
    t0 = I["events"][0]["t_start"] if I["events"] else 0.0
    last_end = max((e["t_end"] for e in I["events"]), default=t0) - t0
    msgs, seq = [], 0
    for w in I["wins_plan"]:
        slots = []
        for f in w["positions"]:
            e = by_seq.get(seq)
            slots.append({"seq": seq, "requested_hz": f, "event": e})
            seq += 1
        ends = [s["event"]["t_end"] - t0 for s in slots if s["event"]]
        rx = next((s["event"]["rx"] for s in slots if s["event"]), None)
        msgs.append({"window": w["index"], "rx": rx, "available_rel_s": max(ends) if ends else last_end,
                     "window_record": {k: I["windows"].get(w["index"], {}).get(k) for k in ("state", "rf", "health")},
                     "config_key": keys[rx][0] if rx else None, "config_key_complete": keys[rx][2] if rx else False,
                     "gain_tenth_db": meta["gains_tenth_db"].get(rx) if rx else None, "slots": slots})
    return {"messages": msgs, "rate": meta["rate"], "dwell": meta["dwell"], "duration_s": last_end,
            "scheduled_slots": seq, "inputs_sha256": I["hashes"]}


def slot_record(msg, sl, iq, rate, measure, cycle):
    e = sl["event"]
    rec = {"schema": SCHEMA, "cycle": cycle, "seq": sl["seq"], "window": msg["window"], "requested_hz": sl["requested_hz"]}
    if e is None:
        rec.update(quality="NOT_EXECUTED", rx=None, frequency={"state": None, "verified": False}, measurement=None,
                   baseline_eligible=False)
        return rec
    win = msg["window_record"]
    q, basis = SO.quality(e, win, len(iq[e["rx"]]))
    verified = e["frequency_state"] == "CONFIRMED" and e.get("slot_rf_status") != "RF_CONTRADICTED"
    rec.update(rx=e["rx"], gain_tenth_db=msg["gain_tenth_db"], offset_hz=e["offset_hz"], config_key=msg["config_key"],
               frequency={"requested_hz": sl["requested_hz"], "readback_hz": e.get("readback_hz"),
                          "attributed_hz": e.get("attributed_hz"), "state": e["frequency_state"],
                          "slot_rf_status": e.get("slot_rf_status"), "verified": verified},
               sample_loss=bool(e.get("discontinuity")), quality=q, quality_basis=basis, measurement=None)
    if q in SO.MEASURED:
        m = measure(iq[e["rx"]][2 * e["rf_sample_start"]:2 * e["rf_sample_end"]], e["offset_hz"], rate, sl["seq"])
        if m is None:
            rec.update(quality="DATA_UNAVAILABLE", quality_basis="slot span holds no whole FFT frame")
        rec["measurement"] = m
    rec["baseline_eligible"] = rec["quality"] == "MEASURED_VERIFIED" and verified and bool(msg["config_key_complete"])
    return rec


# ---------------------------------------------------------------------------------------------- worker process
def worker_main(q, run_dir, roles, rate, out_dir, measure_name, incarnation, ready, crash_after=None, delay_s=0.0):
    """Consumer process: never touches the producer; exits on the None sentinel."""
    try:                                                      # below the sweep's priority (the 008D starvation lesson)
        import psutil
        p = psutil.Process()
        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if hasattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS") else 10)
    except Exception:                                         # priority is best effort; the run records it
        pass
    measure = MEASURES[measure_name]
    iq = {r: np.memmap(os.path.join(run_dir, f"iq_{r}.u8"), np.uint8, "r") for r in roles}
    led = open(os.path.join(out_dir, "worker_ledger.jsonl"), "a", encoding="utf-8")
    obs = open(os.path.join(out_dir, "observations.jsonl"), "a", encoding="utf-8")
    led.write(json.dumps({"event": "WORKER_START", "incarnation": incarnation, "t": time.perf_counter()}) + "\n")
    led.flush()
    ready.set()
    done = 0
    while True:
        item = q.get()
        if item is None:
            break
        msg, cycle, t_avail = item
        t_deq = time.perf_counter()
        led.write(json.dumps({"event": "START", "cycle": cycle, "window": msg["window"], "incarnation": incarnation,
                              "t": t_deq}) + "\n")
        led.flush()
        if crash_after is not None and done >= crash_after:
            os._exit(3)                                       # injected crash after START, before any record
        if delay_s:
            time.sleep(delay_s)                               # injected slow consumer
        recs = [slot_record(msg, sl, iq, rate, measure, cycle) for sl in msg["slots"]]
        t_done = time.perf_counter()
        for r in recs:
            r["delivery"] = {"available_perf": t_avail, "dequeued_perf": t_deq, "done_perf": t_done,
                             "latency_s": t_done - t_avail, "delayed": t_done - t_avail > DELAY_REPORT_S,
                             "incarnation": incarnation}
        obs.write("".join(json.dumps(r) + "\n" for r in recs))
        obs.flush()
        led.write(json.dumps({"event": "DONE", "cycle": cycle, "window": msg["window"], "n": len(recs),
                              "t": time.perf_counter()}) + "\n")
        led.flush()
        done += 1
    led.write(json.dumps({"event": "WORKER_STOP", "incarnation": incarnation, "t": time.perf_counter()}) + "\n")
    led.close()
    obs.close()


# ---------------------------------------------------------------------------------------------- supervisor
class Supervisor:
    def __init__(self, run_dir, att_dir, out_dir, measure="fast", maxsize=32, cycles=1, speed=1.0,
                 max_restarts=2, crash_after=None, delay_s=0.0, wrapper_record=None, setup_id=None,
                 shutdown_timeout_s=30.0):
        if os.path.exists(out_dir):
            raise SO.IncompatibleInput(f"output directory exists: {out_dir}")
        self.B = build_messages(run_dir, att_dir, wrapper_record, setup_id)
        self.run_dir, self.out_dir = run_dir, out_dir
        self.roles = sorted({m["rx"] for m in self.B["messages"] if m["rx"]})
        self.measure, self.cycles, self.speed = measure, cycles, speed
        self.max_restarts, self.crash_after, self.delay_s = max_restarts, crash_after, delay_s
        self.shutdown_timeout_s = shutdown_timeout_s
        self.ctx = mp.get_context("spawn")
        self.q = self.ctx.Queue(maxsize=maxsize)
        self.maxsize = maxsize
        self.proc, self.incarnation, self.restarts = None, 0, 0
        self.plog, self.depth, self.events = [], [], []
        self._stop = threading.Event()
        os.makedirs(out_dir)

    def _start_worker(self, crash_after=None):
        ready = self.ctx.Event()
        self.incarnation += 1
        self.proc = self.ctx.Process(target=worker_main, args=(self.q, self.run_dir, self.roles, self.B["rate"],
                                                               self.out_dir, self.measure, self.incarnation, ready,
                                                               crash_after, self.delay_s), daemon=True)
        self.proc.start()
        t_lim = time.perf_counter() + 60
        while not ready.wait(0.05):
            if not self.proc.is_alive() or time.perf_counter() > t_lim:
                raise RuntimeError(f"worker did not start (exitcode {self.proc.exitcode})")
        self.events.append({"event": "worker_started", "incarnation": self.incarnation, "pid": self.proc.pid,
                            "t": time.perf_counter()})

    def _watch(self):
        while not self._stop.is_set():
            if self.proc is not None and not self.proc.is_alive() and self.proc.exitcode not in (0, None):
                self.events.append({"event": "worker_died", "incarnation": self.incarnation,
                                    "exitcode": self.proc.exitcode, "t": time.perf_counter()})
                if self.restarts < self.max_restarts:
                    self.restarts += 1
                    self._start_worker()
                else:
                    self.events.append({"event": "restart_limit_reached", "t": time.perf_counter()})
                    return
            time.sleep(0.02)

    def run(self):
        self._start_worker(self.crash_after)
        watch = threading.Thread(target=self._watch, daemon=True)
        watch.start()
        msgs, dur = self.B["messages"], self.B["duration_s"]
        sched = sorted(((c * dur + m["available_rel_s"]) / self.speed, c, m) for c in range(self.cycles)
                       for m in msgs) if msgs else []
        T0 = time.perf_counter() + 0.2
        lateness = []
        for t_rel, cycle, m in sched:
            due = T0 + t_rel
            while True:
                d = due - time.perf_counter()
                if d <= 0:
                    break
                time.sleep(min(d, 0.005))
            now = time.perf_counter()
            lateness.append(now - due)
            # the queue outlives a worker: while a restart is possible, offers are queued; only once the restart
            # limit is spent can no worker ever take them
            gone = self.restarts >= self.max_restarts and not (self.proc is not None and self.proc.is_alive())
            status = "ENQUEUED"
            if gone:
                status = "DROPPED_WORKER_DOWN"
            else:
                try:
                    self.q.put_nowait((m, cycle, now))
                except queue.Full:
                    status = "DROPPED_QUEUE_FULL"
            self.plog.append({"cycle": cycle, "window": m["window"], "status": status, "t": now,
                              "slots": [{"seq": s["seq"], "requested_hz": s["requested_hz"],
                                         "rx": (s["event"] or {}).get("rx"),
                                         "frequency_state": (s["event"] or {}).get("frequency_state"),
                                         "audio_valid": (s["event"] or {}).get("audio_valid")} for s in m["slots"]]})
            try:
                self.depth.append((now - T0, self.q.qsize()))
            except NotImplementedError:
                pass
        t_end_prod = time.perf_counter()
        deadline = t_end_prod + self.shutdown_timeout_s
        while time.perf_counter() < deadline:                 # sentinel: wait for room, bounded
            if self.proc is not None and self.proc.is_alive():
                try:
                    self.q.put(None, timeout=0.2)
                    break
                except queue.Full:
                    continue
            elif self.restarts >= self.max_restarts:
                break
            time.sleep(0.05)
        if self.proc is not None:
            self.proc.join(max(0.0, deadline - time.perf_counter()))
            if self.proc.is_alive():
                self.proc.terminate()
                self.events.append({"event": "worker_terminated_at_shutdown", "t": time.perf_counter()})
        self._stop.set()
        watch.join(2)
        undelivered = []
        while True:
            try:
                it = self.q.get_nowait()
            except (queue.Empty, OSError, ValueError):
                break
            if it is not None:
                undelivered.append((it[1], it[0]["window"]))
        self.q.close()
        return self._reconcile(lateness, t_end_prod - T0, set(undelivered))

    def _reconcile(self, lateness, prod_s, undelivered):
        led = [json.loads(x) for x in open(os.path.join(self.out_dir, "worker_ledger.jsonl"), encoding="utf-8")]
        recs = [json.loads(x) for x in open(os.path.join(self.out_dir, "observations.jsonl"), encoding="utf-8")] \
            if os.path.exists(os.path.join(self.out_dir, "observations.jsonl")) else []
        started = {(r["cycle"], r["window"]) for r in led if r["event"] == "START"}
        done = {(r["cycle"], r["window"]) for r in led if r["event"] == "DONE"}
        observed = {(r["cycle"], r["seq"]) for r in recs}
        status = {}
        for p in self.plog:
            key = (p["cycle"], p["window"])
            for s in p["slots"]:
                k = (p["cycle"], s["seq"])
                if k in observed:
                    st = "OBSERVED"
                elif p["status"] != "ENQUEUED":
                    st = p["status"]
                elif key in started and key not in done:
                    st = "INTERRUPTED_WORKER_CRASH"
                elif key in undelivered:
                    st = "UNDELIVERED_AT_SHUTDOWN"
                else:
                    st = "UNACCOUNTED"                       # must never happen; reported, never hidden
                status[k] = {"status": st, **s, "cycle": p["cycle"], "window": p["window"]}
        with open(os.path.join(self.out_dir, "producer_log.jsonl"), "x", encoding="utf-8") as f:
            f.writelines(json.dumps(p) + "\n" for p in self.plog)
        with open(os.path.join(self.out_dir, "slot_delivery.jsonl"), "x", encoding="utf-8") as f:
            f.writelines(json.dumps(v) + "\n" for _, v in sorted(status.items()))
        lat = [r["delivery"]["latency_s"] for r in recs]
        counts = {}
        for v in status.values():
            counts[v["status"]] = counts.get(v["status"], 0) + 1
        qual = {}
        for r in recs:
            qual[r["quality"]] = qual.get(r["quality"], 0) + 1
        dup = len(recs) - len(observed)
        summary = {"schema": SCHEMA, "measure": self.measure, "cycles": self.cycles, "speed": self.speed,
                   "queue_maxsize": self.maxsize, "scheduled_slots_per_cycle": self.B["scheduled_slots"],
                   "slots_total": self.B["scheduled_slots"] * self.cycles, "delivery_counts": counts,
                   "duplicate_records": dup, "quality_counts": qual,
                   "baseline_eligible": sum(r["baseline_eligible"] for r in recs),
                   "producer_s": prod_s, "producer_lateness_ms": {"max": 1e3 * max(lateness) if lateness else None,
                                                                  "p99": 1e3 * float(np.percentile(lateness, 99)) if lateness else None},
                   "queue_depth_max": max((d for _, d in self.depth), default=None),
                   "latency_s": {"median": float(np.median(lat)) if lat else None, "p95": float(np.percentile(lat, 95)) if lat else None,
                                 "max": max(lat) if lat else None},
                   "delayed_records": sum(r["delivery"]["delayed"] for r in recs),
                   "worker_events": self.events, "restarts": self.restarts, "inputs_sha256": self.B["inputs_sha256"]}
        with open(os.path.join(self.out_dir, "stream_summary.json"), "x", encoding="utf-8") as f:
            json.dump(summary, f, indent=1)
        with open(os.path.join(self.out_dir, "queue_depth.json"), "x", encoding="utf-8") as f:
            json.dump(self.depth, f)
        return summary
