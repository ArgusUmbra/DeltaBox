"""Phase 5 Task 005A-2: offline sync diagnostics and the diagnostic-only innovation screen (synthetic data only).
Positive tests: injected timing / phase corruptions and inconsistent steps are flagged; a real lost-sample step is
reported as a VERIFIED_SAMPLE_LOSS_SIGNATURE step, not as a suspicion.  Negative tests: clean data and low-information
gaps raise no flags.  The screen must never change block validity or frozen CPI acceptance."""
import argparse
import copy

import numpy as np
import pytest

from deltabox.analysis import sync_diag as SDG
from deltabox.dsp import align as A
from deltabox.dsp import causal as C
from deltabox.dsp import cpi as P

FS = 512_000


def rows_series(n=400, sd=0.004, sp=0.004, fail=(), status="unresolved", seed=0, step_at=None, step=0.0):
    """Rows as the frozen live monitor logs them: Tracker prediction D_hat, measurement D_meas, innov = D_meas - D_hat,
    phase residual against the predicted phase.  Failed blocks still carry their (unreliable) measurement."""
    g = np.random.default_rng(seed)
    rows = []
    for k in range(n):
        t = 0.5 + 0.05 * k
        D = 2000.0 + 0.05 * t + (step if step_at is not None and k >= step_at else 0.0)
        ok = k not in fail
        D_hat = 2000.0 + 0.05 * t
        Dm = D + sd * g.standard_normal()
        rows.append({"k": k, "p": 1000 + 25_600 * k, "t_s": t, "D_hat": D_hat, "D_meas": Dm, "innov": Dm - D_hat,
                     "phase_resid": sp * g.standard_normal(), "Phi_meas": 6.0 * t + sp * g.standard_normal(),
                     "cfo_hat": 1.0, "valid": ok, "status": "confident" if ok else status,
                     "state": "tracking" if ok else "measurement_failed", "p2f_db": 30.0, "pred_abs": 0.999,
                     "oracle_abs": 0.999})
    return rows


def run_of(rows, events=()):
    return {"run_id": "synthetic", "rows": rows, "events": list(events), "rows_source": "synthetic", "verified": {},
            "meta": {"started_wall": None, "streams": [{"label": "ref", "configured": {"gain_tenth_db": 77}},
                                                       {"label": "surv", "configured": {"gain_tenth_db": 125}}]}}


def test_clean_rows_raise_no_flags_and_match_frozen_counts():
    rows = rows_series()
    res = SDG.diagnose(run_of(rows), with_iq=False)
    assert res["innovation_screen"]["flags"] == 0
    assert res["validity"]["measured_valid_fraction"] == 1.0
    starts, rej = P.valid_starts(rows, 40, 25_600, [], FS, guard=20)
    assert res["cpi_003b"]["accepted"] == len(starts) and res["cpi_003b"]["starts"] == starts


def test_low_information_gap_is_confirmed_and_not_flagged():
    rows = rows_series(fail=(200, 201))
    res = SDG.diagnose(run_of(rows), with_iq=False)
    assert res["failure_causes"]["LOW_INFO_CONFIRMED"] == 2 and res["failure_causes"]["UNEXPLAINED"] == 0
    assert res["innovation_screen"]["flags"] == 0


def test_delay_change_inside_gap_is_unconfirmed():
    rows = rows_series(fail=(200, 201), step_at=201, step=0.5)       # half a channel sample lost inside the gap
    res = SDG.diagnose(run_of(rows), with_iq=False)
    assert res["failure_causes"]["LOW_INFO_UNCONFIRMED"] == 2
    assert res["low_info_episodes"]["unconfirmed"][0]["blocks"] == 2


@pytest.mark.parametrize("field,value,why", [("innov", 0.3, "delay"), ("phase_resid", 0.5, "phase")])
def test_corrupted_measurement_is_flagged_but_nothing_changes(field, value, why):
    rows = rows_series()
    before = copy.deepcopy(rows)
    rows[150][field] += value
    if field == "innov":
        rows[150]["D_meas"] += value
    ref = copy.deepcopy(rows)
    res = SDG.diagnose(run_of(rows), with_iq=False)
    fl = res["innovation_screen"]["flag_list"]
    assert len(fl) == 1 and fl[0]["k"] == 150 and fl[0]["exceeds"] == [why]
    assert fl[0]["type"] == "SUSPECTED_DISCONTINUITY"
    assert rows == ref                                                # diagnose never mutates its input
    assert P.block_ok(rows[150])                                      # validity unchanged: flag only
    assert res["cpi_003b"]["starts"] == P.valid_starts(before, 40, 25_600, [], FS, guard=20)[0]   # acceptance unchanged


def test_warmup_blocks_after_acquisition_and_steps_are_not_screened():
    rows = rows_series()
    rows[2]["phase_resid"] = 0.4                                      # inside the tracker's warm-up
    ev = [{"type": "step", "t_first": rows[100]["t_s"], "t_detect": rows[101]["t_s"], "block_first": 100,
           "block_detect": 101, "size": 47.0, "classification": "consistent_with_sample_loss", "raw_samples": 94.0}]
    rows[105]["phase_resid"] = 0.4                                    # warm-up after the step
    res = SDG.diagnose(run_of(rows, ev), with_iq=False)
    assert res["innovation_screen"]["flags"] == 0


def test_steps_are_separated_into_signature_consistent_and_other():
    rows = rows_series()
    ev = [{"type": "step", "t_first": 3.0, "t_detect": 3.05, "block_first": 50, "block_detect": 51, "size": 47.0,
           "classification": "consistent_with_sample_loss", "raw_samples": 94.0},
          {"type": "step", "t_first": 9.0, "t_detect": 9.05, "block_first": 170, "block_detect": 171, "size": 0.28,
           "classification": "inconsistent_alternative_explanation", "raw_samples": 0.56},
          {"type": "transient", "t_first": 12.0, "t_detect": 12.1, "blocks": 1, "max_innov": 0.4}]
    res = SDG.diagnose(run_of(rows, ev), with_iq=False)
    assert res["steps"]["verified_sample_loss_signature"] == 1 and res["steps"]["not_sample_loss"] == 1
    types = {s["type"] for s in res["steps"]["list"]}
    assert types == {"VERIFIED_SAMPLE_LOSS_SIGNATURE", "STEP_NOT_SAMPLE_LOSS"}
    srcs = [f["source"] for f in res["innovation_screen"]["flag_list"]]
    assert srcs == ["transient_event"]                                # steps are never reported as screen flags


def _scene(drop=None, seconds=6.0, seed=5):
    from deltabox.research import predsync_synth as SY               # synthetic signal generator (tests only)
    n = int(seconds * FS)
    prog = SY.S.program(seed, n_tones=24)
    ps = SY.pauses(seed, seconds + 0.1, rate_hz=0.6, lo=0.03, hi=0.07)
    s = SY.receive(prog, n, [(0.0, 1.0, 0.0)], ps, start_s=100 / FS, rate_ppm=0.1, cfo=3.5, seed=1,
                   drops=[drop] if drop else ())
    r = SY.receive(prog, n, [(0.0, 1.0, 0.0)], ps, seed=2)
    ds, dr = A.discriminator(s, FS), A.discriminator(r, FS)
    rows, ev, _ = C.replay(s, r, ds, dr, A.highpass(ds, FS), A.highpass(dr, FS), FS, 0.05, (64, n), (64, n),
                           retry_acquisition=True, raw_per_ch=2, mix_cycles_per_ch=0.0)
    return rows, ev


def test_real_tracker_sample_loss_is_verified_step_not_suspicion():
    rows, ev = _scene(drop=(int(3.3 * FS), 47))
    res = SDG.diagnose(run_of(rows, ev), with_iq=False)
    assert res["steps"]["verified_sample_loss_signature"] >= 1
    st = [s for s in res["steps"]["list"] if s["type"] == "VERIFIED_SAMPLE_LOSS_SIGNATURE"][0]
    assert abs(st["size_channel_samples"] - 47) < 0.5
    near = [f for f in res["innovation_screen"]["flag_list"] if abs(f["t_s"] - 3.3) < 0.3]
    assert not near


def test_real_tracker_clean_scene_raises_no_flags():
    rows, ev = _scene()
    res = SDG.diagnose(run_of(rows, ev), with_iq=False)
    assert res["steps"]["verified_sample_loss_signature"] == 0 and res["steps"]["not_sample_loss"] == 0
    assert res["innovation_screen"]["flags"] == 0


def test_command_is_registered_and_writes_only_to_out(tmp_path, monkeypatch):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    SDG.register(sub)
    a = ap.parse_args(["sync-diag", "RUN", "--no-iq", "--out", str(tmp_path / "out")])
    assert a.func is SDG.cmd_sync_diag and a.run_id == ["RUN"] and a.no_iq
    assert "FLAG ONLY" in SDG.SCREEN["effect"]
    raw = tmp_path / "raw"
    raw.mkdir()
    monkeypatch.setattr("deltabox.provenance.runs.RAW", str(raw))
    monkeypatch.setattr(SDG, "load", lambda d, replay=False: run_of(rows_series()))
    a.func(a)
    written = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert written == ["out/RUN/sync_diag.json", "out/RUN/sync_diag.txt"]
