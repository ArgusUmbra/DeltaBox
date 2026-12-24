"""Evidence availability per fragment and per question.  A question is answerable only when every fragment that
decides it has the inputs; otherwise it is INSUFFICIENT DATA with the exact missing inputs.  Nothing is inferred."""
WARMUP_OUTPUTS = 10


def fragment_inputs(f, session, demod_validated, health_slots):
    """{input: (AVAILABLE|MISSING, reason)} for one fragment"""
    out = {}
    a = f["audio"]
    out["l2_audio"] = ("AVAILABLE", None) if a["valid_samples"] > 0 else ("MISSING", "no valid (demodulated) audio of this slot inside the selection")
    au = session.manifest.get("audio") or {}
    dropped, under = au.get("samples_dropped_at_output"), au.get("output_underruns")
    out["l3_accepted_positions"] = ("MISSING", f"{dropped} submitted samples not accepted at unknown positions; no playback ledger") \
        if dropped else ("MISSING", "no playback ledger: accepted positions not recorded (none reported dropped)")
    out["l4_presentation"] = ("MISSING", f"presentation time not measured; {under} output underrun(s) recorded")
    for role in ("RX-A", "RX-B"):
        t = f["receivers"][role]["tuning"]
        ok = t is not None and t.get("status") == "OK" and t.get("rc") == 0 and t.get("planned_hz") == t.get("requested_hz") == t.get("readback_hz")
        out[f"tuning_{role}"] = ("AVAILABLE", None) if ok else ("MISSING", "no OK timeline row with planned = requested = readback")
        out[f"telemetry_{role}"] = ("AVAILABLE", None) if t and (t.get("tuner_state") or {}).get("div_num") is not None \
            else ("MISSING", "no tuner telemetry")
    d = f["rf"]["dual_slot"]
    out["dual_rf"] = ("AVAILABLE", None) if d and d.get("shared_valid") and min(d.get("a_blocks", 0), d.get("b_blocks", 0)) >= 3 \
        else ("MISSING", "no shared-valid dual slot with >= 3 complete blocks per receiver")
    c = f["rf"]["vpr_calibrated"]
    out["baseline"] = ("AVAILABLE", None) if c and c.get("baseline") and c.get("baseline_class") not in (None, "INSUFFICIENT") \
        else ("MISSING", "no compatible baseline comparison for this frequency")
    out["iq_RX-A"] = ("AVAILABLE", None) if f["iq"]["RX-A"]["inside"] else ("MISSING", "slot valid bytes outside the recorded RX-A IQ window")
    out["iq_RX-B"] = ("AVAILABLE", None) if f["iq"]["RX-B"]["inside"] else ("MISSING", "slot valid bytes outside the recorded RX-B IQ window")
    out["demodulator_validated"] = ("AVAILABLE", None) if demod_validated else ("MISSING", "Python demodulator not validated on this session")
    h = health_slots
    out["receiver_health"] = ("AVAILABLE", None) if h is not None else ("MISSING", "receiver-health assessment not evaluable")
    return out


QUESTION_INPUTS = {
    "Q1": ["l2_audio", "iq_RX-B", "demodulator_validated"],
    "Q2": ["l2_audio", "baseline"],
    "Q3": ["dual_rf", "baseline"],
    "Q4": ["dual_rf", "baseline"],
    "Q5": ["dual_rf", "baseline"],
    "Q6": ["telemetry_RX-A", "telemetry_RX-B", "receiver_health"],
    "Q7": ["l2_audio", "tuning_RX-A"],
    "Q8": [],
}


AUDIO_QUESTIONS = ("Q1", "Q2", "Q7")      # decided only by fragments that carry recorded (valid) audio


def per_question(fragments_inputs):
    """{Q: {answerable, missing: [{slot, input, reason}]}} over the deciding fragments.  For audio questions only the
    fragments that carry valid audio decide; for RF and health questions every fragment decides."""
    res = {}
    for q, need in QUESTION_INPUTS.items():
        missing = []
        for slot, inp in fragments_inputs:
            if q in AUDIO_QUESTIONS and inp["l2_audio"][0] != "AVAILABLE":
                continue                          # a fully muted fragment carries no audio to decide on
            for k in need:
                if inp[k][0] != "AVAILABLE":
                    missing.append({"slot": slot, "input": k, "reason": inp[k][1]})
        deciding = [s for s, inp in fragments_inputs if not (q in AUDIO_QUESTIONS and inp["l2_audio"][0] != "AVAILABLE")]
        res[q] = {"answerable": bool(deciding) and not missing, "deciding_slots": deciding, "missing": missing}
    return res
