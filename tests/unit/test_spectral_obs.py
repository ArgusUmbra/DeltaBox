"""Phase 008P: offline spectral observations (deltabox.sweep.spectral_obs) - deterministic tests on SYNTHETIC IQ and
SIMULATED v2 runs (no hardware; nothing here is evidence about real receivers)."""
import hashlib
import json
import os
import shutil

import numpy as np
import pytest

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import hybrid_v2 as H
from deltabox.sweep import sim
from deltabox.sweep import spectral_obs as SO

RATE = 1_024_000


def _u8(x):
    out = np.empty(2 * len(x), np.uint8)
    out[0::2] = np.clip(np.round(127.5 + x.real), 0, 255)
    out[1::2] = np.clip(np.round(127.5 + x.imag), 0, 255)
    return out


def _tone(amp, off_hz, n=51_200, noise=0.0, seed=0, dc=0.0):
    t = np.arange(n) / RATE
    rng = np.random.default_rng(seed)
    x = amp * np.exp(2j * np.pi * off_hz * t) + noise * (rng.standard_normal(n) + 1j * rng.standard_normal(n)) + dc
    return _u8(x)


# ======================================================================== measurement (synthetic IQ)
def test_known_power_tone_gives_its_dbfs():
    for amp in (10.0, 30.0, 60.0):
        m = SO.measure(_tone(amp, 200_000, noise=1.0), 200_000, RATE, seed=1)
        assert m["channel_dbfs"]["value"] == pytest.approx(20 * np.log10(amp / 127.5), abs=0.1)
        assert m["frames"] == 50 and m["channel_dbfs"]["ci68_halfwidth_db"] < 0.05


def test_white_noise_floor_density_matches_its_known_power():
    sigma = 10.0
    m = SO.measure(_tone(0.0, 0, noise=sigma, seed=3), 100_000, RATE, seed=2)
    density = 10 * np.log10(2 * sigma ** 2 / 127.5 ** 2 / RATE)          # dBFS/Hz of complex white noise
    # a low quantile of 50-frame averages sits slightly below the mean density (predictable, < 1.5 dB)
    assert density - 1.5 < m["floor_dbfs_hz"]["value"] < density
    assert m["occupancy"]["band_fraction"] == 0.0 and m["occupancy"]["channel_fraction"] == 0.0


def test_quiet_and_occupied_channels_are_distinguished_descriptively():
    occ = SO.measure(_tone(40.0, 100_000, noise=3.0), 100_000, RATE, seed=1)
    quiet = SO.measure(_tone(40.0, 100_000, noise=3.0), -250_000, RATE, seed=1)
    assert occ["occupancy"]["channel_fraction"] > 0 and quiet["occupancy"]["channel_fraction"] == 0.0
    assert occ["peak_over_floor_db"] > 30 and quiet["peak_over_floor_db"] < SO.OCCUPANCY_MARGIN_DB
    # the quiet channel holds only the noise: 2 sigma^2 over the full band, scaled to the 150 kHz channel
    assert quiet["channel_dbfs"]["value"] == pytest.approx(10 * np.log10(2 * 9.0 / 127.5 ** 2 * 150 / 1024), abs=0.5)


def test_dc_offset_does_not_move_the_floor_and_dc_slots_are_flagged():
    a = SO.measure(_tone(20.0, 200_000, noise=3.0, seed=5), 200_000, RATE, seed=1)
    b = SO.measure(_tone(20.0, 200_000, noise=3.0, seed=5, dc=6.0 + 4.0j), 200_000, RATE, seed=1)
    assert b["floor_dbfs_hz"]["value"] == pytest.approx(a["floor_dbfs_hz"]["value"], abs=0.2)
    ev = dict(_EV, offset_hz=0)
    assert SO.quality(ev, {}, 10 ** 9)[0] == "DC_CONTAMINATED"


def test_measurement_is_deterministic_and_refuses_too_few_samples():
    raw = _tone(25.0, 100_000, noise=2.0, seed=9)
    assert SO.measure(raw, 100_000, RATE, 7) == SO.measure(raw, 100_000, RATE, 7)
    assert SO.measure(raw[:2 * 1000], 100_000, RATE, 7) is None        # < one 1024-sample frame: no value invented


# ======================================================================== classification (pure)
_EV = {"seq": 5, "frequency_state": "CONFIRMED", "slot_rf_status": "RF_CONFIRMED", "rf_sample_start": 100,
       "rf_sample_end": 51_300, "receiver_health": "SIGNAL", "discontinuity": False, "audio_valid": True,
       "offset_hz": 100_000, "driver_ready": True, "timing_verdict": "valid", "settle_status": "ok"}


@pytest.mark.parametrize("change, expect", [
    ({}, "MEASURED_VERIFIED"),
    ({"frequency_state": "UNCONFIRMED", "slot_rf_status": "RF_UNCONFIRMED"}, "MEASURED_UNVERIFIED"),
    ({"frequency_state": "RETUNE_FAILED", "audio_valid": False}, "RETUNE_FAILED"),
    ({"frequency_state": "CONTRADICTED", "audio_valid": False}, "CONTRADICTED"),
    ({"slot_rf_status": "RF_CONTRADICTED", "audio_valid": False}, "CONTRADICTED"),
    ({"frequency_state": "DATA_UNAVAILABLE", "audio_valid": False}, "DATA_UNAVAILABLE"),
    ({"rf_sample_start": None, "rf_sample_end": None, "audio_valid": False}, "DATA_UNAVAILABLE"),
    ({"rf_sample_end": 10 ** 9}, "DATA_UNAVAILABLE"),                        # IQ ends inside the span
    ({"receiver_health": "DEAD_CONFIRMED", "audio_valid": False}, "RECEIVER_FLOOR"),
    ({"discontinuity": True, "audio_valid": False}, "SAMPLE_LOSS"),
    ({"driver_ready": False, "audio_valid": False}, "INVALID_SLOT"),
    ({"offset_hz": 0, "frequency_state": "UNCONFIRMED"}, "DC_CONTAMINATED"),
])
def test_quality_precedence(change, expect):
    assert SO.quality(dict(_EV, **change), {}, 2 * 60_000)[0] == expect


def test_an_audio_valid_slot_in_a_non_audio_state_is_rejected_not_measured():
    with pytest.raises(SO.IncompatibleInput):
        SO.quality(dict(_EV, frequency_state="WEIRD", slot_rf_status=None), {}, 2 * 60_000)


def test_config_key_separates_receivers_gains_dwell_and_setup():
    ident = {"port_path": {"A": "p1", "B": "p2"}, "setup_id": "DBX-DESK-02", "driver_sha256": "d", "code_fingerprint": "c"}
    k = lambda rx, g, dw, s="DBX-DESK-02": SO.config_key(rx, dict(ident, setup_id=s), g, RATE, dw)[0]
    assert len({k("A", 37, 0.05), k("B", 37, 0.05), k("A", 87, 0.05), k("A", 37, 0.025), k("A", 37, 0.05, "X")}) == 5
    assert SO.config_key("A", dict(ident, setup_id=None), 37, RATE, 0.05)[2] is False     # incomplete key is flagged


# ======================================================================== simulated v2 runs, end to end
def _sha_tree(*dirs):
    return {os.path.join(d, f): hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()
            for d in dirs for f in sorted(os.listdir(d))}


def _sim_run(tmp_path, faults=None, dwell=0.025, start="88.0", stop="90.6", max_attempts=2, drop=None,
             max_seconds=30.0, gains=None, ref_post=None):
    plan, seq, wins = H.plan_sweep(start, stop, "100", "bounce", 2)
    lib = sim.SimLib(faults=faults or {})
    devs = [sim.SimDev(lib, 0), sim.SimDev(lib, 1)]
    sts = [sim.SimStream(d, seed=i, drop=(drop or {}).get(i), max_seconds=max_seconds) for i, d in enumerate(devs)]
    for s in sts:
        s.start()
    art = H.run_core(lib, devs, sts, ["S0", "S1"], wins, seq, dwell, sim.SimLog(lib), max_attempts=max_attempts,
                     start_delay_s=0.3)
    run, att = str(tmp_path / "run"), str(tmp_path / "attr")
    H.write_run(run, art, RATE, dwell, ["S0", "S1"], gains or {"S0": 0, "S1": 0})
    AV.analyse(run, att, {"reference_post": ref_post} if ref_post else None)
    return run, att


def _process(run, att, out, **kw):
    before = _sha_tree(run, att)
    s, recs = SO.process(run, att, out, **kw)
    assert _sha_tree(run, att) == before                        # RAW, logs and WAVs are never modified
    ev = [json.loads(x) for x in open(os.path.join(att, "events_v2.jsonl"))]
    assert s["records"] == s["scheduled_slots"] == len(recs) and [r["seq"] for r in recs] == list(range(len(recs)))
    for e in ev:                                                 # executed slots keep their identity and verdicts
        r = recs[e["seq"]]
        assert (r["window"], r["requested_hz"], r["rx"], r["offset_hz"]) == (e["window"], e["requested_hz"], e["rx"], e["offset_hz"])
        assert r["frequency"]["state"] == e["frequency_state"] and r["attribution"]["audio_valid"] == e["audio_valid"]
        assert (r["measurement"] is not None) == (r["quality"] in SO.MEASURED)
        assert e["audio_valid"] or r["measurement"] is None
        assert not (r["frequency"]["verified"] and e["frequency_state"] != "CONFIRMED")
    return s, recs, ev


def test_clean_simulated_run_known_station_power_and_full_coverage(tmp_path):
    run, att = _sim_run(tmp_path)
    s, recs, ev = _process(run, att, str(tmp_path / "obs"))
    assert s["quality_counts"]["MEASURED_VERIFIED"] > 0 and s["quality_counts"]["NOT_EXECUTED"] == 0
    st = [r for r in recs if r["requested_hz"] == 88_100_000 and r["quality"] in ("MEASURED_VERIFIED", "MEASURED_UNVERIFIED")]
    assert st                                                    # sim station: amplitude 30 LSB, FM within +-75 kHz
    for r in st:
        assert r["measurement"]["channel_dbfs"]["value"] == pytest.approx(20 * np.log10(30 / 127.5), abs=0.5)
    dc = [r for r in recs if r["offset_hz"] == 0 and r["attribution"]["audio_valid"]]
    assert dc and all(r["quality"] == "DC_CONTAMINATED" for r in dc)
    assert all(r["timing"]["utc"] is None for r in recs)         # no precise UTC is invented
    lines = open(os.path.join(str(tmp_path / "obs"), "spectral_obs_v1.jsonl")).read().splitlines()
    prev = None
    for ln in lines:                                             # hash chain
        r = json.loads(ln)
        assert r["prev_record_sha256"] == prev
        prev = hashlib.sha256(SO.canonical(r).encode()).hexdigest()
    assert prev == s["chain_head_sha256"]


def test_repeated_processing_of_identical_evidence_is_byte_identical(tmp_path):
    run, att = _sim_run(tmp_path)
    SO.process(run, att, str(tmp_path / "o1"))
    SO.process(run, att, str(tmp_path / "o2"))
    assert [open(os.path.join(str(tmp_path / d), "spectral_obs_v1.jsonl"), "rb").read() for d in ("o1", "o2")] \
        == [open(os.path.join(str(tmp_path / "o1"), "spectral_obs_v1.jsonl"), "rb").read()] * 2
    a, b = (json.load(open(os.path.join(str(tmp_path / d), "spectral_obs_summary.json"))) for d in ("o1", "o2"))
    assert a == b


def test_failed_retune_is_kept_silenced_unmeasured_and_unverified(tmp_path):
    run, att = _sim_run(tmp_path, faults={(0, 1): "rc_fail"}, max_attempts=1)
    s, recs, _ = _process(run, att, str(tmp_path / "obs"))
    w2 = [r for r in recs if r["window"] == 2]
    assert w2 and all(r["quality"] == "RETUNE_FAILED" and r["measurement"] is None and not r["frequency"]["verified"]
                      for r in w2)
    assert all(r["retune"]["outcomes"] == ["RC_ERROR"] for r in w2)


def test_wrong_frequency_window_is_contradicted_never_measured(tmp_path):
    run, att = _sim_run(tmp_path, faults={(0, 1): "stale_silent"})
    _, recs, _ = _process(run, att, str(tmp_path / "obs"))
    w2 = [r for r in recs if r["window"] == 2]
    assert w2 and all(r["quality"] == "CONTRADICTED" and r["measurement"] is None for r in w2)


def test_receiver_at_adc_floor_is_receiver_floor(tmp_path):
    run, att = _sim_run(tmp_path, faults={(0, 1): "deaf"}, ref_post={"S0": {"healthy": False}, "S1": {"healthy": True}})
    _, recs, _ = _process(run, att, str(tmp_path / "obs"))
    assert all(r["quality"] in ("RECEIVER_FLOOR", "CONTRADICTED") and r["measurement"] is None
               for r in recs if r["window"] in (2, 4, 6))
    assert any(r["quality"] == "RECEIVER_FLOOR" for r in recs)


def test_sample_loss_is_flagged_and_unmeasured(tmp_path):
    run, att = _sim_run(tmp_path, drop={0: [(1.2, 3000)]})
    _, recs, ev = _process(run, att, str(tmp_path / "obs"))
    flagged = {e["seq"] for e in ev if e["discontinuity"]}
    assert flagged and {r["seq"] for r in recs if r["quality"] == "SAMPLE_LOSS"} == flagged
    assert all(r["sample_loss"]["discontinuity"] and r["sample_loss"]["steps_ms"] for r in recs if r["seq"] in flagged)


def test_capture_ending_early_gives_data_unavailable(tmp_path):
    run, att = _sim_run(tmp_path, max_seconds=1.2)
    s, recs, _ = _process(run, att, str(tmp_path / "obs"))
    assert s["quality_counts"]["DATA_UNAVAILABLE"] >= 1
    assert all(r["measurement"] is None for r in recs if r["quality"] == "DATA_UNAVAILABLE")


def test_aborted_run_keeps_every_scheduled_slot_as_not_executed(tmp_path):
    run, att = _sim_run(tmp_path, faults={(0, 1): "rc_fail", (1, 1): "rc_fail", (0, 2): "rc_fail"}, max_attempts=1)
    s, recs, ev = _process(run, att, str(tmp_path / "obs"))
    assert len(ev) < s["scheduled_slots"]
    assert s["quality_counts"]["NOT_EXECUTED"] == s["scheduled_slots"] - len(ev) > 0
    assert all(r["measurement"] is None and not r["frequency"]["verified"] for r in recs if not r["executed"])


def test_truncated_iq_gives_data_unavailable_not_fabricated_values(tmp_path):
    run, att = _sim_run(tmp_path)
    p = os.path.join(run, "iq_S1.u8")
    raw = np.fromfile(p, np.uint8)
    raw[: len(raw) // 3].tofile(p)                               # damaged copy (simulated run, no manifest)
    _, recs, _ = _process(run, att, str(tmp_path / "obs"))
    cut = [r for r in recs if r["executed"] and r["rx"] == "S1" and 2 * r["timing"]["sample_end"] > len(raw) // 3
           and r["frequency"]["state"] in ("CONFIRMED", "UNCONFIRMED")]
    assert cut and all(r["quality"] == "DATA_UNAVAILABLE" and r["measurement"] is None for r in cut)


def test_receiver_gain_differences_stay_separate(tmp_path):
    run, att = _sim_run(tmp_path, gains={"S0": 37, "S1": 87})
    s, recs, _ = _process(run, att, str(tmp_path / "obs"))
    assert s["config_keys"]["S0"]["sha256"] != s["config_keys"]["S1"]["sha256"]
    assert {r["gain_tenth_db"] for r in recs if r["executed"] and r["rx"] == "S0"} == {37}
    assert {r["gain_tenth_db"] for r in recs if r["executed"] and r["rx"] == "S1"} == {87}
    assert not s["config_keys"]["S0"]["complete"]               # no setup id / driver identity in a simulated run


# ======================================================================== incompatible inputs are refused
def test_incompatible_inputs_are_refused_without_output(tmp_path):
    run, att = _sim_run(tmp_path)
    with pytest.raises(SO.IncompatibleInput):
        SO.process(run, att, os.path.join(run, "obs"))           # output inside the evidence
    os.makedirs(str(tmp_path / "exists"))
    with pytest.raises(SO.IncompatibleInput):
        SO.process(run, att, str(tmp_path / "exists"))
    bad_att = str(tmp_path / "attr_bad")
    shutil.copytree(att, bad_att)
    ev = [json.loads(x) for x in open(os.path.join(bad_att, "events_v2.jsonl"))]
    ev[3]["requested_hz"] += 100_000
    with open(os.path.join(bad_att, "events_v2.jsonl"), "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in ev)
    with pytest.raises(SO.IncompatibleInput, match="identity"):
        SO.process(run, bad_att, str(tmp_path / "o_ident"))
    os.remove(os.path.join(bad_att, "windows_v2.json"))
    with pytest.raises(SO.IncompatibleInput, match="incomplete"):
        SO.process(run, bad_att, str(tmp_path / "o_missing"))
    m_run = str(tmp_path / "run_m")
    shutil.copytree(run, m_run)
    with open(os.path.join(m_run, "manifest.json"), "w") as f:
        json.dump({"files": {"iq_S0.u8": {"sha256": "0" * 64, "bytes": 1}}}, f)
    with pytest.raises(SO.IncompatibleInput, match="manifest"):
        SO.process(m_run, att, str(tmp_path / "o_man"))
    legacy = str(tmp_path / "legacy")
    shutil.copytree(run, legacy)
    os.remove(os.path.join(legacy, "run_v2.json"))
    with pytest.raises(SO.IncompatibleInput, match="v2"):
        SO.process(legacy, att, str(tmp_path / "o_legacy"))
    for d in ("o_ident", "o_missing", "o_man", "o_legacy"):
        assert not os.path.exists(str(tmp_path / d))
