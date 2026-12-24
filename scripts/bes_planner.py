"""bes_plan/1 (011A-M1.5, offline): scan plans for the four BES modes, their expected coverage, the actual coverage of
a sealed session, early-stop (partial) reports and baseline/VPR comparability.  Nothing here touches Android or
acquisition; the Android implementation (m5/ScanConfig.kt) mirrors plan() and expected() and is checked against the
same scenarios.

Modes:
  QUICK_SURVEY   the existing validated M4 BES, unchanged: 88.1-107.9 MHz in 200 kHz steps, 200 ms dwell, 180 s
  DEEP           long dwells on selected channels (e.g. 20 s each), optional repeats
  HYBRID         a survey phase (cycles of the full or a custom channel list) followed by a deep phase
  MANUAL         operator: total duration, dwell, channel list, ordering, revisits, coverage-first or depth-first
No mode has an artificial maximum.  Each setting is graded against the envelope actually validated on the D1+D3
hardware (VALIDATED), inside the measured device capacity but not yet run (PROVISIONAL), or outside what the
acquisition timing or the available storage can support (BLOCKED, with the reason).

Counting rule: a visit is one dwell.  Visits of one channel that follow each other within SEPARATION_GAP_MS (the next
dwell starts less than 1 s after the previous one ends) form one contiguous observation; the rest are "separated
visits".  The 1 s rule is a PROVISIONAL SCHEDULING HEURISTIC: separated visits are not statistically independent by
definition (fading, programme and interference are autocorrelated over seconds to minutes).  Baseline eligibility
(bes_rules/1: >= 5 slots per receiver, which the validated BES meets with visits 20 s apart) counts separated visits as
a scheduling floor only; confidence calculations need an effective sample size from the measured autocorrelation
(phase9_task011a_m1_6 design).  Usable samples and 10 ms blocks inside a dwell are depth, never observations.
actual() keeps every visit's acquisition timestamp, frequency, slot and usable time, not only aggregates."""
import hashlib
import json
import random

VERSION = "bes_plan/1"
RATE = 1_024_000
BAND = [88_100_000 + 200_000 * i for i in range(100)]
LEGACY = {"channels": BAND, "dwell_ms": 200, "stream_ms": 180_000, "settle_ms": 10}

# MEASURED on the D1+D3 sessions (VPR 20261112_000006, BES 20261112_000005, DIAG-W1 20261112_000004)
MEASURED = {"retune_ack_ms_p50": 30.0, "retune_ack_ms_p99": 38.3, "retune_ack_ms_max": 216.4,
            "excluded_after_request_ms_p50": 74.0, "excluded_after_request_ms_max": 90.0,
            "monitor_x_realtime_min": 15.0, "fm_x_realtime_min": 16.8, "required_x_realtime": 3.0,
            "blocks_mb_per_min_per_rx": 2.55, "audio_mb_per_min_per_rx": 3.84, "audio_index_mb_per_min": 0.5,
            "timeline_mb_per_1000_retunes_per_rx": 1.61, "iq_window_mb_per_rx": 40.96, "preflight_mb": 8.39,
            "ring_mb_per_rx": 16.0, "usb_buffers_mb_per_rx": 1.0}
# ESTIMATES (not measured on this hardware; shown as such)
ESTIMATED = {"receiver_power_w_each": 1.4, "note": "RTL-SDR V3 typical published draw, about 0.25-0.3 A at 5 V"}
VALIDATED = {"dwell_ms": (200, 200), "stream_ms": (60_000, 180_000), "channels": "88.1-107.9 MHz raster"}
MIN_BLOCKS_MS = 30            # bes_rules/1 min_blocks_per_slot 3 x 10 ms blocks
MIN_VISITS_BASELINE = 5       # bes_rules/1 min_slots_per_receiver
SEPARATION_GAP_MS = 1_000    # visits closer than this (end to next start) are one contiguous observation
STORAGE_MARGIN = 2.0          # free storage must be >= 2 x the expected session size
REFUSE_BELOW = 0.5            # a VPR is refused when fewer than half of its channels are comparable


def _order(channels, order, seed=0):
    ch = list(channels)
    if order == "ascending":
        return sorted(ch)
    if order == "descending":
        return sorted(ch, reverse=True)
    if order == "interleaved":                          # alternate halves: neighbours are never visited back to back
        s = sorted(ch)
        h = (len(s) + 1) // 2
        return [x for pair in zip(s[:h], s[h:] + [None]) for x in pair if x is not None]
    if order == "shuffled":
        random.Random(seed).shuffle(ch)
        return ch
    if order == "as_given":
        return ch
    raise ValueError(f"unknown order {order}")


def plan(mode, **p):
    """slot list [(k, hz, start_ms, dwell_ms, phase)] for a mode; every parameter recorded in the plan"""
    requested_ms = None
    if mode == "QUICK_SURVEY":
        if p:
            raise ValueError("QUICK_SURVEY is the unchanged legacy preset: it takes no parameters")
        d, n = LEGACY["dwell_ms"], LEGACY["stream_ms"] // LEGACY["dwell_ms"]
        slots = [(k, BAND[k % 100], k * d, d, "survey") for k in range(n)]
        params = dict(LEGACY, channels="legacy 100-channel raster")
        requested_ms = LEGACY["stream_ms"]
    elif mode == "DEEP":
        ch = _order(p["channels"], p.get("order", "as_given"), p.get("seed", 0))
        d, reps = int(p["dwell_ms"]), int(p.get("repeats", 1))
        seq = [c for _ in range(reps) for c in ch] if p.get("revisit", "coverage_first") == "coverage_first" \
            else [c for c in ch for _ in range(reps)]
        slots = [(k, hz, k * d, d, "deep") for k, hz in enumerate(seq)]
        params = dict(p, channels=ch)
    elif mode == "HYBRID":
        sv = plan("MANUAL", channels=p.get("survey_channels", BAND), dwell_ms=p.get("survey_dwell_ms", 200),
                  stream_ms=p["survey_ms"], order=p.get("survey_order", "ascending"))["slots"]
        dp = plan("DEEP", channels=p["deep_channels"], dwell_ms=p["deep_dwell_ms"], repeats=p.get("deep_repeats", 1),
                  order=p.get("deep_order", "as_given"), revisit=p.get("deep_revisit", "coverage_first"))["slots"]
        t0 = sv[-1][2] + sv[-1][3] if sv else 0
        slots = [(k, hz, s, d, "survey") for k, hz, s, d, _ in sv] + \
                [(len(sv) + k, hz, t0 + s, d, "deep") for k, hz, s, d, _ in dp]
        params = dict(p)
    elif mode == "MANUAL":
        ch = _order(p["channels"], p.get("order", "ascending"), p.get("seed", 0))
        d, total = int(p["dwell_ms"]), int(p["stream_ms"])
        n = total // d
        if p.get("revisit", "coverage_first") == "coverage_first":
            seq = [ch[k % len(ch)] for k in range(n)]
        else:                                           # depth-first: each channel's share of the time in one block
            per = max(1, n // len(ch))
            seq = [c for c in ch for _ in range(per)][:n]
        slots = [(k, hz, k * d, d, "manual") for k, hz in enumerate(seq)]
        params = dict(p, channels=ch)
        requested_ms = total
    else:
        raise ValueError(f"unknown mode {mode}")
    body = {"version": VERSION, "mode": mode, "params": params, "slots": slots,
            "requested_stream_ms": requested_ms if requested_ms is not None else (slots[-1][2] + slots[-1][3] if slots else 0)}
    body["plan_sha256"] = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    return body


def separated_visits(visits):
    """visits [(start_ms, dwell_ms)] of one channel in time order -> number of contiguous observations"""
    n, end = 0, None
    for s, d in sorted(visits):
        if end is None or s - end >= SEPARATION_GAP_MS:
            n += 1
        end = s + d
    return n


def _per_channel(slots, req):
    by = {}
    for k, hz, start, d, ph in slots:
        by.setdefault(hz, []).append((start, d))
    usable = lambda d: max(0.0, d - MEASURED["excluded_after_request_ms_p50"])
    worst = lambda d: max(0.0, d - MEASURED["excluded_after_request_ms_max"])
    per = {}
    for hz in req:
        v = sorted(by.get(hz, []))
        starts = [s for s, _ in v]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        u = sum(usable(d) for _, d in v)
        per[hz] = {"visits": len(v), "separated_visits": separated_visits(v), "dwell_ms_total": sum(d for _, d in v),
                   "usable_ms_expected": u, "usable_ms_worst": sum(worst(d) for _, d in v),
                   "usable_samples_expected": int(u * RATE / 1000),
                   "revisit_gap_ms": {"min": min(gaps), "median": sorted(gaps)[len(gaps) // 2], "max": max(gaps)} if gaps else None}
    return per


def storage_mb(stream_ms, retunes, rx_b_audio=False):
    minutes = stream_ms / 60_000
    return (2 * MEASURED["iq_window_mb_per_rx"] + MEASURED["preflight_mb"]
            + minutes * (2 * MEASURED["blocks_mb_per_min_per_rx"] + MEASURED["audio_mb_per_min_per_rx"] * (2 if rx_b_audio else 1)
                         + MEASURED["audio_index_mb_per_min"] * (2 if rx_b_audio else 1))
            + 2 * MEASURED["timeline_mb_per_1000_retunes_per_rx"] * retunes / 1000)


def expected(pl, requested=None, rx_b_audio=False, free_mb=None):
    """coverage, depth, revisits, accounting, storage and grading of a plan before it runs"""
    slots = pl["slots"]
    req = list(requested or sorted({s[1] for s in slots}))
    per = _per_channel(slots, req)
    stream_ms = (slots[-1][2] + slots[-1][3]) if slots else 0
    covered = [hz for hz in req if per[hz]["visits"] > 0]
    dwells = sorted({s[3] for s in slots})
    retunes = len(slots)
    st_mb = storage_mb(stream_ms, retunes, rx_b_audio)
    cpu_load = 2 / MEASURED["monitor_x_realtime_min"] + (2 if rx_b_audio else 1) / MEASURED["fm_x_realtime_min"]
    excluded = retunes * MEASURED["excluded_after_request_ms_p50"]
    warnings, grade = [], "VALIDATED"

    def worse(g):
        nonlocal grade
        order = ["VALIDATED", "PROVISIONAL", "BLOCKED"]
        grade = max(grade, g, key=order.index)
    missing = [hz for hz in req if per[hz]["visits"] == 0]
    if missing:
        warnings.append(f"{len(missing)} of {len(req)} requested channels get no dwell: duration {stream_ms / 1000:.0f} s "
                        f"holds {len(slots)} slots at the chosen dwell(s); need >= {len(req)} slots for one visit each")
    unused = pl.get("requested_stream_ms", stream_ms) - stream_ms
    if unused > 0:
        warnings.append(f"{unused} ms of the requested duration is unused (not a whole number of dwells)")
    contiguous = [hz for hz in req if per[hz]["visits"] > per[hz]["separated_visits"]]
    if contiguous:
        warnings.append(f"{len(contiguous)} channels have back-to-back dwells: their visits count as "
                        f"{sum(per[hz]['separated_visits'] for hz in contiguous)} separated observations (provisional 1 s heuristic), not "
                        f"{sum(per[hz]['visits'] for hz in contiguous)}")
    thin = [hz for hz in req if 0 < per[hz]["separated_visits"] < MIN_VISITS_BASELINE]
    if thin:
        warnings.append(f"{len(thin)} channels have fewer than {MIN_VISITS_BASELINE} separated visits (provisional 1 s heuristic): valid for "
                        f"observation, not as a baseline under bes_rules/1 (min_slots_per_receiver {MIN_VISITS_BASELINE})")
    for d in dwells:
        if d - MEASURED["excluded_after_request_ms_max"] < MIN_BLOCKS_MS:
            worse("BLOCKED")
            warnings.append(f"dwell {d} ms: after the worst measured retune exclusion ({MEASURED['excluded_after_request_ms_max']:.0f} ms) "
                            f"fewer than {MIN_BLOCKS_MS} ms (3 blocks) remain")
        elif not (VALIDATED["dwell_ms"][0] <= d <= VALIDATED["dwell_ms"][1]):
            worse("PROVISIONAL")
            warnings.append(f"dwell {d} ms is outside the hardware-validated dwell (200 ms): needs a validation session")
    if not (VALIDATED["stream_ms"][0] <= stream_ms <= VALIDATED["stream_ms"][1]):
        worse("PROVISIONAL")
        warnings.append(f"duration {stream_ms / 1000:.0f} s is outside the hardware-validated 60-180 s: needs a validation "
                        f"session (thermal, storage and delivery timing over the full duration)")
    if any(hz not in BAND for hz in req):
        worse("PROVISIONAL")
        warnings.append("channels off the validated 88.1-107.9 MHz raster")
    if cpu_load > 1 / MEASURED["required_x_realtime"]:
        worse("BLOCKED")
        warnings.append(f"DSP load {cpu_load:.2f} of one core exceeds the 1/{MEASURED['required_x_realtime']:.0f} budget")
    if free_mb is not None and st_mb * STORAGE_MARGIN > free_mb:
        worse("BLOCKED")
        warnings.append(f"expected session size {st_mb:.0f} MB needs {st_mb * STORAGE_MARGIN:.0f} MB free "
                        f"({STORAGE_MARGIN:g} x margin); {free_mb:.0f} MB available")
    return {"version": VERSION, "mode": pl["mode"], "plan_sha256": pl["plan_sha256"], "grade": grade, "warnings": warnings,
            "stream_s": stream_ms / 1000, "requested_stream_s": pl.get("requested_stream_ms", stream_ms) / 1000,
            "slots": len(slots), "retunes": retunes, "dwell_ms": dwells,
            "accounting": {"scheduled_ms": stream_ms, "unused_ms": max(unused, 0), "retune_excluded_ms_expected": excluded,
                           "usable_fraction_expected": (stream_ms - excluded) / stream_ms if stream_ms else 0.0},
            "coverage": {"requested": len(req), "covered": len(covered), "fraction": len(covered) / max(len(req), 1),
                         "baseline_eligible": sum(per[hz]["separated_visits"] >= MIN_VISITS_BASELINE for hz in req)},
            "per_channel": per,
            "resources": {"storage_mb": {"value": round(st_mb, 1), "basis": "MEASURED rates"},
                          "dsp_load_one_core": {"value": round(cpu_load, 3), "basis": "MEASURED throughput"},
                          "native_memory_mb": {"value": 2 * (MEASURED["ring_mb_per_rx"] + MEASURED["usb_buffers_mb_per_rx"]),
                                               "basis": "MEASURED configuration"},
                          "receiver_power_w": {"value": 2 * ESTIMATED["receiver_power_w_each"], "basis": "ESTIMATE"},
                          "thermal": {"value": None, "basis": "NOT MEASURED beyond 180 s"}},
            "storage_mb": round(st_mb, 1), "dsp_load_one_core": round(cpu_load, 3)}


def truncate(pl, stop_ms, requested=None):
    """an early stop at stop_ms: which dwells completed, which was cut, and the partial coverage (status PARTIAL)"""
    done = [s for s in pl["slots"] if s[2] + s[3] <= stop_ms]
    cut = [s for s in pl["slots"] if s[2] < stop_ms < s[2] + s[3]]
    full = expected(pl, requested)
    req = list(requested or full["per_channel"])
    per = _per_channel(done, req)
    never = [hz for hz in req if per[hz]["visits"] == 0]
    return {"status": "COMPLETE" if len(done) == len(pl["slots"]) else "PARTIAL", "stop_ms": stop_ms,
            "completed_slots": len(done), "planned_slots": len(pl["slots"]),
            "cut_slot": {"k": cut[0][0], "hz": cut[0][1], "ran_ms": stop_ms - cut[0][2]} if cut else None,
            "coverage": {"requested": len(req), "covered": len(req) - len(never), "never_visited": never,
                         "baseline_eligible": sum(per[hz]["separated_visits"] >= MIN_VISITS_BASELINE for hz in req)},
            "baseline_use": "never (a partial session is not baseline-eligible)", "per_channel": per}


def compatibility(baseline, vpr, baseline_keys, vpr_keys):
    """per-channel comparability of a VPR plan with a baseline.  baseline / vpr: expected() (or the same per_channel
    shape from an actual session); keys: the acquisition settings that must match (rate, gains, fft, settle, dwell
    class).  Never silent: every VPR channel is COMPARABLE or NOT COMPARABLE with a reason."""
    mism = sorted(k for k in set(baseline_keys) | set(vpr_keys) if baseline_keys.get(k) != vpr_keys.get(k))
    per = {}
    for hz, v in vpr["per_channel"].items():
        if v["visits"] == 0:
            continue
        b = baseline["per_channel"].get(hz)
        if mism:
            per[hz] = ("NOT COMPARABLE", f"acquisition settings differ: {', '.join(mism)}")
        elif b is None or b["visits"] == 0:
            per[hz] = ("NOT COMPARABLE", "the baseline never observed this channel")
        elif b["separated_visits"] < MIN_VISITS_BASELINE:
            per[hz] = ("NOT COMPARABLE", f"the baseline has {b['separated_visits']} separated visits "
                                         f"(< {MIN_VISITS_BASELINE})")
        else:
            per[hz] = ("COMPARABLE", "")
    n_ok = sum(1 for s, _ in per.values() if s == "COMPARABLE")
    frac = n_ok / max(len(per), 1)
    verdict = "COMPATIBLE" if n_ok == len(per) and per else "REFUSED" if frac < REFUSE_BELOW else "PARTIAL"
    return {"verdict": verdict, "comparable": n_ok, "channels": len(per), "fraction": frac, "refuse_below": REFUSE_BELOW,
            "per_channel": {hz: {"status": s, "reason": r} for hz, (s, r) in per.items()},
            "rule": "calibrated questions answer INSUFFICIENT DATA on NOT COMPARABLE channels; REFUSED below "
                    f"{REFUSE_BELOW:.0%} comparable"}


def actual(session_dir, health_rules=None):
    """what a sealed session actually achieved per channel and receiver (read-only)"""
    import os
    rows = {r: [json.loads(x) for x in open(os.path.join(session_dir, f"timeline_{r[-1]}.jsonl"), encoding="utf-8") if x.strip()]
            for r in ("RX-A", "RX-B")}
    m = json.load(open(os.path.join(session_dir, "manifest.json"), encoding="utf-8"))
    win = {r: ((m.get("receivers") or {}).get(r, {}).get("recording") or {}) for r in ("RX-A", "RX-B")}
    audio = [json.loads(x) for x in open(os.path.join(session_dir, "audio_index.jsonl"), encoding="utf-8") if x.strip()] \
        if os.path.exists(os.path.join(session_dir, "audio_index.jsonl")) else []
    aud_by_slot = {}
    for a in audio:
        if a.get("valid") and "slot" in a:
            aud_by_slot[a["slot"]] = aud_by_slot.get(a["slot"], 0) + (a["sample_to"] - a["sample_from"])
    hs = (health_rules or {}).get("slots", {})
    out = {}
    for role, tl in rows.items():
        w0 = win[role].get("window_start_byte"); wn = win[role].get("window_bytes_planned")
        slots = [r for r in tl if "slot" in r]
        nxt = {r["slot"]: r for r in slots}
        per = {}
        for r in slots:
            hz = r.get("requested_hz")
            e = per.setdefault(hz, {"visits": 0, "ok": 0, "usable_ms": 0.0, "t": [], "iq_slots": 0, "audio_s": 0.0,
                                    "health": {}, "visit_records": []})
            e["visits"] += 1
            if r.get("status") == "OK" and r.get("rc") == 0:
                e["ok"] += 1
                n = nxt.get(r["slot"] + 1)
                end = n["accepted_at_request"] if n else None
                if end is not None and r.get("valid_from_accepted") is not None:
                    e["usable_ms"] += max(0, end - r["valid_from_accepted"]) / 2 / RATE * 1000
                    if w0 is not None and wn and r["valid_from_accepted"] >= w0 and end <= w0 + wn:
                        e["iq_slots"] += 1
            e["t"].append(r.get("t_ack_ns"))
            e["visit_records"].append({"slot": r["slot"], "hz": hz, "t_request_ns": r.get("t_request_ns"),
                                       "t_ack_ns": r.get("t_ack_ns"), "status": r.get("status"),
                                       "valid_from_accepted": r.get("valid_from_accepted")})
            if role == "RX-A":
                e["audio_s"] += aud_by_slot.get(r["slot"], 0) / 32_000
            c = ((hs.get(str(r["slot"])) or {}).get(role) or {}).get("class")
            if c:
                e["health"][c] = e["health"].get(c, 0) + 1
        for hz, e in per.items():
            t = [x for x in e.pop("t") if x is not None]
            gaps = [(b - a) / 1e6 for a, b in zip(t, t[1:])]
            e["revisit_gap_ms"] = {"min": min(gaps), "median": sorted(gaps)[len(gaps) // 2], "max": max(gaps)} if gaps else None
            # ack-to-ack spacing here (the session records no per-dwell end); same heuristic, start-to-start
            e["separated_visits"] = 1 + sum(g >= SEPARATION_GAP_MS for g in gaps) if t else 0
        out[role] = per
    files = {f: os.path.getsize(os.path.join(session_dir, f)) for f in os.listdir(session_dir)}
    return {"version": VERSION, "session": os.path.basename(session_dir.rstrip("/\\")), "per_receiver": out,
            "stream_ms": (m.get("config") or {}).get("stream_ms"), "session_mb": round(sum(files.values()) / 1e6, 1),
            "timing": {r: {k: v for k, v in ((m.get("receivers") or {}).get(r, {}).get("delivery_timing") or {}).items()
                           if k in ("late_total", "per_second_max_gap_ms_max")} for r in ("RX-A", "RX-B")},
            "thermal_status_at_start": (m.get("environment") or {}).get("thermal_status_at_start")}
