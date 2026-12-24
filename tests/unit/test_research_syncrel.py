"""RESEARCH modules (Task 005A: syncdiag, syncrel) - synthetic data only.  Isolation from production code is enforced
by test_research_predsync.test_research_is_isolated_and_inactive (it covers the whole research package)."""
import numpy as np
import pytest

from deltabox.dsp import cpi as P
from deltabox.dsp import fmsim as S
from deltabox.research import predsync as PS
from deltabox.research import syncdiag as SD
from deltabox.research import syncrel as SR

HYP = {"q_D": 1e-6, "r_D": 1e-4, "q_P": 1e-2, "r_P": 1e-5}


def rows_series(n=400, rate=0.05, cfo=3.0, cfo_rate=0.01, sd=0.01, sp=0.003, fail=(), status="unresolved", seed=0,
                step_at=None, step=0.0, wander=0.0):
    """Live-monitor-like rows: D(t) linear, carrier phase quadratic (+ optional random-walk wander), white noise.
    Failed blocks still carry the (unchanged) measurement's delay/phase, as the monitor logs them."""
    g = np.random.default_rng(seed)
    rows, w = [], 0.0
    for k in range(n):
        t = 0.5 + 0.05 * k
        D = 2000.0 + rate * t + (step if step_at is not None and k >= step_at else 0.0)
        w += wander * g.standard_normal()
        ph = 2 * np.pi * (cfo * t + 0.5 * cfo_rate * t * t) + w
        ok = k not in fail
        Dm = D + sd * g.standard_normal()
        rows.append({"k": k, "p": 1000 + 25_600 * k, "t_s": t, "D_meas": Dm, "D_hat": D, "innov": Dm - D,
                     "Phi_meas": ph + sp * g.standard_normal(), "phase_resid": 0.0, "cfo_hat": cfo + cfo_rate * t,
                     "valid": ok, "status": "confident" if ok else status, "state": "tracking" if ok else "measurement_failed",
                     "p2f_db": 30.0 if ok else 15.0, "pred_abs": 0.999, "oracle_abs": 0.999})
    return rows


def test_policy_v1_is_inactive_and_labels_never_promote_to_measured():
    assert SR.POLICY_V1["active"] is False
    rows = rows_series(fail=(200, 201, 202))
    sr = PS.series(rows, [])
    st, sig, cls = SR.policy_v1(sr, rows, [], HYP)
    for i in (200, 201, 202):
        assert st[i] != "MEASURED" and cls[i] != "MEASURED"
    assert all(st[i] == "MEASURED" for i in range(len(rows)) if P.block_ok(rows[i]))
    br = st == "BRIDGED"
    assert br.any() and np.isfinite(sig[br]).all()                  # every non-measured usable block has a sigma


def test_rts_smoother_interpolates_gap_with_growing_sigma():
    rows = rows_series(fail=tuple(range(200, 204)))
    sr = PS.series(rows, [])
    Ds, sD, Ps, sP = SR.rts_smooth(sr, HYP)
    true_D = 2000.0 + 0.05 * (0.5 + 0.05 * np.arange(len(rows)))
    for i in range(200, 204):
        assert abs(Ds[i] - true_D[i]) <= 3 * np.sqrt(sD[i] ** 2 + HYP["r_D"])
    assert sP[201] > sP[150] and sD[201] >= sD[150]                # gap blocks are less certain than measured ones


def test_smoother_never_uses_hidden_measurements():
    rows = rows_series(fail=())
    sr = PS.series(rows, [])
    use = sr["use"].copy()
    use[250:252] = False
    a = SR.rts_smooth(sr, HYP, use=use)
    sr2 = dict(sr, D=sr["D"].copy(), Phi=sr["Phi"].copy())
    sr2["D"][250:252] += 5.0
    sr2["Phi"][250:252] += 2.0
    b = SR.rts_smooth(sr2, HYP, use=use)
    assert np.allclose(a[0][250:252], b[0][250:252]) and np.allclose(a[2][250:252], b[2][250:252])


def test_adaptive_kf_inflates_on_underestimated_phase_noise():
    """With the frozen real-data hyper-parameters (003C-C, 600 s training half) and a phase random walk of
    0.01 rad per block that the fixed model does not include, the fixed filter's 2-sigma coverage of 1-block-ahead
    phase predictions falls well below nominal; the adaptive filter restores it."""
    hyp = {"q_D": 1e-6, "r_D": 3.16e-4, "q_P": 31.6, "r_P": 1e-5}
    rows = rows_series(n=1200, wander=0.01, seed=3, sd=0.018, sp=0.0032)
    sr = PS.series(rows, [])
    cov = {}
    for adaptive in (False, True):
        kf, z = None, []
        for i in range(len(rows)):
            if kf is not None and i > 100 and i % 3 == 0:
                _, _, ph, vp, _ = kf.predict(sr["t"][i])
                z.append(abs(PS.wrap(sr["Phi"][i] - ph)) / np.sqrt(vp + kf.r_P))
            if kf is None:
                kf = SR.make_kf(hyp, adaptive)
                kf.init(sr["t"][i], sr["D"][i], sr["Phi"][i], sr["cfo"][i])
            else:
                kf.update(sr["t"][i], sr["D"][i], sr["Phi"][i])
        cov[adaptive] = np.mean(np.array(z) <= 2)
    assert cov[False] < 0.8 and cov[True] > 0.93


def test_classify_separates_low_information_from_discontinuity():
    rows = rows_series(fail=(200, 201))
    cls, _, _ = SR.classify_blocks(rows, [], PS.series(rows, []), HYP)
    assert cls[200] == cls[201] == "LOW_INFO_CONFIRMED"
    rows = rows_series(fail=(200, 201), step_at=201, step=0.5)       # half a channel sample lost inside the gap
    cls, _, _ = SR.classify_blocks(rows, [], PS.series(rows, []), HYP)
    assert cls[200] == cls[201] == "LOW_INFO_UNCONFIRMED"
    rows = rows_series(fail=(200,), status="ambiguous")
    cls, _, _ = SR.classify_blocks(rows, [], PS.series(rows, []), HYP)
    assert cls[200] == "AMBIGUOUS_PEAK"


def test_policy_v1_refuses_unconfirmed_and_long_gaps():
    rows = rows_series(fail=(200, 201), step_at=201, step=0.5)
    st, _, _ = SR.policy_v1(PS.series(rows, []), rows, [], HYP)
    assert st[200] == st[201] == "UNLOCKED"
    rows = rows_series(fail=tuple(range(200, 206)))                  # 6 blocks > bridge limit, no wide measurement
    st, _, _ = SR.policy_v1(PS.series(rows, []), rows, [], HYP)
    assert (st[200:206] == "UNLOCKED").all()


def test_wide_measure_recovers_delay_and_rejects_unrelated_reference():
    n = 12 * 25_600
    prog = S.program(4, n_tones=24)
    t = np.arange(n + 20_000) / 512_000
    x = np.exp(1j * S.fm_phase(prog, t)).astype(np.complex64)
    D = 37
    s = P.ArraySource(x[D:D + n])                   # s[n] = x[n + D] = r[n + D]
    r = P.ArraySource(x)
    out = SR.wide_measure(s, r, 4 * 25_600, D + 0.4, 0.0, 0.0)
    conf = [o for o in out if o["status"] == "confident"]
    assert conf and abs(conf[0]["D"] - D) < 0.05
    other = S.program(9, n_tones=24)
    y = np.exp(1j * S.fm_phase(other, t)).astype(np.complex64)          # an unrelated programme as reference
    out = SR.wide_measure(s, P.ArraySource(y), 4 * 25_600, D, 0.0, 0.0)
    assert not any(o["status"] == "confident" for o in out)


def test_coherence_loss_from_phase_sigma():
    assert SR.coherence_loss_db([0.0, 0.0]) == pytest.approx(0.0)
    assert 0.0 < SR.coherence_loss_db([0.1] * 10) < 0.05


def test_syncdiag_helpers():
    assert SD.runs_of([1, 1, 0, 1, 0, 0, 1]) == [(0, 2), (3, 1), (6, 1)]
    y = np.array([0, 0, 1, 1])
    assert SD.auc(y, np.array([0.1, 0.2, 0.8, 0.9])) == 1.0
    g = np.random.default_rng(0)
    X = g.standard_normal((400, 2))
    yy = (X[:, 0] + 0.3 * g.standard_normal(400) > 0).astype(float)
    p = SD.logistic_predict(SD.logistic_fit(X, yy), X)
    assert SD.auc(yy, p) > 0.9
    rows = rows_series(n=200, fail=(100,))
    starts, rej = SD.cpi_starts(rows, [])                             # the unchanged 003B gate returns a tuple
    assert isinstance(starts, list) and rej.get("invalid_block", 0) >= 1
