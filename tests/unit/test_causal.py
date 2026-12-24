"""SIMULATED data only: Phase 3 Task 002C causal replay and discontinuity detection.

Scenarios carry the drift seen on the real recordings (rate -0.8 ppm, CFO 77 Hz drifting -0.6 Hz/s), so
'ordinary clock drift' is present in every case.  Deterministic seeds; <= 4 s at 512 kS/s per scenario.
"""
import numpy as np
import pytest

from deltabox.dsp import align as A
from deltabox.dsp import causal as C
from deltabox.dsp import fmsim as S

FS = 512_000
DUR = 4.0
D0 = 2478.3
DRIFT = dict(rate_ppm=-0.8, cfo_hz=77.0, cfo_rate_hz_s=-0.6, phase0=0.4)


def ref_t(j):
    """Surveillance time at which reference sample j is used (s[n] ~ r[n + D])."""
    return (j - D0) / FS


SCENARIOS = {
    "single_sample_surv": {"drops_s": [(int(1.6 * FS), 1)], "truth": [{"t": 1.6, "size": 1}]},
    "burst37_ref": {"drops_r": [(int(2.1 * FS), 37)], "truth": [{"t": ref_t(int(2.1 * FS)), "size": -37}]},
    "long5000_surv": {"drops_s": [(int(1.8 * FS), 5000)], "truth": [{"t": 1.8, "size": 5000}]},
    "multiple_mixed": {"drops_s": [(int(1.2 * FS), 3), (int(2.9 * FS) - 3, 1)], "drops_r": [(int(2.0 * FS), 120)],
                       "truth": [{"t": 1.2, "size": 3}, {"t": ref_t(int(2.0 * FS)), "size": -120}, {"t": 2.9, "size": 1}]},
    "drift_only": {"truth": []},
    "multipath_change_far": {"paths_after": ((0.0, 1.0), (40e-6, 0.5)), "change_s": 2.0, "truth": []},
    "multipath_change_close": {"paths_after": ((0.0, 1.0), (6e-6, 0.7)), "change_s": 2.0, "truth": []},
}


def make(sc, seed=21):
    n = int(DUR * FS)
    pr = S.program(seed)
    kw_s = dict(DRIFT)
    if "paths_after" in sc:
        kw_s.update(paths_after=sc["paths_after"], change_index=int(sc["change_s"] * FS))
    r = S.receive(pr, n, FS, snr_db=25, seed=1, drops=sc.get("drops_r", ()))
    s = S.receive(pr, n, FS, start_s=D0 / FS, snr_db=25, seed=2, drops=sc.get("drops_s", ()), **kw_s)
    return s, r


def run(s, r, block_s=0.05, **kw):     # channel-level simulations: no digital mixer (mix_cycles_per_ch = 0)
    ds, dr = A.discriminator(s, FS), A.discriminator(r, FS)
    dsh, drh = A.highpass(ds, FS), A.highpass(dr, FS)
    return C.replay(s, r, ds, dr, dsh, drh, FS, block_s, (64, len(s)), (64, len(r)), **kw)


def test_replay_is_causal_future_samples_cannot_change_past_predictions():
    """Replace everything after 2.0 s with unrelated signal: every prediction and score for blocks that end
    before 2.0 s must be bit-identical (the non-causal interpolation column is excluded by design)."""
    s, r = make(SCENARIOS["drift_only"])
    rows_a, _, _ = run(s, r)
    s2 = s.copy()
    cut = int(2.0 * FS)
    s2[cut:] = S.receive(S.program(99), len(s) - cut, FS, snr_db=25, seed=7)
    rows_b, _, _ = run(s2, r)
    early_a = [x for x in rows_a if x["p"] + int(0.05 * FS) <= cut]
    early_b = [x for x in rows_b if x["p"] + int(0.05 * FS) <= cut]
    assert len(early_a) == len(early_b) > 10
    for x, y in zip(early_a, early_b):
        for k in ("D_hat", "cfo_hat", "pred_abs", "pred_phase_err", "D_meas", "oracle_abs"):
            assert x[k] == y[k]


def test_causal_prediction_tracks_drifting_clocks():
    """With drifting rate and CFO, the causal 50 ms predictor keeps |rho| > 0.95 and phase RMS < 0.2 rad
    in steady state, while the constant (acquisition-only) correction does not."""
    s, r = make(SCENARIOS["drift_only"])
    rows, ev, acq = run(s, r)
    sm = C.summarise(rows, ev, 0.05, 0.5, 0)
    assert acq is not None and sm["causal"]["median"] > 0.95 and sm["causal"]["phase_rms_rad"] < 0.2
    assert sm["causal"]["coherent_gain"] > 0.95
    assert sm["constant"]["median"] < 0.5 * sm["causal"]["median"] or sm["constant"]["coherent_gain"] < 0.5
    assert [e for e in ev if e["type"] == "step"] == []


@pytest.mark.parametrize("name", ["single_sample_surv", "burst37_ref", "long5000_surv", "multiple_mixed"])
def test_known_losses_detected_with_size_sign_and_bounded_latency(name):
    """Every loss found (recall 1), no false steps (precision 1), size error <= 0.1 channel samples,
    detection latency <= 4 blocks (200 ms)."""
    sc = SCENARIOS[name]
    s, r = make(sc)
    rows, ev, _ = run(s, r)
    sc_ = C.score(ev, sc["truth"], 0.05)
    assert sc_["recall"] == 1.0 and sc_["precision"] == 1.0, (sc_, ev)
    for m in sc_["matches"]:
        assert abs(m["size_err"]) <= 0.1
        assert 0 <= m["latency_s"] <= 0.2
        assert m["classification"] == "consistent_with_sample_loss"


@pytest.mark.parametrize("name", ["drift_only", "multipath_change_far"])
def test_no_false_steps_without_losses(name):
    s, r = make(SCENARIOS[name])
    rows, ev, _ = run(s, r)
    assert [e for e in ev if e["type"] == "step"] == []


@pytest.mark.parametrize("who", ["reference", "surveillance"])
def test_single_raw_sample_loss_end_to_end(who):
    """One RAW sample (1.024 MS/s) lost = 0.5 channel samples, through uint8 + extraction (station mixed from
    +200 kHz).  Detected with the right sign, and both physical signatures (half-sample quantisation, predicted
    mixer + CFO phase jump) hold."""
    raw_fs, dur = 1_024_000, 3.0
    n = int(dur * raw_fs)
    pr = S.program(31)
    j = int(1.5 * raw_fs)
    dr_, ds_ = ([(j, 1)], ()) if who == "reference" else ((), [(j, 1)])
    r = S.receive(pr, n, raw_fs, carrier_hz=200_000, snr_db=30, seed=1, drops=dr_)
    s = S.receive(pr, n, raw_fs, start_s=2 * D0 / raw_fs, carrier_hz=200_000, snr_db=30, seed=2,
                  rate_ppm=-0.8, cfo_hz=77.0, cfo_rate_hz_s=-0.6, drops=ds_)
    xr, _ = A.extract_stream(S.to_u8(r), 0, n, raw_fs, 200_000)
    xs, _ = A.extract_stream(S.to_u8(s), 0, n, raw_fs, 200_000)
    rows, ev, _ = run(xs, xr, mix_cycles_per_ch=200_000 / FS)
    truth = [{"t": (j / 2 - D0) / FS, "size": -0.5}] if who == "reference" else [{"t": j / 2 / FS, "size": 0.5}]
    sc_ = C.score(ev, truth, 0.05)
    assert sc_["recall"] == 1.0 and sc_["precision"] == 1.0, (sc_, ev)
    assert abs(sc_["matches"][0]["size_err"]) <= 0.1
    step = [e for e in ev if e["type"] == "step"][0]
    assert step["classification"] == "consistent_with_sample_loss", step
    assert abs(step["phase_err_rad"]) < 0.3


def test_close_multipath_change_is_declared_but_flagged_inconsistent_with_sample_loss():
    """A strong echo appearing 6 us after the direct path shifts the delay estimate by a non-integer number
    of raw samples: the detector fires (documented limitation) but the step fails the loss signatures."""
    s, r = make(SCENARIOS["multipath_change_close"])
    rows, ev, _ = run(s, r)
    steps = [e for e in ev if e["type"] == "step"]
    assert steps and all(e["classification"] == "inconsistent_alternative_explanation" for e in steps)
