"""CAB process isolation (Phase 008E, R2): the CAB runs in its own low-priority process; the producer side only
offers observations through a bounded, non-blocking interprocess channel.

Producer side (radar / replay process):  ch = ProcessChannel(capacity); ch.offer(obs) -> True | False (dropped)
CAB side (separate process):             CABWorker(ch, snapshot, log_path).start() ... stop_and_join()

offer() never waits: the observation is serialised to its versioned transfer dict (Observation.to_dict) and put with
put_nowait; a full channel drops it and accounts the drop (count, samples, ranges).  Backpressure is measured as the
channel depth seen at each offer and the number of offers that found it full.  The worker evaluates each observation
against the pinned BES and appends to an AppendOnlyLog; it refuses to run in the main process of the interpreter that
created it.  No receiver code is imported here; nothing in this module tunes or opens a device.
Live receiver integration is NOT implemented (not authorised in Phase 008E).
"""
import multiprocessing as mp
import os
import queue
import time

TRANSFER = "deltabox.cab.transfer/1"


class ProcessChannel:
    """Bounded interprocess hand-off with drop and backpressure accounting (producer side)."""

    def __init__(self, capacity, ctx=None, max_logged_drops=1000):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self.ctx = ctx or mp.get_context("spawn")
        self.capacity, self.max_logged = capacity, max_logged_drops
        self.q = self.ctx.Queue(capacity)
        self.offered = self.sent = self.dropped = self.dropped_samples = 0
        self.full_events, self.max_depth = 0, 0
        self.drop_log, self.drop_log_truncated = [], 0
        self.offer_ns_max = 0

    def offer(self, obs):
        t0 = time.perf_counter_ns()
        self.offered += 1
        try:
            depth = self.q.qsize()
        except NotImplementedError:                       # not available on every platform
            depth = None
        if depth is not None:
            self.max_depth = max(self.max_depth, depth)
        try:
            self.q.put_nowait({"transfer": TRANSFER, "observation": obs.to_dict()})
            self.sent += 1
            ok = True
        except queue.Full:
            self.full_events += 1
            self.dropped += 1
            self.dropped_samples += int(obs.sample_range[1] - obs.sample_range[0])
            if len(self.drop_log) < self.max_logged:
                self.drop_log.append({"seq": obs.seq, "sample_range": list(obs.sample_range)})
            else:
                self.drop_log_truncated += 1
            ok = False
        self.offer_ns_max = max(self.offer_ns_max, time.perf_counter_ns() - t0)
        return ok

    def stats(self):
        return {"capacity": self.capacity, "offered": self.offered, "sent": self.sent, "dropped": self.dropped,
                "dropped_samples": self.dropped_samples, "full_events": self.full_events,
                "max_depth_seen": self.max_depth, "drop_log": list(self.drop_log),
                "drop_log_truncated": self.drop_log_truncated, "offer_ns_max": self.offer_ns_max,
                "conservation_ok": self.offered == self.sent + self.dropped}


def worker_main(q, stop, results, snapshot, log_path, policy_kwargs, test_delay_s=0.0, low_priority=True):
    """CAB worker entry point.  Runs only in a child process."""
    if mp.parent_process() is None:
        raise RuntimeError("the CAB worker must run in a separate process, never in the receiver/radar process")
    from . import interface as C
    prio = None
    if low_priority:
        try:
            import psutil
            p = psutil.Process()
            p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
            prio = str(p.nice())
        except Exception as e:                            # priority is best effort; record why it was not set
            prio = f"not set: {type(e).__name__}"
    ref = C.BESReference(snapshot)
    pol = C.QuarantinePolicy(**(policy_kwargs or {}))
    log = C.AppendOnlyLog(log_path)
    n, seqs_in_order, last, bad = 0, True, -1, 0
    while True:
        try:
            msg = q.get(timeout=0.05)
        except queue.Empty:
            if stop.is_set():
                break
            continue
        if msg.get("transfer") != TRANSFER:
            bad += 1
            continue
        if msg.get("end_of_stream"):                      # FIFO: everything offered before it has been received
            break
        obs = C.Observation.from_dict(msg["observation"])
        seqs_in_order = seqs_in_order and obs.seq > last
        last = obs.seq
        log.append(C.evaluate(obs, ref, pol))
        n += 1
        if test_delay_s:
            time.sleep(test_delay_s)
    records = log._seq
    log.close()
    results.put({"pid": os.getpid(), "evaluated": n, "rejected_messages": bad, "seq_in_order": seqs_in_order,
                 "priority": prio, "log_records": records})


class CABWorker:
    """Owns the CAB child process.  start(), then stop_and_join() drains the channel and returns the worker's
    summary (evaluated count, pid, priority)."""

    def __init__(self, channel, snapshot, log_path, policy_kwargs=None, test_delay_s=0.0, low_priority=True):
        from ..bes import canon
        self.ch = channel
        self.stop = channel.ctx.Event()
        self.results = channel.ctx.Queue(1)
        self.proc = channel.ctx.Process(target=worker_main, name="deltabox-cab",
                                        args=(channel.q, self.stop, self.results, canon.plain(snapshot), log_path,
                                              policy_kwargs, test_delay_s, low_priority), daemon=True)

    def start(self):
        self.proc.start()
        return self

    def stop_and_join(self, timeout=120.0):
        # shutdown path only (never the producer's hot path): a blocking put of the end-of-stream marker, queued
        # behind every observation already offered; the stop event is the fallback if the worker has died
        try:
            self.ch.q.put({"transfer": TRANSFER, "end_of_stream": True}, timeout=timeout)
        finally:
            self.stop.set()
        summary = self.results.get(timeout=timeout)
        self.proc.join(timeout)
        summary["exitcode"] = self.proc.exitcode
        summary["separate_process"] = summary["pid"] != os.getpid()
        return summary
