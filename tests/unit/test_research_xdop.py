"""RESEARCH module (Task 005B, xdop-research-0.1) - synthetic data only.  The frozen +-50 Hz detector must stay
untouched; the +-100 Hz mode is a separate configuration of the same unchanged code."""
import numpy as np

from deltabox.analysis import broadcast_003b as B3
from deltabox.dsp import discriminate as D
from deltabox.dsp import sourcesim as SS
from deltabox.research import xdop as XD

FS = 512_000
N = 262_144                                     # 0.512 s, a whole number of 256-sample batches


def _scene(targets=()):
    c, _ = SS.scene(seed=3, n=N, multipath=((1.0, 0.1), (7.0, 0.03)), targets=targets, prog_kw=dict(n_tones=24))
    return c


def test_frozen_configuration_is_unchanged_and_research_differs_only_in_fmax():
    assert D.DEFAULT["fmax"] == 50.0 and B3.CFG["fmax"] == 50.0
    diff = {k for k in XD.XCFG if XD.XCFG[k] != D.DEFAULT[k]}
    assert diff == {"fmax"} and XD.XCFG["fmax"] == 100.0
    a, b = XD.config_record(), XD.config_record()
    assert a["config_sha256"] == b["config_sha256"] and a["version"] == XD.VERSION


def test_sliced_maps_equal_a_direct_frozen_explain():
    c = _scene()
    exf = D.explain(c, FS, B3.CFG)
    exs = XD.slice_frozen(XD.explain(c, "x100"))
    for k in ("O", "R", "Pred", "b", "b_obs", "retention_map", "retention_db", "freqs"):
        assert np.array_equal(np.asarray(exf[k]), np.asarray(exs[k])), k
    amb = D.self_ambiguity(c, FS, dtau=48)
    fa, sa = D.classify(exf, 13.76, amb, cfg=B3.CFG)
    fb, sb = D.classify(exs, 13.76, amb, cfg=B3.CFG)
    assert sa == sb and [(f["tau"], f["f_hz"], f["label"]) for f in fa] == [(f["tau"], f["f_hz"], f["label"]) for f in fb]


def test_extended_map_sees_an_echo_outside_the_frozen_span():
    c = _scene(targets=((20, 10 ** (-30 / 20), 75.0),))
    ex = XD.explain(c, "x100")
    assert abs(ex["freqs"]).max() <= 100.0 and abs(ex["freqs"]).max() > 99.0
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    i = list(ex["taus"]).index(20)
    j = int(np.argmax(Z[i]))
    assert abs(ex["freqs"][j] - 75.0) <= 1.0 / (N / FS) and Z[i, j] > 30.0
    exs = XD.slice_frozen(ex)
    assert abs(exs["freqs"]).max() <= 50.0                  # the frozen span cannot contain it


def test_edge_guard_moves_to_the_new_boundary():
    c = _scene()
    ex = XD.explain(c, "x100")
    T = N / FS
    cols = D._edge_cols(ex["freqs"], T, XD.XCFG)
    assert cols[np.abs(ex["freqs"]) > 100.0 - 2.0 / T].all() and not cols[np.abs(ex["freqs"]) <= 50.0].any()
    m = D.search_mask(ex, "positive", XD.XCFG)
    assert not m[:, np.abs(ex["freqs"]) > 100.0 - 2.0 / T].any()


def test_mirror_is_an_involution():
    c = _scene()
    ex = XD.explain(c, "x100")
    amb = XD.ambiguity(c, "x100")
    em, am = XD.mirrored(*XD.mirrored(ex, amb))
    assert np.array_equal(np.asarray(em["R"]), np.asarray(ex["R"])) and np.array_equal(am["P"], amb["P"])
