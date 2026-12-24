"""RESEARCH module (Task 005B-2, xdop-fa-0.2x) - synthetic data only.  The cached residual-map operator, the
injection statistic and the direct-path gain estimator must reproduce the frozen operators / known truth."""
import numpy as np

from deltabox.analysis import broadcast_003b as B3
from deltabox.dsp import discriminate as D
from deltabox.dsp import sourcesim as SS
from deltabox.research import xdop as XD
from deltabox.research import xdop_fa as FA

FS = 512_000
N = 262_144


def _scene():
    c, _ = SS.scene(seed=5, n=N, multipath=((1.0, 0.1), (7.0, 0.03)), prog_kw=dict(n_tones=24))
    return c


def test_cached_operator_equals_frozen_apply_component():
    c = _scene()
    ex = D.explain(c, FS, XD.XCFG, keep_signals=True)
    t = XD.unit_echo(c, ex["_fit"].g_direct, 12, 63.0)
    _, Rt = D.apply_component(ex, c, t, FS)
    assert np.array_equal(FA.r_operator(ex, c)(t), Rt)


def test_injection_statistic_equals_with_component():
    c = _scene()
    ex = D.explain(c, FS, XD.XCFG, keep_signals=True)
    t = XD.unit_echo(c, ex["_fit"].g_direct, 12, 63.0)
    Rt = FA.r_operator(ex, c)(t)
    z = FA.zmax_levels(ex["R"], Rt, ex["freqs"], ex["taus"], 12, 63.0, np.array([-40.0]))[0]
    exa = XD.with_component(ex, 0 * Rt, Rt, 10 ** (-40 / 20))
    Z = np.abs(exa["R"]) ** 2 / exa["b"][:, None]
    i = list(ex["taus"]).index(12)
    win = np.abs(ex["freqs"] - 63.0) <= 0.5
    assert abs(z - 10 * np.log10(Z[i - 1:i + 2][:, win].max())) < 1e-6


def test_direct_gain_recovers_an_applied_frequency_offset():
    c = _scene()
    base = FA.direct_gain(c)["cfo_res_hz"]
    for v in (0.02, 0.2):
        got = FA.direct_gain(FA._perturb(c, "cfo_hz", v))["cfo_res_hz"] - base
        assert abs(got - v) < 2e-3


def test_zones_partition_doppler():
    assert [FA.zone_of(f) for f in (0.0, -3.0, 3.125, 6.0, -49.0, 50.5, 99.0)] == \
        ["slow", "slow", "edge3_6", "edge3_6", "mid", "outer", "outer"]
    assert FA.region_of(-4) == "neg" and FA.region_of(3) == "near" and FA.region_of(4) == "pos"


def test_research_outputs_are_isolated_and_labelled():
    assert FA.OUT.endswith("phase5_task005b2") and "EXPLORATORY" in FA.LABEL and B3.CFG["fmax"] == 50.0
