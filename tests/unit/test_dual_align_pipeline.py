"""SIMULATED data only: the Task 002B analysis pipeline on a synthetic recording in the real
deltabox-dual-iq/1 format (written to pytest's tmp_path, never to results/)."""
import json
import os

import numpy as np
import pytest

from deltabox.analysis import dual_align
from deltabox.capture import dualfile as DF
from deltabox.dsp import fmsim as S

RAW_FS = 1_024_000
BUF = 16384


def make_run(root, dur=3.0, delay_raw=4915.3, rate_ppm=-1.2, cfo=73.0, drop_at_s=None, drop=0, tail_s=0.3):
    """Station at +200 kHz.  Surveillance starts delay_raw raw samples later, clock 1.2 ppm fast."""
    run = os.path.join(root, "synthetic_run")
    os.makedirs(run)
    pr = S.program(11)
    n = int((dur + tail_s) * RAW_FS) // BUF * BUF
    r = S.receive(pr, n, RAW_FS, carrier_hz=200_000, snr_db=30, seed=1)
    drops = [(int(drop_at_s * RAW_FS), drop)] if drop else ()
    s = S.receive(pr, n, RAW_FS, start_s=delay_raw / RAW_FS, rate_ppm=rate_ppm, cfo_hz=cfo, carrier_hz=200_000,
                  snr_db=30, seed=2, drops=drops)
    files, streams = {}, []
    for lb, x in (("ref", r), ("surv", s)):
        u = S.to_u8(x, dc=(0.7, -0.4))
        u.tofile(os.path.join(run, f"iq_{lb}.u8"))
        nb = len(u) // BUF
        b = np.arange(1, nb + 1) * BUF
        t = 0.01 + b / 2 / RAW_FS
        DF.write_buffer_csv(os.path.join(run, f"buffers_{lb}.csv"), DF.buffer_table(b, t, 0.0))
        files[f"iq_{lb}.u8"] = {"sha256": DF.sha256_file(os.path.join(run, f"iq_{lb}.u8")), "bytes": len(u)}
        streams.append({"label": lb, "role": f"SIM-{lb}", "usb_port_path": "sim", "device_index": 0,
                        "sample_rate": RAW_FS, "center_freq_hz": 99_800_000, "station_hz": 100_000_000,
                        "station_offset_hz": 200_000, "configured": {"gain_tenth_db": 0},
                        "cancel_call_s": 0.01 + dur, "buf_len": BUF, "buf_num": 32})
    DF.write_capture_json(os.path.join(run, "capture.json"), {"streams": streams})
    with open(os.path.join(run, "manifest.json"), "w") as f:
        json.dump({"files": files, "dll": {"sha256": "simulated"}}, f)
    return "synthetic_run"


def test_pipeline_recovers_delay_drift_cfo_and_excludes_tail(tmp_path):
    rid = make_run(str(tmp_path))
    out = str(tmp_path / "out")
    s = dual_align.analyze(rid, raw_root=str(tmp_path), out_root=out)
    o = s["observations"]
    assert "stopped" not in s
    assert o["coarse"]["confident_fraction"] == 1.0
    c = o["clock"]
    fs = 512_000
    assert c["delay_at_t0_samples"] == pytest.approx(4915.3 / 2, abs=0.05)        # channel samples
    assert c["ppm"] == pytest.approx(1.2, abs=0.03)                                 # dD/dn = -rate_ppm
    # apparent CFO in the nominal digital time base: the whole surveillance waveform, carrier included
    # (200 kHz + 73 Hz), is time-scaled by its fast clock: (73 + 200e3) / (1 - 1.2e-6) - 200e3 = 73.2401 Hz
    assert o["cfo"]["fine_hz"] == pytest.approx((73.0 + 200_000) / (1 - 1.2e-6) - 200_000, abs=0.01)
    assert o["fine_50ms"]["steps"] == []
    full = o["correction"]["train_first_half_test_second"]["metrics"]
    assert full["full_linear"]["abs"]["median"] > 0.95 and full["none"]["abs"]["median"] < 0.05
    assert full["full_linear"]["coherent_gain"] > 0.95 and full["full_quadratic"]["coherent_gain"] > 0.95
    il = o["correction"]["interleaved_100ms_neighbours"]
    assert il["abs"]["median"] > 0.95 and il["phase_rms_rad"] < 0.1
    # tail is analysed separately and only after the cancel point
    rng = s["inputs"]["ranges"]
    assert rng["surv"]["post_cancel_raw_samples"] > 0
    assert o["post_cancel_tail"]["windows"] > 0
    for name in ("summary.json", "coarse_windows.csv", "fine_50ms.csv", "alignment_overview.png"):
        assert os.path.exists(os.path.join(out, dual_align.OUT_NAME, name))


def test_pipeline_reports_a_mid_capture_drop(tmp_path):
    rid = make_run(str(tmp_path), drop_at_s=1.7, drop=120)                          # 120 raw = 60 channel samples
    s = dual_align.analyze(rid, raw_root=str(tmp_path), out_root=str(tmp_path / "out"))
    steps = s["observations"]["fine_50ms"]["steps"]
    assert len(steps) == 1
    assert steps[0]["size"] == pytest.approx(60, abs=0.1) and steps[0]["lost_by"] == "surveillance"
    assert 1.6 < steps[0]["t_after"] < 1.8


def test_pipeline_refuses_hash_mismatch(tmp_path):
    rid = make_run(str(tmp_path), dur=1.0)
    p = tmp_path / rid / "iq_surv.u8"
    b = bytearray(p.read_bytes())
    b[1000] ^= 1
    p.write_bytes(bytes(b))
    with pytest.raises(SystemExit):
        dual_align.analyze(rid, raw_root=str(tmp_path), out_root=str(tmp_path / "out"))
