"""Offline frequency attribution, slot validity and audio assembly for hybrid sweep runs (Phase 008J, v2).

Reads a run directory (never modifies it) and writes to a separate output directory:
  windows_v2.json          per window: driver layer (attempts, outcomes), RF evidence, receiver health, settle
                           analysis, frequency state (tuning.STATES) and its basis
  events_v2.jsonl / .csv   per slot: requested frequency, centre, readback, frequency state, attributed frequency
                           and its basis, timing verdict, receiver health, discontinuity flag, audio decision and
                           the audio-sample spans in both WAVs
  sweep_v2_listening.wav   48 kHz mono 16-bit, schedule length; audio only for VALID slots, explicit silence
                           (zeros) for every other slot; nothing is repeated or shifted
  sweep_v2_quarantine.wav  audio of slots that had samples but are not valid, concatenated in order; each
                           segment is listed in quarantine_v2.jsonl with its TRUE or UNCERTAIN attribution
                           (inferred centre from RF evidence, or 'unknown')
  attribution_summary.json availability and attribution-integrity figures, reported separately

A slot is VALID (its audio is attributed to the requested frequency) only if ALL hold:
  frequency state CONFIRMED or UNCONFIRMED (UNCONFIRMED is labelled as such: driver-OK only, RF inconclusive);
  the receiver was driver-ready at the slot start; receiver health SIGNAL or LIVE_QUIET (not at the ADC floor);
  timing verdict valid / valid_by_timing (frozen-render rules); no suspected sample discontinuity in the slot.
Run formats: v2 (run_v2.json, slots_v2.jsonl, tuning_history_<rx>.jsonl) or the frozen hybrid layout
(manifest.json, slots.jsonl, commands_<rx>.jsonl), the latter adapted with one attempt per window.
Usage: python -m deltabox.sweep.attribution_v2 RUN_DIR OUT_DIR [--wrapper-record JSON]"""
import argparse
import csv
import json
import os

import numpy as np

from . import health as HE
from . import tuning as TU

TIMING_EVIDENCE_S = 0.100            # as the frozen render: retune returned >= 100 ms before use
DISC_FLAG_MS = 0.2                   # upstream-loss steps at least this large flag the slots they hit
DISC_MARGIN_S = 0.010
WHITEN_MIN_WINDOWS = 10
PERSIST_FACTOR, PERSIST_KEEP = 4, 0.7
SWITCH_GUARD_S = 0.008               # located RF switch: 4-frame averaging + estimation error (sim: |err| <= 3.4 ms)
VALID_TIMING = ("valid", "valid_by_timing")
LIVE_HEALTH = ("SIGNAL", "LIVE_QUIET")


def _jl(p):
    return [json.loads(l) for l in open(p) if l.strip()] if os.path.exists(p) else []


def load_run(run_dir):
    if os.path.exists(os.path.join(run_dir, "run_v2.json")):
        meta = json.load(open(os.path.join(run_dir, "run_v2.json")))
        slots = _jl(os.path.join(run_dir, "slots_v2.jsonl"))
        hist = {r: _jl(os.path.join(run_dir, f"tuning_history_{r}.jsonl")) for r in meta["roles"]}
        fmt = "v2"
    else:
        man = json.load(open(os.path.join(run_dir, "manifest.json")))
        meta = {"rate": man["config"]["rate"], "dwell": man["config"]["dwell"], "roles": list(man["devices"]),
                "gains_tenth_db": {r: v["gain_tenth_db"] for r, v in man["devices"].items()}, "T0": man["T0"],
                "aborted": None, "planned_slots": None}
        slots = _jl(os.path.join(run_dir, "slots.jsonl"))
        hist = {}
        for r in meta["roles"]:
            rows = []
            for c in _jl(os.path.join(run_dir, f"commands_{r}.jsonl")):
                out = TU.driver_outcome(c["rc"], c["to_hz"], c.get("readback_hz"), c.get("driver_msgs_any_rx"))
                rows.append({"rx": r, "window": c["window"], "attempt": 0, "requested_hz": c["to_hz"], "rc": c["rc"],
                             "readback_hz": c.get("readback_hz"), "driver_msgs": c.get("driver_msgs_any_rx"),
                             "outcome": out, "t_start": c["t_start"], "t_end": c["t_end"], "api_ms": c["api_ms"]})
            hist[r] = rows
        ok_w = {(r, h["window"]) for r in hist for h in hist[r] if h["outcome"] in TU.DRIVER_OK}
        for s in slots:
            okw = (s["rx"], s["window"]) in ok_w
            s["driver_status"] = "OK" if okw else "FAILED"
            s["driver_ready"] = okw and s.get("ready_at") is not None and s["ready_at"] <= s["t_start"]
            s["readback_hz"] = next((h["readback_hz"] for h in hist[s["rx"]] if h["window"] == s["window"]), None)
        fmt = "legacy"
    data = {}
    for r in meta["roles"]:
        tl = np.load(os.path.join(run_dir, f"timeline_{r}.npz"))
        data[r] = {"raw": np.fromfile(os.path.join(run_dir, f"iq_{r}.u8"), np.uint8),
                   "cb_bytes": tl["cb_bytes"], "cb_time": tl["cb_time"]}
    return {"format": fmt, "meta": meta, "slots": slots, "hist": hist, "data": data}


def localise_steps(cb_bytes, cb_time, rate, n_side=16):
    """Upstream sample-loss steps localised to a callback: the minimum host-time residual
    (host_time - sample_end / rate) over the next n_side callbacks exceeds that over the previous n_side by at
    least DISC_FLAG_MS and the step persists over PERSIST_FACTOR x n_side callbacks (008G host-floor principle,
    evaluated per callback so short runs are covered; crystal-vs-host drift over 2 x 64 callbacks is about
    0.01 ms).  Non-maximum suppression over +-n_side."""
    t = np.asarray(cb_time, float)
    if len(t) < 2 * n_side + 2:
        return []
    r = (t - np.asarray(cb_bytes, float) / 2.0 / rate) * 1e3
    n = len(r)
    lev = np.full(n, -np.inf)
    n_long = PERSIST_FACTOR * n_side
    for i in range(n_side, n - n_side + 1):
        short = r[i:i + n_side].min() - r[i - n_side:i].min()
        # persistence: a delivery delay that later catches up raises the short-horizon floor only; samples lost
        # upstream keep the floor raised, so the long-horizon step must hold too (both sides, clipped to the run)
        longer = r[i:min(n, i + n_long)].min() - r[max(0, i - n_long):i].min()
        lev[i] = short if longer >= PERSIST_KEEP * short else -np.inf
    out, used = [], np.zeros(n, bool)
    for i in np.argsort(-lev):
        if lev[i] < DISC_FLAG_MS:
            break
        if used[max(0, i - n_side):i + n_side].any():
            continue
        used[i] = True
        out.append({"t_host_after": float(t[i]), "t_host_before": float(t[i - 1]), "ms": float(lev[i]),
                    "callback_index": int(i)})
    return sorted(out, key=lambda x: x["t_host_after"])


def locate_switch(raw, n_lo, n_hi, t_of, rate, band_map, center_hz, previous_hz, resp, nfft=TU.NFFT, avg=4):
    """Host time after which a window's spectrum matches the requested centre rather than the previous tuning:
    per 1-ms frame (avg-frame running mean) score = corr(nominal) - corr(previous); the switch is the start of the
    final run of positive scores.  None if the window never matches the request."""
    x = raw[2 * n_lo:2 * n_hi].astype(np.float32) - 127.5
    z = x[0::2] + 1j * x[1::2]
    m = len(z) // nfft
    if m < avg + 2:
        return None
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
    keep = np.abs(f) < 0.4 * rate
    spec = np.abs(np.fft.fftshift(np.fft.fft(z[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    ref_n, ref_p = band_map.values(center_hz, f[keep]), band_map.values(previous_hz, f[keep])
    score = []
    for i in range(m - avg + 1):
        p = 10 * np.log10(spec[i:i + avg].mean(0)[keep] + 1e-12)
        p = p - np.median(p)
        if resp is not None:
            p = p - resp
        cs = []
        for ref in (ref_n, ref_p):
            ok = ~np.isnan(ref)
            cs.append(float(np.corrcoef(p[ok], ref[ok])[0, 1]) if ok.sum() >= TU.MIN_BINS else 0.0)
        score.append(cs[0] - cs[1])
    score = np.array(score)
    pos = score > 0
    if not pos[-1]:
        return None
    j = len(pos) - 1
    while j > 0 and pos[j - 1]:
        j -= 1
    return t_of(n_lo + (j + avg) * nfft)          # end of the first averaged frame of the final positive run


def analyse(run_dir, out_dir, wrapper_record=None, render=True, assume_driver_ok=False):
    """assume_driver_ok: DIAGNOSTIC ONLY - treat every attempt as driver-OK (and every slot as ready when its
    recorded ready time allows) to test the RF layer alone, as if a retune had failed silently."""
    from ..dsp import fm
    from ..dsp.settle import TimeModel, analyze_retunes, u8_to_complex
    R = load_run(run_dir)
    meta, slots, hist, data = R["meta"], R["slots"], R["hist"], R["data"]
    if assume_driver_ok:
        R["format"] += "+assume_driver_ok(diagnostic)"
        for rows in hist.values():
            for h in rows:
                h["outcome"] = "OK"
        for s in slots:
            s["driver_status"] = "OK"
            s["driver_ready"] = s.get("ready_at") is not None and s["ready_at"] <= s["t_start"]
    rate, roles = meta["rate"], meta["roles"]
    gains = meta.get("gains_tenth_db", {})
    for r in roles:
        data[r]["tm"] = TimeModel(data[r]["cb_bytes"].astype(float), data[r]["cb_time"], rate)
    by_win = {}
    for s in slots:
        by_win.setdefault(s["window"], []).append(s)
    ref_post = (wrapper_record or {}).get("reference_post", {})
    # ---------------------------------------------------------------- per window: samples, PSD, health
    W = {}
    for k, ss in sorted(by_win.items()):
        r = ss[0]["rx"]
        D = data[r]
        hrow = [h for h in hist[r] if h["window"] == k]
        ok_rows = [h for h in hrow if h["outcome"] in TU.DRIVER_OK]
        rec = {"window": k, "rx": r, "center_hz": ss[0]["center_hz"], "positions": [s["freq_hz"] for s in ss],
               "attempts": [{kk: h.get(kk) for kk in ("attempt", "requested_hz", "rc", "readback_hz", "outcome",
                                                      "api_ms", "t_start", "t_end", "driver_msgs")} for h in hrow],
               "driver_ok": bool(ok_rows), "ok_attempt": ok_rows[-1] if ok_rows else None,
               "gain_tenth_db": gains.get(r)}
        loc = D["tm"].local(ss[0]["t_start"])
        n_lo = None
        if loc is not None:
            t0 = loc[0]
            t_use = ss[0]["t_start"]
            if ok_rows:
                t_use = max(t_use, ok_rows[-1]["t_end"] + TU.SETTLE_S)
            n_lo = int(round((t_use - t0) * rate))
            n_hi = int(round((ss[-1]["t_end"] - t0) * rate))
            rec["data_ok"] = 0 <= n_lo and 2 * n_hi <= len(D["raw"]) and n_hi - n_lo >= 4 * TU.NFFT
        else:
            rec["data_ok"] = False
        if rec["data_ok"]:
            seg = D["raw"][2 * n_lo:2 * n_hi]
            rec["f_rel"], rec["p"] = TU.window_psd(seg, rate)
            st = HE.raw_stats(seg)
            peak, ch = HE.spectral(seg, rate, [s["offset_hz"] for s in ss])
            rec.update(stats=st, floor=HE.is_floor(st), peak_db=peak,
                       station_db={str(s["freq_hz"]): ch[s["offset_hz"]] for s in ss})
        W[k] = rec
    # ---------------------------------------------------------------- receiver response removal ("whitening")
    # every window of one receiver shares its IF passband shape; correlating raw spectra would match that shape at
    # any centre, so each receiver's median relative spectrum is subtracted before mapping and correlation
    for r in roles:
        ps = [w["p"] for w in W.values() if w["rx"] == r and w.get("data_ok") and not w.get("floor")]
        # a median over few windows is dominated by their stations, not by the receiver response: only whiten
        # with enough windows (a 402-slot 008H sweep has 28-29 windows per receiver)
        resp = np.median(np.vstack(ps), axis=0) if len(ps) >= WHITEN_MIN_WINDOWS else None
        data[r]["resp"] = resp
        for w in W.values():
            if w["rx"] == r and w.get("data_ok"):
                w["p_raw"], w["p"] = w["p"], (w["p"] - resp if resp is not None else w["p"])
    # ---------------------------------------------------------------- RF evidence (leave-one-out band map, 2 passes)
    excluded = set()
    for _ in range(2):
        pool = {k: (w["center_hz"], w["f_rel"], w["p"]) for k, w in W.items()
                if w["driver_ok"] and w.get("data_ok") and not w.get("floor") and k not in excluded}
        full = TU.build_map(list(pool.values()))
        for k, w in W.items():
            if not w.get("data_ok"):
                w["rf"] = {"rf_status": "RF_UNCONFIRMED", "basis": "no samples"}
                w["map"] = None
                continue
            bm = full.without(*pool[k]) if (k in pool and full != {}) else full
            prev = [x for x in W.values() if x["rx"] == w["rx"] and x["window"] < k and x["driver_ok"]]
            w["previous_hz"] = prev[-1]["center_hz"] if prev else None
            w["rf"] = TU.rf_evidence(w["f_rel"], w["p"], bm, w["center_hz"], w["previous_hz"])
            w["map"] = bm
        excluded = {k for k, w in W.items() if w["rf"]["rf_status"] == "RF_CONTRADICTED"}
    # ---------------------------------------------------------------- receiver health (floor needs evidence)
    for k, w in W.items():
        if not w.get("data_ok"):
            w["health"] = "DATA_UNAVAILABLE"
            continue
        ev = []
        if w["floor"]:
            rp = ref_post.get(w["rx"])
            if rp is not None and not rp.get("healthy", False):
                ev.append(f"post-sweep reference check failed for {w['rx']}")
            for o in W.values():
                if o is w or not o.get("data_ok") or o.get("floor"):
                    continue
                if o["rx"] != w["rx"] and (o["gain_tenth_db"] or 0) > (w["gain_tenth_db"] or 0):
                    continue
                for f in w["positions"]:
                    v = o["station_db"].get(str(f))
                    if v is not None and v >= HE.EVIDENCE_DB:
                        ev.append(f"{f} Hz: {v:.1f} dB in window {o['window']} ({o['rx']})")
        w["health_evidence"] = ev
        w["health"] = HE.classify(w["stats"], w["peak_db"], ev)
    # ---------------------------------------------------------------- settle analysis (frozen dsp.settle), per receiver
    for r in roles:
        rows = []
        for k in sorted(k for k, w in W.items() if w["rx"] == r and w["driver_ok"]):
            a = W[k]["ok_attempt"]
            rows.append({"seq": k, "test": "window", "from_hz": rows[-1]["to_hz"] if rows else 98_000_000,
                         "to_hz": a["requested_hz"], "step_hz": 0, "api_ms": a["api_ms"], "pll_not_locked": False,
                         "t_start": a["t_start"], "t_end": a["t_end"], "window": k})
        tl_t = data[r]["cb_time"]
        if not len(tl_t) or not rows:
            continue
        guard = [{"seq": -1, "test": "guard", "from_hz": 0, "to_hz": 0, "step_hz": 0, "api_ms": 0, "pll_not_locked": False,
                  "t_start": float(tl_t[0]) + 0.05, "t_end": float(tl_t[0]) + 0.051}]
        tail = [{"seq": -2, "test": "guard", "from_hz": 0, "to_hz": 0, "step_hz": 0, "api_ms": 0, "pll_not_locked": False,
                 "t_start": float(tl_t[-1]) - 0.01, "t_end": float(tl_t[-1])}]
        for row, st in zip(rows, analyze_retunes(data[r]["raw"], data[r]["cb_bytes"], tl_t, rate, guard + rows + tail)):
            W[row["window"]]["settle"] = {"status": st.get("status"), "valid_from_start_ms": st.get("valid_from_start_ms")}
    # ---------------------------------------------------------------- window states
    for k, w in W.items():
        w["state"] = TU.window_state(w["driver_ok"], w.get("data_ok", False), w["rf"]["rf_status"])
        if w["state"] == "RETUNE_FAILED":
            w["state_basis"] = "no driver-OK retune attempt: " + ", ".join(a["outcome"] for a in w["attempts"]) \
                if w["attempts"] else "never commanded"
        elif w["state"] == "DATA_UNAVAILABLE":
            w["state_basis"] = "no usable samples for the window"
        else:
            w["state_basis"] = "driver OK; " + w["rf"]["basis"]
        inferred = w["rf"].get("inferred_center_hz")
        if w["state"] == "RETUNE_FAILED" and w.get("data_ok"):
            cp = w["rf"].get("c_prev")
            if cp is not None and cp >= TU.T_HI and (w["rf"].get("c_nom") is None or w["rf"]["c_nom"] < TU.T_LO):
                inferred = w["previous_hz"]
        w["inferred_center_hz"] = inferred
    # ---------------------------------------------------------------- discontinuities
    # only steps inside the sweep matter for slots; the stream runs before and after it (start-up and post-cancel
    # transients, e.g. 008H S1/S2: 5-6 ms 'steps' after the last slot)
    t_a = slots[0]["t_start"] - 0.05 if slots else 0.0
    t_b = slots[-1]["t_end"] + 0.05 if slots else 0.0
    disc = {r: [d for d in localise_steps(data[r]["cb_bytes"], data[r]["cb_time"], rate)
                if t_a <= d["t_host_after"] <= t_b] for r in roles}
    # ---------------------------------------------------------------- slots
    design = fm.design(rate)
    blur = design.impulse_span_s
    T0 = meta["T0"]
    x = {r: u8_to_complex(data[r]["raw"]) for r in roles} if render else {}
    total = int(round((slots[-1]["t_end"] - T0) * fm.AUDIO_RATE)) if slots else 0
    # in-window tuning change: for windows whose slot spectra show the previous tuning in some slots, locate the
    # switch and invalidate every slot that starts before it (a slot partly before the switch is mixed audio)
    for k, w in W.items():
        w["switch_t"] = None
        if not (w.get("data_ok") and w.get("map") is not None and w.get("previous_hz") is not None):
            continue
        r = w["rx"]
        ss = by_win[k]
        loc = data[r]["tm"].local(ss[0]["t_start"])
        if loc is None:
            continue
        t0w = loc[0]
        n_a = max(0, int(round((ss[0]["t_start"] - t0w) * rate)))
        n_b = min(len(data[r]["raw"]) // 2, int(round((ss[-1]["t_end"] - t0w) * rate)))
        contra = []
        for sl in ss:
            a_, b_ = int(round((sl["t_start"] - t0w) * rate)), int(round((sl["t_end"] - t0w) * rate))
            if 0 <= a_ and 2 * b_ <= len(data[r]["raw"]):
                sf, sp = TU.window_psd(data[r]["raw"][2 * a_:2 * b_], rate)
                if sf is not None:
                    sp = sp - data[r]["resp"] if data[r].get("resp") is not None else sp
                    contra.append(TU.rf_evidence(sf, sp, w["map"], sl["center_hz"], w["previous_hz"],
                                                 search=False)["rf_status"] == "RF_CONTRADICTED")
        if any(contra) and not all(contra):
            w["switch_t"] = locate_switch(data[r]["raw"], n_a, n_b, lambda n: t0w + n / rate, rate, w["map"],
                                          w["center_hz"], w["previous_hz"], data[r].get("resp"))
    listen = np.zeros(total, np.float32)
    quarantine, qrows, events = [], [], []
    q_cursor = 0
    pre = post = int(0.003 * rate)
    for s in slots:
        w = W[s["window"]]
        r = s["rx"]
        state = w["state"] if s.get("driver_ready") or w["state"] in ("RETUNE_FAILED", "DATA_UNAVAILABLE") \
            else "RETUNE_FAILED"
        basis = w["state_basis"] if state == w["state"] else "retune not complete at the slot start (late)"
        a = w["ok_attempt"]
        st = w.get("settle", {})
        if a is not None and st.get("status") == "ok" and st.get("valid_from_start_ms") is not None:
            t_valid = a["t_start"] + st["valid_from_start_ms"] / 1e3
            usable = s["t_end"] - max(s["t_start"] + blur, t_valid)
            timing = "valid" if t_valid <= s["t_start"] - blur else ("invalid" if usable <= 0 else "partial")
        elif a is not None and s["t_start"] - a["t_end"] >= TIMING_EVIDENCE_S:
            timing = "valid_by_timing"
        else:
            timing = "unverified"
        dhit = [d for d in disc[r] if s["t_start"] - DISC_MARGIN_S <= d["t_host_after"]
                and d["t_host_before"] <= s["t_end"] + DISC_MARGIN_S]
        a0 = int(round((s["t_start"] - T0) * fm.AUDIO_RATE))
        a1 = int(round((s["t_end"] - T0) * fm.AUDIO_RATE))
        seg, n0, n1, srf = None, None, None, None
        loc = data[r]["tm"].local(s["t_start"])
        if loc is not None:
            n0 = int(round((s["t_start"] - loc[0]) * rate))
            n1 = int(round((s["t_end"] - loc[0]) * rate))
            # slot-level RF check against the window's leave-one-out map: catches a tuner that switched (or stayed)
            # within the window, which window-level evidence and the settle search (<= 150 ms) can miss
            if w.get("map") is not None and 0 <= n0 and 2 * n1 <= len(data[r]["raw"]):
                sf, sp = TU.window_psd(data[r]["raw"][2 * n0:2 * n1], rate)
                if sf is not None:
                    if data[r].get("resp") is not None:
                        sp = sp - data[r]["resp"]
                    srf = TU.rf_evidence(sf, sp, w["map"], s["center_hz"], w.get("previous_hz"), search=False)
                    if state in TU.AUDIO_STATES and srf["rf_status"] == "RF_CONTRADICTED":
                        state = "CONTRADICTED"
                        basis = ("slot spectrum matches the receiver's previous tuning (late settling or a tuning "
                                 "change inside the window)")
                    elif state in TU.AUDIO_STATES and w.get("switch_t") is not None                             and s["t_start"] < w["switch_t"] + SWITCH_GUARD_S:
                        state = "CONTRADICTED"
                        basis = (f"slot starts {1e3 * (w['switch_t'] - s['t_start']):.1f} ms before the located RF "
                                 "switch to the requested centre (mixed audio)")
            if render and n0 - pre >= 0 and n1 + post <= len(x[r]):
                seg = fm.demod_aligned(x[r][n0 - pre:n1 + post], design, s["offset_hz"], n0 - pre, n0, n1)[:a1 - a0]
        valid = (state in TU.AUDIO_STATES and w.get("health") in LIVE_HEALTH and timing in VALID_TIMING and not dhit)
        if state == "CONFIRMED" or state == "UNCONFIRMED":
            attributed, abasis = s["freq_hz"], ("RF-confirmed window" if state == "CONFIRMED"
                                                else "driver readback only (RF unconfirmed)")
        elif (srf or {}).get("rf_status") == "RF_CONTRADICTED" or w["inferred_center_hz"] is not None:
            slot_contra = (srf or {}).get("rf_status") == "RF_CONTRADICTED"
            ic = srf["inferred_center_hz"] if slot_contra else w["inferred_center_hz"]
            attributed = ic + s["offset_hz"]
            abasis = f"inferred from RF evidence: tuner at {ic} Hz (not the requested centre)"
        else:
            attributed, abasis = None, "unknown"
        ev = {"seq": s["seq"], "pass": s["pass"], "pos_index": s["pos_index"], "requested_hz": s["freq_hz"],
              "window": s["window"], "rx": r, "center_requested_hz": s["center_hz"], "offset_hz": s["offset_hz"],
              "readback_hz": s.get("readback_hz"), "driver_status": s.get("driver_status"),
              "driver_ready": s.get("driver_ready"), "attempts": len(w["attempts"]), "frequency_state": state,
              "state_basis": basis, "attributed_hz": attributed, "attribution_basis": abasis,
              "rf_c_nom": w["rf"].get("c_nom"), "rf_c_prev": w["rf"].get("c_prev"), "rf_c_best": w["rf"].get("c_best"),
              "slot_rf_status": (srf or {}).get("rf_status"), "slot_c_nom": (srf or {}).get("c_nom"),
              "slot_c_prev": (srf or {}).get("c_prev"),
              "receiver_health": w.get("health"), "timing_verdict": timing, "settle_status": st.get("status"),
              "discontinuity": bool(dhit), "audio_valid": bool(valid), "t_start": s["t_start"], "t_end": s["t_end"],
              "rf_sample_start": n0, "rf_sample_end": n1, "listen_start_sample": a0, "listen_end_sample": a1,
              "quarantine_start_sample": None, "quarantine_end_sample": None}
        if seg is not None and valid:
            listen[a0:a0 + len(seg)] = seg
        elif seg is not None:
            quarantine.append(seg)
            ev["quarantine_start_sample"], ev["quarantine_end_sample"] = q_cursor, q_cursor + len(seg)
            qrows.append({"seq": s["seq"], "requested_hz": s["freq_hz"], "attributed_hz": attributed,
                          "attribution_basis": abasis, "frequency_state": state, "receiver_health": w.get("health"),
                          "timing_verdict": timing, "discontinuity": bool(dhit), "rx": r,
                          "start_sample": q_cursor, "end_sample": q_cursor + len(seg)})
            q_cursor += len(seg)
        events.append(ev)
    # ---------------------------------------------------------------- outputs
    os.makedirs(out_dir, exist_ok=True)
    wr = lambda name: open(os.path.join(out_dir, name), "x", newline="" if name.endswith(".csv") else None)
    if render:
        from scipy.io import wavfile
        pk = max(float(np.abs(listen).max()) if total else 0.0,
                 max((float(np.abs(q).max()) for q in quarantine), default=0.0), 1.0)
        wavfile.write(os.path.join(out_dir, "sweep_v2_listening.wav"), fm.AUDIO_RATE,
                      (listen / pk * 0.9 * 32767).astype(np.int16))
        qa = np.concatenate(quarantine) if quarantine else np.zeros(0, np.float32)
        wavfile.write(os.path.join(out_dir, "sweep_v2_quarantine.wav"), fm.AUDIO_RATE,
                      (qa / pk * 0.9 * 32767).astype(np.int16))
    with wr("events_v2.jsonl") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    with wr("events_v2.csv") as f:
        if events:
            cw = csv.DictWriter(f, fieldnames=list(events[0]))
            cw.writeheader(); cw.writerows(events)
    with wr("quarantine_v2.jsonl") as f:
        for q in qrows:
            f.write(json.dumps(q) + "\n")
    win_out = [{k2: v for k2, v in w.items() if k2 not in ("f_rel", "p", "p_raw", "ok_attempt", "map")} for w in W.values()]
    with wr("windows_v2.json") as f:
        json.dump(win_out, f, indent=1, default=str)
    summ = summarise(R, W, events, disc, total, meta)
    with wr("attribution_summary.json") as f:
        json.dump(summ, f, indent=1, default=str)
    return {"summary": summ, "windows": W, "events": events, "quarantine": qrows}


def summarise(R, W, events, disc, total_frames, meta):
    cnt = lambda key, rows: {k: sum(1 for x in rows if x[key] == k) for k in sorted({x[key] for x in rows}, key=str)}
    n = len(events)
    planned = meta.get("planned_slots") or n
    valid = sum(e["audio_valid"] for e in events)
    bad_audio = [e["seq"] for e in events if e["audio_valid"] and e["frequency_state"] not in TU.AUDIO_STATES]
    hist = [h for r in R["hist"].values() for h in r]
    rec = [w for w in W.values() if w["driver_ok"] and len(w["attempts"]) > 1]
    return {
        "format": R["format"], "planned_slots": planned, "executed_slots": n, "aborted": meta.get("aborted"),
        "availability": {"valid_audio_slots": valid, "fraction_of_planned": valid / planned if planned else None,
                         "per_rx": {r: f"{sum(e['audio_valid'] for e in events if e['rx'] == r)}/"
                                       f"{sum(e['rx'] == r for e in events)}" for r in meta["roles"]}},
        "attribution_integrity": {
            "valid_slots_in_non_audio_states": bad_audio,
            "valid_slots_confirmed": sum(e["audio_valid"] and e["frequency_state"] == "CONFIRMED" for e in events),
            "valid_slots_unconfirmed": sum(e["audio_valid"] and e["frequency_state"] == "UNCONFIRMED" for e in events),
            "invalid_slots_silenced": n - valid},
        "window_states": cnt("state", list(W.values())), "slot_states": cnt("frequency_state", events),
        "receiver_health": cnt("health", list(W.values())), "timing_verdicts": cnt("timing_verdict", events),
        "retunes": {"attempts": len(hist), "outcomes": cnt("outcome", hist) if hist else {},
                    "windows_recovered_by_retry": [w["window"] for w in rec],
                    "windows_failed": [w["window"] for w in W.values() if not w["driver_ok"]]},
        "deadline": {"windows_not_ready_at_first_slot": sorted({e["window"] for e in events if not e["driver_ready"]
                                                                and e["seq"] == min(x["seq"] for x in events
                                                                                    if x["window"] == e["window"])})},
        "discontinuities": {r: v for r, v in disc.items()}, "slots_with_discontinuity": sum(e["discontinuity"] for e in events),
        "audio": {"listening_frames": total_frames,
                  "log_end_sample": events[-1]["listen_end_sample"] if events else 0,
                  "wav_matches_log": (abs(total_frames - events[-1]["listen_end_sample"]) <= 1) if events else True,
                  "log_contiguous": all(events[i + 1]["listen_start_sample"] == events[i]["listen_end_sample"]
                                        for i in range(len(events) - 1))}}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--wrapper-record")
    a = ap.parse_args(argv)
    wr = json.load(open(a.wrapper_record)) if a.wrapper_record else None
    r = analyse(a.run_dir, a.out_dir, wr)
    print(json.dumps({k: r["summary"][k] for k in ("availability", "attribution_integrity", "window_states",
                                                    "slot_states", "receiver_health", "retunes", "audio")},
                     indent=1, default=str))


if __name__ == "__main__":
    main()
