"""fragment_class/1 (M1.1): classify each fragment BEFORE any audio comparison, from independent measurements only
(never from a similarity score).

  BROADCAST_BEARING  BES class OCCUPIED and the channel is not empty now (not both receivers <= 3 dB centre over floor),
                     or centre-over-floor >= 10 dB on both receivers now
  NOISE_ONLY         BES class QUIET, centre-over-floor <= 3 dB on both receivers now, RX-A audio NOT_VOICE_LIKE or SILENT
  INDETERMINATE      everything else (including missing measurements), always with the reason

Thresholds are the existing bes_rules/1 values (occupied_center_over_floor_median_db 10, quiet_center_over_floor_p90_db
3); nothing is tuned here.  "Now" = this session's slot measurement (vpr_calibrated measurements of the slot)."""
VERSION = "fragment_class/1"
OCCUPIED_DB = 10.0           # bes_rules/1 occupied_center_over_floor_median_db
QUIET_DB = 3.0               # bes_rules/1 quiet_center_over_floor_p90_db
QUIET_AUDIO = ("NOT_VOICE_LIKE", "SILENT")


def classify(fragment):
    cal = fragment["rf"].get("vpr_calibrated") or {}
    m = cal.get("measurements") or {}
    bes = cal.get("baseline_class")
    ca, cb = m.get("a_center_over_floor_db"), m.get("b_center_over_floor_db")
    vad = fragment.get("vad_rx_a")
    inputs = {"bes_class": bes, "centre_over_floor_db": {"A": ca, "B": cb}, "vad_rx_a": vad,
              "source": "vpr_calibrated.jsonl measurements (this session) + baseline class"}
    if bes is None or ca is None or cb is None:
        return {"class": "INDETERMINATE", "reasons": ["missing baseline class or current centre-over-floor measurement"], "inputs": inputs, "version": VERSION}
    empty_now = ca <= QUIET_DB and cb <= QUIET_DB
    strong_now = ca >= OCCUPIED_DB and cb >= OCCUPIED_DB
    if (bes == "OCCUPIED" and not empty_now) or strong_now:
        why = ["BES OCCUPIED and the channel carries energy now"] if bes == "OCCUPIED" and not empty_now else []
        if strong_now:
            why.append(f"centre-over-floor >= {OCCUPIED_DB} dB on both receivers now")
        return {"class": "BROADCAST_BEARING", "reasons": why, "inputs": inputs, "version": VERSION}
    if bes == "QUIET" and empty_now and vad in QUIET_AUDIO:
        return {"class": "NOISE_ONLY", "reasons": [f"BES QUIET, centre-over-floor <= {QUIET_DB} dB on both receivers now, RX-A audio {vad}"],
                "inputs": inputs, "version": VERSION}
    why = []
    if bes == "OCCUPIED" and empty_now:
        why.append("BES OCCUPIED but no channel-centre energy on either receiver now")
    elif bes == "QUIET" and not empty_now:
        why.append("BES QUIET but channel-centre energy now on at least one receiver")
    elif bes == "QUIET":
        why.append(f"BES QUIET and empty now, but RX-A audio is {vad}")
    else:
        why.append(f"BES class {bes} with centre-over-floor A {ca} / B {cb} dB: neither rule applies")
    return {"class": "INDETERMINATE", "reasons": why, "inputs": inputs, "version": VERSION}
