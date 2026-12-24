"""response_dossier/1: availability, Q1..Q8, the 12 false-positive assessments and evidence references for one
response event.  Statuses: SUPPORTED / NOT SUPPORTED / UNKNOWN / INSUFFICIENT DATA, always with reasons.  Every
question is phrased as a proposition; NOT SUPPORTED means the measurements did not support it, never that it is
impossible.  An unexplained result is reported as unexplained; it is never interpreted further."""
import importlib.util
import json
import os

from . import availability, schemas
from .evidence import sha256_file

S = schemas.status
PROPOSITIONS = {
    "Q1": "both receivers captured corresponding audio in the selected fragments",
    "Q2": "the selected audio is consistent with ordinary FM broadcast content on its channels",
    "Q3": "the receivers showed unusual differential RF behaviour (calibrated A-B departure)",
    "Q4": "the event coincided with a common-mode RF change (both receivers)",
    "Q5": "signal behaviour was abnormal relative to the frequency-specific BES",
    "Q6": "there were signs of interference or tuner/receiver malfunction",
    "Q7": "the timing is accurate enough to associate the RF measurements with the audio",
    "Q8": "alternative (ordinary) explanations that remain",
}


def health(session_path, baseline_dir=None):
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "verify_android_receiver_health.py")
    spec = importlib.util.spec_from_file_location("verify_android_receiver_health", p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    try:
        r = m.assess(session_path, m.load_baseline(baseline_dir) if baseline_dir else None)
    except (OSError, KeyError, ValueError) as e:          # missing or unreadable inputs: not evaluable, never "healthy"
        return {"verifier": getattr(m, "VERSION", None), "verdict": "NOT EVALUABLE", "reason": f"{type(e).__name__}: {e}",
                "flagged_slots": None}
    flagged = {}
    for f in r.get("dh1_flags", []):
        flagged.setdefault(f["slot"], []).append(f"DH-1 {f['kind']} {f['rx']}")
    for run in r.get("dh2_runs", []):
        for s in range(run.get("first_slot", 0), run.get("last_slot", -1) + 1):
            flagged.setdefault(s, []).append(f"DH-2 run {run.get('rx')}")
    return {"verifier": r.get("verifier"), "verdict": r.get("verdict"), "dh2_reference": r.get("dh2_reference"), "flagged_slots": flagged}


def _cal(f):
    return f["rf"]["vpr_calibrated"] or {}


def _z(f, q):
    return ((_cal(f).get("thresholds") or {}).get("z") or {}).get(q)


def _chg(f, q):
    return (_cal(f).get("change_db") or {}).get(q)


def build(session, event, demod_validation, sim=None, health_info=None, derived=None, health_rules=None, adjacent=None,
          occupancy=None):
    """response_dossier/1.1: every /1 field (questions = aggregation m1/1) plus the M1.1 layers; /1.2 adds the M1.4
    layers (aggregation m1.4/1 on fragment_class/2) when the occupancy result is given"""
    d = _build_v1(session, event, demod_validation, sim, health_info, derived)
    d.update(m1_1_layers(event, d, sim, health_rules, adjacent, occupancy))
    d["schema"] = "response_dossier/1.1"
    d["definitions_m1_1_sha256"] = schemas.DEFINITIONS_M1_1_SHA256
    if occupancy is not None:                       # M1.4 layers; without fragment_class/2 the dossier is exactly /1.1
        from . import aggregate_m14
        d.update(aggregate_m14.layers(event, d, sim, health_rules, occupancy))
        d["schema"] = "response_dossier/1.2"
        d["definitions_m1_4_sha256"] = schemas.DEFINITIONS_M1_4_SHA256
        d["aggregation_versions"] = dict(d["aggregation_versions"], questions_m1_4=aggregate_m14.VERSION)
    return d


BAD_HEALTH = ("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA")


def m1_1_layers(event, d, sim, health_rules, adjacent, occupancy=None):
    """fragment classes (before comparison), Q1 aggregated by class (m1.1/1), contradictions, Q6 from
    receiver_health_rules/1, adjacent-channel test results, and a Delta Index evidence matrix (unscored).
    fragment_class/2 (RF occupancy, when given) is reported beside fragment_class/1; every decision here still uses /1"""
    from . import classify
    sims = (sim or {}).get("slots", {})
    rh_slots = (health_rules or {}).get("slots", {})
    classes, rows = {}, []
    for f in event["fragments"]:
        s = f["slot"]
        c = classify.classify(f)
        hs = rh_slots.get(str(s), {})
        health = hs.get("slot_class") if hs else None
        o = ((occupancy or {}).get("slots") or {}).get(s)
        v2 = {k: o.get(k) for k in ("class", "reasons", "usable", "occupied_receivers", "single_receiver", "shared_rf",
                                    "rf_occupied", "broadcast_characteristics", "source_identity", "record_schema",
                                    "version")} if o else None
        classes[s] = dict(c, health_class=health, fragment_class_v2=v2)
        if f["audio"]["valid_samples"] > 0:
            rows.append((s, c["class"], health, sims.get(s)))
    broad, noise, indet, faulted, contradictions = [], [], [], [], []
    for s, cls, health, r in rows:
        st = (r or {}).get("status", "INSUFFICIENT DATA")
        item = {"slot": s, "class": cls, "health": health, "similarity_status": st, "score": (r or {}).get("score")}
        if health in BAD_HEALTH:
            faulted.append(item)                    # receiver malfunction never corroborates anything
        elif cls == "BROADCAST_BEARING":
            broad.append(item)
        elif cls == "NOISE_ONLY":
            noise.append(item)
            if st == "SUPPORTED":
                contradictions.append(dict(item, why="NOISE_ONLY fragment whose audio corresponds across receivers "
                                                     "(above the mismatched-fragment p99): investigate (shared interference, "
                                                     "adjacent-channel leakage, or a signal on a BES-quiet channel)"))
        else:
            indet.append(item)
    if not broad:
        q1b = S("INSUFFICIENT DATA", ["no healthy broadcast-bearing fragment with audio in the selection"])
    elif any(x["similarity_status"] == "INSUFFICIENT DATA" for x in broad):
        q1b = S("INSUFFICIENT DATA", [f"slot {x['slot']}: no RX-B comparison" for x in broad if x["similarity_status"] == "INSUFFICIENT DATA"])
    elif all(x["similarity_status"] == "SUPPORTED" for x in broad):
        q1b = S("SUPPORTED", ["every healthy broadcast-bearing fragment corresponds across receivers"])
    elif any(x["similarity_status"] == "NOT SUPPORTED" for x in broad):
        q1b = S("NOT SUPPORTED", [f"slot {x['slot']}: {x['similarity_status']}" for x in broad if x["similarity_status"] != "SUPPORTED"])
    else:
        q1b = S("UNKNOWN", [f"slot {x['slot']}: {x['similarity_status']}" for x in broad if x["similarity_status"] != "SUPPORTED"])
    status = q1b["status"]
    reasons = list(q1b["reasons"])
    if indet:
        if status != "INSUFFICIENT DATA":
            status = "UNKNOWN"
        reasons.append(f"{len(indet)} INDETERMINATE fragment(s) unresolved: {[x['slot'] for x in indet]}")
    if faulted:
        reasons.append(f"excluded (receiver health {sorted({x['health'] for x in faulted})}): {[x['slot'] for x in faulted]}")
    if contradictions:
        reasons.append(f"CONTRADICTION(S): {[x['slot'] for x in contradictions]} (see contradictions)")
    noise_exp = {"met": [x["slot"] for x in noise if x["similarity_status"] in ("NOT SUPPORTED", "UNKNOWN")],
                 "contradicted": [x["slot"] for x in contradictions],
                 "not_evaluable": [x["slot"] for x in noise if x["similarity_status"] == "INSUFFICIENT DATA"]}
    q1 = S(status, reasons, aggregation="m1.1/1", broadcast=q1b, broadcast_fragments=broad, noise_only_fragments=noise,
           noise_expectation=noise_exp, indeterminate_fragments=indet, excluded_receiver_health=faulted,
           proposition=PROPOSITIONS["Q1"])
    # Q6 from receiver_health_rules/1
    if health_rules is None:
        q6 = S("INSUFFICIENT DATA", ["receiver_health_rules/1 not evaluated"], proposition=PROPOSITIONS["Q6"])
    else:
        per = {f["slot"]: rh_slots.get(str(f["slot"]), {}) for f in event["fragments"]}
        bad = {s: v.get("slot_class") for s, v in per.items() if v.get("slot_class") in ("RECEIVER_FAULT", "ACQUISITION_INVALID")}
        deg = {s: v.get("slot_class") for s, v in per.items() if v.get("slot_class") == "DEGRADED_EVIDENCE"}
        miss = [s for s, v in per.items() if not v or v.get("slot_class") == "INSUFFICIENT_DATA"]
        if bad:
            q6 = S("SUPPORTED", [f"slot {s}: {c}" for s, c in bad.items()])
        elif miss:
            q6 = S("INSUFFICIENT DATA", [f"slot {s}: no health class / insufficient data" for s in miss])
        elif deg:
            q6 = S("UNKNOWN", [f"slot {s}: DEGRADED_EVIDENCE (review)" for s in deg])
        else:
            q6 = S("NOT SUPPORTED", ["every fragment HEALTHY or HEALTHY_WITH_RF_CHANGE under receiver_health_rules/1"])
        q6.update(proposition=PROPOSITIONS["Q6"], rules=health_rules.get("version"),
                  per_slot={s: {"slot_class": v.get("slot_class"), "flags": [f for r in ("RX-A", "RX-B") for f in (v.get(r) or {}).get("flags", [])]}
                            for s, v in per.items()})
    adj = {}
    if adjacent:
        for f in event["fragments"]:
            a = adjacent["fragments"].get(f["slot"])
            if a:
                adj[f["slot"]] = dict(a, roles={r: adjacent["roles"][r]["slots"].get(f["slot"]) for r in ("RX-A", "RX-B")})
    a5 = {}
    for ver in ("status", "v1_1"):
        sts = {s: (v[ver]["status"] if ver == "v1_1" else v["status"]) for s, v in adj.items()
               if any(f["slot"] == s and f["audio"]["valid_samples"] > 0 for f in event["fragments"])}
        if not adjacent:
            a5[ver] = S("UNKNOWN", ["adjacent-channel test not run"], untested=True)
        elif not sts or any(v == "INSUFFICIENT DATA" for v in sts.values()):
            a5[ver] = S("INSUFFICIENT DATA", [f"slot {s}: no IQ for the test" for s, v in sts.items() if v == "INSUFFICIENT DATA"]
                        or ["no fragment with audio and IQ"])
        elif all(v == "SUPPORTED" for v in sts.values()):
            a5[ver] = S("SUPPORTED", ["adjacent-channel audio leakage accounts for every fragment (both receivers)"])
        elif all(v == "NOT SUPPORTED" for v in sts.values()):
            a5[ver] = S("NOT SUPPORTED", ["no fragment's centre audio corresponds to an adjacent channel of the same capture"])
        else:
            a5[ver] = S("UNKNOWN", [f"slot {s}: {v}" for s, v in sts.items()])
    v2 = (adjacent or {}).get("v2")
    if v2:
        sts = {f["slot"]: v2["fragments"][f["slot"]]["status"] for f in event["fragments"]
               if f["slot"] in v2["fragments"] and f["audio"]["valid_samples"] > 0}
        if not sts or any(v == "INSUFFICIENT DATA" for v in sts.values()):
            a5v2 = S("INSUFFICIENT DATA", [f"slot {s}: no IQ for the test" for s, v in sts.items() if v == "INSUFFICIENT DATA"]
                     or ["no fragment with audio and IQ"])
        elif all(v == "SUPPORTED" for v in sts.values()):
            a5v2 = S("SUPPORTED", ["adjacent-channel audio leakage accounts for every fragment (both receivers)"])
        elif all(v == "NOT SUPPORTED" for v in sts.values()):
            a5v2 = S("NOT SUPPORTED", ["leakage at the required level is disfavoured for every fragment (validated power, or no source)"])
        else:
            a5v2 = S("UNKNOWN", [f"slot {s}: {v}" for s, v in sts.items()])
        a5_out = dict(a5v2, proposition="adjacent-channel audio leakage accounts for the selected fragments",
                      rule=v2["version"], v1_1=a5["v1_1"]["status"], as_declared_v1=a5["status"],
                      per_fragment={s: {r: v2["roles"][r]["slots"][s] for r in ("RX-A", "RX-B")} for s in sts})
    else:
        a5_out = dict(a5["v1_1"], proposition="adjacent-channel audio leakage accounts for the selected fragments",
                      rule="adjacent_channel_test/1.1", as_declared_v1=a5["status"])
    return {"fragment_classes": classes, "questions_m1_1": {"Q1": q1, "Q6": q6, "A5_adjacent_channel": a5_out},
            "contradictions": contradictions,
            "adjacent_channel": {"version": (adjacent or {}).get("version"), "fragments": adj} if adjacent else None,
            "evidence_matrix": evidence_matrix(event, d, q1, q6, classes, health_rules),
            "aggregation_versions": {"questions": "m1/1 (unchanged)", "questions_m1_1": "m1.1/1"}}


def evidence_matrix(event, d, q1, q6, classes, health_rules):
    """Delta Index foundation (UNSCORED): three separate dimensions; every contribution names its root cause
    (correlation group) and is counted once per group, so one equipment or playback defect never appears as two
    independent confirmations."""
    rh_slots = (health_rules or {}).get("slots", {})
    unusual, quality, groups = [], [], {}
    for f in event["fragments"]:
        s = f["slot"]
        c = (f["rf"].get("vpr_calibrated") or {})
        z = (c.get("thresholds") or {}).get("z")
        if z:
            unusual.append({"slot": s, "z": z, "change_db": c.get("change_db"), "group": f"rf:slot{s}"})
        for role in ("RX-A", "RX-B"):
            for fl in (rh_slots.get(str(s), {}).get(role) or {}).get("flags", []):
                g = fl[2]
                if g not in groups:
                    groups[g] = {"group": g, "class": fl[0], "first_seen": {"slot": s, "rx": role, "reason": fl[1]}, "also_triggers": []}
                else:
                    groups[g]["also_triggers"].append({"slot": s, "rx": role, "reason": fl[1]})
    au = d.get("audio_statement", {})
    groups["playback:L3/L4"] = {"group": "playback:L3/L4", "class": "UNKNOWN", "first_seen": {"reason": "; ".join(au.get("unknown", []))},
                                "also_triggers": ["any CFCD/SIAD-type finding resting on playback timing shares this group"]}
    quality = {"fragment_health": {s: v.get("health_class") for s, v in classes.items()},
               "availability": {q: v["answerable"] for q, v in d.get("availability", {}).items()},
               "root_cause_groups": list(groups.values())}
    expl = {k: v.get("status") for k, v in d.get("false_positive_assessments", {}).items()}
    expl["Q1 (m1.1/1)"] = q1["status"]; expl["Q6 (receiver_health_rules/1)"] = q6["status"]
    return {"status": "UNSCORED", "note": "no weights or score until validated against controlled data",
            "measured_unusualness": unusual, "evidence_quality": quality, "ordinary_explanations": expl,
            "counting_rule": "one contribution per correlation group (root cause); receiver faults and playback defects are "
                             "evidence-quality findings, never corroboration of a voice interaction"}


def _build_v1(session, event, demod_validation, sim=None, health_info=None, derived=None):
    validated = (demod_validation or {}).get("verdict") == "VALIDATED"
    hs = (health_info or {}).get("flagged_slots") if health_info else None
    inputs = [(f["slot"], availability.fragment_inputs(f, session, validated, hs)) for f in event["fragments"]]
    avail = availability.per_question(inputs)
    by = {f["slot"]: f for f in event["fragments"]}
    sims = (sim or {}).get("slots", {})
    q = {}

    def insufficient(qn):
        return S("INSUFFICIENT DATA", [f"slot {m['slot']}: {m['input']}: {m['reason']}" for m in avail[qn]["missing"]]
                 or ["no deciding fragment in the selection"], proposition=PROPOSITIONS[qn])

    # Q1 cross-receiver audio correspondence
    if not avail["Q1"]["answerable"]:
        q["Q1"] = insufficient("Q1")
    else:
        st = {s: (sims.get(s) or {}).get("status", "INSUFFICIENT DATA") for s in avail["Q1"]["deciding_slots"]}
        if any(v == "INSUFFICIENT DATA" for v in st.values()):
            q["Q1"] = S("INSUFFICIENT DATA", [f"slot {s}: no RX-B comparison" for s, v in st.items() if v == "INSUFFICIENT DATA"])
        elif all(v == "SUPPORTED" for v in st.values()):
            q["Q1"] = S("SUPPORTED", [f"every deciding fragment corresponds (rule {sim['version']})"])
        elif any(v == "NOT SUPPORTED" for v in st.values()):
            q["Q1"] = S("NOT SUPPORTED", [f"slot {s}: {v}" for s, v in st.items() if v != "SUPPORTED"])
        else:
            q["Q1"] = S("UNKNOWN", [f"slot {s}: {v}" for s, v in st.items() if v != "SUPPORTED"])
        q["Q1"]["per_slot"] = {s: sims.get(s) for s in avail["Q1"]["deciding_slots"]}
        q["Q1"]["proposition"] = PROPOSITIONS["Q1"]
    # Q2 ordinary broadcast consistency (baseline class + Q1)
    if not avail["Q2"]["answerable"]:
        q["Q2"] = insufficient("Q2")
    else:
        cls = {s: _cal(by[s]).get("baseline_class") for s in avail["Q2"]["deciding_slots"]}
        quiet_voice = [s for s, c in cls.items() if c == "QUIET" and by[s].get("vad_rx_a") == "VOICE_LIKE"]
        if quiet_voice:
            q["Q2"] = S("NOT SUPPORTED", [f"slot {s}: voice-like audio on a BES-QUIET channel" for s in quiet_voice])
        elif q["Q1"]["status"] == "SUPPORTED" and all(c in ("OCCUPIED", "UNCERTAIN") for c in cls.values()):
            q["Q2"] = S("SUPPORTED", ["every fragment is on a BES OCCUPIED/UNCERTAIN channel and present on both receivers"])
        else:
            q["Q2"] = S("UNKNOWN", [f"baseline classes {cls}; Q1 {q['Q1']['status']}"])
        q["Q2"]["proposition"] = PROPOSITIONS["Q2"]
    # Q3-Q5 RF (calibrated layer, unchanged rules: |z| >= 4 and |change| >= 3 dB)
    for qn, test in (("Q3", lambda f: abs(_z(f, "AB") or 0) >= 4 and abs(_chg(f, "AB") or 0) >= 3),
                     ("Q4", lambda f: all(abs(_z(f, k) or 0) >= 4 and abs(_chg(f, k) or 0) >= 3 for k in ("A", "B"))
                      and (_chg(f, "A") or 0) * (_chg(f, "B") or 0) > 0),
                     ("Q5", lambda f: any(abs(_z(f, k) or 0) >= 4 and abs(_chg(f, k) or 0) >= 3 for k in ("A", "B", "cA", "cB")))):
        if not avail[qn]["answerable"]:
            q[qn] = insufficient(qn)
            continue
        hits = [s for s in avail[qn]["deciding_slots"] if test(by[s])]
        q[qn] = S("SUPPORTED" if hits else "NOT SUPPORTED",
                  [f"slots meeting the rule: {hits}"] if hits else ["no fragment meets |z| >= 4 and |change| >= 3 dB (vpr_calibration/1)"],
                  proposition=PROPOSITIONS[qn],
                  per_slot={s: {"z": (_cal(by[s]).get("thresholds") or {}).get("z"), "change_db": _cal(by[s]).get("change_db")}
                            for s in avail[qn]["deciding_slots"]})
    # Q6 interference / malfunction
    if not avail["Q6"]["answerable"]:
        q["Q6"] = insufficient("Q6")
    else:
        signs = []
        for s in avail["Q6"]["deciding_slots"]:
            for role in ("RX-A", "RX-B"):
                t = by[s]["receivers"][role]["tuning"] or {}
                ts, pll = t.get("tuner_state") or {}, t.get("pll") or {}
                if ts.get("status_read_r4_raw") == 0xFF or ts.get("div_num") not in (4, None) or pll.get("retry") or pll.get("status") != "LOCKED":
                    signs.append(f"slot {s} {role}: tuner state r4={ts.get('status_read_r4_raw')} div_num={ts.get('div_num')} pll={pll}")
            signs += [f"slot {s}: {x}" for x in (hs or {}).get(s, [])]
        acq = session.manifest.get("loss_accounting") or {}
        q["Q6"] = S("SUPPORTED" if signs else "NOT SUPPORTED", signs or ["no tuner anomaly, PLL retry or DH-1/DH-2 flag in the deciding slots"],
                    proposition=PROPOSITIONS["Q6"], acquisition=acq.get("acquisition"))
    # Q7 timing association
    q["Q7"] = S("SUPPORTED" if avail["Q7"]["answerable"] else "INSUFFICIENT DATA",
                ["recorded audio (L2) -> slot and RX-A bytes exact through audio_index.jsonl; bytes -> time +-1 USB transfer (about 16 ms)"]
                if avail["Q7"]["answerable"] else [m["reason"] for m in avail["Q7"]["missing"]],
                proposition=PROPOSITIONS["Q7"],
                heard_time=S("INSUFFICIENT DATA", ["accepted positions (L3) and presentation timing (L4) were not recorded"]))
    # Q8 alternatives register
    reg = {
        "concatenated broadcast fragments (the sweep itself)": "SUPPORTED" if event["n_slots"] >= 2 else "UNTESTED",
        "single-station speech within one fragment": "SUPPORTED" if q.get("Q2", {}).get("status") == "SUPPORTED" else "UNTESTED",
        "co-channel / DX station (RDS)": "UNTESTED",
        "propagation / fading change": "WEAKENED" if q["Q3"]["status"] == "NOT SUPPORTED" and q["Q4"]["status"] == "NOT SUPPORTED" else "UNTESTED",
        "receiver or chain artefact": "SUPPORTED" if q["Q6"]["status"] == "SUPPORTED" else ("WEAKENED" if q["Q6"]["status"] == "NOT SUPPORTED" else "UNTESTED"),
        "local electrical interference": "UNTESTED",
        "audio processing artefact (mute edges, warm-up, dropped samples)": "UNTESTED",
        "timing mis-association": "WEAKENED" if q["Q7"]["status"] == "SUPPORTED" else "UNTESTED",
    }
    q["Q8"] = S("UNKNOWN", ["see register: SUPPORTED / WEAKENED / UNTESTED per mechanism"], proposition=PROPOSITIONS["Q8"], register=reg)
    fp = _assessments(session, event, q, inputs)
    au = session.manifest.get("audio") or {}
    statement = {"level": "L2", "meaning": schemas.AUDIO_LEVELS["L2"],
                 "unknown": [f"L3: {au.get('samples_dropped_at_output')} submitted samples not accepted at unknown positions",
                             f"L4: presentation timing not measured; {au.get('output_underruns')} output underrun(s), "
                             f"{au.get('output_routing_changes')} routing change(s) recorded"]}
    return {"schema": "response_dossier/1", "definitions_sha256": schemas.DEFINITIONS_SHA256, "tool": schemas.VERSION,
            "event": event, "fragment_inputs": {s: inp for s, inp in inputs}, "availability": avail, "questions": q,
            "false_positive_assessments": fp, "audio_statement": statement,
            "demodulator_validation": {k: demod_validation.get(k) for k in ("version", "verdict", "runs_compared", "runs_passed", "max_abs_lsb_overall")} if demod_validation else None,
            "receiver_health": {k: v for k, v in (health_info or {}).items() if k != "flagged_slots"} if health_info else None,
            "derived": derived or [],
            "limitations": ["VAD classes are not speech recognition; no word is recognised", "RDS/station identity not implemented in M1",
                            "RX-B attribution follows the recorded timeline rule (live race measured on RX-A in the derivation record)",
                            "similarity rule m1/1 is provisional and not validated against controlled data",
                            "no statement about the physical origin of any signal is made"]}


def _assessments(session, event, q, inputs):
    a = {}
    a["1 known broadcast content"] = dict(q.get("Q2", S("INSUFFICIENT DATA", ["no audio"])))
    a["2 station identification"] = S("UNKNOWN", ["not implemented in M1 (RDS / pilot need IQ-based analysis)"], untested=True)
    a["3 multipath and fading"] = S("UNKNOWN", ["no multipath model yet (bes_ext/1); calibrated spreads only"], untested=True)
    a["4 common-mode RF changes"] = dict(q["Q4"])
    groups = [f["rf"]["vpr_calibrated"].get("group") for f in event["fragments"] if f["rf"]["vpr_calibrated"]]
    a["5 adjacent-channel interference"] = S("UNKNOWN", [f"calibration groups touching the fragments: {[g for g in groups if g]}"
                                                        if any(groups) else "no adjacent-channel group recorded"], untested=True)
    a["6 receiver health"] = dict(q["Q6"])
    a["7 sweep timing"] = S("SUPPORTED" if event["n_slots"] >= 2 else "NOT SUPPORTED",
                            [f"the selection spans {event['n_slots']} sweep steps ({event['frequencies_hz']}) with "
                             f"{sum(f['audio']['muted_samples'] for f in event['fragments'])} muted retune samples"])
    au = session.manifest.get("audio") or {}
    a["8 demodulator and playback artefacts"] = S("UNKNOWN", [f"warm-up zeros after every retune (10 samples); "
                                                             f"{au.get('samples_dropped_at_output')} samples not accepted at unknown positions; "
                                                             f"{au.get('output_underruns')} underrun(s)"])
    an = session.manifest.get("analysis") or {}
    a["9 baseline compatibility"] = S("SUPPORTED" if an.get("baseline_ref") and not an.get("incompatibilities") else "INSUFFICIENT DATA",
                                      [f"baseline {an.get('baseline_ref')}, age {an.get('baseline_age_hours')} h, incompatibilities {an.get('incompatibilities')}"])
    a["10 cross-receiver audio correspondence"] = dict(q["Q1"])
    miss = sorted({k for _, inp in inputs for k, (st, _) in inp.items() if st != "AVAILABLE"})
    a["11 measurement completeness"] = S("INSUFFICIENT DATA" if miss else "SUPPORTED", [f"missing inputs: {miss}"] if miss else ["complete"])
    a["12 alternative explanations not yet tested"] = S("UNKNOWN", [k for k, v in q["Q8"]["register"].items() if v == "UNTESTED"])
    return a


def write_sealed(out_dir, name, obj):
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, name)
    with open(p, "x", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, default=str)
    return p


def seal_dir(out_dir):
    covers = {}
    for root, _, files in os.walk(out_dir):
        for fn in sorted(files):
            if fn == "dossier_seal.json":
                continue
            p = os.path.join(root, fn)
            covers[os.path.relpath(p, out_dir).replace(os.sep, "/")] = {"bytes": os.path.getsize(p), "sha256": sha256_file(p)}
    with open(os.path.join(out_dir, "dossier_seal.json"), "x", encoding="utf-8") as f:
        json.dump({"schema": "dossier_seal/1", "covers": covers, "rule": "recompute to verify"}, f, indent=1)
    return covers
