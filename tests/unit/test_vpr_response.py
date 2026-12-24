"""011A-M1 offline response dossier (scripts/vpr_response): deterministic synthetic sessions + local-evidence checks.

The synthetic session is built like an M4 session at 256 kS/s (audio 8 kHz): 24 slots of 100 ms, each with a 16 ms
muted retune span and a valid span; occupied slots carry an FM-modulated speech-like signal (different per slot), RX-B
the same modulation 1 ms later with independent noise; quiet slots carry independent noise only.  The recorded RX-A
audio and its index follow the app's process / silence rules (fmref is validated against the Kotlin reference and the
phone separately).  The IQ files stop after slot 19, so slots 20-23 have audio but no IQ."""
import hashlib
import json
import os
import sys

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from vpr_response import availability, dossier, evidence, fmref, rxb_audio, schemas, select, similarity, validate_demod  # noqa: E402
from vpr_response.cli import analyse  # noqa: E402

RATE = 256_000
SLOTS = 24
SB = 51_200                     # bytes per slot (100 ms)
EXCL = 8_192                    # muted retune + settling bytes at each slot start
IQ_SLOTS = 20                   # IQ recorded for slots 0..19 only
QUIET = {3, 9, 15, 21}
DIFF_SLOT, FAULT_SLOT = 6, 7
DELAY = 256                     # RX-B content delay in IQ samples (1 ms)
HZ0 = 88_100_000
LEAK_HZ = 80_000                # offset of the leaking carrier in a leak slot
SYN_DEV = 15_000                # synthetic deviation: at 256 kS/s the 64 kS/s discriminator stage needs < pi per sample


def _message(slot, n, t0):
    t = (np.arange(n) + t0) / RATE
    f0 = 110 + 7 * slot
    env = 0.6 + 0.4 * np.sin(2 * np.pi * (3 + 0.3 * slot) * t)
    m = sum(np.sin(2 * np.pi * f0 * h * t) / h for h in (1, 2, 3)) + 0.5 * np.sin(2 * np.pi * (700 + 60 * slot) * t)
    return 0.35 * env * m


def _iq(slot, rng, delay, leak=()):
    n = SB // 2
    noise = (rng.normal(size=n) + 1j * rng.normal(size=n)) * 0.08
    if slot in leak:                    # empty channel centre, a modulated carrier LEAK_HZ away inside the capture
        m = _message(slot, n, -delay)
        t = np.arange(n) / RATE
        z = 0.7 * np.exp(1j * (2 * np.pi * LEAK_HZ * t + 2 * np.pi * SYN_DEV * np.cumsum(m) / RATE)) + noise
    elif slot in QUIET:
        z = noise * 3
    else:
        m = _message(slot, n, -delay)
        z = 0.7 * np.exp(1j * 2 * np.pi * SYN_DEV * np.cumsum(m) / RATE) + noise
    out = np.empty(2 * n, dtype=np.uint8)
    out[0::2] = np.clip(np.round(127.5 + 127.5 * z.real), 0, 255)
    out[1::2] = np.clip(np.round(127.5 + 127.5 * z.imag), 0, 255)
    return out


def _tl(slot, extra=None):
    start = slot * SB
    r = {"slot": slot, "cycle": 0, "planned_hz": HZ0 + 200_000 * slot, "requested_hz": HZ0 + 200_000 * slot,
         "readback_hz": HZ0 + 200_000 * slot, "rc": 0, "status": "OK", "t_request_ns": slot * 100_000_000,
         "t_ack_ns": slot * 100_000_000 + 5_000_000, "accepted_at_request": start, "accepted_at_ack": start + 2_560,
         "valid_from_accepted": start + EXCL, "pll": {"status": "LOCKED", "retry": False, "first_check_locked": True},
         "tuner_state": {"status_read_raw": [105, 0, 0, 255, 39], "status_read_errors": 0,
                         "decoded": {"documented": {"vco_fine_tune": 2, "div_num": 4}}}}
    if extra:
        r.update(extra)
    return r


def build_session(d, with_audio=True, dropped=17, leak=()):
    os.makedirs(d)
    p = fmref.FmParams(in_rate=RATE)
    rng_a, rng_b = np.random.default_rng(1), np.random.default_rng(2)
    iq_a = np.concatenate([_iq(s, rng_a, 0, leak) for s in range(SLOTS)])
    iq_b = np.concatenate([_iq(s, rng_b, DELAY, leak) for s in range(SLOTS)])
    audio, index, c1, c2 = [], [], 0, 0
    for s in range(SLOTS):
        st = s * SB
        n_mute = (EXCL // 2 + c1 + c2 * p.d1) // (p.d1 * p.d2)
        index.append({"slot": s, "valid": False, "from_accepted": st, "to_accepted": st + EXCL,
                      "sample_from": len(audio), "sample_to": len(audio) + n_mute})
        audio += [0] * n_mute
        y = fmref.to_int16(fmref.demod_run(iq_a[st + EXCL:st + SB], p))
        index.append({"slot": s, "valid": True, "from_accepted": st + EXCL, "to_accepted": st + SB,
                      "sample_from": len(audio), "sample_to": len(audio) + len(y)})
        audio += list(y)
        nin = (SB - EXCL) // 2
        c1, c2 = nin % p.d1, (nin // p.d1) % p.d2
    files = {}

    def put(name, data):
        path = os.path.join(d, name)
        if isinstance(data, (bytes, bytearray)):
            open(path, "wb").write(data)
        else:
            open(path, "w", encoding="utf-8").write(data)
        files[name] = path

    put("rx_A.iq.u8", iq_a[:IQ_SLOTS * SB].tobytes())
    put("rx_B.iq.u8", iq_b[:IQ_SLOTS * SB].tobytes())
    put("timeline_A.jsonl", "".join(json.dumps(_tl(s)) + "\n" for s in range(SLOTS)))
    put("timeline_B.jsonl", "".join(json.dumps(_tl(s, {"tuner_state": {"status_read_raw": [105, 0, 0, 255, 255], "status_read_errors": 0,
                                                                         "decoded": {"documented": {"vco_fine_tune": 3, "div_num": 3}}}}
                                                       if s == FAULT_SLOT else None)) + "\n" for s in range(SLOTS)))
    put("dual_slots.jsonl", "".join(json.dumps({"slot": s, "planned_hz": HZ0 + 200_000 * s, "shared_valid": True, "a_blocks": 9, "b_blocks": 9,
                                                "a_power_dbfs": -20.0, "b_power_dbfs": -22.0, "power_diff_db": 2.0}) + "\n" for s in range(SLOTS)))

    def cal(s):
        z = {"A": 0.1, "B": 0.1, "AB": 6.0 if s == DIFF_SLOT else 0.1, "cA": 0.0, "cB": 0.0}
        ch = {"A": 0.1, "B": 0.1, "AB": 4.0 if s == DIFF_SLOT else 0.1, "cA": 0.0, "cB": 0.0}
        quiet = s in QUIET or s in leak
        return {"slot": s, "hz": HZ0 + 200_000 * s, "baseline_class": "QUIET" if quiet else "OCCUPIED",
                "measurements": {"a_center_over_floor_db": 0.5 if quiet else 25.0, "b_center_over_floor_db": 0.5 if quiet else 25.0},
                "baseline": {"AB": {"median": 2.0, "spread": 0.2, "n": 9}}, "thresholds": {"z": z}, "change_db": ch,
                "outcome": "NEGATIVE", "classification": "NO_CANDIDATE", "group": None}
    put("vpr_calibrated.jsonl", "".join(json.dumps(cal(s)) + "\n" for s in range(SLOTS)))
    put("vad_slots.jsonl", "".join(json.dumps({"slot": s, "class": "NOT_VOICE_LIKE" if s in QUIET else "UNCERTAIN"}) + "\n" for s in range(SLOTS)))
    if with_audio:
        put("audio_A.s16le", np.asarray(audio, dtype="<i2").tobytes())
        put("audio_index.jsonl", "".join(json.dumps(r) + "\n" for r in index))
    man = {"run_id": "synthetic_011a_m1", "simulated": True,
           "config": {"sample_rate": RATE, "record_start_bytes": 0, "record_bytes": IQ_SLOTS * SB, "deemphasis_us": 75.0},
           "audio": {"sample_rate": p.audio_rate, "samples_dropped_at_output": dropped, "output_underruns": 1, "output_routing_changes": 0,
                     "input_gaps": 0},
           "receivers": {r: {"identity": {"device_name": f"/dev/bus/usb/001/00{i}", "serial": f"SYN{i}"}, "recording": {"window_start_byte": 0}}
                         for i, r in ((4, "RX-A"), (5, "RX-B"))},
           "identity_assessment": {"serial_status": "UNIQUE"},
           "analysis": {"baseline_ref": {"baseline_id": "synthetic_bes", "sha256": "0" * 64}, "incompatibilities": [], "baseline_age_hours": 0.3}}
    put("manifest.json", json.dumps(man))
    covers = {n: {"bytes": os.path.getsize(pth), "sha256": evidence.sha256_file(pth)} for n, pth in files.items()}
    open(os.path.join(d, "seal.json"), "w").write(json.dumps({"covers": covers}))
    return d


@pytest.fixture(scope="module")
def syn(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("m1") / "session")
    build_session(d)
    s = evidence.Session(d)
    v = validate_demod.validate(s)
    out = str(tmp_path_factory.mktemp("m1out") / "derived_run")
    os.makedirs(out)
    rec = rxb_audio.derive(s, v, out)
    sim = similarity.compare(s, rxb_audio.load_derived(out))
    return {"dir": d, "s": s, "v": v, "rec": rec, "sim": sim}


def _audio_range(s, slots):
    rows = [r for r in s.audio_index() if r["slot"] in slots and r["valid"]]
    return rows[0]["sample_from"] + 20, rows[-1]["sample_to"] - 20


# ------------------------------------------------------------------------------------------------ demodulator
KOTLIN_FIXTURE = os.path.join(ROOT, "android", ".build-guard", "dsp_fixture_011a")


@pytest.mark.skipif(not os.path.isdir(KOTLIN_FIXTURE), reason="Kotlin DSP fixture not exported (DELTABOX_DSP_FIXTURE_OUT)")
def test_port_matches_the_kotlin_reference_fixture():
    r = validate_demod.check_kotlin_reference(KOTLIN_FIXTURE)
    assert r["verdict"] == "PASS" and r["max_abs_diff"] <= 1e-6 and not r["count_mismatches"]


def test_port_recovers_a_modulating_tone():
    p = fmref.FmParams(in_rate=RATE)
    n = RATE // 2
    m = 0.5 * np.sin(2 * np.pi * 1000 * np.arange(n) / RATE)
    z = np.exp(1j * 2 * np.pi * SYN_DEV * np.cumsum(m) / RATE)
    iq = np.empty(2 * n, dtype=np.uint8); iq[0::2] = np.round(127.5 + 120 * z.real); iq[1::2] = np.round(127.5 + 120 * z.imag)
    y = fmref.demod_run(iq, p)[p.warmup + 200:]
    f = np.fft.rfftfreq(len(y), 1 / p.audio_rate)[np.argmax(np.abs(np.fft.rfft(y)))]
    assert abs(f - 1000) < 20 and np.all(fmref.demod_run(iq, p)[:p.warmup] == 0)


def test_validation_compares_only_runs_inside_the_iq_window(syn):
    v = syn["v"]
    assert v["verdict"] == "VALIDATED" and v["runs_compared"] == IQ_SLOTS and v["runs_passed"] == IQ_SLOTS
    assert v["runs_skipped"]["outside_window"] == SLOTS - IQ_SLOTS and v["max_abs_lsb_overall"] == 0


def test_a_wrong_demodulator_parameter_is_not_validated(syn):
    v = validate_demod.validate(syn["s"], params=fmref.FmParams(in_rate=RATE, deemphasis_us=50.0))
    assert v["verdict"] == "NOT VALIDATED" and v["runs_passed"] < v["runs_compared"]


# ------------------------------------------------------------------------------------------------ selection
def test_single_frequency_fragment(syn):
    s = syn["s"]
    a, b = _audio_range(s, {4})
    ev = select.select(s, a, b)
    assert ev["n_slots"] == 1 and ev["fragments"][0]["slot"] == 4 and ev["frequencies_hz"] == [HZ0 + 800_000]
    f = ev["fragments"][0]
    assert f["audio"]["valid_samples"] == b - a and f["audio"]["muted_samples"] == 0 and f["iq"]["RX-B"]["inside"]


def test_response_crossing_several_frequencies_reports_every_step_and_the_retune_silence(syn):
    s = syn["s"]
    a, b = _audio_range(s, {4, 5, 6})
    ev = select.select(s, a, b)
    assert [f["slot"] for f in ev["fragments"]] == [4, 5, 6]
    assert ev["frequencies_hz"] == [HZ0 + 200_000 * k for k in (4, 5, 6)]
    assert sum(f["audio"]["muted_samples"] for f in ev["fragments"]) > 0          # the retune gaps are part of the event
    for f in ev["fragments"]:
        assert f["receivers"]["RX-A"]["tuning"]["planned_hz"] == f["hz"] and f["rf"]["dual_slot"]["slot"] == f["slot"]


def test_retune_silence_alone_has_no_audio_to_decide_on(syn):
    s = syn["s"]
    r = [x for x in s.audio_index() if x["slot"] == 5 and not x["valid"]][0]
    ev = select.select(s, r["sample_from"], r["sample_to"])
    d = dossier.build(s, ev, syn["v"], syn["sim"])
    assert ev["fragments"][0]["audio"]["valid_samples"] == 0
    for q in ("Q1", "Q2", "Q7"):
        assert d["questions"][q]["status"] == "INSUFFICIENT DATA"


def test_missing_iq_gives_insufficient_data_for_cross_receiver_audio(syn):
    s = syn["s"]
    a, b = _audio_range(s, {20, 22})
    d = dossier.build(s, select.select(s, a, b), syn["v"], syn["sim"])
    q1 = d["questions"]["Q1"]
    assert q1["status"] == "INSUFFICIENT DATA" and any("iq_RX-B" in r for r in q1["reasons"])
    assert d["questions"]["Q3"]["status"] in ("SUPPORTED", "NOT SUPPORTED")      # RF questions do not need IQ


def test_missing_audio_recording(tmp_path):
    d = build_session(str(tmp_path / "noaudio"), with_audio=False)
    s = evidence.Session(d)
    ev = select.select(s, 0, 100)
    assert ev["fragments"] == [] and any("no audio index" in p for p in ev["problems"])
    assert validate_demod.validate(s)["verdict"] == "NOT EVALUABLE"


def test_dropped_playback_samples_are_stated_not_reconstructed(syn):
    s = syn["s"]
    a, b = _audio_range(s, {4})
    d = dossier.build(s, select.select(s, a, b), syn["v"], syn["sim"])
    assert d["audio_statement"]["level"] == "L2" and "17 submitted samples not accepted at unknown positions" in d["audio_statement"]["unknown"][0]
    inp = d["fragment_inputs"][4]
    assert inp["l3_accepted_positions"][0] == "MISSING" and inp["l4_presentation"][0] == "MISSING"
    assert d["questions"]["Q7"]["status"] == "SUPPORTED" and d["questions"]["Q7"]["heard_time"]["status"] == "INSUFFICIENT DATA"


def test_corrupt_or_unsealed_evidence_is_refused(tmp_path):
    d = build_session(str(tmp_path / "s1"))
    with open(os.path.join(d, "rx_A.iq.u8"), "r+b") as f:
        f.seek(1000); b = f.read(1); f.seek(1000); f.write(bytes([b[0] ^ 1]))
    with pytest.raises(evidence.EvidenceError, match="rx_A.iq.u8"):
        evidence.Session(d)
    d2 = build_session(str(tmp_path / "s2"))
    open(os.path.join(d2, "extra.txt"), "w").write("x")
    with pytest.raises(evidence.EvidenceError, match="unsealed"):
        evidence.Session(d2)


# ------------------------------------------------------------------------------------------------ RX-A / RX-B
def test_alignment_uncertainty_is_measured_against_the_anchor_expectation(syn):
    occ = [r for r in syn["sim"]["slots"].values() if r["slot"] not in QUIET]
    # RX-B content arrives 1 ms later (b[i] = a[i - 8] at 8 kHz); with b[i] ~ a[i + lag] that is lag = -8
    expected_audio_lag = -DELAY // (4 * 8)
    assert all(r["expected_lag_samples"] == 0 for r in occ)   # identical anchors in the synthetic timelines
    assert all(abs(r["measured_lag_samples"] - expected_audio_lag) <= 1 for r in occ)
    assert all(abs(r["lag_difference_ms"] + 1.0) <= 0.2 for r in occ)   # 1 ms not explained by the anchors


def test_negative_controls_separate_matched_from_mismatched_fragments(syn):
    sim = syn["sim"]
    occ = [r for r in sim["slots"].values() if r["slot"] not in QUIET]
    quiet = [r for r in sim["slots"].values() if r["slot"] in QUIET]
    assert sim["null"]["n"] > 20 and all(r["score"] > sim["null"]["p99"] for r in occ)
    assert all(r["status"] == "SUPPORTED" for r in occ)
    assert all(r["status"] != "SUPPORTED" for r in quiet)


def test_rf_and_receiver_questions_follow_the_recorded_measurements(syn):
    s = syn["s"]
    a, b = _audio_range(s, {6, 7})
    d = dossier.build(s, select.select(s, a, b), syn["v"], syn["sim"], health_info={"flagged_slots": {}})
    assert d["questions"]["Q3"]["status"] == "SUPPORTED"               # slot 6: |z_AB| 6, change 4 dB
    assert d["questions"]["Q6"]["status"] == "SUPPORTED"               # slot 7 RX-B: R4 0xFF, div_num 3
    a, b = _audio_range(s, {4})
    d2 = dossier.build(s, select.select(s, a, b), syn["v"], syn["sim"])
    assert d2["questions"]["Q6"]["status"] == "INSUFFICIENT DATA"      # health not assessed -> not "healthy"


def test_every_question_and_assessment_uses_the_four_statuses(syn):
    s = syn["s"]
    a, b = _audio_range(s, {10, 11, 12})
    d = dossier.build(s, select.select(s, a, b), syn["v"], syn["sim"], health_info={"flagged_slots": {}})
    assert set(d["questions"]) == {f"Q{i}" for i in range(1, 9)} and len(d["false_positive_assessments"]) == 12
    for x in list(d["questions"].values()) + list(d["false_positive_assessments"].values()):
        assert x["status"] in schemas.STATUSES and x["reasons"]


# ------------------------------------------------------------------------------------------------ outputs
def test_analysis_outputs_are_exclusive_sealed_and_leave_the_session_untouched(tmp_path):
    d = build_session(str(tmp_path / "s"))
    before = {n: evidence.sha256_file(os.path.join(d, n)) for n in os.listdir(d)}
    out = str(tmp_path / "out")
    r = analyse(d, out, selections=["0:4000"])
    assert r["validation"] == "VALIDATED" and r["sealed_files"] >= 7
    assert {n: evidence.sha256_file(os.path.join(d, n)) for n in os.listdir(d)} == before
    seal = json.load(open(os.path.join(out, "dossier_seal.json")))
    for f, v in seal["covers"].items():
        assert evidence.sha256_file(os.path.join(out, f)) == v["sha256"]
    der = json.load(open(os.path.join(out, "derived", "rx_b_redemod.derivation.json")))
    assert der["kind"] == "REDEMODULATED" and der["validation"]["verdict"] == "VALIDATED"
    with pytest.raises(FileExistsError):
        analyse(d, out, selections=["0:4000"])


def test_schema_definitions_are_versioned_by_hash():
    assert schemas.DEFINITIONS_SHA256 == hashlib.sha256(schemas.canonical(schemas.DEFINITIONS).encode()).hexdigest()
    assert set(schemas.DEFINITIONS) >= {"response_event/1", "fragment/1", "response_dossier/1", "evidence_ref/1", "derivation/1"}


# ------------------------------------------------------------------------------------------------ local evidence
VPR = os.path.join(PROCESSED_ROOT, "phase8_task010w_rxb_deaf_dwell", "vpr_d1d3", "transfer", "20261112_000006_android_m4_inv")


@pytest.mark.skipif(not os.path.isfile(os.path.join(VPR, "seal.json")), reason="D1 + D3 VPR evidence not present (local only)")
def test_port_reproduces_the_recorded_rx_a_audio_of_the_d1_d3_vpr():
    v = validate_demod.validate(evidence.Session(VPR))
    assert v["verdict"] == "VALIDATED" and v["runs_compared"] == 100 and v["max_abs_lsb_overall"] == 0
