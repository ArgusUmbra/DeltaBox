"""Phase 4 Task 003B: broadcast-explanation model, source discrimination, REM records (synthetic data only)."""
import numpy as np
import pytest

from deltabox.dsp import broadcast as B
from deltabox.dsp import caf as X
from deltabox.dsp import discriminate as D
from deltabox.dsp import rem as M
from deltabox.dsp import sourcesim as SS

FS = 512_000
N = 128_000                      # 0.25 s: 500 batches of 256
MP = ((1.0, 0.1), (2.6, 0.05), (7.0, 0.0316), (23.0, 0.0178))


def _scene(**kw):
    kw.setdefault("prog_kw", dict(n_tones=24))
    kw.setdefault("multipath", MP)
    return SS.scene(n=N, **kw)


@pytest.fixture(scope="module")
def clutter():
    return _scene(seed=11, mains=SS.MAINS_MEASURED)[0]


# ---------------------------------------------------------------- model
def test_batch_caf_equals_caf_module(clutter):
    c = clutter
    taus = np.arange(-8, 9)
    Y = B.caf_batches(c["s"], c["r_ext"], c["o"], taus)
    chi, fr = B.batches_to_map(Y, B.window_energy(c["s"]), B.window_energy(c["r_ext"][c["o"]:c["o"] + N]), FS)
    m = X.caf(c["s"], c["r_ext"], c["o"], taus, FS)
    assert np.allclose(fr, m["freqs"])
    assert np.max(np.abs(chi - m["chi"])) < 1e-6 * np.max(np.abs(m["chi"]))


def test_static_model_removes_multipath_and_profile_is_measured():
    c, _ = _scene(seed=12, ref_noise_db=-50, surv_noise_db=-50)
    fit = B.BroadcastModel(c["r_ext"], c["o"], N, FS, static_taps=range(-16, 33)).fit(c["s"])
    assert fit.info["suppression_db"] > 40
    # measured zero-Doppler profile: the -35 dB path at 23 samples raises its cell above the same scene without it
    # (it sits on the direct path's own FM correlation sidelobes, ~-30 dB, so it is not a clean peak)
    c2, _ = _scene(seed=12, ref_noise_db=-50, surv_noise_db=-50, multipath=MP[:3])
    cfg = {"taus": [-24, 24], "static_taps": [-24, 24]}
    p1 = D.explain(c, FS, cfg=cfg, mains_hz=None)["zero_doppler_profile"]
    p2 = D.explain(c2, FS, cfg=cfg, mains_hz=None)["zero_doppler_profile"]
    assert 10 * np.log10(p1[24 + 23] / p2[24 + 23]) > 3.0
    assert abs(10 * np.log10(p1[24 - 23] / p2[24 - 23])) < 1.0


def test_mains_frequency_and_model_gain(clutter):
    c = clutter
    st = B.BroadcastModel(c["r_ext"], c["o"], N, FS, static_taps=range(-16, 33))
    e0 = st.fit(c["s"])
    f, info = B.mains_frequency(B.relative_residual(e0.e, c["r_ext"], c["o"], c["s"]), 0, FS)
    assert f is not None and abs(f - 60.0) < 0.02 and info["nominal_hz"] == 60.0
    full = B.BroadcastModel(c["r_ext"], c["o"], N, FS, static_taps=range(-16, 33), mains_hz=f, mains_h=24).fit(c["s"])
    assert full.info["suppression_db"] > e0.info["suppression_db"] + 2.0
    lines = full.mains_lines()
    assert lines["+2"] > lines["+3"] and abs(10 * np.log10(10 ** (lines["+2"] / 10) + 10 ** (lines["-2"] / 10)) + 28.0) < 3.0


def test_no_mains_line_reported_without_ripple():
    c, _ = _scene(seed=13)
    e0 = B.BroadcastModel(c["r_ext"], c["o"], N, FS, static_taps=range(-16, 33)).fit(c["s"])
    f, info = B.mains_frequency(B.relative_residual(e0.e, c["r_ext"], c["o"], c["s"]), 0, FS)
    assert f is None and info["line_to_neighbourhood_db"] < 10


def test_model_is_linear_and_preserves_doppler_echo(clutter):
    c = clutter
    model = B.BroadcastModel(c["r_ext"], c["o"], N, FS, static_taps=range(-48, 49), mains_hz=60.0, mains_h=24)
    fit = model.fit(c["s"])
    tt = np.arange(N) / FS
    t = (1e-2 * c["r_ext"][c["o"] - 12:c["o"] - 12 + N] * np.exp(2j * np.pi * 30.0 * tt)).astype(np.complex64)
    both = model.fit(c["s"] + t).e
    assert np.allclose(both, fit.e + fit.apply(t), atol=1e-6 * np.abs(both).max())
    m0 = X.caf(t, c["r_ext"], c["o"], [12], FS)
    m1 = X.caf(fit.apply(t), c["r_ext"], c["o"], [12], FS)
    j = int(np.argmin(np.abs(m0["freqs"] - 30.0)))
    kept = 10 * np.log10(np.abs(m1["chi"][0, j] * np.sqrt(m1["Es"])) ** 2 / np.abs(m0["chi"][0, j] * np.sqrt(m0["Es"])) ** 2)
    assert kept > -0.5                                          # a (12, +30 Hz) echo is not explained away (8 Doppler cells at T = 0.25 s)


def test_colour_factor():
    rng = np.random.default_rng(1)
    w1 = rng.standard_normal(N) + 1j * rng.standard_normal(N)
    w2 = rng.standard_normal(N) + 1j * rng.standard_normal(N)
    assert abs(10 * np.log10(B.colour_factor(w1, w2, FS))) < 0.3
    c, _ = _scene(seed=14)
    r = c["r_ext"][c["o"]:c["o"] + N]
    assert 10 * np.log10(B.colour_factor(r, r, FS)) > 3.0     # FM occupies ~1/3 of the channel


def test_parent_cleaning_removes_slow_zero_delay_leakage_and_predicts_retention():
    c, _ = _scene(seed=15, multipath=(), surv_noise_db=-45, ref_noise_db=-45)
    tt = np.arange(N) / FS
    ra = c["r_ext"][c["o"]:c["o"] + N]
    # slow direct-path gain/phase wander (1.3 Hz) and timing wander (0.05 samples at 0.9 Hz): pure leakage sources
    d = 0.05 * np.sin(2 * np.pi * 0.9 * tt)
    xr = np.interp(np.arange(N) + d, np.arange(-c["o"], len(c["r_ext"]) - c["o"]), c["r_ext"].real) +         1j * np.interp(np.arange(N) + d, np.arange(-c["o"], len(c["r_ext"]) - c["o"]), c["r_ext"].imag)
    lk = (0.03 * ra * np.cos(2 * np.pi * 1.3 * tt) + (xr - ra)).astype(np.complex64)
    taus = np.arange(-24, 25)
    Y = B.caf_batches(lk, c["r_ext"], c["o"], taus)
    Yc, _, ret = B.parent_clean(Y, c["r_ext"], c["o"], N, taus, (-1, 0, 1), band_hz=3.0)
    off = np.abs(taus) >= 4
    # >= 15 dB: the linear interpolation used to synthesise the timing wander adds some non-slow error
    assert np.sum(np.abs(Yc[off]) ** 2) < 10 ** -1.5 * np.sum(np.abs(Y[off]) ** 2)
    # predicted vs measured retention of a (tau, 0 Hz) component
    for tau in (6, 20):
        x = c["r_ext"][c["o"] - tau:c["o"] - tau + N]
        Yx = B.caf_batches(x, c["r_ext"], c["o"], taus)
        Yxc, _, _ = B.parent_clean(Yx, c["r_ext"], c["o"], N, taus, (-1, 0, 1), band_hz=3.0)
        w = X.window("hann", Yx.shape[1])
        i = list(taus).index(tau)
        meas = 10 * np.log10(abs(np.sum(w * Yxc[i])) ** 2 / abs(np.sum(w * Yx[i])) ** 2)
        assert abs(meas - ret[i]) < 1.0
    # a Doppler echo outside the cleaning band at a resolved delay is preserved
    x = (c["r_ext"][c["o"] - 9:c["o"] - 9 + N] * np.exp(2j * np.pi * 21.0 * tt)).astype(np.complex64)
    Yx = B.caf_batches(x, c["r_ext"], c["o"], taus)
    Yxc, _, _ = B.parent_clean(Yx, c["r_ext"], c["o"], N, taus, (-1, 0, 1), band_hz=3.0)
    i = list(taus).index(9)
    assert 10 * np.log10(np.sum(np.abs(Yxc[i]) ** 2) / np.sum(np.abs(Yx[i]) ** 2)) > -0.5


# ---------------------------------------------------------------- thresholds and classification
def test_threshold_and_meff_fit():
    rng = np.random.default_rng(2)
    M_true = 3000
    mx = np.array([rng.exponential(size=M_true).max() for _ in range(400)])
    m = D.fit_meff(mx)
    assert 0.8 * M_true < m < 1.25 * M_true
    z = D.threshold(0.01, M_true)
    assert abs(np.mean(mx > z) - 0.01) < 0.015


@pytest.fixture(scope="module")
def zmap():
    return D.threshold(0.01, 6000)


def test_clutter_only_scene_gives_no_distinct_candidate(clutter, zmap):
    ex = D.explain(clutter, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    feats, summ = D.classify(ex, zmap, D.self_ambiguity(clutter, FS, dtau=48))
    assert summ["DISTINCT_COMPONENT_CANDIDATE"] == 0
    assert ex["model_info"]["suppression_db"] > 25


@pytest.mark.parametrize("tau,f,label", [(20, 17.0, "DISTINCT_COMPONENT_CANDIDATE"),
                                         (-20, 17.0, "BROADCAST_COMPATIBLE_UNRESOLVED"),
                                         (20, 1.0, "BROADCAST_COMPATIBLE_UNRESOLVED")])
def test_echo_labels(tau, f, label, zmap):
    tg = (tau, 10 ** (-32 / 20), f) if tau >= 0 else None
    if tau >= 0:
        c, _ = _scene(seed=16, targets=(tg,))
    else:                                                      # non-physical advanced copy: a control
        c, _ = _scene(seed=16)
        tt = np.arange(N) / FS
        c["s"] = (c["s"] + 10 ** (-32 / 20) * c["r_ext"][c["o"] - tau:c["o"] - tau + N]
                  * np.exp(2j * np.pi * f * tt)).astype(np.complex64)
    ex = D.explain(c, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    feats, _ = D.classify(ex, zmap, D.self_ambiguity(c, FS, dtau=48))
    tol = 1.0 if abs(f) > 8 else 8.0                           # a slow echo spreads over the 4 Hz cells at T = 0.25 s
    hit = [x for x in feats if abs(x["tau"] - tau) <= 1 and abs(x["f_hz"] - f) <= tol]
    assert hit and hit[0]["label"] == label, (hit[:1], [(x["tau"], x["f_hz"], x["label"]) for x in feats[:6]])


def test_unassessable_quality_overrides(clutter, zmap):
    ex = D.explain(clutter, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    why = D.assess_quality(ex, {"valid": False, "reason": "step", "acf_width": 12.0})
    assert len(why) == 2
    feats, summ = D.classify(ex, zmap, unassessable=why)
    assert feats and all(f["label"] == "UNASSESSABLE" for f in feats)


# ---------------------------------------------------------------- spectral branch
@pytest.mark.parametrize("kind", ["none", "surv", "both", "spur"])
def test_spectral_branch_labels(kind):
    kw = {}
    if kind == "surv":
        kw["carriers"] = ((47_000.0, -45.0, "surv"),)
    elif kind == "both":
        kw["carriers"] = ((47_000.0, -45.0, "both", -40.0),)
    elif kind == "spur":
        kw["spur"] = (47_000.0, -45.0)
    c, _ = SS.scene(seed=17, n=4 * N, prog_kw=dict(n_tones=24), **kw)
    sp = D.spectral(c, FS)
    near = [f for f in sp["features"] if abs(f["f_hz"] - 47_000.0) < 300]
    if kind == "none":
        assert not near
    elif kind == "surv":
        assert near and near[0]["label"] == "DISTINCT_COMPONENT_CANDIDATE" and near[0]["coherence"] < sp["thr_coh"]
    elif kind == "both":
        assert near and near[0]["label"] == "DISTINCT_COMPONENT_CANDIDATE" and near[0]["coherence"] >= sp["thr_coh"]
    else:
        assert near and near[0]["label"] == "BROADCAST_COMPATIBLE_UNRESOLVED"
    assert sum(f["label"] != "BROADCAST_COMPATIBLE_UNRESOLVED" for f in sp["features"] if abs(f["f_hz"] - 47_000) > 300) <= 1


# ---------------------------------------------------------------- REM
def test_rem_record_groups_and_baseline_invalidation(clutter, zmap):
    ex = D.explain(clutter, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    feats, summ = D.classify(ex, zmap)
    fp, h = M.fingerprint({"station_hz": 100.0e6, "center_hz": 99.8e6, "rate": 1_024_000, "offset_hz": 200_000,
                           "gain_tenth_db": {"ref": 77, "surv": 125}, "roles": {}}, "cfg1")
    rec = M.record(ex, summ, None, {"valid": True, "coherence": 0.997}, {"run_id": "syn", "stream_time_s": [0, 0.25]}, h)
    assert set(rec) >= {"quality", "measured", "modeled", "hypothetical", "baseline"}
    assert len(__import__("json").dumps(rec)) < 4000
    bl = M.Baseline(h, criteria={"min_records": 4, "min_span_s": 0.0})
    for i in range(6):
        r = dict(rec, interval=dict(rec["interval"], stream_time_s=[i, i + 0.25]),
                 measured=dict(rec["measured"], residual_db_rel_direct=rec["measured"]["residual_db_rel_direct"] + 0.1 * i))
        bl.add(r)
    frozen = bl.freeze()
    z = M.deviation(dict(rec, measured=dict(rec["measured"], residual_db_rel_direct=rec["measured"]["residual_db_rel_direct"] + 5)), frozen)
    assert z["residual_db_rel_direct"] > 5
    _, h2 = M.fingerprint({"station_hz": 100.0e6, "center_hz": 99.8e6, "rate": 1_024_000, "offset_hz": 200_000,
                           "gain_tenth_db": {"ref": 77, "surv": 200}, "roles": {}}, "cfg1")
    with pytest.raises(ValueError):
        bl.add(dict(rec, fingerprint=h2))
    assert "invalid" in M.deviation(dict(rec, fingerprint=h2), frozen)


def test_spectral_band_finds_gated_modulated_signal_and_inherits_quality():
    mod = (dict(f_hz=55_000.0, power_db=-40.0, dev_hz=2500.0, where="surv", on=(0.5, 1.0), seed=4),)
    c, _ = SS.scene(seed=18, n=4 * N, prog_kw=dict(n_tones=24), modulated=mod)
    sp = D.spectral(c, FS)
    near = [f for f in sp["features"] if abs(f["f_hz"] - 55_000.0) <= 5_000.0]
    assert near and near[0]["label"] == "DISTINCT_COMPONENT_CANDIDATE"
    assert not [f for f in sp["features"] if abs(f["f_hz"] - 55_000.0) > 5_000.0]
    sp2 = D.spectral(c, FS, unassessable=["validity gate: step"])
    assert sp2["features"] and all(f["label"] == "UNASSESSABLE" for f in sp2["features"])


def test_strong_echo_sidelobes_are_not_distinct(zmap):
    c, _ = _scene(seed=19, targets=((12, 10 ** (-30 / 20), 23.0),))
    ex = D.explain(c, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    feats, summ = D.classify(ex, zmap, D.self_ambiguity(c, FS, dtau=48))
    dist = [(f["tau"], f["f_hz"]) for f in feats if f["label"] == "DISTINCT_COMPONENT_CANDIDATE"]
    assert len(dist) == 1 and dist[0][0] == 12 and abs(dist[0][1] - 23.0) <= 1.0, dist
    assert any(f["evidence"][0].startswith("self-ambiguity sidelobe") for f in feats)


def test_search_and_control_regions_are_mirror_images(clutter):
    ex = D.explain(clutter, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    pos, neg = D.search_mask(ex, "positive"), D.search_mask(ex, "negative")
    assert pos.sum() > 0 and abs(int(pos.sum()) - int(neg.sum())) <= 0.05 * pos.sum()
    assert not (pos & neg).any()


def test_map_edge_features_are_unresolved(zmap):
    c, _ = _scene(seed=20, targets=((24, 10 ** (-32 / 20), 17.0),))          # on the last delay row of the map
    ex = D.explain(c, FS, cfg={"taus": [-24, 24], "static_taps": [-24, 24]})
    feats, _ = D.classify(ex, zmap, D.self_ambiguity(c, FS, dtau=48))
    hit = [f for f in feats if f["tau"] == 24 and abs(f["f_hz"] - 17.0) <= 1.0]
    assert hit and hit[0]["label"] == "BROADCAST_COMPATIBLE_UNRESOLVED"
    assert any(e.startswith("map edge") for e in hit[0]["evidence"])
