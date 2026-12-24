"""SIMULATED data only: Phase 4 Task 003A passive-radar CAF, cancellation, CPI construction and controls.

Channel-level scenes at 512 kS/s from dsp/radarsim (exact-time FM), deterministic seeds, <= 3 s each.
Detection threshold used throughout: 13 dB over the robust map floor (map-level false-alarm control, see report).
"""
import json
import os

import numpy as np
import pytest

from deltabox.dsp import align as A
from deltabox.dsp import caf as X
from deltabox.dsp import causal as C
from deltabox.dsp import cpi as P
from deltabox.dsp import fmsim as S
from deltabox.dsp import radarsim as R

FS = 512_000
TM, TL = 64, 16
THR = 13.0
PK = dict(n_tones=24)
TAPS = tuple(range(-8, 17))


def aligned(n=128_000, **kw):
    """Scene already aligned (no receiver impairments): s_cpi[n] = s[TM + n], r_al[m] = r_ext[m + TM]."""
    s, r, truth = R.scene(n=TM + n + TL, prog_kw=PK, **kw)
    return s[TM:TM + n], r, truth


def best(m):
    i, j = np.unravel_index(np.argmax(m["power"]), m["power"].shape)
    return int(m["taus"][i]), float(m["freqs"][j])


def features(m, f_excl=5.0, exclude=None):
    fl, _ = X.noise_floor(m["power"], m["freqs"], f_excl)
    return X.peaks_over(m["power"], m["taus"], m["freqs"], fl, THR, exclude=exclude, max_n=1000), fl


# ---------------------------------------------------------------- conventions -------------------------------------
@pytest.mark.parametrize("tau,fd", [(5, 12.0), (11, -7.0), (-3, 4.0), (0, 20.0)])
def test_caf_delay_and_doppler_sign(tau, fd):
    """An echo injected at excess delay tau (later than the direct path) with Doppler +fd peaks at (+tau, +fd).
    (tau = -3 is a non-physical injection used only to check the sign of the delay axis.)"""
    s, r, _ = aligned(seed=2, dpi=0.0, multipath=(), targets=((tau, 1.0, fd),), surv_noise_db=-20)
    m = X.caf(s, r, TM, np.arange(-8, 17), FS, fmax=30)
    t_b, f_b = best(m)
    assert t_b == tau
    assert abs(f_b - fd) <= m["doppler_bin_hz"] / 2 + 1e-9


def test_caf_normalisation_and_white_noise_floor():
    s, r, _ = aligned(seed=3, multipath=(), ref_noise_db=-60, surv_noise_db=-60)
    m = X.caf(s, r, TM, np.arange(-4, 5), FS)
    assert abs(m["power"][4].max() - 1.0) < 2e-3          # s = r_al: |chi_n(0, 0)| = 1
    rng = np.random.default_rng(1)
    w = (rng.standard_normal(len(s)) + 1j * rng.standard_normal(len(s))).astype(np.complex64)
    mw = X.caf(w, r, TM, np.arange(-16, 17), FS)
    fl, _ = X.noise_floor(mw["power"], mw["freqs"], 0.0)
    # white surveillance x any reference: the product is white, floor = 1/N_eff (median/ln2 estimator)
    assert abs(10 * np.log10(fl) - mw["floor_theory_db"]) < 1.0


def test_partial_windows_are_rejected_not_truncated():
    s, r, _ = aligned(seed=4)
    with pytest.raises(ValueError, match="whole number"):
        X.caf(s[:-100], r, TM, [0], FS)
    with pytest.raises(ValueError, match="whole number"):
        X.cancel(s, r, TM, (0,), seg=30_000)
    with pytest.raises(ValueError, match="cover"):
        X.caf(s, r, TM, [TM + 1], FS)


def test_doppler_droop_reported_and_small():
    m = X.caf(*aligned(seed=4)[:2], TM, [0], FS, fmax=50)
    assert 0.998 < m["droop_at_fmax"] <= 1.0
    assert m["doppler_ambiguity_hz"] == FS / 256 / 2


# ---------------------------------------------------------------- cancellation ------------------------------------
def test_cancellation_removes_direct_path_and_static_multipath():
    s, r, _ = aligned(seed=5, ref_noise_db=-45, surv_noise_db=-45)
    taus = np.arange(-8, 17)
    m0 = X.caf(s, r, TM, taus, FS)
    e, inf = X.cancel(s, r, TM, TAPS)
    m1 = X.caf(e, r, TM, taus, FS)
    assert inf["suppression_db"] > 35
    zero = np.argmin(np.abs(m1["freqs"]))
    for tau in (0, 1, 3, 7):                         # direct path and the static echoes (1, 2.6, 7 samples)
        i = list(taus).index(tau)
        assert 10 * np.log10(m1["power"][i, zero] / m0["power"][i, zero]) < -30
    ep, ip = X.cancel(s, r, TM, (0,))
    assert 15 < ip["suppression_db"] < inf["suppression_db"]   # projection leaves the multipath


def test_weak_target_recovered_only_after_cancellation():
    """-45 dB echo at (6 samples, +15 Hz) under 0 dB direct path and -10..-30 dB static multipath."""
    s, r, _ = aligned(n=256_000, seed=6, targets=((6, 10 ** (-45 / 20), 15.0),), ref_noise_db=-40, surv_noise_db=-40)
    taus = np.arange(-8, 17)
    m0 = X.caf(s, r, TM, taus, FS)
    f0, fl0 = features(m0)
    hit0 = [p for p in f0 if abs(p["tau"] - 6) <= 1 and abs(p["f_hz"] - 15) <= 1]
    e, _ = X.cancel(s, r, TM, TAPS)
    m1 = X.caf(e, r, TM, taus, FS)
    f1, fl1 = features(m1)
    hit1 = [p for p in f1 if abs(p["tau"] - 6) <= 1 and abs(p["f_hz"] - 15) <= 1]
    assert not hit0 or hit0[0]["snr_db"] < hit1[0]["snr_db"] - 10
    assert hit1 and hit1[0]["snr_db"] > 20
    assert f1[0]["tau"] == 6 and abs(f1[0]["f_hz"] - 15) <= 1        # strongest remaining feature is the target


def test_batched_cancellation_suppresses_slow_targets():
    """Cancellation-induced target suppression: a 3 Hz zero-delay echo survives whole-CPI LS but is largely
    removed by 50 ms batched LS (f * seg / fs = 0.15); a 40 Hz echo survives both."""
    s, r, _ = aligned(n=256_000, seed=7, multipath=(), targets=((0, 0.01, 3.0), (2, 0.01, 40.0)),
                      ref_noise_db=-50, surv_noise_db=-50)
    out = {}
    for name, seg in (("eca", None), ("ecab", 25_600)):
        e, _ = X.cancel(s, r, TM, TAPS, seg=seg)
        m = X.caf(e, r, TM, np.arange(-8, 17), FS)
        out[name] = (X.cell(m, 0, 3.0)[1], X.cell(m, 2, 40.0)[1])
    slow_loss = 10 * np.log10(out["eca"][0] / out["ecab"][0])
    fast_loss = 10 * np.log10(out["eca"][1] / out["ecab"][1])
    assert slow_loss > 10
    assert abs(fast_loss) < 3


def test_canceller_is_linear_in_surveillance():
    """The MDS analysis relies on P(s_bg + a t) = P(s_bg) + a P(t) for a canceller built from the reference only."""
    s, r, _ = aligned(seed=12)
    t, _, _ = aligned(seed=12, dpi=0.0, multipath=(), targets=((3, 1.0, 5.0),), surv_noise_db=-80)
    cn = X.Canceller(r, TM, len(s), TAPS, seg=25_600)
    a = 0.0123
    lhs, _ = cn.apply((s + a * t).astype(np.complex64))
    e1, _ = cn.apply(s)
    e2, _ = cn.apply(t)
    assert np.max(np.abs(lhs - (e1 + a * e2))) < 1e-5 * np.max(np.abs(e1))


# ---------------------------------------------------------------- negative controls ------------------------------
@pytest.mark.parametrize("kind", ["noise_only", "unrelated_reference"])
def test_negative_controls_give_no_features(kind):
    kw = dict(dpi=0.0, multipath=()) if kind == "noise_only" else dict(ref_prog_seed=99)
    s, r, truth = aligned(n=256_000, seed=8, **kw)
    m = X.caf(s, r, TM, np.arange(-16, 33), FS)
    f, _ = features(m, f_excl=0.0)
    assert f == []
    if kind == "unrelated_reference":
        assert truth["unrelated_reference"]


# ---------------------------------------------------------------- CPI construction -------------------------------
def fake_rows(n=12, N=25_600, p0=1000, bad=(), gap_at=None):
    rows = []
    p = p0
    for k in range(n):
        if gap_at is not None and k == gap_at:
            p += N                                   # one block missing from the grid
        ok = k not in bad
        rows.append({"k": k, "p": p, "t_s": (p + N / 2) / FS, "valid": ok, "status": "confident" if ok else "weak",
                     "state": "tracking" if ok else "measurement_failed", "D_hat": 10.25, "cfo_hat": 0.0,
                     "Phi_meas": 0.1, "phase_resid": 0.0, "D_meas": 10.25})
        p += N
    return rows


def test_invalid_blocks_and_guards_reject_cpis():
    N = 25_600
    rows = fake_rows(bad=(5,))
    starts, rej = P.valid_starts(rows, 3, N, [], FS, hop=1, guard=1)
    covered = {k for k0 in starts for k in range(k0 - 1, k0 + 4)}
    assert 5 not in covered                          # neither inside a CPI nor as its guard block
    assert rej.get("invalid_block", 0) > 0
    assert P.check_span(P.index_rows(rows), 2, 3, N, [], FS) is not None


def test_grid_gaps_and_discontinuity_events_reject_cpis():
    N = 25_600
    rk = P.index_rows(fake_rows(gap_at=6))
    assert "discontinuous" in P.check_span(rk, 4, 4, N, [], FS)
    rk = P.index_rows(fake_rows())
    t_step = rk[6]["t_s"]
    for ev in ({"type": "step", "t_first": t_step, "t_detect": t_step + 0.05},
               {"type": "invalid_interval", "t_from": t_step, "t_to": t_step + 0.1},
               {"type": "monitor_data_gap", "t": t_step}):
        assert "discontinuity" in P.check_span(rk, 4, 4, N, [ev], FS)
    assert P.check_span(rk, 4, 4, N, [{"type": "lock", "t": t_step}], FS) is None
    with pytest.raises(ValueError):
        P.build(P.ArraySource(np.zeros(10 ** 6, np.complex64)), P.ArraySource(np.zeros(10 ** 6, np.complex64)),
                fake_rows(bad=(6,)), 4, 4, FS, N)


def test_frac_fir_matches_exact_time_signal():
    pr = S.program(3, n_tones=24)
    n = 40_000
    x = R.receive(pr, n, FS, [(0.0, 1.0, 0.0, None)])
    for D in (0.0, 0.3, 0.75, 17.4):
        want = R.receive(pr, n, FS, [(-D / FS, 1.0, 0.0, None)])          # x(m + D) exactly
        got = P.shift_read(P.ArraySource(x), 100, n - 200, D)
        err = np.sum(np.abs(got - want[100:n - 200]) ** 2) / np.sum(np.abs(want[100:n - 200]) ** 2)
        assert 10 * np.log10(err) < -55, (D, 10 * np.log10(err))


def sync_scene(targets=(), seed=11, dur=3.0, D0=2478.3, base=5000, cfo_hz=7.5):
    imp = dict(rate_ppm=-0.3, cfo_hz=cfo_hz, cfo_rate_hz_s=-0.01, phase0=0.4)
    s, r, truth = R.scene(seed=seed, n=int(dur * FS), targets=targets, D0=D0, impair=imp, prog_kw=PK)
    ds, dr = A.discriminator(s, FS), A.discriminator(r, FS)
    rows, ev, _ = C.replay(s, r, ds, dr, A.highpass(ds, FS), A.highpass(dr, FS), FS, 0.05, (64, len(s)), (64, len(r)))
    # absolute indexing: shift both streams' rows to an arbitrary base, as in a recording that started earlier
    rows = [dict(x, p=x["p"] + base, t_s=x["t_s"] + base / FS) for x in rows]
    ev = [dict(e, **{k: e[k] + base / FS for k in ("t", "t_first", "t_detect") if k in e}) for e in ev]
    return P.ArraySource(s, base), P.ArraySource(r, base), rows, ev, truth


def test_sample_index_alignment_through_causal_sync():
    """Direct path lands at tau = 0 exactly, a 4-sample echo at tau = 4, with absolute indices preserved."""
    ss, sr, rows, ev, _ = sync_scene(targets=((4, 0.03, 9.0),))
    starts, _ = P.valid_starts(rows, 20, 25_600, ev, FS, guard=2)
    assert starts
    for mode in ("causal", "smooth"):
        c = P.build(ss, sr, rows, starts[0], 20, FS, 25_600, mode=mode, events=ev, guard=2)
        assert c["n0"] == P.index_rows(rows)[starts[0]]["p"]
        m = X.caf(c["s"], c["r_ext"], c["o"], np.arange(-8, 17), FS)
        assert best(m) == (0, 0.0)
        e, _ = X.cancel(c["s"], c["r_ext"], c["o"], TAPS)
        me = X.caf(e, c["r_ext"], c["o"], np.arange(-8, 17), FS)
        t_b, f_b = best(me)
        assert t_b == 4 and abs(f_b - 9.0) <= 0.5


@pytest.mark.parametrize("cfo_hz", [-17.0, 17.0, 31.0])
def test_smooth_model_handles_cfo_above_block_nyquist(cfo_hz):
    """Regression: per-block phases are sampled at 20 Hz; with |CFO| > 10 Hz a plain np.unwrap aliases the CFO by
    multiples of 20 Hz and the CPI decorrelates.  The smooth model must keep coherence ~ the live score."""
    ss, sr, rows, ev, _ = sync_scene(cfo_hz=cfo_hz, seed=17)
    k0 = P.valid_starts(rows, 20, 25_600, ev, FS, guard=2)[0][0]
    c = P.build(ss, sr, rows, k0, 20, FS, 25_600, mode="smooth", events=ev, guard=2)
    assert abs(c["sync"]["cfo_hz_mid"] - cfo_hz) < 0.5
    assert abs(A.coherence(c["s"], c["r_ext"][c["o"]:c["o"] + c["N"]])) > 0.99


def test_smooth_model_refuses_inconsistent_phase():
    rows = fake_rows()
    for i, r in enumerate(rows):
        r["Phi_meas"] = 3.0 * i                      # 3 rad per block while the tracker says 0 Hz
    with pytest.raises(ValueError, match="disagrees"):
        P.models(P.index_rows(rows), 3, 4, FS, "smooth", guard=2)


def test_causal_mode_reproduces_phase3_correction():
    ss, sr, rows, ev, _ = sync_scene()
    rk = P.index_rows(rows)
    k0 = P.valid_starts(rows, 4, 25_600, ev, FS)[0][0]
    c = P.build(ss, sr, rows, k0, 4, FS, 25_600, mode="causal", events=ev)
    r = rk[k0 + 1]
    p, N = r["p"], 25_600
    cf = r["cfo_hat"]
    want_s = A.cfo_rotate(ss.get(p, p + N), p, cf, FS, P.phi_hat(r) - 2 * np.pi * cf * r["t_s"])
    got_s = c["s"][N:2 * N]
    assert np.max(np.abs(got_s - want_s)) < 1e-5 * np.max(np.abs(want_s))
    # coherence with the Phase 3 aligned reference equals the live 'pred_abs' score of that block
    sc, ra = A.corrected_block(ss.arr, sr.arr, p - ss.base, N, r["D_hat"], cf,
                               P.phi_hat(r) - 2 * np.pi * cf * r["t_s"] + 2 * np.pi * cf * ss.base / FS, FS)
    assert abs(abs(A.coherence(sc, ra)) - r["pred_abs"]) < 1e-6
    assert abs(abs(A.coherence(got_s, c["r_ext"][c["o"] + N:c["o"] + 2 * N])) - r["pred_abs"]) < 2e-4


def test_smooth_sync_reduces_tracker_mirror_of_slow_zero_delay_echo():
    """Known hazard: the per-block causal tracker follows the phase perturbation of a slow zero-delay echo, which
    halves it and creates a mirror at -f.  The CPI-smooth model must keep the true sign dominant."""
    ss, sr, rows, ev, _ = sync_scene(targets=((0, 0.03, 1.5),), dur=4.5, seed=13)
    k0 = P.valid_starts(rows, 40, 25_600, ev, FS, guard=10)[0][0]
    res = {}
    for mode in ("causal", "smooth"):
        c = P.build(ss, sr, rows, k0, 40, FS, 25_600, mode=mode, events=ev, guard=10)
        e, _ = X.cancel(c["s"], c["r_ext"], c["o"], TAPS)
        m = X.caf(e, c["r_ext"], c["o"], np.arange(-8, 17), FS, fmax=10)
        res[mode] = 10 * np.log10(X.cell(m, 0, 1.5)[1] / X.cell(m, 0, -1.5)[1])
    assert res["smooth"] > 10                       # true sign dominates by > 10 dB
    assert res["smooth"] > res["causal"] + 5


# ---------------------------------------------------------------- reproducibility --------------------------------
def test_processing_is_deterministic_and_configs_hash_stably():
    s, r, _ = aligned(seed=9, targets=((3, 0.01, -6.0),))
    outs = []
    for _ in range(2):
        e, inf = X.cancel(s, r, TM, TAPS)
        m = X.caf(e, r, TM, np.arange(-4, 9), FS)
        outs.append((e, m["chi"], inf["weights_first"]))
    assert np.array_equal(outs[0][0], outs[1][0]) and np.array_equal(outs[0][1], outs[1][1])
    assert outs[0][2] == outs[1][2]
    cfg = {"taps": list(TAPS), "L": 256, "win": "hann", "mode": "smooth"}
    assert X.config_hash(cfg) == X.config_hash(json.loads(json.dumps(cfg)))
    assert X.config_hash(cfg) != X.config_hash(dict(cfg, win="rect"))


def test_recording_source_and_integrity(tmp_path):
    """RecordingSource == extract_stream over the whole stream (after warm-up); a tampered file stops open_run."""
    from deltabox.analysis import radar_input as RI
    from deltabox.capture import dualfile as DF
    rate, off = 1_024_000, 200_000
    pr = S.program(5, n_tones=24)
    n = 400_000
    x = R.receive(pr, n, rate, [(0.0, 1.0, 0.0, None)], carrier_hz=off, noise_rms=0.05, seed=1)
    u8 = S.to_u8(x)
    whole, _ = A.extract_stream(u8, 0, n, rate, off, dc=127.4)
    src = RI.RecordingSource(u8, rate, off)
    got = src.get(1000, 9000)
    assert np.max(np.abs(got - whole[1000:9000])) < 1e-4
    with pytest.raises(IndexError):
        src.get(10, 100)
    # minimal run directory with a manifest
    d = tmp_path / "run"
    d.mkdir()
    (d / "live_sync_rows.jsonl").write_text('{"k": 0}\n')
    (d / "live_sync.json").write_text(json.dumps({"config": {"rate": rate, "offset_hz": off, "block_s": 0.05},
                                                  "events": []}))
    man = {"files": {fn: {"sha256": DF.sha256_file(os.path.join(d, fn)), "bytes": os.path.getsize(os.path.join(d, fn))}
                     for fn in ("live_sync_rows.jsonl", "live_sync.json")}}
    (d / "manifest.json").write_text(json.dumps(man))
    (d / "live_sync_rows.jsonl").write_text('{"k": 1}\n')
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        RI.open_run(str(d), verify_iq=False)
