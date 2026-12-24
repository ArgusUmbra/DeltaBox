"""VPR calibration layer, deltabox.vpr_calibration/2: a reference implementation, ported to m4/VprCalibration.kt.

Version 2 (4F.4A-M1) differs from version 1 in one input only: baseline visits that the model excluded for acquisition
reasons no longer count as audio history. All thresholds are unchanged. Version 1 stays available so that recorded
version 1 results are verified under their own rules.

This is a separate, versioned layer applied AFTER the unchanged VPR slot evaluation (deltabox.vpr_rules/1).
- **Unchanged:** the M4-DS1 protocol, the BES model and the vpr_rules/1 thresholds (|z| >= 4, >= 3 dB, 0.5 dB floor).
- **What it adds:** the information a single 3-minute baseline cannot carry.

**Additions:**
1. **Per-frequency variation.** Each baseline spread is raised to its 95 % upper confidence bound for the small
   sample. The rule is chi-square with Wilson-Hilferty, at the MAD's effective degrees of freedom.
   - The session's own frequency-wide variation (a robust spread of the residuals over all usable slots) is added in
     quadrature.
   - A change common to every frequency (the session median residual: receiver gain, temperature) is removed.
   - Neither K nor the minimum change is altered.
2. **Adjacent-channel correlation.** Within one sweep pass, adjacent slots that move are grouped.
   - A group no wider than one capture footprint (the channels whose 1.024 MHz capture can contain one narrow
     emission) is LOCAL; a wider one is BAND_WIDE.
   - Slot power is the whole capture. An RF candidate whose channel centre (centre-over-floor, +/-100 kHz) did not
     change differentially therefore has its change elsewhere in the shared capture.
3. **Baseline speech history.** Speech-like audio is compared with the baseline's own VAD classes at the same
   frequency, read from the baseline session's vad_slots.jsonl, authenticated by the model's source_files hash.
   - Speech already present in the baseline is broadcast or noise content, unless the channel centre gained energy
     (independent RF support).
   Every slot the uncalibrated vpr_rules/1 test would flag is still a candidate, and is explained or kept, never
   dropped.
4. **Persistence.** Candidate visits are counted per frequency across the session's sweep passes.
   - A single observation stays a candidate, at LOW confidence. Nothing is deleted.
5. **Explainable records.** Every slot keeps its measurements, baseline values, applied thresholds, audio evidence,
   group, the tested ordinary explanations and the reasons.

**Outcomes:**
- **POSITIVE:** an unexplained candidate.
- **INCONCLUSIVE:** either an ordinary explanation fits (explained_by is not empty), or the data cannot decide
  (data_limited).
- **NEGATIVE:** nothing beyond the rules.

The Delta Index stays DISABLED. Every number here is PROVISIONAL engineering, not statistical calibration.
"""
import math

VERSION_1 = "deltabox.vpr_calibration/1"
VERSION = "deltabox.vpr_calibration/2"
RULES_1 = {
    "version": VERSION_1,
    "applies_after": "deltabox.vpr_rules/1 (unchanged)",
    "z_threshold": 4.0, "min_abs_change_db": 3.0, "spread_floor_db": 0.5,
    "small_sample": "baseline spread x sqrt(k / chi2_0.05(k)), k = max(1, 0.37 (n - 1)) (MAD efficiency), Wilson-Hilferty",
    "session_term": "robust spread (1.4826 MAD) of the residuals over all usable slots of the session, added in quadrature; "
                    "the session median residual is removed (a change common to all frequencies)",
    "min_session_slots": 20,
    "notable_z": 2.0,
    "footprint": "channels whose capture (+/- sample_rate / 2) contains the channel: one narrow emission reaches at most these",
    "local_support": "channel-centre differential (centre-over-floor A minus B, session-corrected) of >= min_abs_change_db with the "
                     "sign of the slot A-B change: a narrow emission at the channel raises its centre at least as much as its slot power",
    "band_wide_consistency": "a slot is explained by its BAND_WIDE group only when its A-B change is within min_abs_change_db of the "
                             "median change of the group members OUTSIDE its own capture footprint (which its own emission cannot reach); "
                             "a slot standing out from the rest of its group is evaluated on its own",
    "speech_rf_support": "RX-A channel-centre rise >= min_abs_change_db and z >= z_threshold",
    "speech_history_min_analysed": 5,
    "speech_history": "speech-like audio is explained when the baseline audio at that frequency was VOICE_LIKE, or partly voiced "
                      "(UNCERTAIN), in at least one analysed visit; it stays a candidate only where the baseline audio was never voiced",
    "status": "PROVISIONAL engineering rules from one control session; not statistically calibrated",
}
RULES = {**RULES_1, "version": VERSION,
         "speech_history_exclusions": "baseline visits listed in the model's acquisition_exclusions.excluded_slots (either receiver) are "
                                      "removed before counting; no other visit is removed, whatever its audio"}
RULES_BY_VERSION = {VERSION_1: RULES_1, VERSION: RULES}
K, MIN_DIFF, FLOOR = 4.0, 3.0, 0.5
NOTABLE_Z = 2.0
MIN_SESSION = 20
MIN_HISTORY = 5
ANALYSED = ("VOICE_LIKE", "UNCERTAIN", "NOT_VOICE_LIKE", "SILENT")


def median(v):
    if not v:
        return None
    s = sorted(v); n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def spread(v):
    m = median(v)
    return None if m is None else 1.4826 * median([abs(x - m) for x in v])


def r3(x):
    return None if x is None else math.floor(x * 1000 + 0.5) / 1000.0


def upper_factor(n):
    """95 % upper confidence factor of a MAD-based sigma from n observations (chi-square, Wilson-Hilferty)"""
    if n is None or n < 2:
        return None
    k = max(1.0, 0.37 * (n - 1))
    c = 2.0 / (9.0 * k)
    q = k * (1.0 - c - 1.6448536269514722 * math.sqrt(c)) ** 3
    return math.sqrt(k / q) if q > 0 else None


def excluded_slots(model):
    """slots the baseline model excluded for acquisition reasons; empty when it records none (or predates exclusions);
    None when the record is malformed"""
    if not model:
        return set()
    if "acquisition_exclusions" not in model:
        return set() if not (model.get("coverage_summary") or {}).get("excluded_slots_total") else None
    ex = model["acquisition_exclusions"]
    slots = ex.get("excluded_slots") if isinstance(ex, dict) else None
    if not isinstance(slots, dict) or ex.get("schema") != "deltabox.bes_acquisition_exclusions/1" or \
            ex.get("excluded_slot_count") != len(slots):
        return None
    if any(not (k.isascii() and k.isdigit()) or not isinstance(v, list) or not v for k, v in slots.items()):
        return None
    out = {int(k) for k in slots}
    return out if len(out) == len(slots) else None


def exclusion_summary(rows, excluded):
    return {"model_excluded_slots": len(excluded),
            "analysed_visits_removed": len({r["slot"] for r in rows if r["slot"] != 0 and r["slot"] in excluded and r["class"] in ANALYSED})}


def vad_history(rows, channels, excluded):
    """baseline VAD classes per frequency from the baseline session's vad_slots.jsonl rows.
    Collapses chunked multi-window VAD rows (Phase 4F.3 extended dwell) conservatively per slot so each slot
    counts as at most one visit (identical to single-row-per-slot legacy baselines).
    excluded: excluded_slots(model) for version 2; the empty set reproduces version 1."""
    rank = {"VOICE_LIKE": 4, "UNCERTAIN": 3, "NOT_VOICE_LIKE": 2, "SILENT": 1}
    per_slot = {}
    for r in rows:
        slot = r["slot"]
        if slot == 0 or slot in excluded:
            continue
        cls = r["class"]
        if cls not in rank:
            continue
        prev = per_slot.get(slot)
        if prev is None or rank[cls] > rank[prev]:
            per_slot[slot] = cls
    h = {}
    for slot, cls in per_slot.items():
        e = h.setdefault(channels[slot % len(channels)], {"analysed": 0, "VOICE_LIKE": 0, "UNCERTAIN": 0, "NOT_VOICE_LIKE": 0, "SILENT": 0})
        e["analysed"] += 1
        e[cls] += 1
    return h


def footprint(channels, rate):
    step = min(b - a for a, b in zip(channels, channels[1:]) if b > a)
    half = int((rate / 2.0 - 1) // step)
    return 2 * half + 1, step


def _sess(v):
    if len(v) < MIN_SESSION:
        return 0.0, 0.0
    return median(v), spread(v)


def calibrate(dual, measures, vad, baseline, incompat, channels, rate, history, v1=None, ablate=(), version=VERSION):
    """dual: dual_slots rows; measures: role -> slot -> {power, cof}; vad: slot -> class; history: hz -> counts or None;
    v1: slot -> vpr_rules/1 outcome (recorded for comparison only); ablate: offline study only, components switched off
    ("small_sample", "session_term", "explanations").  Returns (slots, groups, summary)."""
    by_hz = {f["hz"]: f for f in (baseline or {}).get("frequencies", [])}
    nch = len(channels); idx = {hz: i for i, hz in enumerate(channels)}
    fp, step = footprint(channels, rate)
    q_names = ("A", "B", "AB", "cA", "cB")

    def base(f):
        ra, rb = f["receivers"]["RX-A"], f["receivers"]["RX-B"]
        return {"A": ra["power_dbfs"], "B": rb["power_dbfs"], "AB": f["ab_diff_db"], "cA": ra["center_over_floor_db"], "cB": rb["center_over_floor_db"]}

    rows = []
    for d in sorted(dual, key=lambda x: x["slot"]):
        if d["slot"] == 0:
            continue
        f = by_hz.get(d["planned_hz"])
        a = measures["RX-A"].get(d["slot"]); b = measures["RX-B"].get(d["slot"])
        why = None
        if baseline is None:
            why = "no baseline"
        elif incompat:
            why = f"baseline incompatible: {incompat[0]}"
        elif not d["shared_valid"]:
            why = f"no shared valid observation: {d.get('invalid_reason')}"
        elif f is None or f["class"] == "INSUFFICIENT":
            why = "frequency insufficiently observed in the baseline"
        elif d.get("power_diff_db") is None or a is None or b is None or f["ab_diff_db"].get("median") is None:
            why = "A-B comparison unavailable"
        raw = {}
        if why is None:
            bs = base(f)
            now = {"A": a["power"], "B": b["power"], "AB": d["power_diff_db"], "cA": a.get("cof"), "cB": b.get("cof")}
            for q in q_names:
                if now[q] is not None and bs[q].get("median") is not None:
                    raw[q] = now[q] - bs[q]["median"]
        rows.append({"d": d, "f": f, "a": a, "b": b, "why": why, "raw": raw})

    usable = [r for r in rows if r["why"] is None]
    sess = {q: (0.0, 0.0) if "session_term" in ablate else _sess([r["raw"][q] for r in usable if q in r["raw"]]) for q in q_names}

    for r in rows:
        r["res"], r["sig"], r["z"] = {}, {}, {}
        if r["why"] is not None:
            continue
        bs = base(r["f"])
        for q, x in r["raw"].items():
            off, s_s = sess[q]
            sf, n = bs[q].get("spread"), bs[q].get("n")
            u = 1.0 if "small_sample" in ablate else upper_factor(n)
            s_f = sf * u if sf is not None and u is not None else 0.0
            sig = max(FLOOR, math.sqrt(s_f * s_f + s_s * s_s))
            r["res"][q] = x - off; r["sig"][q] = sig; r["z"][q] = (x - off) / sig

    # adjacent-channel groups, per sweep pass
    def notable(r):
        return r["why"] is None and any(abs(r["z"].get(q, 0.0)) >= NOTABLE_Z for q in ("A", "B", "AB"))
    groups, cur = [], None
    for r in rows:
        s = r["d"]["slot"]; p, ci = s // nch, idx[r["d"]["planned_hz"]]
        if notable(r):
            if cur is not None and cur["pass"] == p and cur["last_ci"] == ci - 1 and cur["last_slot"] == s - 1:
                cur["members"].append(r)
            else:
                cur = {"pass": p, "members": [r]}; groups.append(cur)
            cur["last_ci"], cur["last_slot"] = ci, s
        else:
            cur = None
    gid, gmed = {}, {}
    out_groups = []
    for g in groups:
        m = g["members"]
        hz0, hz1 = m[0]["d"]["planned_hz"], m[-1]["d"]["planned_hz"]
        kind = "LOCAL" if len(m) <= fp else "BAND_WIDE"
        name = f"g{g['pass']}:{hz0}"
        for r in m:
            gid[r["d"]["slot"]] = (name, kind)
            far = [o["res"]["AB"] for o in m if abs(o["d"]["planned_hz"] - r["d"]["planned_hz"]) >= rate / 2.0]
            gmed[r["d"]["slot"]] = median(far)
        peak = max(m, key=lambda r: abs(r["res"].get("AB", 0.0)))
        out_groups.append({"group_id": name, "pass": g["pass"], "hz_from": hz0, "hz_to": hz1, "channels": len(m), "footprint_channels": fp,
                           "type": kind, "slots": [r["d"]["slot"] for r in m], "peak_slot": peak["d"]["slot"],
                           "peak_change_db": {q: r3(peak["res"].get(q)) for q in ("A", "B", "AB")}, "median_ab_change_db": r3(median([r["res"]["AB"] for r in m])),
                           "mean_change_db": {q: r3(sum(r["res"].get(q, 0.0) for r in m) / len(m)) for q in ("A", "B", "AB")}})
    for g in out_groups:
        lo, hi = g["hz_from"], g["hz_to"]
        g["seen_in_passes"] = sorted({h["pass"] for h in out_groups if h["hz_from"] <= hi and h["hz_to"] >= lo})

    # per-slot classification
    cand_kind = {}
    for r in rows:
        if r["why"] is not None:
            continue
        z, res = r["z"], r["res"]
        rf = abs(z["AB"]) >= K and abs(res["AB"]) >= MIN_DIFF
        ab = r["f"]["ab_diff_db"]; x = r["raw"]["AB"]
        r["raw_rf"] = ab.get("spread") is not None and abs(x / max(ab["spread"], FLOOR)) >= K and abs(x) >= MIN_DIFF
        r["rf_c"] = rf
        rf = rf or r["raw_rf"]
        speech = r["f"]["class"] == "QUIET" and vad.get(r["d"]["slot"], "NOT_ANALYSED") == "VOICE_LIKE"
        r["rf"], r["speech"] = rf, speech
        if rf or speech:
            cand_kind.setdefault(r["d"]["planned_hz"], []).append((r["d"]["slot"], "RF" if rf else "SPEECH"))
    visits = {}
    for r in rows:
        if r["why"] is None:
            visits[r["d"]["planned_hz"]] = visits.get(r["d"]["planned_hz"], 0) + 1

    out = []
    for r in rows:
        d = r["d"]; s = d["slot"]; hz = d["planned_hz"]
        v = vad.get(s, "NOT_ANALYSED")
        rec = {"slot": s, "hz": hz, "pass": s // nch, "v1_outcome": (v1 or {}).get(s), "vad": v,
               "baseline_class": r["f"]["class"] if r["f"] else None}
        explained, limited, reasons, tests = [], [], [], {}
        conf, cls = None, None
        if r["why"] is not None:
            outcome, cls = "INCONCLUSIVE", "DATA_LIMITED"
            limited.append(r["why"]); reasons.append(r["why"])
        else:
            z, res, sig = r["z"], r["res"], r["sig"]
            loc = None
            if "cA" in res and "cB" in res:
                ld = res["cA"] - res["cB"]; ls = math.sqrt(sig["cA"] ** 2 + sig["cB"] ** 2)
                loc = {"change_db": ld, "z": ld / ls, "support": abs(ld) >= MIN_DIFF and (ld > 0) == (res["AB"] > 0)}
            same = (res["A"] > 0) == (res["B"] > 0)
            cm_dom = same and abs(res["A"] + res["B"]) / 2.0 > abs(res["AB"])
            common = not r["rf"] and abs(z["A"]) >= K and abs(z["B"]) >= K and same
            g = gid.get(s)
            dev = res["AB"] - gmed[s] if g is not None and gmed.get(s) is not None else None
            tests.update({"shared_capture": None, "band_wide": g is not None and g[1] == "BAND_WIDE" and dev is not None and abs(dev) < MIN_DIFF,
                          "deviation_from_group_db": r3(dev), "common_mode_dominant": cm_dom,
                          "local_support": None if loc is None else loc["support"], "speech_in_baseline_history": None,
                          "speech_rf_support": None})
            hist = (history or {}).get(hz) if history is not None else None
            if r["rf"]:
                tests["calibrated_threshold"] = r["rf_c"]; tests["uncalibrated_threshold"] = r["raw_rf"]
                if not r["rf_c"]:
                    explained.append(f"WITHIN_SESSION_VARIATION: |z| {abs(z['AB']):.2f} < {K} against the calibrated spread "
                                     f"({sig['AB']:.2f} dB: small-sample bound and this session's frequency-wide variation)")
                tests["shared_capture"] = loc is None or not loc["support"]
                if "explanations" in ablate:
                    tests["shared_capture"] = tests["band_wide"] = cm_dom = False
                if tests["shared_capture"]:
                    explained.append("SHARED_CAPTURE: the channel centre did not change differentially; the slot-power change lies elsewhere in the 1.024 MHz capture (neighbouring stations)")
                if tests["band_wide"]:
                    explained.append(f"BAND_WIDE: part of {g[0]}, wider than one capture footprint ({fp} channels), and within {MIN_DIFF:g} dB of its "
                                     "A-B change outside its own footprint: propagation, station levels, gain or antenna surroundings")
                if cm_dom:
                    explained.append("COMMON_MODE_DOMINANT: both receivers moved the same way by more than they diverged")
                if explained:
                    outcome, cls = "INCONCLUSIVE", "RF_CHANGE_ORDINARY_EXPLANATION_FITS"
                else:
                    outcome, cls = "POSITIVE", "RF_DIFFERENTIAL_LOCAL"
                    reasons.append("channel-local differential RF change, not explained by shared capture, band-wide or common-mode change")
            elif r["speech"]:
                sup = "cA" in res and res["cA"] >= MIN_DIFF and z["cA"] >= K
                tests["speech_rf_support"] = sup
                if hist is not None and hist["analysed"] >= MIN_HISTORY:
                    tests["speech_in_baseline_history"] = hist["VOICE_LIKE"] + hist["UNCERTAIN"] >= 1
                if sup:
                    outcome, cls = "POSITIVE", "SPEECH_WITH_RF_SUPPORT"
                    reasons.append("voice-like audio on a baseline-quiet channel whose RX-A channel centre gained energy")
                elif tests["speech_in_baseline_history"] is None:
                    outcome, cls = "INCONCLUSIVE", "SPEECH_HISTORY_UNAVAILABLE"
                    limited.append("no baseline audio history for this frequency (or fewer than %d analysed visits)" % MIN_HISTORY)
                elif tests["speech_in_baseline_history"]:
                    outcome, cls = "INCONCLUSIVE", "SPEECH_LIKE_CONTENT_IN_BASELINE"
                    explained.append(f"SPEECH_IN_BASELINE: the baseline audio at this frequency was VOICE_LIKE {hist['VOICE_LIKE']} and partly voiced "
                                     f"(UNCERTAIN) {hist['UNCERTAIN']} of {hist['analysed']} visits (weak broadcast or demodulated noise); no RF support")
                else:
                    outcome, cls = "POSITIVE", "SPEECH_ON_QUIET_CHANNEL"
                    reasons.append(f"voice-like audio on a baseline-quiet channel whose baseline audio was never voiced (0 of {hist['analysed']})")
            elif r["f"]["class"] == "QUIET" and v in ("UNCERTAIN", "TOO_SHORT", "NOT_ANALYSED"):
                outcome, cls = "INCONCLUSIVE", "AUDIO_UNCLASSIFIED"
                limited.append(f"audio on a baseline-quiet channel could not be classified ({v})")
            else:
                outcome, cls = "NEGATIVE", "COMMON_MODE_CHANGE" if common else "NO_CANDIDATE"
                if v == "VOICE_LIKE":
                    reasons.append(f"voice-like audio on a {r['f']['class']} channel (expected broadcast content where occupied)")
            kinds = cand_kind.get(hz, [])
            mine = "RF" if r["rf"] else "SPEECH" if r["speech"] else None
            if mine:
                same_kind = [k for k in kinds if k[1] == mine]
                rec["persistence"] = {"visits": visits.get(hz, 0), "candidate_visits": len(same_kind), "candidate_slots": [k[0] for k in same_kind]}
                if outcome == "POSITIVE":
                    conf = "HIGH" if len(same_kind) >= 2 else "LOW"
                    if conf == "LOW":
                        reasons.append("single observation in this session: kept at LOW confidence (a sweep revisits a frequency only every ~20 s)")
            bs = base(r["f"])
            rec["measurements"] = {"a_power_dbfs": r3(r["a"]["power"]), "b_power_dbfs": r3(r["b"]["power"]), "ab_diff_db": r3(d["power_diff_db"]),
                                   "a_center_over_floor_db": r3(r["a"].get("cof")), "b_center_over_floor_db": r3(r["b"].get("cof")),
                                   "overlap_start_ns": d.get("overlap_start_ns"), "overlap_end_ns": d.get("overlap_end_ns")}
            rec["baseline"] = {q: {"median": bs[q].get("median"), "spread": bs[q].get("spread"), "n": bs[q].get("n")} for q in q_names}
            rec["change_db"] = {q: r3(x) for q, x in res.items()}
            rec["thresholds"] = {"sigma_db": {q: r3(x) for q, x in sig.items()}, "z": {q: r3(x) for q, x in z.items()},
                                 "z_threshold": K, "min_abs_change_db": MIN_DIFF}
            rec["local"] = None if loc is None else {"change_db": r3(loc["change_db"]), "z": r3(loc["z"]), "support": loc["support"]}
            rec["audio_history"] = hist
            rec["group"] = gid[s][0] if s in gid else None
        rec.update({"outcome": outcome, "classification": cls, "confidence": conf, "explained_by": explained,
                    "data_limited": limited, "tests": tests, "reasons": reasons})
        out.append(rec)

    summ = {"version": version, "slots": len(out),
            "outcomes": {o: sum(1 for x in out if x["outcome"] == o) for o in ("POSITIVE", "NEGATIVE", "INCONCLUSIVE")},
            "classifications": {}, "explained_candidates": sum(1 for x in out if x["explained_by"]),
            "positive_slots": [x["slot"] for x in out if x["outcome"] == "POSITIVE"],
            "groups": len(out_groups), "groups_by_type": {t: sum(1 for g in out_groups if g["type"] == t) for t in ("LOCAL", "BAND_WIDE")},
            "candidate_events": len({x["group"] or f"s{x['slot']}" for x in out if x.get("persistence")}),
            "session_terms_db": {q: {"offset": r3(sess[q][0]), "spread": r3(sess[q][1])} for q in q_names},
            "footprint_channels": fp, "audio_history": "available" if history is not None else "unavailable"}
    for x in out:
        summ["classifications"][x["classification"]] = summ["classifications"].get(x["classification"], 0) + 1
    summ["classifications"] = dict(sorted(summ["classifications"].items()))
    return out, out_groups, summ
