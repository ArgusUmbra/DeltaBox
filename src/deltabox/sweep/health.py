"""Per-window receiver health and sweep evidence checks for a recorded hybrid run (offline; Phase 008H).

The frozen render (cli_hybrid.render) flags a slot `no_signal` when its IQ is at the ADC idle level.  That cannot
tell a dead ("deaf") receiver from a live receiver on a quiet channel at low gain: both sit near the ADC floor.
This module measures each WINDOW (one receiver, one tuning) from the recorded IQ and classifies it:

  SIGNAL           not at the ADC floor, and the window spectrum has a component >= SIGNAL_DB above its median
  LIVE_QUIET       not at the ADC floor, no such component: the receiver delivers noise, the RF is quiet
  FLOOR_UNCONFIRMED  at the ADC floor (the project's pinned rule: rms < 0.75, >= 90 % of I/Q at 127/128,
                   <= 6 unique values) WITHOUT supporting evidence of a receiver failure: NOT counted as a
                   hardware failure, and NOT counted as usable
  DEAD_CONFIRMED   at the ADC floor WITH supporting evidence, either
                     (a) the same receiver failed its post-sweep reference-station check, or
                     (b) a position of this window showed a station >= EVIDENCE_DB above the window median in
                         another window of the same run, seen by the same receiver or by a receiver whose
                         gain was not higher than this one's (so the RF demonstrably existed at that gain)

A slot is USABLE when it is timing-valid (render verdict valid / valid_by_timing, or a render `no_signal` whose
IQ-verified usable_ms covers the slot) and its window is SIGNAL or LIVE_QUIET (the receiver delivered RF; a
quiet channel is a correct slot).
Station presence per slot (channel power at the slot offset +-75 kHz over the window median) is reported only.
Nothing here judges audio quality: a listening assessment is separate.
Usage: python -m deltabox.sweep.health RUN_ID OUT_JSON [--wrapper-record JSON]"""
import argparse
import json
import os
import wave

import numpy as np

SIGNAL_DB = 10.0
EVIDENCE_DB = 20.0
STATION_DB = 10.0
CHANNEL_HALF_HZ = 75_000
NFFT = 1024
PINNED_RMS, PINNED_MID_PCT, PINNED_UNIQUE = 0.75, 90.0, 6     # as capture/dualfile.py and benchmarks/trigger
USABLE_VERDICTS = ("valid", "valid_by_timing")
STEP_THR_MS, STEP_WIN_S, STEP_HALF = 0.06, 0.5, 4             # host-floor discontinuity rule (Phase 008G)


def raw_stats(raw):
    """rms per I/Q component about the mean, % of I/Q pairs both at 127/128, unique values, clip fraction."""
    a = np.asarray(raw, np.uint8)
    i, q = a[0::2].astype(np.float64), a[1::2].astype(np.float64)
    n = min(len(i), len(q))
    i, q = i[:n], q[:n]
    mid = ((a[0::2][:n] == 127) | (a[0::2][:n] == 128)) & ((a[1::2][:n] == 127) | (a[1::2][:n] == 128))
    rms = float((i.std() + q.std()) / 2) if n else 0.0
    return {"rms": rms, "mid_pct": float(100 * mid.mean()) if n else 100.0, "unique_values": int(len(np.unique(a))),
            "clip_frac": float(np.mean((a == 0) | (a == 255))) if len(a) else 0.0, "n_samples": int(n)}


def is_floor(st):
    return st["rms"] < PINNED_RMS and st["mid_pct"] >= PINNED_MID_PCT and st["unique_values"] <= PINNED_UNIQUE


def psd_db(raw, rate, nfft=NFFT):
    a = np.asarray(raw, np.uint8).astype(np.float32) - 127.5
    x = a[0::2] + 1j * a[1::2]
    m = len(x) // nfft
    if m < 1:
        return None, None
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    return np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate)), 10 * np.log10(s.mean(0) + 1e-12)


def spectral(raw, rate, offsets):
    """(peak dB over median, {offset: channel dB over median}) inside the usable band (|f| in 3 kHz .. 0.4 rate)."""
    f, p = psd_db(raw, rate)
    if f is None:
        return None, {o: None for o in offsets}
    keep = (np.abs(f) > 3_000) & (np.abs(f) < 0.4 * rate)
    med = float(np.median(p[keep]))
    k = max(1, int(round(25_000 / (rate / NFFT))))
    sm = 10 * np.log10(np.convolve(10 ** (p / 10), np.ones(k) / k, mode="same") + 1e-12)   # 25 kHz, linear power
    peak = float(sm[keep].max() - med)
    ch = {}
    for o in offsets:
        m = np.abs(f - o) <= CHANNEL_HALF_HZ
        ch[o] = float(10 * np.log10(np.mean(10 ** (p[m] / 10))) - med) if m.any() else None
    return peak, ch


def timing_ok(e):
    """Timing evidence of one rendered slot.  The frozen render overrides its timing verdict with `no_signal`
    when the slot IQ is near the ADC idle level; its IQ-verified usable_ms survives, so a no_signal slot whose
    whole slot (less the DSP boundary blur) was after the verified settle point is timing-valid."""
    if e["verdict"] in USABLE_VERDICTS:
        return True
    if e["verdict"] == "no_signal" and e.get("usable_ms") is not None and e.get("slot_ms") is not None:
        return e["usable_ms"] >= e["slot_ms"] - e.get("boundary_blur_ms", 0.0) - 0.01
    return False


def classify(st, peak_db, evidence):
    """Window class from raw stats, spectral peak and the list of supporting-evidence strings."""
    if is_floor(st):
        return "DEAD_CONFIRMED" if evidence else "FLOOR_UNCONFIRMED"
    return "SIGNAL" if (peak_db is not None and peak_db >= SIGNAL_DB) else "LIVE_QUIET"


def floor_steps(cb_bytes, cb_time, rate):
    """Upstream sample-discontinuity candidates: persistent steps of the per-0.5 s minimum of
    host_time - sample_end / rate (Phase 008G method).  Returns (steps, ppm, noise_ms)."""
    r = (np.asarray(cb_time) - np.asarray(cb_bytes) / 2.0 / rate) * 1e3
    t = np.asarray(cb_time) - cb_time[0]
    w = np.floor(t / STEP_WIN_S).astype(int)
    idx = np.unique(w)
    fl = np.array([r[w == i].min() for i in idx])
    if len(fl) < 2 * STEP_HALF + 2:
        return [], None, None
    slope = float(np.median(np.diff(fl)))
    d = fl - slope * np.arange(len(fl))
    lev = np.full(len(fl), np.nan)
    for i in range(STEP_HALF, len(fl) - STEP_HALF + 1):
        lev[i] = np.median(d[i:i + STEP_HALF]) - np.median(d[i - STEP_HALF:i])
    out, used = [], np.zeros(len(fl), bool)
    for i in np.argsort(-np.nan_to_num(np.abs(lev))):
        if np.isnan(lev[i]) or abs(lev[i]) < STEP_THR_MS:
            break
        if used[max(0, i - STEP_HALF):i + STEP_HALF].any():
            continue
        used[i] = True
        out.append({"t_rel_s": float(idx[i] * STEP_WIN_S), "ms": float(lev[i])})
    return sorted(out, key=lambda x: x["t_rel_s"]), slope / STEP_WIN_S * 1e3, float(np.median(np.abs(np.diff(d))) * 1.4826)


def continuity(events, wav_frames, wav_rate, audio):
    """Audio continuity of the rendered WAV against the frequency log."""
    gaps = sum(events[i + 1]["audio_start_sample"] != events[i]["audio_end_sample"] for i in range(len(events) - 1))
    rms = np.array([np.sqrt(np.mean(audio[e["audio_start_sample"]:e["audio_end_sample"]] ** 2))
                    if e["audio_end_sample"] > e["audio_start_sample"] else 0.0 for e in events])
    return {"slots": len(events), "rendered_all": all(e["rendered"] for e in events),
            "log_contiguous": gaps == 0, "log_gaps": int(gaps),
            "wav_frames": int(wav_frames), "log_end_sample": int(events[-1]["audio_end_sample"]) if events else 0,
            "wav_matches_log": bool(events) and abs(wav_frames - events[-1]["audio_end_sample"]) <= 1,
            "wav_rate": wav_rate, "finite": bool(np.isfinite(audio).all()),
            "silent_slots_lt_-60dbfs": int((rms < 1e-3).sum()),
            "slot_rms_dbfs_median": float(np.median(20 * np.log10(np.maximum(rms, 1e-9)))) if len(rms) else None}


def handoffs(slots, cmds_by_rx):
    """Receiver-role handoff checks: windows alternate receivers; each window's retune exists, succeeded, read
    back the commanded frequency, and was ready (API return + margin) before the window's first slot."""
    first = {}
    for s in slots:
        first.setdefault(s["window"], s)
    wins = sorted(first)
    rx_seq = [first[w]["rx"] for w in wins]
    alternating = all(rx_seq[i] != rx_seq[i + 1] for i in range(len(rx_seq) - 1))
    probs = []
    for w in wins:
        s = first[w]
        c = next((c for c in cmds_by_rx.get(s["rx"], []) if c["window"] == w), None)
        if c is None:
            probs.append({"window": w, "problem": "no retune record"})
            continue
        if c["rc"] != 0 or c.get("readback_hz") != c["to_hz"] or c["to_hz"] != s["center_hz"]:
            probs.append({"window": w, "problem": "retune rc/readback/centre mismatch"})
        if s.get("ready_at") is not None and s["ready_at"] > s["t_start"]:
            probs.append({"window": w, "problem": "not ready before first slot", "late_ms": (s["ready_at"] - s["t_start"]) * 1e3})
    lead = [(first[w]["t_start"] - next(c["t_end"] for c in cmds_by_rx[first[w]["rx"]] if c["window"] == w)) * 1e3
            for w in wins[1:] if any(c["window"] == w for c in cmds_by_rx.get(first[w]["rx"], []))]
    return {"windows": len(wins), "alternating": alternating, "problems": probs,
            "lead_ms_after_return": {"min": float(min(lead)), "median": float(np.median(lead))} if lead else None}


def analyse(run_id, wrapper_record=None, root=None):
    from ..dsp.settle import TimeModel
    root = root or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    d = os.path.join(root, "results", "raw", run_id)
    pdir = os.path.join(root, "results", "processed", run_id)
    load = lambda p: [json.loads(l) for l in open(p) if l.strip()]
    man = json.load(open(os.path.join(d, "manifest.json")))
    rate = man["config"]["rate"]
    slots = load(os.path.join(d, "slots.jsonl"))
    events = load(os.path.join(pdir, "events.jsonl"))
    roles = list(man["devices"])
    gains = {r: man["devices"][r]["gain_tenth_db"] for r in roles}
    data, cmds = {}, {}
    for r in roles:
        tl = np.load(os.path.join(d, f"timeline_{r}.npz"))
        data[r] = {"raw": np.fromfile(os.path.join(d, f"iq_{r}.u8"), np.uint8),
                   "tm": TimeModel(tl["cb_bytes"].astype(float), tl["cb_time"], rate),
                   "cb_bytes": tl["cb_bytes"], "cb_time": tl["cb_time"]}
        cmds[r] = load(os.path.join(d, f"commands_{r}.jsonl"))
    by_win = {}
    for s in slots:
        by_win.setdefault(s["window"], []).append(s)
    wins = []
    for w, ss in sorted(by_win.items()):
        r = ss[0]["rx"]
        D = data[r]
        loc = D["tm"].local(ss[0]["t_start"])
        rec = {"window": w, "rx": r, "center_hz": ss[0]["center_hz"], "gain_tenth_db": gains[r],
               "positions": [s["freq_hz"] for s in ss], "seqs": [s["seq"] for s in ss]}
        if loc is None:
            rec.update(status="no_time_model")
            wins.append(rec)
            continue
        t0 = loc[0]
        n0 = int(round((ss[0]["t_start"] - t0) * rate))
        n1 = int(round((ss[-1]["t_end"] - t0) * rate))
        seg = D["raw"][max(0, 2 * n0):max(0, 2 * n1)]
        st = raw_stats(seg)
        peak, ch = spectral(seg, rate, [s["offset_hz"] for s in ss])
        rec.update(stats=st, floor=is_floor(st), peak_db=peak,
                   station_db={str(s["freq_hz"]): ch[s["offset_hz"]] for s in ss})
        wins.append(rec)
    # supporting evidence for floor windows
    ref_post = (wrapper_record or {}).get("reference_post", {})
    for rec in wins:
        if not rec.get("floor"):
            continue
        ev = []
        rp = ref_post.get(rec["rx"])
        if rp is not None and not rp.get("healthy", False):
            ev.append(f"post-sweep reference check failed for {rec['rx']}")
        for o in wins:
            if o is rec or o.get("floor") or "station_db" not in o:
                continue
            if o["rx"] != rec["rx"] and o["gain_tenth_db"] > rec["gain_tenth_db"]:
                continue
            for f in rec["positions"]:
                v = o["station_db"].get(str(f))
                if v is not None and v >= EVIDENCE_DB:
                    ev.append(f"{f} Hz: {v:.1f} dB in window {o['window']} ({o['rx']})")
        rec["evidence"] = ev
    for rec in wins:
        if "stats" in rec:
            rec["class"] = classify(rec["stats"], rec["peak_db"], rec.get("evidence"))
    wclass = {rec["window"]: rec.get("class", "UNMEASURED") for rec in wins}
    slot_rows = []
    for e in events:
        wc = wclass.get(e["window"])
        sd = next((r["station_db"].get(str(e["freq_hz"])) for r in wins if r["window"] == e["window"] and "station_db" in r), None)
        tok = timing_ok(e)
        slot_rows.append({"seq": e["seq"], "freq_hz": e["freq_hz"], "rx": e["rx"], "window": e["window"],
                          "render_verdict": e["verdict"], "window_class": wc, "timing_ok": tok,
                          "usable": tok and wc in ("SIGNAL", "LIVE_QUIET"),
                          "station_db": sd, "station_present": sd is not None and sd >= STATION_DB})
    wp = os.path.join(pdir, "sweep.wav")
    with wave.open(wp) as wv:
        fr, n = wv.getframerate(), wv.getnframes()
        audio = np.frombuffer(wv.readframes(n), np.int16).astype(float) / 32768
    disc = {}
    for r in roles:
        st, ppm, noise = floor_steps(data[r]["cb_bytes"], data[r]["cb_time"], rate)
        g = np.diff(data[r]["cb_time"]) * 1e3
        disc[r] = {"steps": st, "loss_ms_total": float(sum(x["ms"] for x in st if x["ms"] > 0)),
                   "ppm_vs_host": ppm, "floor_noise_ms": noise, "callback_gap_max_ms": float(g.max()),
                   "throughput_ratio": man["streams"][r]["throughput_ratio"], "overflow": man["streams"][r]["overflow"],
                   "rc": man["streams"][r]["rc"], "clip_frac_sweep": raw_stats(data[r]["raw"])["clip_frac"]}
    res_p = os.path.join(d, "resources.jsonl")
    res = load(res_p) if os.path.exists(res_p) else []
    counts = lambda key, rows: {k: sum(x[key] == k for x in rows) for k in sorted({x[key] for x in rows})}
    return {"run_id": run_id, "rules": {"signal_db": SIGNAL_DB, "evidence_db": EVIDENCE_DB, "station_db": STATION_DB,
                                        "pinned": [PINNED_RMS, PINNED_MID_PCT, PINNED_UNIQUE]},
            "driver": man.get("dll"), "gains_tenth_db": gains,
            "windows": wins, "window_classes": counts("class", [w for w in wins if "class" in w]),
            "window_classes_per_rx": {r: counts("class", [w for w in wins if w["rx"] == r and "class" in w]) for r in roles},
            "slots": slot_rows, "usable_slots": sum(s["usable"] for s in slot_rows),
            "usable_slots_per_rx": {r: f"{sum(s['usable'] for s in slot_rows if s['rx'] == r)}/{sum(s['rx'] == r for s in slot_rows)}" for r in roles},
            "station_present_slots": sum(s["station_present"] for s in slot_rows),
            "render_verdicts": counts("render_verdict", slot_rows),
            "continuity": continuity(events, n, fr, audio), "handoffs": handoffs(slots, cmds),
            "retunes": {r: {"n": len(c), "api_ms_median": float(np.median([x["api_ms"] for x in c])),
                            "api_ms_max": float(max(x["api_ms"] for x in c)), "rc_errors": sum(x["rc"] != 0 for x in c),
                            "readback_mismatch": sum(x.get("readback_hz") != x["to_hz"] for x in c),
                            "pll_not_locked": sum(bool(x.get("pll_not_locked_any_rx")) for x in c)} for r, c in cmds.items()},
            "timing": {"slots": len(slots), "deadline_missed_windows": len({s["window"] for s in slots if s["deadline_missed"]}),
                       "slip_ms_max": max(s.get("slip_ms", 0) for s in slots),
                       "wall_s": slots[-1]["t_end"] - slots[0]["t_start"], "nominal_s": len(slots) * man["config"]["dwell"],
                       "passes_complete_ordered": _passes_ok(slots, man)},
            "discontinuities": disc,
            "resources": {"proc_cpu_pct_median": float(np.median([x["proc_cpu_pct"] for x in res])) if res else None,
                          "proc_cpu_pct_max": float(max(x["proc_cpu_pct"] for x in res)) if res else None,
                          "rss_mb_max": float(max(x["rss_mb"] for x in res)) if res else None}}


def _passes_ok(slots, man):
    per = {}
    for s in slots:
        per.setdefault(s["pass"], []).append(s["freq_hz"])
    n = man["plan"]["count_per_pass"]
    return all(len(v) == n and len(set(v)) == n and (all(np.diff(v) > 0) or all(np.diff(v) < 0)) for v in per.values()) \
        and len(per) == man["plan"]["passes"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_id")
    ap.add_argument("out_json")
    ap.add_argument("--wrapper-record")
    a = ap.parse_args(argv)
    wr = json.load(open(a.wrapper_record)) if a.wrapper_record else None
    r = analyse(a.run_id, wr)
    with open(a.out_json, "x") as f:
        json.dump(r, f, indent=1, default=str)
    print(json.dumps({k: r[k] for k in ("window_classes", "window_classes_per_rx", "usable_slots", "usable_slots_per_rx",
                                        "station_present_slots", "render_verdicts", "timing", "continuity", "retunes")},
                     indent=1, default=str))
    return r


if __name__ == "__main__":
    main()
