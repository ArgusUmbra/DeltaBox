"""Offline VPR calibration study (Phase 010U), read-only on immutable session copies.

The script never writes into a session directory. It replays VPR on recorded evidence:
- vpr_rules/1, the verifier's port of m4/Vpr.kt;
- deltabox.vpr_calibration/1, scripts/m4_vpr_calibration.py (the study stays on version 1: its baselines predate exclusions).

It reports:
- **target:** the first VPR control against its baseline (before and after, with evidence retention).
- **leave_one_pass_out:** each BES session; every 20 s sweep pass in turn is held out as an "investigation" against a
  baseline rebuilt from the other passes (age about 0 h, a negative control).
- **cross_session:** each BES session against a baseline from a different session, hours apart (a leave-one-session-out
  negative control). Setup labels are reported, not enforced: this is offline data, not a policy decision.
- **synthetic:** controlled injections into the target and into a quiet held-out pass, which show that genuine changes
  remain detectable:
  - narrow differential emissions (persistent and single-visit);
  - common-mode and band-wide changes;
  - speech-like audio with and without baseline history and RF support.
- **ablation:** the target and the controls, each with one calibration component switched off.

  python scripts/vpr_calibration_replay.py --target <VPR> --baseline <BES> --bes <BES> [--bes <BES> ...] --out <dir>
"""
import argparse
import copy
import hashlib
import importlib.util
import json
import math
import os

_here = os.path.dirname(os.path.abspath(__file__))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_here, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load("verify_m4_for_replay", "verify_android_m4_session.py")
C = _load("m4_vpr_calibration", "m4_vpr_calibration.py")
ROLES = V.ROLES


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def session(d):
    """everything VPR needs, recomputed from the session's evidence files (the verifier's ports)"""
    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    plan = json.load(open(os.path.join(d, "dual_sweep_plan.json"), encoding="utf-8"))
    ch = plan["sweep"]["channels_hz"]
    ms = {r: V.slot_measures(V.rows_lite(V.lines(d, f"timeline_{r[-1]}.jsonl"), ch), V.lines(d, f"blocks_{r[-1]}.jsonl")) for r in ROLES}
    return {"dir": d, "id": m["run_id"], "manifest": m, "channels": ch, "rate": m["receivers"]["RX-A"]["readback"]["sample_rate"],
            "measures": ms, "dual": V.lines(d, "dual_slots.jsonl"), "vad_rows": V.lines(d, "vad_slots.jsonl") or [],
            "label": (m.get("analysis") or {}).get("setup_label"), "started": m["started"], "status": m["status"]}


def by_slot(ms):
    return {r: {x["slot"]: x for x in ms[r]} for r in ROLES}


def baseline_from(s, keep):
    """a BES-rules/1 model rebuilt from the slots in [keep] (the verifier's port of Bes.build)"""
    ms = {r: [x for x in s["measures"][r] if keep(x["slot"])] for r in ROLES}
    ab = {}
    for x in s["dual"]:
        if keep(x["slot"]) and x["shared_valid"] and x["power_diff_db"] is not None:
            ab.setdefault(x["planned_hz"], []).append(x["power_diff_db"])
    per, counts, floors = V.build_baseline(s["channels"], ms, ab)
    hist = C.vad_history([v for v in s["vad_rows"] if keep(v["slot"])], s["channels"], set())
    return {"frequencies": per, "class_counts": counts, "floor_reference_dbfs": floors}, hist


def run(inv, keep, baseline, hist, ablate=(), mutate=None):
    dual = [copy.deepcopy(x) for x in inv["dual"] if keep(x["slot"])]
    ms = by_slot({r: [copy.deepcopy(x) for x in inv["measures"][r] if keep(x["slot"])] for r in ROLES})
    vad = {v["slot"]: v["class"] for v in inv["vad_rows"] if keep(v["slot"])}
    if mutate:
        mutate(dual, ms, vad)
    v1 = V.vpr(dual, {r: list(ms[r].values()) for r in ROLES}, vad, baseline, [])
    v1map = {x["slot"]: x["outcome"] for x in v1}
    slots, groups, summ = C.calibrate(dual, ms, vad, baseline, [], inv["channels"], inv["rate"], hist, v1map, ablate, C.VERSION_1)
    return v1, slots, groups, summ


def counts(rs, key="outcome"):
    return {o: sum(1 for x in rs if x[key] == o) for o in ("POSITIVE", "NEGATIVE", "INCONCLUSIVE")}


def brief(v1, slots, summ):
    return {"v1": counts(v1), "v1_positive_slots": [x["slot"] for x in v1 if x["outcome"] == "POSITIVE"],
            "v2": summ["outcomes"], "v2_positive_slots": summ["positive_slots"], "v2_classifications": summ["classifications"],
            "v2_explained_candidates": summ["explained_candidates"], "v2_candidate_events": summ["candidate_events"],
            "v2_groups_by_type": summ["groups_by_type"], "session_terms_db": summ["session_terms_db"]}


# ------------------------------------------------------------------ synthetic injections (measurement level)
def emission(hz0, role, x_db, slots_hit, channels, rate):
    """A narrow emission at hz0 seen by [role] that raises that receiver's slot power at hz0 by x_db.
    - The same absolute power is added to every slot whose capture (+/- rate/2) contains hz0.
    - The centre-over-floor at hz0 rises by at least as much as the slot power (a lower bound: the centre band holds
      at most the slot's power).
    - dual_slots' A-B difference follows.
    - Only slots in slots_hit (None = all visits) are changed."""
    def mut(dual, ms, vad):
        ref = [m for m in ms[role].values() if m["hz"] == hz0]
        if not ref:
            return
        add = {}
        for s, m in ms[role].items():
            if abs(m["hz"] - hz0) < rate / 2 and (slots_hit is None or s // len(channels) in slots_hit):
                p0 = next((r["power"] for r in ref if r["slot"] // len(channels) == s // len(channels)), ref[0]["power"])
                lin = 10 ** (p0 / 10) * (10 ** (x_db / 10) - 1)
                new = 10 * math.log10(10 ** (m["power"] / 10) + lin)
                add[s] = new - m["power"]
                m["power"] = new
                if m["hz"] == hz0 and m.get("cof") is not None:
                    m["cof"] += add[s]
        for d in dual:
            if d["slot"] in add and d["power_diff_db"] is not None:
                d["power_diff_db"] += add[d["slot"]] if role == "RX-A" else -add[d["slot"]]
    return mut


def common_change(lo, hi, x_db, roles=ROLES):
    def mut(dual, ms, vad):
        add = {}
        for r in roles:
            for s, m in ms[r].items():
                if lo <= m["hz"] <= hi:
                    m["power"] += x_db; add.setdefault(s, {})[r] = x_db
        for d in dual:
            a = add.get(d["slot"], {})
            if d["power_diff_db"] is not None:
                d["power_diff_db"] += a.get("RX-A", 0.0) - a.get("RX-B", 0.0)
    return mut


def speech_at(hz0, passes, channels):
    def mut(dual, ms, vad):
        for d in dual:
            if d["planned_hz"] == hz0 and (passes is None or d["slot"] // len(channels) in passes):
                vad[d["slot"]] = "VOICE_LIKE"
    return mut


def chain(*fs):
    def mut(dual, ms, vad):
        for f in fs:
            f(dual, ms, vad)
    return mut


def result_at(slots, hz0):
    rs = [x for x in slots if x["hz"] == hz0]
    return {"outcomes": [x["outcome"] for x in rs], "classifications": sorted({x["classification"] for x in rs}),
            "confidence": sorted({x["confidence"] for x in rs if x["confidence"]}),
            "detected": any(x["outcome"] == "POSITIVE" for x in rs)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--bes", action="append", default=[])
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    out = {"tool": "vpr_calibration_replay/1", "calibration": C.RULES_1, "calibration_module_sha256": sha(os.path.join(_here, "m4_vpr_calibration.py")),
           "inputs": {}}
    T = session(a.target); B = session(a.baseline)
    bes = [session(x) for x in a.bes]
    for s in [T, B] + bes:
        out["inputs"][s["id"]] = {"status": s["status"], "started": s["started"], "setup_label": s["label"],
                                   "manifest_sha256": sha(os.path.join(s["dir"], "manifest.json")),
                                   "seal_sha256": sha(os.path.join(s["dir"], "seal.json"))}
    bmodel = json.load(open(os.path.join(B["dir"], "bes_baseline.json"), encoding="utf-8"))
    vad_file = os.path.join(B["dir"], "vad_slots.jsonl")
    hist_ok = sha(vad_file) == bmodel["source_files"].get("vad_slots.jsonl")
    hist = C.vad_history(B["vad_rows"], B["channels"], set()) if hist_ok else None
    allk = lambda s: s != 0

    # target, before/after, retention
    v1, slots, groups, summ = run(T, allk, bmodel, hist)
    rec_v1 = {x["slot"]: x for x in (V.lines(T["dir"], "vpr_results.jsonl") or [])}
    out["target"] = {"session": T["id"], "baseline": B["id"], "baseline_audio_history_authenticated": hist_ok, **brief(v1, slots, summ),
                     "v1_replay_matches_recorded": all(rec_v1[x["slot"]]["outcome"] == x["outcome"] for x in v1),
                     "transitions": {}, "retention": {}}
    for x in slots:
        k = f"{x['v1_outcome']}->{x['outcome']}:{x['classification']}"
        out["target"]["transitions"][k] = out["target"]["transitions"].get(k, 0) + 1
    v1pos = [x["slot"] for x in v1 if x["outcome"] == "POSITIVE"]
    kept = {x["slot"]: x for x in slots}
    out["target"]["retention"] = {
        "v1_positives": len(v1pos),
        "v1_positives_with_full_record": sum(1 for s in v1pos if kept[s].get("measurements") and kept[s].get("baseline") and kept[s].get("thresholds")
                                              and (kept[s]["explained_by"] or kept[s]["outcome"] == "POSITIVE")),
        "v1_positives_silently_negative": [s for s in v1pos if kept[s]["outcome"] == "NEGATIVE"]}
    with open(os.path.join(a.out, "target_vpr_calibrated.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for x in slots:
            f.write(json.dumps(x, sort_keys=False) + "\n")
    with open(os.path.join(a.out, "target_vpr_groups.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for g in groups:
            f.write(json.dumps(g) + "\n")

    # negative controls
    out["leave_one_pass_out"] = {}
    for s in bes:
        npass = (max(x["slot"] for x in s["dual"]) // len(s["channels"])) + 1
        rows = []
        for p in range(npass):
            held = lambda x, p=p: x != 0 and x // len(s["channels"]) == p
            rest = lambda x, p=p: x != 0 and x // len(s["channels"]) != p
            bm, h = baseline_from(s, rest)
            v1, sl, _, sm = run(s, held, bm, h)
            rows.append({"pass": p, "slots": len(sl), **brief(v1, sl, sm)})
        tot = lambda key, o: sum(r[key][o] for r in rows)
        out["leave_one_pass_out"][s["id"]] = {"status": s["status"], "passes": rows,
                                               "total": {"slots": sum(r["slots"] for r in rows), "v1_positive": tot("v1", "POSITIVE"),
                                                         "v2_positive": tot("v2", "POSITIVE")}}
    out["cross_session"] = []
    for inv in bes:
        for base in bes:
            if base is inv:
                continue
            bm, h = baseline_from(base, allk)
            v1, sl, _, sm = run(inv, allk, bm, h)
            out["cross_session"].append({"investigation": inv["id"], "baseline": base["id"],
                                         "labels": [inv["label"], base["label"]], **brief(v1, sl, sm)})
    # the target against the other baselines too
    for base in bes:
        if base["id"] == B["id"]:
            continue
        bm, h = baseline_from(base, allk)
        v1, sl, _, sm = run(T, allk, bm, h)
        out["cross_session"].append({"investigation": T["id"], "baseline": base["id"], "labels": [T["label"], base["label"]], **brief(v1, sl, sm)})

    # synthetic positives and negatives
    quiet = [f["hz"] for f in bmodel["frequencies"] if f["class"] == "QUIET" and hist and hist.get(f["hz"], {}).get("VOICE_LIKE", 1) == 0
             and hist[f["hz"]]["UNCERTAIN"] == 0]
    occ = [f["hz"] for f in bmodel["frequencies"] if f["class"] == "OCCUPIED"]
    pick_q = [quiet[0], quiet[len(quiet) // 2], quiet[-1]]
    pick_o = [occ[len(occ) // 3]]
    hist_speech = [hz for hz, h in (hist or {}).items() if h["VOICE_LIKE"] >= 1 and any(f["hz"] == hz and f["class"] == "QUIET" for f in bmodel["frequencies"])]
    quiet_pass = 0  # pass 0 of the baseline session held out: a same-hour (quiet-day) reference
    bm_q, h_q = baseline_from(B, lambda x: x != 0 and x // len(B["channels"]) != quiet_pass)
    held_q = lambda x: x != 0 and x // len(B["channels"]) == quiet_pass
    syn = []

    def case(name, sess, keep, bm, h, mut, hz0, expect):
        v1, sl, _, sm = run(sess, keep, bm, h, mutate=mut)
        v1at = [x["outcome"] for x in v1 if x["hz"] == hz0]
        r = {"case": name, "context": sess["id"] if sess is T else f"{sess['id']} pass {quiet_pass} held out", "hz": hz0,
             "v1_outcomes": v1at, "v2": result_at(sl, hz0), "expected": expect,
             "v2_positive_elsewhere": [x["slot"] for x in sl if x["outcome"] == "POSITIVE" and x["hz"] != hz0]}
        r["meets_expectation"] = None if expect == "SWEEP" else (r["v2"]["detected"] if expect.startswith("POSITIVE") else not r["v2"]["detected"])
        if expect.startswith("POSITIVE, LOW"):
            r["meets_expectation"] = r["v2"]["detected"] and r["v2"]["confidence"] == ["LOW"]
        syn.append(r)

    for ctx, sess, keep, bm, h in (("target", T, allk, bmodel, hist), ("quiet", B, held_q, bm_q, h_q)):
        for hz0 in pick_q + pick_o:
            for x in (3.0, 4.0, 6.0, 8.0, 12.0):
                case(f"{ctx}: persistent narrow emission at RX-A +{x:g} dB", sess, keep, bm, h,
                     emission(hz0, "RX-A", x, None, sess["channels"], sess["rate"]), hz0, "SWEEP")
            if ctx == "target":
                for x in (6.0, 12.0):
                    case(f"{ctx}: single-visit narrow emission at RX-A +{x:g} dB", sess, keep, bm, h,
                         emission(hz0, "RX-A", x, {1}, sess["channels"], sess["rate"]), hz0, "POSITIVE, LOW confidence")
        hz0 = pick_q[1]
        case(f"{ctx}: common-mode +6 dB on both receivers, 1 MHz", sess, keep, bm, h, common_change(hz0 - 400000, hz0 + 400000, 6.0), hz0, "not POSITIVE")
        case(f"{ctx}: band-wide RX-B -5 dB over 4 MHz", sess, keep, bm, h, common_change(hz0 - 2000000, hz0 + 2000000, -5.0, ("RX-B",)), hz0,
             "not POSITIVE (BAND_WIDE)")
        case(f"{ctx}: speech-like audio on a quiet channel with no baseline speech, every visit", sess, keep, bm, h,
             speech_at(pick_q[0], None, sess["channels"]), pick_q[0], "POSITIVE")
        if ctx == "target":
            case(f"{ctx}: speech-like audio, one visit", sess, keep, bm, h, speech_at(pick_q[0], {1}, sess["channels"]), pick_q[0], "POSITIVE, LOW confidence")
            for hz1 in hist_speech[:2]:
                case(f"{ctx}: speech-like audio where the baseline had speech, no RF change", sess, keep, bm, h,
                     speech_at(hz1, None, sess["channels"]), hz1, "not POSITIVE (SPEECH_LIKE_CONTENT_IN_BASELINE)")
                case(f"{ctx}: speech-like audio where the baseline had speech, plus a +8 dB channel emission", sess, keep, bm, h,
                     chain(speech_at(hz1, None, sess["channels"]), emission(hz1, "RX-A", 8.0, None, sess["channels"], sess["rate"])), hz1,
                     "POSITIVE (RF support)")
    out["synthetic"] = {"model": "measurement-level injections; a narrow emission adds the same absolute power to every capture containing it "
                                 "and raises its channel centre by at least the slot-power change (lower bound)",
                        "quiet_channels_without_baseline_speech": pick_q, "occupied_channels": pick_o, "baseline_speech_channels": hist_speech,
                        "cases": syn, "met": sum(1 for r in syn if r["meets_expectation"]),
                        "total": sum(1 for r in syn if r["meets_expectation"] is not None),
                        "sensitivity_sweep_cases": sum(1 for r in syn if r["meets_expectation"] is None)}
    # minimum detectable persistent emission per context
    mdl = {}
    for r in syn:
        if "persistent narrow" in r["case"]:
            ctx = r["case"].split(":")[0]; x = float(r["case"].split("+")[1].split(" ")[0])
            key = f"{ctx} {r['hz']}"
            e = mdl.setdefault(key, {"v1": None, "v2": None})
            if any(o == "POSITIVE" for o in r["v1_outcomes"]) and (e["v1"] is None or x < e["v1"]):
                e["v1"] = x
            if r["v2"]["detected"] and (e["v2"] is None or x < e["v2"]):
                e["v2"] = x
    out["synthetic"]["min_detectable_db"] = mdl

    # ablation
    out["ablation"] = {}
    for ab in ((), ("small_sample",), ("session_term",), ("explanations",), ("session_term", "explanations"), ("small_sample", "session_term", "explanations")):
        k = "+".join(ab) or "none"
        v1, sl, _, sm = run(T, allk, bmodel, hist, ablate=ab)
        lo = 0
        for s in bes:
            npass = (max(x["slot"] for x in s["dual"]) // len(s["channels"])) + 1
            for p in range(npass):
                bm, h = baseline_from(s, lambda x, p=p: x != 0 and x // len(s["channels"]) != p)
                lo += run(s, lambda x, p=p: x != 0 and x // len(s["channels"]) == p, bm, h, ablate=ab)[3]["outcomes"]["POSITIVE"]
        out["ablation"][k] = {"switched_off": list(ab), "target_positive": sm["outcomes"]["POSITIVE"], "target_positive_slots": sm["positive_slots"],
                              "leave_one_pass_out_positive": lo}
    with open(os.path.join(a.out, "calibration_replay.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1)
    print(json.dumps({k: out[k] for k in ("target",)}, indent=1)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
