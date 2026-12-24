"""Task 006B (EXPERIMENTAL): programme-leakage identification, near-cell parent model and the synthetic benchmark
generator.  Deterministic synthetic scenes only."""
import numpy as np
import pytest

from deltabox.dsp import discriminate as D
from deltabox.research import programme_bench as PB
from deltabox.research import programme_leakage as PL
from deltabox.research import xdop as XD

Z = 14.259721236628996                          # registered z_x
NS = 262_144                                    # 0.512 s scenes keep the unit tests fast


def _ex(c):
    return PL.explain_nearcell(c, PB.FS, XD.XCFG)


@pytest.fixture(scope="module")
def bass_short():
    c, truth = PB.scene("bass", 11, n=NS, echoes=[(15, -55.0, 23.0)])
    ex, exv, audit = _ex(c)
    return c, truth, ex, exv, audit


def test_scene_is_deterministic_and_labelled():
    a, ta = PB.scene("speech", 3, n=NS, echoes=[(9, -60.0, -31.0)])
    b, tb = PB.scene("speech", 3, n=NS, echoes=[(9, -60.0, -31.0)])
    c, _ = PB.scene("speech", 4, n=NS)
    assert np.array_equal(a["s"], b["s"]) and np.array_equal(a["r_ext"], b["r_ext"]) and ta == tb
    assert not np.array_equal(a["s"], c["s"])
    assert a["synthetic"] and ta["echoes"] == [{"tau": 9.0, "amplitude_db": -60.0, "doppler_hz": -31.0}]
    assert len(a["s"]) == NS and len(a["r_ext"]) == PB.TM + NS + PB.TAIL
    with pytest.raises(ValueError):
        PB.scene("noise", 1, n=NS)


@pytest.mark.parametrize("kind", PB.KINDS)
def test_every_programme_kind_builds(kind):
    fi, info = PB.instantaneous_frequency(kind, 5, 50_000)
    assert np.all(np.isfinite(fi)) and info["kind"] == kind
    assert (len(info["bass_hz"]) == 3) == (kind == "bass")


def test_audio_spectrum_finds_the_bass_lines():
    c, truth = PB.scene("bass", 7, n=PB.N)
    nu, pdb = PL.audio_spectrum(c, PB.FS)
    for fb in truth["programme"]["bass_hz"]:
        w = np.abs(nu - fb) <= 1.0
        assert pdb[w].max() > 30.0                         # strong programme line at each bass tone


def test_frozen_parents_reproduce_frozen_explain(bass_short):
    c, _, ex, exv, audit = bass_short
    assert audit["frozen_reproduced"]
    fresh = D.explain(c, PB.FS, XD.XCFG)
    assert np.array_equal(fresh["R"], ex["R"]) and np.array_equal(fresh["b"], ex["b"])
    ex0, exv0, a0 = PL.explain_nearcell(c, PB.FS, XD.XCFG, parents=(-1, 0, 1), ex=ex)
    assert np.allclose(exv0["R"], ex["R"], rtol=1e-9, atol=0) and a0["frozen_reproduced"]


def test_variant_touches_only_what_it_should(bass_short):
    c, _, ex, exv, audit = bass_short
    taus = list(ex["taus"])
    for t in (-3, -2, -1, 0, 1, 2, 3):                      # default near_rows='frozen': the near cell is frozen
        assert np.allclose(exv["R"][taus.index(t)], ex["R"][taus.index(t)], rtol=1e-9, atol=0)
    assert exv["cfg"]["parents"] == [-1, 0, 1] == ex["cfg"]["parents"]      # classifier parent rule unchanged
    assert audit["parents"] == [-3, -2, -1, 0, 1, 2, 3] and audit["near_rows"] == "frozen"
    assert np.array_equal(exv["O"], ex["O"])                # observed map untouched
    assert set(audit["retention_db_by_row"]) == set(int(t) for t in taus)
    assert not np.allclose(exv["R"][taus.index(5)], ex["R"][taus.index(5)])   # rows outside the cell do change


def test_uncleaned_near_rows_option(bass_short):
    c, _, ex, _, _ = bass_short
    _, exu, au = PL.explain_nearcell(c, PB.FS, XD.XCFG, ex=ex, near_rows="uncleaned")
    taus = list(ex["taus"])
    assert exu["cfg"]["parents"] == [-3, -2, -1, 0, 1, 2, 3] and au["near_rows"] == "uncleaned"
    for t in (-1, 0, 1):
        assert np.array_equal(exu["R"][taus.index(t)], ex["R"][taus.index(t)])
    with pytest.raises(ValueError):
        PL.explain_nearcell(c, PB.FS, XD.XCFG, ex=ex, near_rows="other")


def test_injection_operator_frozen_matches_apply_component(bass_short):
    c, _, ex, exv, _ = bass_short
    t = XD.unit_echo(c, ex["_fit"].g_direct, 12, -41.0)
    Ot0, Rt0 = D.apply_component(ex, c, t, PB.FS)
    Ot, Rts = PL.injection_operator(ex, c, PB.FS, {"nc3": exv})(t)
    assert np.allclose(Ot, Ot0, rtol=1e-9, atol=1e-12 * np.abs(Ot0).max())
    assert np.allclose(Rts["frozen"], Rt0, rtol=1e-9, atol=1e-12 * np.abs(Rt0).max())
    assert np.allclose(Rts["nc3"], PL.variant_operator(exv, c, PB.FS, ex)(t), rtol=1e-12, atol=0)


def test_bypass_keeps_frozen_object_unchanged(bass_short):
    c, _, ex, _, _ = bass_short
    R = ex["R"].copy()
    PL.explain_nearcell(c, PB.FS, XD.XCFG, ex=ex)
    assert np.array_equal(ex["R"], R) and ex["cfg"]["parents"] == [-1, 0, 1]


def test_variant_operator_is_linear(bass_short):
    c, _, ex, exv, _ = bass_short
    op = PL.variant_operator(exv, c, PB.FS, ex)
    t = XD.unit_echo(c, ex["_fit"].g_direct, 20, 37.0)
    a = 10 ** (-58 / 20)
    c2 = dict(c, s=(c["s"] + a * t).astype(np.complex64))
    _, exv2, _ = PL.explain_nearcell(c2, PB.FS, XD.XCFG, ex=D.explain(c2, PB.FS, dict(XD.XCFG), mains_hz=ex["mains_hz"],
                                                                        keep_signals=True))
    pred = exv["R"] + a * op(t)
    assert np.allclose(exv2["R"], pred, rtol=1e-4, atol=1e-6 * np.abs(pred).max())


def test_annotation_and_compare_never_drop_or_relabel(bass_short):
    c, _, ex, exv, _ = bass_short
    amb = XD.ambiguity(c, "x100")
    f0, _ = D.classify(ex, Z, amb, cfg=XD.XCFG)
    f1, _ = D.classify(exv, Z, amb, cfg=exv["cfg"])
    lines = PL.programme_lines(c, ex, Z, PB.FS)
    labels = [f["label"] for f in f0]
    ann = PL.annotate(f0, lines)
    assert len(ann) == len(f0) and [f["label"] for f in f0] == labels
    cmp = PL.compare(f0, f1, Z, lines)
    zd = 10 * np.log10(Z)
    assert len(cmp["frozen_exceedances"]) == sum(f["Z_res_db"] >= zd for f in f0)
    for r in cmp["frozen_exceedances"]:
        assert r["still_exceeds"] or r["reason"]


def test_programme_pair_is_identified_and_coherent():
    c, truth = PB.scene("bass", 2, n=PB.N)
    ex, _, _ = _ex(c)
    lines = PL.programme_lines(c, ex, Z, PB.FS)
    assert any(ln["coherent"] for ln in lines)
    assert all(ln["pair_row"] in (-1, 1) for ln in lines)
    nolines = PL.programme_lines(c, dict(ex, R=np.zeros_like(ex["R"]) + 1e-9), Z, PB.FS)
    assert nolines == []


def test_near_multipath_wander_ridge_is_removed_and_echo_kept():
    """A slowly wandering near-delay path spreads programme lines across delay (frozen); the near-cell parent model
    removes that spread, while an injected echo ON a programme line survives at the same level."""
    c, truth = PB.scene("bass", 2, n=PB.N, mp_wander={1: (0.5, 0.5)})
    ex, exv, _ = _ex(c)
    lines = [ln for ln in PL.programme_lines(c, ex, Z, PB.FS) if ln["coherent"]]
    assert lines
    taus, fr = np.asarray(ex["taus"]), np.asarray(ex["freqs"])
    rows = (np.abs(taus) > 3) & (np.abs(taus) <= 45)
    on = np.zeros(len(fr), bool)
    for ln in lines:
        on |= np.abs(np.abs(fr) - ln["f_hz"]) <= 1.0

    def n_exc(e):
        zz = np.abs(e["R"]) ** 2 / e["b"][:, None]
        return int(np.sum(zz[rows][:, on] >= Z))
    assert n_exc(ex) >= 5 and n_exc(exv) <= 0.2 * n_exc(ex)
    fl = lines[0]["f_hz"]
    op0 = __import__("deltabox.research.xdop_fa", fromlist=["r_operator"]).r_operator(ex, c)
    op1 = PL.variant_operator(exv, c, PB.FS, ex)
    t = XD.unit_echo(c, ex["_fit"].g_direct, 15, fl)
    a = 10 ** (-60 / 20)
    i, j = list(taus).index(15), int(np.argmin(np.abs(fr - fl)))
    z0 = np.abs(ex["R"][i, j] + a * op0(t)[i, j]) ** 2 / ex["b"][i]
    z1 = np.abs(exv["R"][i, j] + a * op1(t)[i, j]) ** 2 / exv["b"][i]
    assert z1 >= Z and abs(10 * np.log10(z1 / z0)) < 1.5
