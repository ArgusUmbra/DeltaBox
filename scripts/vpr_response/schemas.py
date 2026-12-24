"""Versioned formats of 011A-M1 (definitions identified by the SHA-256 of their canonical JSON)."""
import hashlib
import json

STATUSES = ("SUPPORTED", "NOT SUPPORTED", "UNKNOWN", "INSUFFICIENT DATA")
AUDIO_LEVELS = {
    "L1": "generated PCM (demodulator output, float); not stored by the app",
    "L2": "submitted PCM: the 16-bit samples offered to playback (audio_A.s16le)",
    "L3": "accepted PCM: the samples the playback system took (per-write ledger; totals only in existing sessions)",
    "L4": "presented audio: when and how accepted samples reached the listener (not measured in existing sessions)",
}

DEFINITIONS = {
    "response_event/1": {
        "purpose": "an operator-selected (or proposed) interval of recorded playback audio and its contributing sweep steps",
        "fields": {
            "event_id": "sha256-derived id of (session seal, level, sample range)",
            "session": "run_id and seal sha256 of the source session",
            "created_by": "OPERATOR_POSTHOC | OPERATOR_MARK | AUTO_PROPOSAL",
            "audio_level": "the level the sample range refers to (L2 for existing sessions)",
            "selection": "{sample_from, sample_to, audio_rate, t_from_s, t_to_s (offsets in the recorded stream)}",
            "operator": "{question_text?, heard_text?, note?}: free text, never parsed",
            "fragments": "list of fragment/1, in stream order, including muted retune gaps",
        },
    },
    "fragment/1": {
        "purpose": "one contributing slot (one frequency) of a selected interval",
        "fields": {
            "slot": "plan slot", "hz": "planned frequency",
            "audio": "{valid_sample_ranges, muted_sample_ranges, valid_samples, muted_samples} within the selection",
            "rx_a_bytes": "RX-A accepted-byte ranges of the valid audio (audio_index)",
            "receivers": "per role: identity (role, usb path, serial) and tuning/telemetry (timeline row)",
            "rf": "dual_slots row (A/B power, A-B, floors, overlap) and the VPR/calibration rows",
            "iq": "per role: whether the slot's valid bytes lie inside the recorded raw-IQ window",
            "availability": "per input: AVAILABLE or MISSING with reason (availability.py)",
        },
    },
    "response_dossier/1": {
        "purpose": "the analysis of one response event: availability, questions, assessments, evidence references",
        "fields": {
            "event": "response_event/1", "availability": "per question status and missing inputs",
            "questions": "Q1..Q8: {status, reasons, evidence}",
            "false_positive_assessments": "the 12 assessments of the design (16.4): {status, reasons, evidence}",
            "audio_statement": "what the recorded audio is (L2) and what is unknown (L3/L4)",
            "derived": "derivation/1 records of every derived file used",
            "evidence": "evidence_ref/1 list",
            "limitations": "free list",
        },
    },
    "evidence_ref/1": {"fields": {"file": "session-relative file name", "sha256": "hash from the session seal",
                                  "range": "bytes / samples / slots / lines covered"}},
    "derivation/1": {
        "purpose": "provenance of any derived (never source-of-record) data",
        "fields": {"kind": "REDEMODULATED | ALIGNED | ENHANCED_FOR_LISTENING | ANALYSIS",
                   "sources": "evidence_ref/1 list", "operations": "ordered list of {op, parameters}",
                   "tool": "module and version", "output": "{file, sha256, bytes}",
                   "validation": "reference to the validation that permits use as evidence (REDEMODULATED only)"},
    },
    "dossier_seal/1": {"fields": {"covers": "{file: {bytes, sha256}} of every analysis output except the seal",
                                  "rule": "recompute to verify"}},
}

# M1.1 (versioned additions; the /1 definitions above are kept exactly as M1 produced its sealed outputs with them)
CREATED_BY = ("OPERATOR_POSTHOC", "OPERATOR_MARK", "AUTO_PROPOSAL", "ANALYST_DEMONSTRATION")
DEFINITIONS_M1_1 = {
    "response_event/1.1": {
        "purpose": "as response_event/1",
        "change": "created_by gains ANALYST_DEMONSTRATION (an analyst-chosen interval, not an operator-reported response); "
                  "M1 (response_event/1) outputs already used this value without the definition listing it",
        "fields": dict(DEFINITIONS["response_event/1"]["fields"], created_by=" | ".join(CREATED_BY)),
    },
    "fragment_class/1": {
        "purpose": "classification of a fragment BEFORE any audio comparison, from independent measurements only",
        "classes": {"BROADCAST_BEARING": "BES OCCUPIED (and not empty now), or channel-centre-over-floor >= 10 dB on both receivers now",
                    "NOISE_ONLY": "BES QUIET and centre-over-floor <= 3 dB on both receivers now and RX-A audio NOT_VOICE_LIKE or SILENT",
                    "INDETERMINATE": "everything else, including missing measurements"},
        "thresholds": "bes_rules/1 occupied_center_over_floor_median_db = 10, quiet_center_over_floor_p90_db = 3 (existing)",
        "never_uses": "similarity scores (no circularity)",
    },
    "adjacent_channel_test/1": {
        "purpose": "independent test of the adjacent-channel leakage explanation for one fragment",
        "method": "from the fragment's own recorded IQ: demodulate the channel centre and the channels offset by +-200 and "
                  "+-400 kHz in the same capture (same samples, same demodulator); compare the centre audio with each "
                  "offset channel's audio (similarity score, lag search +-2 ms); null = centre audio of the fragment against "
                  "offset-channel audio of OTHER fragments (same offsets)",
        "rule": "SUPPORTED when for some offset the score exceeds the 99th percentile of the null; NOT SUPPORTED when every "
                "offset scores at or below the null median; UNKNOWN otherwise; INSUFFICIENT DATA without IQ for the fragment",
        "declared": "before running on any recorded data (M1.1, 2026-11-12)",
    },
    "adjacent_channel_test/1.1": {
        "change": "adj/1 compares the best of several offset scores with a null of single-offset scores (multiple-comparison "
                  "bias: NOT SUPPORTED nearly unreachable). /1.1 builds the null from the same best-of-offsets statistic on "
                  "mismatched fragments; rule thresholds unchanged (null p99 / null median)",
        "declared": "after adj/1 results were seen (all 100 window fragments UNKNOWN), before adj/1.1 was run; adj/1 results kept",
    },
    "response_dossier/1.1": {
        "purpose": "as response_dossier/1 plus the M1.1 layers; every /1 field is kept unchanged",
        "added": {"fragment_classes": "fragment_class/1 per fragment", "adjacent_channel": "adjacent_channel_test/1 per fragment",
                  "questions_m1_1": "Q1 aggregated by fragment class (m1.1/1), Q6 from receiver_health_rules/1",
                  "contradictions": "NOISE_ONLY fragments whose audio corresponds across receivers, never absorbed",
                  "aggregation_versions": "m1/1 (questions) and m1.1/1 (questions_m1_1)"},
    },
}


# M1.3 / M1.4 (versioned additions; the /1 and M1.1 definitions above are unchanged)
DEFINITIONS_M1_4 = {
    "fragment_class/2": {
        "purpose": "RF occupancy of a fragment's channel from its recorded IQ, beside fragment_class/1 (never replacing it)",
        "classes": {"BROADCAST_BEARING": "broadcast-like characteristics observed (stereo pilot, neighbour digital sideband, "
                                         "strong FM-raster carrier); NOT a confirmed source",
                    "RF_OCCUPIED_UNIDENTIFIED": "RF energy, a narrowband line or shared RF present; content not identified",
                    "NOISE_ONLY": "no RF found on any usable receiver and no shared RF",
                    "INDETERMINATE": "evidence between the limits or missing, with the reason",
                    "ACQUISITION_INVALID": "no usable receiver (health or IQ)"},
        "rules": "scripts/vpr_response/occupancy.py module text and RULES (declared before held-out evaluation)",
        "record_schema": "fragment_class_record/2: rf_occupied, shared_rf, broadcast_characteristics, source_identity "
                         "(always NOT VERIFIED) kept separate",
        "never_uses": "cross-receiver demodulated-audio similarity",
    },
    "aggregation m1.4/1": {
        "purpose": "Q1 and contradictions on fragment_class/2; m1/1 and m1.1/1 results kept beside it",
        "rules": "scripts/vpr_response/aggregate_m14.py module text",
        "contradiction": "a healthy fragment_class/2 NOISE_ONLY fragment whose audio corresponds across receivers",
        "never": "shared RF alone corroborates a voice response; receiver-health findings count as environmental",
        "statements": "every status names its proposition: receiver health, RF occupancy, shared reception, broadcast-like "
                      "characteristics, audio correspondence, source identity (NOT VERIFIED), apparent intelligent "
                      "voice response (NOT ESTABLISHED)",
    },
    "response_dossier/1.2": {
        "purpose": "response_dossier/1.1 plus the M1.4 layers when fragment_class/2 is available; every /1.1 field unchanged",
        "added": {"fragment_classes[*].fragment_class_v2": "fragment_class/2 summary beside /1",
                  "questions_m1_4": "Q1 aggregated by fragment_class/2 (m1.4/1)",
                  "statements_m1_4": "event-level statements, each naming its proposition",
                  "contradictions_m1_4": "healthy /2 NOISE_ONLY fragments whose audio corresponds",
                  "fragment_evidence_m1_4": "per fragment: group, occupancy, shared RF, characteristics, source identity, "
                                            "timing uncertainty",
                  "evidence_matrix_m1_4": "UNSCORED; one correlation group per slot's common content"},
    },
}


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


DEFINITIONS_SHA256 = sha256_text(canonical(DEFINITIONS))          # unchanged since M1 (response_event/1 etc.)
DEFINITIONS_M1_1_SHA256 = sha256_text(canonical(DEFINITIONS_M1_1))
DEFINITIONS_M1_4_SHA256 = sha256_text(canonical(DEFINITIONS_M1_4))
VERSION = "vpr_response/0.2-m1.1"                                  # M1 outputs record "vpr_response/0.1-m1"


def status(value, reasons, evidence=None, **extra):
    assert value in STATUSES, value
    out = {"status": value, "reasons": list(reasons), "evidence": list(evidence or [])}
    out.update(extra)
    return out
