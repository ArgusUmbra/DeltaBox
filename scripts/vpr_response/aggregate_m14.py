"""aggregation m1.4/1 (011A-M1.4): Q1 and the contradiction analysis on fragment_class/2 (RF occupancy), beside the
m1/1 and m1.1/1 results, which stay as they are.

Per fragment with audio, in this order (each fragment lands in exactly one group):
  excluded_receiver_health   receiver_health_rules/1 slot class ACQUISITION_INVALID, RECEIVER_FAULT or INSUFFICIENT_DATA:
                             an equipment finding, never an environmental one, never corroboration
  occupancy_unavailable      no fragment_class/2 record (no IQ for the slot): evidence availability, not a result
  excluded_acquisition       fragment_class/2 ACQUISITION_INVALID (no usable receiver)
  broadcast_like             BROADCAST_BEARING: broadcast-like characteristics; the source is NOT verified
  occupied_unidentified      RF_OCCUPIED_UNIDENTIFIED (sub-labels: shared_rf_only, differential = one receiver)
  noise_only                 NOISE_ONLY
  indeterminate              INDETERMINATE
Q1 (proposition unchanged: both receivers captured corresponding audio):
  decided on broadcast_like fragments with the m1.1/1 rule (all SUPPORTED -> SUPPORTED; any NOT SUPPORTED -> NOT
  SUPPORTED; any missing comparison -> INSUFFICIENT DATA; otherwise UNKNOWN); INSUFFICIENT DATA without one.  Any
  occupied_unidentified, indeterminate or occupancy_unavailable fragment caps a decided status at UNKNOWN (unresolved,
  with the reason).  SUPPORTED here means "consistent with reception of broadcast-like RF", never a confirmed source.
Contradiction: a healthy NOISE_ONLY fragment (no RF found on any usable receiver, no shared RF) whose audio corresponds
  across receivers.  An occupied_unidentified fragment whose audio corresponds is NOT a contradiction (an RF signal is
  there to carry it) and NOT a corroborated voice response: shared RF alone never corroborates anything.
Evidence matrix (UNSCORED): audio similarity, shared IQ coherence and broadcast characteristics of one slot measure the
  same common content and form one correlation group (common_content:slot); receiver-health flags keep their own groups;
  the calibrated RF change keeps rf:slot.  One contribution per group.
Statements: every status is reported with the proposition it answers, never as a bare SUPPORTED.  Per fragment and for
  the event: receiver health, RF occupancy, shared reception, broadcast-like characteristics, cross-receiver audio
  correspondence, source identity (always NOT VERIFIED here) and apparent intelligent voice response (always NOT
  ESTABLISHED here: nothing in m1.4/1 can establish one)."""
VERSION = "m1.4/1"
BAD_HEALTH = ("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA")
PROPOSITION_Q1 = "both receivers captured corresponding audio in the selected fragments"
GOOD_HEALTH = ("HEALTHY", "HEALTHY_WITH_RF_CHANGE")
P = {"receiver_health": "both receivers healthy (receiver_health_rules/1)",
     "rf_occupancy": "RF present in the channel (fragment_class/2)",
     "shared_reception": "both receivers received common RF (IQ coherence)",
     "broadcast_characteristics": "broadcast-like RF characteristics observed (pilot, digital sideband, strong carrier)",
     "audio_correspondence": "both receivers captured corresponding audio",
     "source_identity": "the transmitting source is identified",
     "voice_response": "an apparent intelligent voice response"}


def _st(key, status, why=""):
    return {"proposition": P[key], "status": status, "label": f"{P[key]}: {status}" + (f" ({why})" if why else "")}


def fragment_statements(health, o, sim_status):
    hs = ("INSUFFICIENT DATA" if health is None else "SUPPORTED" if health in GOOD_HEALTH else
          "NOT SUPPORTED" if health in BAD_HEALTH else "UNKNOWN")
    if o is None:
        occ = sh = bc = ("INSUFFICIENT DATA", "no fragment_class/2 record")
    else:
        rf = o.get("rf_occupied")
        occ = ({True: "SUPPORTED", False: "NOT SUPPORTED"}.get(rf, "UNKNOWN"), o["class"])
        sh = ({True: "SUPPORTED", False: "NOT SUPPORTED"}.get(o.get("shared_rf"), "UNKNOWN"),
              "" if o.get("shared_rf") is not None else "alignment failed or not measured")
        kinds = sorted({c["kind"] for c in o.get("broadcast_characteristics") or []})
        if kinds:
            bc = ("SUPPORTED", ", ".join(kinds))
        elif o["class"] in ("NOISE_ONLY", "RF_OCCUPIED_UNIDENTIFIED"):
            bc = ("NOT SUPPORTED", "")
        else:
            bc = ("UNKNOWN", o["class"])
    return {"receiver_health": _st("receiver_health", hs, health or "not evaluated"),
            "rf_occupancy": _st("rf_occupancy", *occ), "shared_reception": _st("shared_reception", *sh),
            "broadcast_characteristics": _st("broadcast_characteristics", *bc),
            "audio_correspondence": _st("audio_correspondence", sim_status),
            "source_identity": _st("source_identity", "NOT VERIFIED"),
            "voice_response": _st("voice_response", "NOT ESTABLISHED")}


def event_statements(per, q1):
    def agg(key):
        sts = [x["statements"][key]["status"] for x in per.values()]
        if not sts:
            return "INSUFFICIENT DATA"
        if all(v == sts[0] for v in sts):
            return sts[0]
        return "MIXED: " + ", ".join(f"slot {s} {x['statements'][key]['status']}" for s, x in per.items())
    out = {k: _st(k, agg(k)) for k in ("receiver_health", "rf_occupancy", "shared_reception", "broadcast_characteristics")}
    out["audio_correspondence"] = {
        "proposition": P["audio_correspondence"] + " (fragments with broadcast-like characteristics)",
        "status": q1["status"],
        "label": f"{P['audio_correspondence']} (fragments with broadcast-like characteristics): {q1['status']}"}
    out["source_identity"] = _st("source_identity", "NOT VERIFIED")
    out["voice_response"] = _st("voice_response", "NOT ESTABLISHED")
    return out


def _S(status, reasons, **kw):
    return dict({"status": status, "reasons": reasons}, **kw)


def _occ(occupancy, s):
    sl = (occupancy or {}).get("slots") or {}
    return sl.get(s) if s in sl else sl.get(str(s))


def group_of(health, o):
    if health in BAD_HEALTH:
        return "excluded_receiver_health"
    if o is None:
        return "occupancy_unavailable"
    return {"ACQUISITION_INVALID": "excluded_acquisition", "BROADCAST_BEARING": "broadcast_like",
            "RF_OCCUPIED_UNIDENTIFIED": "occupied_unidentified", "NOISE_ONLY": "noise_only",
            "INDETERMINATE": "indeterminate"}[o["class"]]


def layers(event, d, sim, health_rules, occupancy):
    sims = (sim or {}).get("slots", {})
    rh = (health_rules or {}).get("slots", {})
    avail = d.get("availability", {}).get("Q1", {})
    groups = {k: [] for k in ("excluded_receiver_health", "occupancy_unavailable", "excluded_acquisition", "broadcast_like",
                              "occupied_unidentified", "noise_only", "indeterminate")}
    per = {}
    for f in event["fragments"]:
        if f["audio"]["valid_samples"] <= 0:
            continue
        s = f["slot"]
        health = (rh.get(str(s)) or {}).get("slot_class") if health_rules else None
        o = _occ(occupancy, s)
        r = sims.get(s) or {}
        g = group_of(health, o)
        sh = (o or {}).get("shared_rf_record") or {}
        item = {"slot": s, "group": g, "health": health, "similarity_status": r.get("status", "INSUFFICIENT DATA"),
                "score": r.get("score"), "fragment_class_v2": (o or {}).get("class"),
                "rf_occupied": (o or {}).get("rf_occupied"), "shared_rf": (o or {}).get("shared_rf"),
                "broadcast_characteristics": (o or {}).get("broadcast_characteristics", []),
                "source_identity": ((o or {}).get("source_identity") or {}).get("status", "NOT VERIFIED"),
                "labels": [], "timing": {"audio_alignment_uncertainty": r.get("alignment_uncertainty_ms"),
                                         "audio_lag_difference_ms": r.get("lag_difference_ms"),
                                         "iq_alignment_ok": sh.get("alignment_ok"), "iq_lag_samples": sh.get("lag"),
                                         "iq_df_hz": sh.get("df_hz")}}
        item["statements"] = fragment_statements(health, o, item["similarity_status"])
        if g == "occupied_unidentified":
            if o.get("shared_rf") and not o.get("occupied_receivers"):
                item["labels"].append("shared_rf_only")
            if o.get("single_receiver"):
                item["labels"].append("differential (one receiver)")
        groups[g].append(item)
        per[s] = item
    broad = groups["broadcast_like"]
    if not broad:
        q1b = _S("INSUFFICIENT DATA", ["no healthy fragment with broadcast-like characteristics and audio in the selection"])
    elif any(x["similarity_status"] == "INSUFFICIENT DATA" for x in broad):
        q1b = _S("INSUFFICIENT DATA", [f"slot {x['slot']}: no RX-B comparison" for x in broad if x["similarity_status"] == "INSUFFICIENT DATA"])
    elif all(x["similarity_status"] == "SUPPORTED" for x in broad):
        q1b = _S("SUPPORTED", ["every healthy broadcast-like fragment corresponds across receivers (source not verified)"])
    elif any(x["similarity_status"] == "NOT SUPPORTED" for x in broad):
        q1b = _S("NOT SUPPORTED", [f"slot {x['slot']}: {x['similarity_status']}" for x in broad if x["similarity_status"] != "SUPPORTED"])
    else:
        q1b = _S("UNKNOWN", [f"slot {x['slot']}: {x['similarity_status']}" for x in broad if x["similarity_status"] != "SUPPORTED"])
    status, reasons = q1b["status"], list(q1b["reasons"])
    for g, why in (("occupied_unidentified", "RF present but unidentified"), ("indeterminate", "occupancy INDETERMINATE"),
                   ("occupancy_unavailable", "no fragment_class/2 record (evidence not available)")):
        if groups[g]:
            if status != "INSUFFICIENT DATA":
                status = "UNKNOWN"
            reasons.append(f"{len(groups[g])} fragment(s) unresolved, {why}: {[x['slot'] for x in groups[g]]}")
    for g, why in (("excluded_receiver_health", "receiver health (equipment)"), ("excluded_acquisition", "no usable receiver")):
        if groups[g]:
            reasons.append(f"excluded, {why}: {[x['slot'] for x in groups[g]]}")
    contradictions = [dict(x, why="NOISE_ONLY on fragment_class/2 (no RF on any usable receiver, no shared RF) yet the audio "
                                  "corresponds across receivers: investigate (local interference below the occupancy "
                                  "limits, an RF signal outside the tested structures, or a measurement fault)")
                      for x in groups["noise_only"] if x["similarity_status"] == "SUPPORTED"]
    if contradictions:
        reasons.append(f"CONTRADICTION(S): {[x['slot'] for x in contradictions]} (see contradictions_m1_4)")
    shared_explained = [x["slot"] for x in groups["occupied_unidentified"] if x["similarity_status"] == "SUPPORTED"]
    q1 = _S(status, reasons, aggregation=VERSION, proposition=PROPOSITION_Q1, broadcast=q1b, source_verified=False,
            label=f"{PROPOSITION_Q1} (fragments with broadcast-like characteristics): {status}; source identity: NOT "
                  f"VERIFIED; apparent intelligent voice response: NOT ESTABLISHED",
            groups={g: [x["slot"] for x in v] for g, v in groups.items()},
            correspondence_carried_by_unidentified_rf=shared_explained,
            noise_expectation={"met": [x["slot"] for x in groups["noise_only"] if x["similarity_status"] in ("NOT SUPPORTED", "UNKNOWN")],
                               "contradicted": [x["slot"] for x in contradictions],
                               "not_evaluable": [x["slot"] for x in groups["noise_only"] if x["similarity_status"] == "INSUFFICIENT DATA"]},
            availability={"answerable_m1": avail.get("answerable"), "missing": avail.get("missing", [])})
    return {"questions_m1_4": {"Q1": q1}, "statements_m1_4": event_statements(per, q1),
            "contradictions_m1_4": contradictions, "fragment_evidence_m1_4": per,
            "evidence_matrix_m1_4": evidence_matrix(event, per, contradictions, health_rules)}


def evidence_matrix(event, per, contradictions, health_rules):
    rh = (health_rules or {}).get("slots", {})
    common, unusual, eq = {}, [], {}
    for s, x in per.items():
        common[f"common_content:slot{s}"] = {
            "measurements": {"audio_similarity": x["similarity_status"], "shared_iq_coherence": x["shared_rf"],
                             "broadcast_characteristics": [c["kind"] for c in x["broadcast_characteristics"]]},
            "counted_as": "one group (the same common content measured three ways)"}
    for c in contradictions:
        unusual.append({"slot": c["slot"], "group": f"common_content:slot{c['slot']}", "finding": "NOISE_ONLY contradiction"})
    for f in event["fragments"]:
        z = ((f["rf"].get("vpr_calibrated") or {}).get("thresholds") or {}).get("z")
        if z:
            unusual.append({"slot": f["slot"], "group": f"rf:slot{f['slot']}", "finding": "calibrated RF change", "z": z})
        for role in ("RX-A", "RX-B"):
            for fl in ((rh.get(str(f["slot"])) or {}).get(role) or {}).get("flags", []):
                eq.setdefault(fl[2], {"group": fl[2], "class": fl[0], "triggers": []})["triggers"].append(
                    {"slot": f["slot"], "rx": role, "reason": fl[1]})
    return {"status": "UNSCORED", "version": VERSION, "note": "no weights or score until validated against control data",
            "measured_unusualness": unusual, "common_content_groups": common,
            "equipment_groups": list(eq.values()),
            "counting_rule": "one contribution per correlation group; equipment findings are evidence quality, never "
                             "corroboration; unidentified or shared RF is occupancy, not unusualness"}
