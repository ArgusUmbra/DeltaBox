"""Streaming post-run reconciliation of a v5 session (Phase 008Z).  Same checks and final statuses as reconcile.py
(which is kept unchanged), without loading the session into memory:
  - IQ segments are hashed and compared with the deterministic content in 4 MiB chunks
  - each receiver's timeline is read segment by segment; sample-loss steps (attribution_v2's definition, via
    loss_bounded.levels / steps_from_levels) are computed in overlapping chunks: a chunk [a, b) is evaluated on
    [a - PAD, b + PAD) and keeps the steps whose callback index lies in [a, b).  Levels are local (finite look-back
    and look-ahead windows) and suppression couples candidates at most SUPPRESS_REACH apart, so with PAD larger than
    both the result equals the whole-timeline computation except where tie order differs (np.argsort on a different
    array); equality is checked on every recorded timeline available (steps_equal_whole_timeline)
  - slot and window records and live records are read in file order; live records are matched window by window
    with a bounded look-ahead (only the incarnation that wrote DONE for a window counts)
  - slot bytes are read with seek from the sealed segment (or regenerated for a simulation-discarded segment)
Memory: O(windows) for the ledger index, O(steps) for loss steps, O(1) segments of timeline per receiver.
Per slot the output keeps: requested / centre / readback frequencies and whether the frequency is verified; exact
sample range and byte offsets (segment + offset); UTC of the slot start with its uncertainty; the sha256 of the
live record line (the live record is never modified); the spool-copy status; the final status.
Writes OUT_DIR/{reconciled_obs.jsonl, reconcile_summary.json} (mode "x").
009A: the sample-loss authority is the whole-timeline definition (timeline metadata only is loaded); the chunked
pass is a cross-check and any slot it disagrees on is LOSS_TIE_INDETERMINATE (status LIVE_UNCERTAIN, never
baseline-eligible).
Usage: python -m deltabox.sweep.v5.reconcile_stream SESSION_DIR OUT_DIR"""
import bisect
import collections
import hashlib
import json
import os
import sys
import time

import numpy as np

from .. import loss_bounded as LB
from .. import obs_stream as OS
from .. import spool_v3 as SP3
from ..hybrid_v2 import plan_sweep
from . import shm as SH
from .journal import read_journal
from .source_sim import Content

CHUNK = 65536
PAD = 4 * LB.N_LONG + 8 * LB.SUPPRESS_REACH + 64
LOOKAHEAD_WINDOWS = 64


def _jl_iter(p):
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    yield line, json.loads(line)
                except ValueError:
                    continue


def _files(pdir, prefix, ext):
    out = []
    for f in sorted(os.listdir(pdir)):
        base = f.replace(".recovered", "").replace(".partial", "")
        if base.startswith(prefix) and base.endswith(ext):
            out.append(f)
    return out


# ---------------------------------------------------------------------------------------------- loss, chunked
def steps_chunked(tl_iter, rate, chunk=CHUNK):
    """Sample-loss steps over a timeline delivered as an iterator of TL_DTYPE arrays (in order), sorted by
    callback index."""
    bb, tt = np.zeros(0, np.int64), np.zeros(0, float)
    base, pos, steps = 0, 0, []

    def run(a, b, lo, hi):
        lev = LB.levels(bb[lo - base:hi - base], tt[lo - base:hi - base], rate)
        if lev is None:
            return
        for d in LB.steps_from_levels(lev, tt[lo - base:hi - base]):
            j = d["callback_index"] + lo
            if a <= j < b:
                steps.append(dict(d, callback_index=j))

    for arr in tl_iter:
        bb = np.concatenate([bb, arr["bytes"].astype(np.int64)])
        tt = np.concatenate([tt, arr["t"].astype(float)])
        end = base + len(bb)
        while end - pos >= chunk + PAD:
            run(pos, pos + chunk, max(0, pos - PAD), pos + chunk + PAD)
            pos += chunk
            cut = max(0, pos - PAD) - base
            bb, tt, base = bb[cut:], tt[cut:], base + cut
    end = base + len(bb)
    if end > pos:
        run(pos, end, max(0, pos - PAD), end)
    return sorted(steps, key=lambda d: d["callback_index"])


class Timeline:
    """Segment-by-segment cursor over one receiver's timeline: slice(t_lo, t_hi) for monotonically advancing ranges."""

    def __init__(self, paths):
        self.paths, self.i = list(paths), 0
        self.buf = np.zeros(0, SH.TL_DTYPE)

    def _load_next(self):
        if self.i >= len(self.paths):
            return False
        self.buf = np.concatenate([self.buf, np.fromfile(self.paths[self.i], SH.TL_DTYPE)])
        self.i += 1
        return True

    def slice(self, t_lo, t_hi):
        while (not len(self.buf) or self.buf["t"][-1] < t_hi) and self._load_next():
            pass
        a = int(np.searchsorted(self.buf["t"], t_lo))
        if a > 4096:                                      # forget what no later window can need
            self.buf, a = self.buf[a - 1024:], 1024
        b = int(np.searchsorted(self.buf["t"], t_hi))
        return self.buf[a:b]

    def end_time(self):
        while self._load_next():
            pass
        return float(self.buf["t"][-1]) if len(self.buf) else -1e300


class Primary:
    def __init__(self, pdir, jr, seg_bytes, content):
        self.pdir, self.sb, self.content = pdir, seg_bytes, content
        disc = {(e["rx"], e["segment"]) for e in jr if e["event"] == "SEGMENT_DISCARDED_SIM_VERIFIED"}
        self.seg = {}
        for e in jr:
            if e["event"] == "SEGMENT_SEALED":
                self.seg[(e["rx"], e["segment"])] = dict(e, discarded=(e["rx"], e["segment"]) in disc, recovered=False)
        for f in _files(pdir, "iq_r", ".u8"):
            if f.endswith((".recovered", ".partial")):
                rx, n = int(f[4:f.index("_s")]), int(f[f.index("_s") + 2:f.index(".")])
                if (rx, n) not in self.seg:
                    nb = os.path.getsize(os.path.join(pdir, f))
                    tlf = "tl_" + f[3:].replace(".u8", ".bin")
                    nt = os.path.getsize(os.path.join(pdir, tlf)) // SH.TL_DTYPE.itemsize if os.path.exists(os.path.join(pdir, tlf)) else 0
                    self.seg[(rx, n)] = {"rx": rx, "segment": n, "discarded": False, "recovered": True,
                                         "iq": {"file": f, "bytes": nb, "sha256": None, "byte0": n * seg_bytes, "byte1": n * seg_bytes + nb},
                                         "tl": {"file": tlf, "records": nt, "sha256": None}}
        self.fh = collections.OrderedDict()

    def read(self, rx, b0, b1):
        out = []
        while b0 < b1:
            s = b0 // self.sb
            e = self.seg.get((rx, s))
            if e is None:
                return None
            n = min(b1, e["iq"]["byte1"]) - b0
            if n <= 0:
                return None
            if e["discarded"]:
                out.append(self.content.span(rx, b0, b0 + n))
            else:
                f = self.fh.get((rx, s))
                if f is None:
                    f = open(os.path.join(self.pdir, e["iq"]["file"]), "rb")
                    self.fh[(rx, s)] = f
                    if len(self.fh) > 4:
                        self.fh.popitem(last=False)[1].close()
                f.seek(b0 - e["iq"]["byte0"])
                out.append(np.frombuffer(f.read(n), np.uint8))
            b0 += n
        return np.concatenate(out) if len(out) > 1 else out[0]

    def close(self):
        for f in self.fh.values():
            f.close()


class LiveReader:
    """live_obs.jsonl in file order -> accepted records of one window at a time (bounded look-ahead)."""

    def __init__(self, path, done_by):
        self.it = _jl_iter(path)
        self.done_by = done_by
        self.pending = collections.defaultdict(dict)
        self.max_seen = -1
        self.superseded = self.duplicates = 0
        self.eof = False

    def get(self, k):
        while not self.eof and self.max_seen <= k + LOOKAHEAD_WINDOWS:
            try:
                line, r = next(self.it)
            except StopIteration:
                self.eof = True
                break
            w = r["window"]
            self.max_seen = max(self.max_seen, w)
            if self.done_by.get(w) != r["delivery"]["incarnation"]:
                self.superseded += 1
                continue
            if r["seq"] in self.pending[w]:
                self.duplicates += 1
            self.pending[w][r["seq"]] = (r, hashlib.sha256(line.encode()).hexdigest())
        return self.pending.pop(k, {})


def _utc(anchors):
    t = [a["perf_mid"] for a in anchors]
    off = [a["offset_s"] for a in anchors]

    def f(tp):
        if not t:
            return None
        i = bisect.bisect_left(t, tp)
        if i <= 0:
            o = off[0]
        elif i >= len(t):
            o = off[-1]
        else:
            w = (tp - t[i - 1]) / (t[i] - t[i - 1])
            o = off[i - 1] + w * (off[i] - off[i - 1])
        return int(round((tp + o) * 1e9))
    return f


def reconcile_stream(sdir, out_dir, verify_bytes=True):
    import psutil
    proc = psutil.Process()
    rss_peak = proc.memory_info().rss
    t0 = time.perf_counter()
    os.makedirs(out_dir, exist_ok=True)
    cfg = json.load(open(os.path.join(sdir, "config.json"), encoding="utf-8"))
    rate, seg_bytes = cfg["rate"], cfg["seg_bytes"]
    content = Content(cfg["content"]) if str(cfg.get("content", "")).startswith(("noise:", "tiled:")) else None
    pdir = os.path.join(sdir, "primary")
    jr, torn = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    js, _ = read_journal(os.path.join(sdir, "journal_supervisor.jsonl"))
    sup = json.load(open(os.path.join(sdir, "summary.json"), encoding="utf-8")) if os.path.exists(os.path.join(sdir, "summary.json")) else {}
    out = {"session": os.path.basename(sdir), "version": "reconcile_stream/1", "journal_torn_lines": torn,
           "primary_complete": any(e["event"] == "PRIMARY_SEALED" for e in jr)}
    P = Primary(pdir, jr, seg_bytes, content)
    # ---- segments: hash + content, chunked -------------------------------------------------------------------
    sr = {"files_checked": 0, "hash_mismatch": [], "missing": [], "recovered_segments": 0, "discarded_regenerated_ok": 0,
          "discarded_regenerated_bad": [], "bytes_equal_content": None if content is None or not verify_bytes else True}
    reasm = {}
    for rx in sorted({k[0] for k in P.seg}):
        segs = sorted((k[1], v) for k, v in P.seg.items() if k[0] == rx)
        pos, ok = 0, True
        for s, e in segs:
            ok &= e["iq"]["byte0"] == pos
            pos = e["iq"]["byte1"]
            sr["recovered_segments"] += e["recovered"]
            tlp = os.path.join(pdir, e["tl"]["file"])
            if os.path.exists(tlp):
                sr["files_checked"] += 1
                if e["tl"]["sha256"] and _sha_file(tlp) != e["tl"]["sha256"]:
                    sr["hash_mismatch"].append(e["tl"]["file"])
            else:
                sr["missing"].append(e["tl"]["file"])
            iqp = os.path.join(pdir, e["iq"]["file"])
            if e["discarded"]:
                h = hashlib.sha256()
                for c0 in range(e["iq"]["byte0"], e["iq"]["byte1"], 4 * 2**20):
                    h.update(content.span(rx, c0, min(c0 + 4 * 2**20, e["iq"]["byte1"])).tobytes())
                if h.hexdigest() == e["iq"]["sha256"]:
                    sr["discarded_regenerated_ok"] += 1
                else:
                    sr["discarded_regenerated_bad"].append(e["iq"]["file"])
                continue
            if not os.path.exists(iqp):
                sr["missing"].append(e["iq"]["file"])
                continue
            sr["files_checked"] += 1
            h = hashlib.sha256()
            with open(iqp, "rb") as f:
                c0 = e["iq"]["byte0"]
                for chunk in iter(lambda: f.read(4 * 2**20), b""):
                    h.update(chunk)
                    if sr["bytes_equal_content"] and not np.array_equal(np.frombuffer(chunk, np.uint8),
                                                                        content.span(rx, c0, c0 + len(chunk))):
                        sr["bytes_equal_content"] = False
                    c0 += len(chunk)
            if e["iq"]["sha256"] and h.hexdigest() != e["iq"]["sha256"]:
                sr["hash_mismatch"].append(e["iq"]["file"])
        tl_files = [os.path.join(pdir, v["tl"]["file"]) for _, v in segs if os.path.exists(os.path.join(pdir, v["tl"]["file"]))]
        reasm[rx] = {"segments": len(segs), "contiguous": bool(ok), "bytes": pos, "tl_files": tl_files}
        rss_peak = max(rss_peak, proc.memory_info().rss)
    for f, h in ((e["file"], e["sha256"]) for e in jr if e["event"] in ("SLOTS_SEALED", "WINDOWS_SEALED")):
        sr["files_checked"] += 1
        if _sha_file(os.path.join(pdir, f)) != h:
            sr["hash_mismatch"].append(f)
    totals = next((e["totals"] for e in reversed(jr) if e["event"] in ("PRIMARY_SEALED", "PRIMARY_INCOMPLETE")), None) or {}
    for rx, v in reasm.items():
        v["acquired_bytes"] = totals.get(str(rx), {}).get("acquired_bytes")
        v["all_acquired_bytes_recorded"] = v["acquired_bytes"] == v["bytes"]
    nr = {}
    for e in jr + js:
        if e["event"] == "PRIMARY_NOT_RECORDED":
            nr.setdefault((e["rx"], e["byte0"], e["byte1"]), dict(e, reported_by=[]))["reported_by"].append(e["who"])
    out["not_recorded"] = list(nr.values())
    # ---- loss steps, chunked, per receiver ---------------------------------------------------------------------
    # 009A: the AUTHORITY is the original definition, attribution_v2.localise_steps on the whole timeline (via the
    # bit-identical localise_steps_fast; the timeline is metadata, ~7 MB per receiver-hour, not IQ).  The chunked
    # computation is a cross-check: a slot whose flag differs between the two (np.argsort tie order inside a plateau)
    # is not determined by the definition and becomes LOSS_TIE_INDETERMINATE -> explicitly uncertain.
    steps, steps_c = {}, {}
    for rx, v in reasm.items():
        parts = [np.fromfile(p_, SH.TL_DTYPE) for p_ in v["tl_files"]]
        whole = np.concatenate(parts) if parts else np.zeros(0, SH.TL_DTYPE)
        steps[rx] = sorted(LB.localise_steps_fast(whole["bytes"].astype(np.int64), whole["t"].astype(float), rate),
                           key=lambda d: d["callback_index"]) if len(whole) > 40 else []
        steps_c[rx] = steps_chunked(iter(parts), rate) if len(whole) > 40 else []
        del whole, parts
    step_t = {rx: [d["t_host_after"] for d in s_] for rx, s_ in steps.items()}
    step_tc = {rx: [d["t_host_after"] for d in s_] for rx, s_ in steps_c.items()}
    out["loss_steps"] = {str(rx): len(s_) for rx, s_ in steps.items()}
    out["loss_steps_chunked_crosscheck"] = {str(rx): len(s_) for rx, s_ in steps_c.items()}
    out["loss_authority"] = "attribution_v2.localise_steps definition on the whole timeline (localise_steps_fast)"
    rss_peak = max(rss_peak, proc.memory_info().rss)
    # ---- ledger index ----------------------------------------------------------------------------------------
    done_by, skipped, started, spool_by = {}, {}, {}, {}
    reclaimed = set()
    drain_ack = False
    for _, e in _jl_iter(os.path.join(sdir, "live", "ledger.jsonl")):
        ev = e["event"]
        if ev == "DONE":
            done_by[e["window"]] = e["incarnation"]
            spool_by[e["window"]] = e.get("spool")
        elif ev == "SKIPPED":
            skipped[e["window"]] = e["reason"]
        elif ev == "START":
            started.setdefault(e["window"], set()).add(e["incarnation"])
        elif ev == "SPOOL_RECLAIMED":
            reclaimed.add(e["window"])
        elif ev == "DRAIN_ACK":
            drain_ack = True
    mon_outcome = (sup.get("outcome") or {}).get("monitor")
    live = LiveReader(os.path.join(sdir, "live", "live_obs.jsonl"), done_by)
    anchors = json.load(open(os.path.join(sdir, "clock_anchors.json"))) if os.path.exists(os.path.join(sdir, "clock_anchors.json")) else []
    utc_of = _utc(anchors)
    utc_unc = (sup.get("utc_uncertainty") or {}).get("absolute_utc_uncertainty_s")
    _, plan_seq, plan_wins = plan_sweep(rate=rate)
    W = len(plan_wins)
    tls = {rx: Timeline(v["tl_files"]) for rx, v in reasm.items()}
    tl_end = {rx: Timeline(v["tl_files"]).end_time() for rx, v in reasm.items()}
    wins = {}
    win_iter = (r for f in _files(pdir, "windows_s", ".jsonl") for _, r in _jl_iter(os.path.join(pdir, f)))
    slot_iter = (r for f in _files(pdir, "slots_s", ".jsonl") for _, r in _jl_iter(os.path.join(pdir, f)))
    counts, spool_counts, mism = {}, {}, {"range": 0, "bytes": 0, "measurement": 0, "loss_certified": 0}
    tie_n = [0]
    attr = {k: 0 for k in ("window_center_mismatch", "freq_mismatch", "offset_mismatch", "pass_pos_mismatch",
                           "rx_assignment_mismatch", "readback_mismatch_ok_windows", "seq_gaps", "timing_discontinuities",
                           "frequency_verified_slots")}
    lat = collections.Counter()
    n_slots, prev, accepted = 0, None, 0
    fo = open(os.path.join(out_dir, "reconciled_obs.jsonl"), "x", encoding="utf-8", newline="\n")

    def win_rec(k):
        while k not in wins:
            try:
                r = next(win_iter)
            except StopIteration:
                return {}
            wins[r["window"]] = r
        return wins.pop(k)

    def flush(ws):
        nonlocal accepted
        k, rx = ws[0]["window"], ws[0]["rx"]
        wr = win_rec(k)
        drv_ok = SH.DRIVER_NAMES.get(wr.get("driver_status"), "?") == "OK"
        if drv_ok and wr.get("readback_hz") != wr.get("center_hz"):
            attr["readback_mismatch_ok_windows"] += 1
        sl = tls[rx].slice(ws[0]["t_start"] - 0.3, ws[-1]["t_end"] + 0.3) if rx in tls else np.zeros(0, SH.TL_DTYPE)
        sd = [{"seq": s["seq"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in ws]
        ranges = SP3.slot_ranges(sl["bytes"].astype(np.int64), sl["t"].astype(float), rate, sd) if len(sl) >= 4 else {}
        lo = bisect.bisect_left(step_t.get(rx, []), ws[0]["t_start"] - 1.0)
        flags = LB.slot_flags(steps.get(rx, [])[lo:lo + 64], sd)
        lo_c = bisect.bisect_left(step_tc.get(rx, []), ws[0]["t_start"] - 1.0)
        flags_c = LB.slot_flags(steps_c.get(rx, [])[lo_c:lo_c + 64], sd)
        recs = live.get(k)
        accepted += len(recs)
        sp = spool_by.get(k)
        sp_status = ("NOT_SPOOLED_REFERENCE_MODE" if sp is None else "SPOOL_FULL" if sp == "SPOOL_FULL"
                     else "SPOOLED_RECLAIMED_VERIFIED" if k in reclaimed else "SPOOLED_NOT_RECLAIMED")
        for s in ws:
            q = s["seq"]
            fr = ranges.get(q)
            got = recs.get(q)
            plan_ok = (s["center_hz"] == plan_wins[s["window_in_cycle"]].center_hz and s["freq_hz"] == plan_seq[s["seq_in_cycle"]][3])
            fver = drv_ok and wr.get("readback_hz") == s["center_hz"] and plan_ok
            attr["frequency_verified_slots"] += fver
            row = {"seq": q, "cycle": s["cycle"], "window": k, "rx": rx, "requested_hz": s["freq_hz"],
                   "center_hz": s["center_hz"], "offset_hz": s["offset_hz"], "readback_hz": wr.get("readback_hz"),
                   "frequency_verified": bool(fver), "t_start_perf": s["t_start"], "utc_start_ns": utc_of(s["t_start"]),
                   "utc_uncertainty_s": utc_unc, "sample_range": list(fr) if fr is not None else None,
                   "byte0": 2 * fr[0] if fr else None, "byte1": 2 * fr[1] if fr else None,
                   "segment": (2 * fr[0]) // seg_bytes if fr else None, "loss_full_ms": flags.get(q, []),
                   "loss_tie_indeterminate": flags.get(q, []) != flags_c.get(q, []),
                   "spool_copy": sp_status}
            spool_counts[sp_status] = spool_counts.get(sp_status, 0) + 1
            if got is None:
                if k in skipped:
                    st = "MISSING_" + skipped[k]
                elif k in started and k not in done_by:
                    st = "MISSING_WORKER_CRASH"
                elif mon_outcome in ("TERMINATED_AT_SHUTDOWN_NO_ACK", "DIED_RESTART_BUDGET_EXHAUSTED") or not drain_ack:
                    st = "MISSING_UNDELIVERED_AT_SHUTDOWN"
                else:
                    st = "MISSING_UNKNOWN"
            else:
                r, line_sha = got
                row["live_record_sha256"] = line_sha
                row["live_quality"] = r["quality_live"]
                row["live_measurement"] = r["measurement"]
                lat[round(r["delivery"]["latency_s"], 2)] += 1
                rl = r["sample_range"]
                if (rl is not None and 2 * rl[1] > reasm.get(rx, {}).get("bytes", 0)) or s["t_end"] + 0.25 > tl_end.get(rx, -1e300):
                    st = "UNVERIFIABLE_NOT_IN_PRIMARY"
                else:
                    bad = []
                    if (list(fr) if fr is not None else None) != rl:
                        bad.append("range")
                    if r["raw_sha256"] is not None and fr is not None:
                        raw = P.read(rx, 2 * fr[0], 2 * fr[1])
                        if raw is None or hashlib.sha256(raw.tobytes()).hexdigest() != r["raw_sha256"]:
                            bad.append("bytes")
                        elif r["measurement"] is not None:
                            m = OS.measure_fast(raw, s["offset_hz"], rate, q)
                            if json.dumps(m, sort_keys=True) != json.dumps(r["measurement"], sort_keys=True):
                                bad.append("measurement")
                    if r["provisional_loss_certified"] and r["provisional_loss_ms"] != flags.get(q, []):
                        bad.append("loss_certified")
                    for b_ in bad:
                        mism[b_] += 1
                    row["mismatch"] = bad
                    if bad:
                        st = "INCONSISTENT"
                    elif not r["provisional_loss_certified"] or row["loss_tie_indeterminate"]:
                        st = "LIVE_UNCERTAIN"             # loss not certifiable against the original definition
                    else:
                        st = "CONSISTENT_VERIFIED"
            row["status"] = st
            row["verified"] = st == "CONSISTENT_VERIFIED"
            row["baseline_eligible"] = bool(st == "CONSISTENT_VERIFIED" and row.get("live_quality") == "LIVE_MEASURED"
                                            and not row["loss_full_ms"] and fver)
            counts[st] = counts.get(st, 0) + 1
            tie_n[0] += row["loss_tie_indeterminate"]
            fo.write(json.dumps(row) + "\n")

    cur = []
    for s in slot_iter:
        n_slots += 1
        attr["window_center_mismatch"] += s["center_hz"] != plan_wins[s["window_in_cycle"]].center_hz
        attr["freq_mismatch"] += s["freq_hz"] != plan_seq[s["seq_in_cycle"]][3]
        attr["offset_mismatch"] += s["offset_hz"] != s["freq_hz"] - s["center_hz"]
        attr["pass_pos_mismatch"] += (s["pass"], s["pos_index"]) != (plan_seq[s["seq_in_cycle"]][1], plan_seq[s["seq_in_cycle"]][2])
        attr["rx_assignment_mismatch"] += s["rx"] != s["window"] % 2 or s["window"] != s["cycle"] * W + s["window_in_cycle"]
        if prev is not None:
            attr["seq_gaps"] += s["seq"] != prev["seq"] + 1
            attr["timing_discontinuities"] += abs(s["t_start"] - prev["t_end"]) > 1e-9
        prev = s
        if cur and s["window"] != cur[0]["window"]:
            flush(cur)
            cur = []
            if n_slots % 2000 == 0:
                rss_peak = max(rss_peak, proc.memory_info().rss)
        cur.append(s)
    if cur:
        flush(cur)
    fo.close()
    P.close()
    rss_peak = max(rss_peak, proc.memory_info().rss)
    end_slots = int((sup.get("status") or {}).get("end_slots", n_slots) or n_slots)
    observed = n_slots - sum(v for k_, v in counts.items() if k_.startswith("MISSING"))
    out.update({
        "segments": sr, "reassembly": {str(k): {kk: vv for kk, vv in v.items() if kk != "tl_files"} for k, v in reasm.items()},
        "frequency_attribution": dict(attr, slots=n_slots),
        "live": {"accepted_records": accepted, "superseded_records": live.superseded, "duplicate_records": live.duplicates,
                 "drain_ack": drain_ack, "monitor_outcome": mon_outcome},
        "availability": {"executed_slots": n_slots,
                         "live_observation_fraction": observed / n_slots if n_slots else None,
                         "post_run_verified_fraction": counts.get("CONSISTENT_VERIFIED", 0) / n_slots if n_slots else None,
                         "spool_copy": spool_counts,
                         "spool_copy_fraction": (spool_counts.get("SPOOLED_RECLAIMED_VERIFIED", 0) + spool_counts.get("SPOOLED_NOT_RECLAIMED", 0)) / n_slots if n_slots else None,
                         "primary_integrity": None},
        "accounting": {"executed_slots": n_slots, "statuses": counts, "sum": sum(counts.values()),
                       "complete": sum(counts.values()) == n_slots and "MISSING_UNKNOWN" not in counts,
                       "engine_slots_reported": end_slots, "executed_slots_without_slot_record": max(0, end_slots - n_slots),
                       "slots_refused_not_recorded": int((sup.get("status") or {}).get("slots_refused", 0))},
        "mismatches": mism, "slots_loss_tie_indeterminate": tie_n[0], "utc_uncertainty_s": utc_unc, "reconcile_s": time.perf_counter() - t0,
        "rss_peak_mb": rss_peak / 2**20})
    out["verdict_integrity"] = (not sr["hash_mismatch"] and not sr["missing"] and not sr["discarded_regenerated_bad"]
                                and sr["bytes_equal_content"] is not False and all(v["contiguous"] for v in reasm.values()))
    out["availability"]["primary_integrity"] = out["verdict_integrity"]
    with open(os.path.join(out_dir, "reconcile_summary.json"), "x", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1, default=str)
    return out


def _sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


if __name__ == "__main__":
    r = reconcile_stream(sys.argv[1], sys.argv[2])
    print(json.dumps({k: r[k] for k in ("availability", "accounting", "mismatches", "verdict_integrity", "rss_peak_mb",
                                        "reconcile_s")}, indent=1, default=str))
