"""Post-run verified reconciliation of a v5 session (one pass over the sealed primary evidence).

  1 segments: every sealed file re-hashed against the recorder journal; a simulation-discarded IQ segment is
    regenerated from the deterministic content and its sha256 must equal the journalled one
  2 exact reassembly: per receiver the IQ segments are contiguous from byte 0 to the recorded total, and (simulated
    sources) every byte equals the deterministic content; the timeline segments are contiguous, one record per
    transfer, monotonic in time
  3 frequency attribution: every slot's window / centre / frequency / offset / pass / position against the frozen
    sweep plan; receiver = window mod 2; readback == centre for driver-OK windows; slot timing contiguous
  4 sample-loss: attribution_v2's definition (loss_bounded.localise_steps_fast, bit-identical) over the WHOLE timeline
    once; each certified live flag must equal it
  5 each accepted live record (from the incarnation that wrote DONE for its window): sample range recomputed from
    the sealed timeline, slot bytes re-read from the sealed segment (or regenerated) and hashed, measurement
    recomputed; any difference -> INCONSISTENT
  6 accounting: exactly one final status per executed slot
Final statuses: CONSISTENT_VERIFIED, LIVE_UNCERTAIN (consistent data, loss uncertified live), INCONSISTENT,
MISSING_<reason> (no accepted live record: WORKER_CRASH, <SKIPPED reason>, UNDELIVERED_AT_SHUTDOWN, UNKNOWN),
UNVERIFIABLE_NOT_IN_PRIMARY (a live record exists, but its bytes or timeline were acquired and never recorded:
recorder death, forced shutdown, write error; the record stays provisional).
Writes SESSION/reconcile/{reconciled_obs.jsonl, reconcile_summary.json}.
Usage: python -m deltabox.sweep.v5.reconcile SESSION_DIR"""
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


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def _jl(p):
    out = []
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


class Primary:
    def __init__(self, sdir, cfg, jr, content):
        self.pdir, self.cfg, self.content = os.path.join(sdir, "primary"), cfg, content
        self.seg = {}
        disc = {(e["rx"], e["segment"]) for e in jr if e["event"] == "SEGMENT_DISCARDED_SIM_VERIFIED"}
        for e in jr:
            if e["event"] == "SEGMENT_SEALED":
                self.seg[(e["rx"], e["segment"])] = dict(e, discarded=(e["rx"], e["segment"]) in disc, recovered=False)
        self.sb = cfg["seg_bytes"]
        # segments never sealed (crash, write error, forced stop): recover.py renamed NAME.partial -> NAME.recovered;
        # they are used as found (not padded), flagged recovered, and hashed here (no journal hash exists)
        for f in sorted(os.listdir(self.pdir)) if os.path.isdir(self.pdir) else []:
            for suf in (".u8.recovered", ".u8.partial"):
                if f.startswith("iq_r") and f.endswith(suf):
                    rx, n = int(f[4:f.index("_s")]), int(f[f.index("_s") + 2:f.index(".")])
                    if (rx, n) in self.seg:
                        continue
                    tlf = "tl_" + f[3:].replace(".u8", ".bin")
                    nb = os.path.getsize(os.path.join(self.pdir, f))
                    nt = os.path.getsize(os.path.join(self.pdir, tlf)) // SH.TL_DTYPE.itemsize                         if os.path.exists(os.path.join(self.pdir, tlf)) else 0
                    b0, c0 = n * self.sb, n * (self.sb // 16384)
                    self.seg[(rx, n)] = {"rx": rx, "segment": n, "discarded": False, "recovered": True,
                                         "iq": {"file": f, "bytes": nb, "sha256": _sha(os.path.join(self.pdir, f)),
                                                "byte0": b0, "byte1": b0 + nb},
                                         "tl": {"file": tlf, "records": nt, "cb0": c0, "cb1": c0 + nt,
                                                "sha256": _sha(os.path.join(self.pdir, tlf)) if nt or os.path.exists(os.path.join(self.pdir, tlf)) else None}}
        self._mm = {}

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
                if (rx, s) not in self._mm:
                    self._mm[(rx, s)] = np.memmap(os.path.join(self.pdir, e["iq"]["file"]), np.uint8, "r")
                o = b0 - e["iq"]["byte0"]
                out.append(np.array(self._mm[(rx, s)][o:o + n]))
            b0 += n
        return np.concatenate(out) if len(out) > 1 else out[0]


def reconcile(sdir, verify_bytes=True):
    t0 = time.perf_counter()
    cfg = json.load(open(os.path.join(sdir, "config.json"), encoding="utf-8"))
    rate, dwell, seg_bytes = cfg["rate"], cfg["dwell"], cfg["seg_bytes"]
    content = Content(cfg["content"]) if cfg["content"].startswith(("noise:", "tiled:")) else None
    jr, torn = read_journal(os.path.join(sdir, "journal_recorder.jsonl"))
    out = {"session": os.path.basename(sdir), "journal_torn_lines": torn}
    P = Primary(sdir, cfg, jr, content)
    pdir = P.pdir
    # ---- 1 + 2 segments and reassembly ----------------------------------------------------------------------
    seg_report = {"files_checked": 0, "recovered_segments": sum(1 for v in P.seg.values() if v["recovered"]),
                  "hash_mismatch": [], "missing": [], "discarded_regenerated_ok": 0,
                  "discarded_regenerated_bad": [], "bytes_equal_content": None}
    reasm = {}
    equal_all = True
    for rx in sorted({k[0] for k in P.seg}):
        segs = sorted((k[1], v) for k, v in P.seg.items() if k[0] == rx)
        pos, cpos, ok_contig, tl_t = 0, 0, True, []
        sha_stream = hashlib.sha256()
        for s, e in segs:
            if e["iq"]["byte0"] != pos or e["tl"]["cb0"] != cpos:
                ok_contig = False
            pos, cpos = e["iq"]["byte1"], e["tl"]["cb1"]
            tlp = os.path.join(pdir, e["tl"]["file"])
            if os.path.exists(tlp):
                seg_report["files_checked"] += 1
                if _sha(tlp) != e["tl"]["sha256"]:
                    seg_report["hash_mismatch"].append(e["tl"]["file"])
                tl = np.fromfile(tlp, SH.TL_DTYPE)
                tl_t.append(tl)
            else:
                seg_report["missing"].append(e["tl"]["file"])
            if e["discarded"]:
                if content is not None:
                    data = content.span(rx, e["iq"]["byte0"], e["iq"]["byte1"])
                    h = hashlib.sha256(data.tobytes()).hexdigest()
                    if h == e["iq"]["sha256"]:
                        seg_report["discarded_regenerated_ok"] += 1
                    else:
                        seg_report["discarded_regenerated_bad"].append(e["iq"]["file"])
                    sha_stream.update(data.tobytes())
                continue
            iqp = os.path.join(pdir, e["iq"]["file"])
            if not os.path.exists(iqp):
                seg_report["missing"].append(e["iq"]["file"])
                continue
            seg_report["files_checked"] += 1
            data = np.fromfile(iqp, np.uint8)
            if hashlib.sha256(data.tobytes()).hexdigest() != e["iq"]["sha256"]:
                seg_report["hash_mismatch"].append(e["iq"]["file"])
            sha_stream.update(data.tobytes())
            if verify_bytes and content is not None:
                if not np.array_equal(data, content.span(rx, e["iq"]["byte0"], e["iq"]["byte1"])):
                    equal_all = False
        tl = np.concatenate(tl_t) if tl_t else np.zeros(0, SH.TL_DTYPE)
        reasm[rx] = {"segments": len(segs), "contiguous": ok_contig, "bytes": pos, "callbacks": cpos,
                     "timeline_records": int(len(tl)), "timeline_monotonic": bool(np.all(np.diff(tl["t"]) > 0)) if len(tl) > 1 else True,
                     "timeline_bytes_step_ok": bool(np.all(np.diff(tl["bytes"]) == 16384)) if len(tl) > 1 else True,
                     "timeline_matches_bytes": int(tl["bytes"][-1]) == pos if len(tl) else pos == 0,
                     "stream_sha256": sha_stream.hexdigest(), "tl": tl}
    seg_report["bytes_equal_content"] = equal_all if (verify_bytes and content is not None) else None
    totals = next((e["totals"] for e in reversed(jr) if e["event"] in ("PRIMARY_SEALED", "PRIMARY_INCOMPLETE")), None)
    for rx, v in reasm.items():
        v["acquired_bytes"] = (totals or {}).get(str(rx), {}).get("acquired_bytes")
        v["all_acquired_bytes_recorded"] = v["acquired_bytes"] == v["bytes"]
    out["segments"] = seg_report
    js, _ = read_journal(os.path.join(sdir, "journal_supervisor.jsonl"))
    nr = {}
    for e in jr + js:                                   # the recorder and the supervisor may both report a range
        if e["event"] == "PRIMARY_NOT_RECORDED":
            nr.setdefault((e["rx"], e["byte0"], e["byte1"]), dict(e, reported_by=[]))["reported_by"].append(e["who"])
    out["not_recorded"] = list(nr.values())
    out["primary_complete"] = any(e["event"] == "PRIMARY_SEALED" for e in jr)
    # ---- slots, windows, plan ---------------------------------------------------------------------------------
    slots, wins_rec = [], {}
    recovered_records = []
    for f in sorted(os.listdir(pdir)):
        base = f.replace(".recovered", "").replace(".partial", "")
        if not base.endswith(".jsonl"):
            continue
        if f != base:
            recovered_records.append(f)
        if base.startswith("slots_s"):
            slots += _jl(os.path.join(pdir, f))
        elif base.startswith("windows_s"):
            for w in _jl(os.path.join(pdir, f)):
                wins_rec[w["window"]] = w
    out["recovered_record_files"] = recovered_records
    rec_hash = {e["file"]: e["sha256"] for e in jr if e["event"] in ("SLOTS_SEALED", "WINDOWS_SEALED")}
    for f, h in rec_hash.items():
        seg_report["files_checked"] += 1
        if _sha(os.path.join(pdir, f)) != h:
            seg_report["hash_mismatch"].append(f)
    slots.sort(key=lambda s: s["seq"])
    _, plan_seq, plan_wins = plan_sweep(rate=rate)
    W = len(plan_wins)
    attr = {"slots": len(slots), "window_center_mismatch": 0, "freq_mismatch": 0, "offset_mismatch": 0,
            "pass_pos_mismatch": 0, "rx_assignment_mismatch": 0, "readback_mismatch_ok_windows": 0,
            "seq_gaps": 0, "timing_discontinuities": 0, "windows": len(wins_rec), "driver_status": {}}
    prev = None
    for s in slots:
        w = plan_wins[s["window_in_cycle"]]
        p = plan_seq[s["seq_in_cycle"]]
        attr["window_center_mismatch"] += s["center_hz"] != w.center_hz
        attr["freq_mismatch"] += s["freq_hz"] != p[3]
        attr["offset_mismatch"] += s["offset_hz"] != s["freq_hz"] - s["center_hz"]
        attr["pass_pos_mismatch"] += (s["pass"], s["pos_index"]) != (p[1], p[2])
        attr["rx_assignment_mismatch"] += s["rx"] != s["window"] % 2 or s["window"] != s["cycle"] * W + s["window_in_cycle"]
        if prev is not None:
            attr["seq_gaps"] += s["seq"] != prev["seq"] + 1
            attr["timing_discontinuities"] += abs(s["t_start"] - prev["t_end"]) > 1e-9
        prev = s
    for k, w in wins_rec.items():
        name = SH.DRIVER_NAMES.get(w["driver_status"], "?")
        attr["driver_status"][name] = attr["driver_status"].get(name, 0) + 1
        if name == "OK" and w["readback_hz"] != w["center_hz"]:
            attr["readback_mismatch_ok_windows"] += 1
    out["frequency_attribution"] = attr
    # ---- 4 full-timeline sample loss (once) -----------------------------------------------------------------
    full_steps = {}
    for rx, v in reasm.items():
        tl = v["tl"]
        full_steps[rx] = LB.localise_steps_fast(tl["bytes"].astype(np.int64), tl["t"].astype(float), rate) if len(tl) > 40 else []
    out["loss_steps_full_timeline"] = {str(rx): len(v) for rx, v in full_steps.items()}
    # ---- 5 live records -------------------------------------------------------------------------------------
    ldir = os.path.join(sdir, "live")
    ledger = _jl(os.path.join(ldir, "ledger.jsonl"))
    done_by = {}
    skipped, started = {}, {}
    for e in ledger:
        if e["event"] == "DONE":
            done_by[e["window"]] = e["incarnation"]
        elif e["event"] == "SKIPPED":
            skipped[e["window"]] = e["reason"]
        elif e["event"] == "START":
            started.setdefault(e["window"], set()).add(e["incarnation"])
    drain_ack = any(e["event"] == "DRAIN_ACK" for e in ledger)
    recs = {}
    dup = superseded = 0
    for r in _jl(os.path.join(ldir, "live_obs.jsonl")):
        if done_by.get(r["window"]) != r["delivery"]["incarnation"]:
            superseded += 1
            continue
        if r["seq"] in recs:
            dup += 1
        recs[r["seq"]] = r
    sup = json.load(open(os.path.join(sdir, "summary.json"), encoding="utf-8")) if os.path.exists(os.path.join(sdir, "summary.json")) else {}
    mon_outcome = (sup.get("outcome") or {}).get("monitor")
    counts, mism = {}, {"range": 0, "bytes": 0, "measurement": 0, "loss_certified": 0}
    lat = []
    rows = []
    by_window = {}
    for s in slots:
        by_window.setdefault(s["window"], []).append(s)
    for k, ws in sorted(by_window.items()):
        rx = ws[0]["rx"]
        tl = reasm.get(rx, {}).get("tl")
        win = wins_rec.get(k, {})
        if tl is not None and len(tl):
            t_lo, t_hi = ws[0]["t_start"] - 0.3, ws[-1]["t_end"] + 0.3
            a, b = int(np.searchsorted(tl["t"], t_lo)), int(np.searchsorted(tl["t"], t_hi))
            ranges = SP3.slot_ranges(tl["bytes"][a:b].astype(np.int64), tl["t"][a:b].astype(float), rate,
                                     [{"seq": s["seq"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in ws]) if b - a >= 4 else {}
        else:
            ranges = {}
        flags = LB.slot_flags(full_steps.get(rx, []), [{"seq": s["seq"], "t_start": s["t_start"], "t_end": s["t_end"]} for s in ws])
        for s in ws:
            q = s["seq"]
            r = recs.get(q)
            fr = ranges.get(q)
            if r is None:
                if k in skipped:
                    st = "MISSING_" + skipped[k]
                elif k in started and k not in done_by:
                    st = "MISSING_WORKER_CRASH"
                elif mon_outcome in ("TERMINATED_AT_SHUTDOWN_NO_ACK", "DIED_RESTART_BUDGET_EXHAUSTED") or not drain_ack:
                    st = "MISSING_UNDELIVERED_AT_SHUTDOWN"
                else:
                    st = "MISSING_UNKNOWN"
                counts[st] = counts.get(st, 0) + 1
                rows.append({"seq": q, "cycle": s["cycle"], "window": k, "rx": rx, "freq_hz": s["freq_hz"], "status": st,
                             "loss_full_ms": flags.get(q, [])})
                continue
            rng_live = r["sample_range"]
            rec_bytes = reasm.get(rx, {}).get("bytes", 0)
            tl_end = float(tl["t"][-1]) if tl is not None and len(tl) else -1e300
            if (rng_live is not None and 2 * rng_live[1] > rec_bytes) or s["t_end"] + 0.25 > tl_end:
                st = "UNVERIFIABLE_NOT_IN_PRIMARY"
                counts[st] = counts.get(st, 0) + 1
                rows.append({"seq": q, "cycle": s["cycle"], "window": k, "rx": rx, "freq_hz": s["freq_hz"], "status": st,
                             "quality_live": r["quality_live"], "verified": False, "baseline_eligible": False})
                continue
            bad = []
            if (list(fr) if fr is not None else None) != r["sample_range"]:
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
            if bad:
                st = "INCONSISTENT"
            elif not r["provisional_loss_certified"]:
                st = "LIVE_UNCERTAIN"
            else:
                st = "CONSISTENT_VERIFIED"
            counts[st] = counts.get(st, 0) + 1
            lat.append(r["delivery"]["latency_s"])
            eligible = (st == "CONSISTENT_VERIFIED" and r["quality_live"] == "LIVE_MEASURED" and not flags.get(q))
            rows.append({"seq": q, "cycle": s["cycle"], "window": k, "rx": rx, "freq_hz": s["freq_hz"], "status": st,
                         "quality_live": r["quality_live"], "loss_full_ms": flags.get(q, []), "mismatch": bad,
                         "measurement": r["measurement"] if st == "CONSISTENT_VERIFIED" else None,
                         "verified": st == "CONSISTENT_VERIFIED", "baseline_eligible": bool(eligible)})
    os.makedirs(os.path.join(sdir, "reconcile"), exist_ok=True)
    with open(os.path.join(sdir, "reconcile", "reconciled_obs.jsonl"), "x", encoding="utf-8", newline="\n") as f:
        f.writelines(json.dumps(x) + "\n" for x in rows)
    executed = len(slots)
    end_slots = int(sup.get("status", {}).get("end_slots", executed) or executed)
    q_counts = {}
    for r in recs.values():
        q_counts[r["quality_live"]] = q_counts.get(r["quality_live"], 0) + 1
    out["live"] = {"accepted_records": len(recs), "superseded_records": superseded, "duplicate_records": dup,
                   "drain_ack": drain_ack, "monitor_outcome": mon_outcome, "quality_live": q_counts,
                   "latency_s": {"p50": float(np.percentile(lat, 50)) if lat else None,
                                 "p95": float(np.percentile(lat, 95)) if lat else None, "max": max(lat) if lat else None}}
    out["accounting"] = {"executed_slots": executed, "statuses": counts, "sum": sum(counts.values()),
                         "complete": sum(counts.values()) == executed and "MISSING_UNKNOWN" not in counts,
                         "observed_fraction": (executed - sum(v for k_, v in counts.items() if k_.startswith("MISSING"))) / executed if executed else None,
                         "certified_fraction_of_observed": counts.get("CONSISTENT_VERIFIED", 0) / max(1, len(recs)),
                         "slots_refused_not_recorded": int(sup.get("status", {}).get("slots_refused", 0)),
                         "engine_slots_reported": end_slots,
                         "executed_slots_without_slot_record": max(0, end_slots - executed)}
    out["mismatches"] = mism
    out["reassembly"] = {str(rx): {k_: v_ for k_, v_ in v.items() if k_ != "tl"} for rx, v in reasm.items()}
    out["reconcile_s"] = time.perf_counter() - t0
    # integrity: everything that exists verifies; completeness (primary_complete, not_recorded) is reported apart
    out["verdict_integrity"] = (not seg_report["hash_mismatch"] and not seg_report["missing"]
                                and not seg_report["discarded_regenerated_bad"]
                                and seg_report["bytes_equal_content"] is not False
                                and all(v["contiguous"] for v in reasm.values()))
    with open(os.path.join(sdir, "reconcile", "reconcile_summary.json"), "x", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1, default=str)
    return out


if __name__ == "__main__":
    r = reconcile(sys.argv[1])
    print(json.dumps({k: r[k] for k in ("segments", "accounting", "mismatches", "frequency_attribution", "verdict_integrity")},
                     indent=1, default=str))
