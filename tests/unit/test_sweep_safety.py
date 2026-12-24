"""Phase 008H: guarded hybrid launcher (driver gate, roles, budget) and per-window receiver health."""
import json
import os

import numpy as np
import pytest

from deltabox import cli_dual
from deltabox.sweep import health as H
from deltabox.sweep import safe_hybrid as S

ROOT = S.ROOT
from deltabox.provenance.results_root import bound_paths as _results_paths  # 011S: active results root
RAW_ROOT, PROCESSED_ROOT = _results_paths()
RAW = os.path.join(RAW_ROOT)
DEAF_RUN = "20261017_000006_hybrid_hybrid_25ms_100k_1024000"
CLEAN_RUN = "20261017_000003_hybrid_hybrid_50ms_100k_1024000"


# ---------------------------------------------------------------- driver gate
def test_registered_driver_file_passes_the_pre_load_gate():
    assert S.check_driver_file(S.REGISTERED_TOOLS, cli_dual.OSMOCOM_SHA256) == os.path.join(
        os.path.abspath(S.REGISTERED_TOOLS), "rtlsdr.dll")


def test_other_folder_is_refused_before_any_load(tmp_path):
    (tmp_path / "rtlsdr.dll").write_bytes(b"x")
    with pytest.raises(S.GateError, match="not the registered"):
        S.check_driver_file(str(tmp_path), cli_dual.OSMOCOM_SHA256)


def test_wrong_hash_is_refused():
    with pytest.raises(S.GateError, match="sha256"):
        S.check_driver_file(S.REGISTERED_TOOLS, "0" * 64)


def test_post_load_gate_checks_isolation_mapped_path_and_hash():
    dll = os.path.join(S.REGISTERED_TOOLS, "rtlsdr.dll")
    good = {"isolated": True, "loaded_module_path": dll, "sha256": cli_dual.OSMOCOM_SHA256}
    S.check_loaded(good, dll, cli_dual.OSMOCOM_SHA256)
    for bad in ({**good, "isolated": False}, {**good, "loaded_module_path": r"C:\elsewhere\rtlsdr.dll"},
                {**good, "sha256": "1" * 64}, {}):
        with pytest.raises(S.GateError):
            S.check_loaded(bad, dll, cli_dual.OSMOCOM_SHA256)


def test_disk_budget_keeps_the_3_gib_floor():
    S.check_budget(int(0.25e9), 4 * 2 ** 30)
    with pytest.raises(S.GateError, match="floor"):
        S.check_budget(int(0.25e9), 3 * 2 ** 30)


# ---------------------------------------------------------------- roles and arguments
def test_default_roles_are_current_registry_ports_not_stale_rx_b():
    reg = json.load(open(os.path.join(ROOT, "configs", "devices.json")))["roles"]
    roles = S.DEFAULT_RECEIVERS.split(",")
    assert roles == ["USB-HUBA-P1", "USB-HUBA-OUTER-P2"] and all(r in reg for r in roles)
    assert "RX-B" not in roles


def test_hybrid_arguments_are_the_17_oct_settings_with_render_deferred():
    a = S.hybrid_args(S.REGISTERED_TOOLS, S.DEFAULT_RECEIVERS, 0.05)
    assert (a.arch, a.rate, a.start, a.stop, a.step_khz, a.direction, a.passes, a.policy, a.ready_margin_ms, a.gain) == \
        ("hybrid", 1024000, "88.0", "108.0", "100", "bounce", 2, "record", 30.0, "auto")
    assert a.dwell == 0.05 and a.receivers == S.DEFAULT_RECEIVERS and a.tools == S.REGISTERED_TOOLS
    assert a.render is False and a.func.__name__ == "cmd_hybrid"


def test_frozen_files_are_unchanged():
    from deltabox.research import xdop_v02_protocol as P
    assert P.verify_frozen() == []


# ---------------------------------------------------------------- window health rule
def _u8(i, q):
    out = np.empty(2 * len(i), np.uint8)
    out[0::2], out[1::2] = np.clip(np.round(i), 0, 255), np.clip(np.round(q), 0, 255)
    return out


def test_adc_floor_without_evidence_is_not_a_hardware_failure():
    rng = np.random.default_rng(1)
    raw = _u8(127.5 + rng.choice([-0.5, 0.5], 50000), 127.5 + rng.choice([-0.5, 0.5], 50000))
    st = H.raw_stats(raw)
    assert H.is_floor(st)
    assert H.classify(st, 1.0, []) == "FLOOR_UNCONFIRMED"
    assert H.classify(st, 1.0, ["post-sweep reference check failed"]) == "DEAD_CONFIRMED"


def test_live_low_level_noise_is_quiet_not_floor():
    rng = np.random.default_rng(2)
    raw = _u8(127.5 + 0.6 * rng.standard_normal(50000), 127.5 + 0.6 * rng.standard_normal(50000))
    st = H.raw_stats(raw)
    assert st["rms"] < H.PINNED_RMS and not H.is_floor(st)      # below 0.75 rms, but not pinned at mid-scale
    peak, _ = H.spectral(raw, 1_024_000, [0])
    assert H.classify(st, peak, []) == "LIVE_QUIET"


def test_carrier_in_window_is_signal_and_channel_power_located():
    rng = np.random.default_rng(3)
    n = 200_000
    t = np.arange(n) / 1_024_000
    x = 4 * rng.standard_normal(n) + 1j * 4 * rng.standard_normal(n) + 30 * np.exp(2j * np.pi * 200_000 * t)
    raw = _u8(127.5 + x.real, 127.5 + x.imag)
    st = H.raw_stats(raw)
    peak, ch = H.spectral(raw, 1_024_000, [200_000, -300_000])
    assert H.classify(st, peak, []) == "SIGNAL"
    assert ch[200_000] >= H.STATION_DB > ch[-300_000]


# ---------------------------------------------------------------- continuity, handoffs, discontinuities
def _events(n, gap_at=None):
    ev, a = [], 0
    for i in range(n):
        if i == gap_at:
            a += 5
        ev.append({"audio_start_sample": a, "audio_end_sample": a + 2400, "rendered": True})
        a += 2400
    return ev


def test_continuity_detects_log_gaps_and_wav_mismatch():
    ev = _events(10)
    audio = np.full(24000, 0.1)
    c = H.continuity(ev, 24000, 48000, audio)
    assert c["log_contiguous"] and c["wav_matches_log"] and c["silent_slots_lt_-60dbfs"] == 0
    c = H.continuity(_events(10, gap_at=4), 24000, 48000, np.full(24005, 0.1))
    assert not c["log_contiguous"] and c["log_gaps"] == 1 and not c["wav_matches_log"]


def test_handoffs_require_alternation_and_readiness():
    slots = [{"window": w, "rx": "A" if w % 2 == 0 else "B", "center_hz": 100 + w, "t_start": 1.0 + w,
              "ready_at": 0.5 + w} for w in range(4)]
    cmds = {"A": [{"window": w, "to_hz": 100 + w, "readback_hz": 100 + w, "rc": 0, "t_end": 0.4 + w} for w in (0, 2)],
            "B": [{"window": w, "to_hz": 100 + w, "readback_hz": 100 + w, "rc": 0, "t_end": 0.4 + w} for w in (1, 3)]}
    h = H.handoffs(slots, cmds)
    assert h["alternating"] and h["problems"] == []
    slots[3]["ready_at"] = 9.0
    cmds["B"][0]["readback_hz"] = 0
    assert {p["window"] for p in H.handoffs(slots, cmds)["problems"]} == {1, 3}


def test_floor_step_detects_a_2_ms_upstream_loss():
    rate, buf = 1_024_000, 16384
    n = 3000
    cb_bytes = np.arange(1, n + 1) * buf
    t = cb_bytes / 2 / rate + 0.003
    t[1500:] += 0.002                                  # 2 ms of samples missing from callback 1500 on
    steps, _, _ = H.floor_steps(cb_bytes, t, rate)
    assert len(steps) == 1 and abs(steps[0]["ms"] - 2.0) < 0.05
    assert H.floor_steps(cb_bytes, cb_bytes / 2 / rate + 0.003, rate)[0] == []


# ---------------------------------------------------------------- historical regression (offline, read-only)
@pytest.mark.skipif(not os.path.isdir(os.path.join(RAW, DEAF_RUN)), reason="historical RAW not present")
def test_historical_deaf_receiver_run_is_flagged_and_clean_run_is_not():
    deaf = H.analyse(DEAF_RUN)
    b = deaf["window_classes_per_rx"]["RX-B"]
    assert b.get("SIGNAL", 0) == 0 and b.get("LIVE_QUIET", 0) == 0 and b.get("DEAD_CONFIRMED", 0) >= 1
    assert deaf["usable_slots_per_rx"]["RX-B"] == "0/196"
    clean = H.analyse(CLEAN_RUN)
    assert clean["usable_slots"] == 402 and set(clean["window_classes"]) <= {"SIGNAL", "LIVE_QUIET"}
    assert clean["continuity"]["wav_matches_log"] and clean["handoffs"]["alternating"]


def test_timing_ok_recovers_render_no_signal_on_a_live_quiet_slot():
    base = {"slot_ms": 50.0, "boundary_blur_ms": 0.645}
    assert H.timing_ok({**base, "verdict": "valid", "usable_ms": 49.4})
    assert H.timing_ok({**base, "verdict": "no_signal", "usable_ms": 49.355})
    assert not H.timing_ok({**base, "verdict": "no_signal", "usable_ms": 20.0})
    assert not H.timing_ok({**base, "verdict": "no_signal", "usable_ms": None})
    assert not H.timing_ok({**base, "verdict": "unverified", "usable_ms": None})
