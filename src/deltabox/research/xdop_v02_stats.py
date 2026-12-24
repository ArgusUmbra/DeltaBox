"""RESEARCH ONLY (Phase 5 Task 005B v0.2): the statistical procedures named by protocol v0.2 section 5.

  crossing        crossing level per CPI x echo on the registered (non-uniform) level grid, with censoring
  boot            CPI bootstrap stratified by session (B = 4000, preregistered seed), percentile intervals
  q90             L90 of pooled crossing levels
  mcnemar         exact McNemar (one- and two-sided) on discordant pairs
  cp              Clopper-Pearson interval
  poisson_ratio_upper   exact conditional upper bound of a Poisson rate ratio
  max_bin_quantile      Monte Carlo quantile of the largest multinomial bin count
Pure functions of their inputs; no data access.
"""
import numpy as np
from scipy import stats

from . import xdop_v02_protocol as P


def crossing(zdb, lv, thr_db, lo=P.CENSOR_LOW, hi=P.CENSOR_HIGH):
    """Lowest level from which Z >= thr holds at every higher level, linearly interpolated between the grid levels
    either side of the last failure.  Never detected at the top level -> hi; detected at every level -> lo.
    zdb [..., L] in dB, lv the increasing level grid (length L)."""
    zdb = np.asarray(zdb, float)
    lv = np.asarray(lv, float)
    if np.any(np.diff(lv) <= 0):
        raise ValueError("level grid must increase")
    ok = zdb >= thr_db
    L = len(lv)
    fail = ~ok
    has = fail.any(-1)
    last = np.where(has, L - 1 - np.argmax(fail[..., ::-1], -1), -1)
    out = np.full(zdb.shape[:-1], lo, float)
    top_fail = has & (last == L - 1)
    out[top_fail] = hi
    idx = np.where(has & (last < L - 1))
    li = last[idx]
    z0, z1 = zdb[idx + (li,)], zdb[idx + (li + 1,)]
    frac = np.clip((thr_db - z0) / np.maximum(z1 - z0, 1e-9), 0, 1)
    out[idx] = lv[li] + frac * (lv[li + 1] - lv[li])
    return out


def q90(x):
    """90 % quantile (linear) of pooled crossing levels (censored values included as censored)."""
    return float(np.quantile(np.asarray(x, float).ravel(), 0.9, method="linear"))


def boot(stat, groups, B=P.BOOT_B, seed=P.SEEDS["boot"]):
    """Stratified CPI bootstrap.  groups: list of index arrays, one per session; stat(idx) -> float or array, idx the
    concatenated resampled CPI indices.  Returns (estimate, draws[B, ...])."""
    rng = np.random.default_rng(seed)
    groups = [np.asarray(g, int) for g in groups]
    full = np.concatenate(groups)
    est = np.asarray(stat(full), float)
    draws = np.empty((B,) + est.shape)
    for b in range(B):
        idx = np.concatenate([g[rng.integers(0, len(g), len(g))] for g in groups])
        draws[b] = stat(idx)
    return est, draws


def pct(draws, level):
    a = (1 - level) / 2
    return np.percentile(draws, [100 * a, 100 * (1 - a)], axis=0)


def within(ci, margin):
    lo, hi = np.asarray(ci[0]), np.asarray(ci[1])
    return bool(np.all(np.isfinite(lo)) and np.all(np.isfinite(hi)) and np.all(lo >= -margin) and np.all(hi <= margin))


def mcnemar(b, c):
    """Exact McNemar on discordant counts b (first only), c (second only).
    Returns {one_sided_greater: P(X >= b | n, 1/2), two_sided}."""
    n = b + c
    if n == 0:
        return {"b": b, "c": c, "one_sided_greater": 1.0, "two_sided": 1.0}
    one = float(stats.binom.sf(b - 1, n, 0.5))
    two = float(min(1.0, 2 * min(stats.binom.cdf(b, n, 0.5), stats.binom.sf(b - 1, n, 0.5))))
    return {"b": int(b), "c": int(c), "one_sided_greater": one, "two_sided": two}


def cp(k, n, conf=0.95):
    a = (1 - conf) / 2
    lo = 0.0 if k == 0 else float(stats.beta.ppf(a, k, n - k + 1))
    hi = 1.0 if k == n else float(stats.beta.ppf(1 - a, k + 1, n - k))
    return lo, hi


def paired_diff_upper(b, c, n, conf=0.95):
    """One-sided `conf` upper bound of the paired rate difference (b - c) / n, conditional on the b + c discordant
    pairs: theta = b / (b + c) bounded by Clopper-Pearson, difference = (2 theta - 1)(b + c) / n.  0 when no pair is
    discordant (the difference is then exactly 0).  A conditional bound: it does not account for sampling variation in
    the number of discordant pairs, so it is an approximation to an exact unconditional non-inferiority bound."""
    m = b + c
    if n <= 0:
        return float("inf")
    if m == 0:
        return 0.0
    th = 1.0 if b == m else float(stats.beta.ppf(conf, b + 1, m - b))
    return float((2 * th - 1) * m / n)


def _ni_stat(b, c, n, margin):
    return (b - c - n * margin) / np.sqrt(b + c + 1.0)


def ni_exact_p(b, c, n, margin=P.A3_MAX_EXCESS, gamma=1e-3, ngrid=200):
    """Exact unconditional p-value for paired non-inferiority, H0: p_x - p_f >= margin against H1: < margin.

    Data: b maps where only x exceeds, c where only f exceeds, n maps.  Statistic T = (b - c - n margin) /
    sqrt(b + c + 1); small T favours H1.  The nuisance is the discordance probability pi = p10 + p01; the p-value is
    the supremum of P(T <= t_obs) over pi on the null boundary p10 - p01 = margin, restricted (Berger-Boos) to the
    1 - gamma Clopper-Pearson interval of pi, plus gamma.  This bounds the size by the nominal level for every nuisance
    value.  Under the boundary, M = B + C ~ Bin(n, pi) and B | M ~ Bin(M, (pi + margin) / (2 pi)).  The probability
    P(T <= t) decreases as the true difference grows beyond the margin, so the boundary is the least favourable part
    of H0 (checked numerically in the tests)."""
    m = b + c
    lo, hi = cp(m, n, 1 - gamma)
    lo = max(lo, abs(margin), 1e-12)
    if hi <= abs(margin):                 # the boundary p10 - p01 = margin needs discordance >= |margin|
        # margin > 0: a difference >= margin is impossible inside the nuisance interval -> reject;
        # margin <= 0: every feasible difference lies in H0 -> cannot reject
        return gamma if margin > 0 else 1.0
    t = _ni_stat(b, c, n, margin)
    pi = np.linspace(lo, hi, ngrid)[:, None]
    m0 = int(stats.binom.ppf(1e-15, n, pi.min()))
    m1 = int(stats.binom.isf(1e-15, n, pi.max()))
    M = np.arange(max(m0, 0), min(m1, n) + 1)[None, :]
    pm = stats.binom.pmf(M, n, pi)
    q = (pi + margin) / (2 * pi)
    bmax = np.floor((t * np.sqrt(M + 1.0) + M + n * margin) / 2 + 1e-9)
    best = float(np.max(np.sum(pm * stats.binom.cdf(bmax, M, q), 1)))
    return min(1.0, best + gamma)


def ni_upper_bound(b, c, n, alpha=0.05, gamma=1e-3, tol=1e-5):
    """Upper confidence limit of p_x - p_f by inverting ni_exact_p (the smallest margin the test rejects at alpha);
    reported alongside the decision."""
    lo, hi = -1.0, 1.0
    if ni_exact_p(b, c, n, hi, gamma) > alpha:
        return 1.0
    while hi - lo > tol:
        mid = (lo + hi) / 2
        if ni_exact_p(b, c, n, mid, gamma) <= alpha:
            hi = mid
        else:
            lo = mid
    return float(hi)


def ratio_upper_bootstrap_t(kx, kf, groups, tail=P.A8B_TAIL, B=P.BOOT_B, seed=P.SEEDS["boot"]):
    """A8b' (amendment 1): one-sided upper confidence limit of sum(kx) / sum(kf) by a session-stratified, paired CPI
    bootstrap-t on the log ratio.  kx, kf: per-CPI counts of the two modes on identical CPIs; groups: per-session CPI
    index arrays.  Whole CPIs are resampled within each session (both modes' counts together).  Studentisation uses
    the linearised stratified standard error of log R (influence d_i = kx_i / X - kf_i / F), recomputed in every
    replicate; U = exp(log R - t*_tail * se), t*_tail the `tail` quantile of the replicate t statistics, undefined
    replicates counted as extreme (t = -inf).  Returns (U, info).  U is None when sum(kf) == 0 (the caller applies the
    zero-count rule); U = 0.0 when sum(kx) == 0 < sum(kf)."""
    kx, kf = np.asarray(kx, float), np.asarray(kf, float)
    X, F = float(kx.sum()), float(kf.sum())
    if F == 0:
        return None, {"X": X, "F": F, "case": "f_total_zero"}
    if X == 0:
        return 0.0, {"X": X, "F": F, "case": "x_total_zero"}
    groups = [np.asarray(g, int) for g in groups]
    d = kx / X - kf / F
    v = sum(len(g) / (len(g) - 1) * np.sum((d[g] - d[g].mean()) ** 2) for g in groups if len(g) > 1)
    se = float(np.sqrt(v))
    rng = np.random.default_rng(seed)
    sx, sf, vs = np.zeros(B), np.zeros(B), np.zeros(B)
    Ws = []
    for g in groups:
        W = rng.multinomial(len(g), np.full(len(g), 1.0 / len(g)), size=B).astype(float)
        Ws.append(W)
        sx += W @ kx[g]
        sf += W @ kf[g]
    with np.errstate(divide="ignore", invalid="ignore"):
        for g, W in zip(groups, Ws):
            n = len(g)
            if n < 2:
                continue
            dd = kx[g][None, :] / sx[:, None] - kf[g][None, :] / sf[:, None]
            dm = (W * dd).sum(1) / n
            vs += n / (n - 1) * (W * (dd - dm[:, None]) ** 2).sum(1)
        t = (np.log(sx / sf) - np.log(X / F)) / np.sqrt(vs)
    t = np.nan_to_num(t, nan=-1e300, neginf=-1e300, posinf=1e300)
    q = float(np.percentile(t, 100 * tail))
    U = float(np.exp(min(np.log(X / F) - q * se, 700.0)))
    return U, {"X": X, "F": F, "ratio": X / F, "se_log": se, "t_tail": q, "tail": tail, "B": B, "case": "evaluated"}


A8B_STATUS = ("pass", "fail_statistical", "not_evaluable_low_information", "not_evaluable_undefined_ratio")


def a8b_information(kx, kf):
    """Information available to an A8b cell: totals of both modes and the number of CPIs carrying an f50 count."""
    kx, kf = np.asarray(kx, float), np.asarray(kf, float)
    return {"X": float(kx.sum()), "F": float(kf.sum()), "f50_cpis": int(np.count_nonzero(kf))}


def a8b_gate(kx, kf, min_f50_total, min_f50_cpis=None):
    """Fail-closed low-information gate of A8b' (amendment 1 safeguard).  Returns None when the cell may be compared,
    otherwise the NOT EVALUABLE status.  A missing minimum (None) is itself not evaluable: missing information is never
    evidence of non-worsening.  Order: f50 total below the minimum (this includes both totals zero), too few CPIs with
    an f50 count, x100 total zero (log ratio undefined)."""
    inf = a8b_information(kx, kf)
    if min_f50_total is None or inf["F"] < max(min_f50_total, 1):
        return "not_evaluable_low_information"
    if min_f50_cpis is not None and inf["f50_cpis"] < min_f50_cpis:
        return "not_evaluable_low_information"
    if inf["X"] == 0:
        return "not_evaluable_undefined_ratio"
    return None


def a8b_cell_decision(kx, kf, groups, min_f50_total, min_f50_cpis=None, tail=P.A8B_TAIL, margin=P.A8B_UPPER,
                      B=P.BOOT_B, seed=P.SEEDS["boot"]):
    """A8b' decision for one cell: the low-information gate, then the one-sided bootstrap-t limit U; pass iff U is finite,
    the studentising standard error is positive and finite, and U <= margin.  Anything else fails.
    Returns (status, U, info), status one of A8B_STATUS; only "pass" passes."""
    g = a8b_gate(kx, kf, min_f50_total, min_f50_cpis)
    info = a8b_information(kx, kf)
    if g is not None:
        return g, None, info
    U, binfo = ratio_upper_bootstrap_t(kx, kf, groups, tail=tail, B=B, seed=seed)
    info.update(binfo)
    se = binfo.get("se_log")
    if U is None or not np.isfinite(U) or se is None or not np.isfinite(se) or se <= 0:
        return "not_evaluable_undefined_ratio", U, info
    return ("pass" if U <= margin else "fail_statistical"), U, info


def poisson_ratio_upper(k1, e1, k2, e2, conf=0.90):
    """Upper limit of the two-sided `conf` interval for (rate1 / rate2), rates k / e, from the conditional binomial
    k1 | k1 + k2 ~ Bin(k1 + k2, p), p = r e1 / (r e1 + e2).  inf if k2 = 0 and k1 > 0; None if both are 0."""
    n = k1 + k2
    if n == 0:
        return None
    if k2 == 0:
        return float("inf")
    _, pu = cp(k1, n, conf)
    if pu >= 1.0:
        return float("inf")
    return float(pu / (1 - pu) * e2 / e1)


def max_bin_quantile(m, p, q=P.A8A_QUANTILE, n=P.A8A_MC, seed=P.SEEDS["a8a_mc"]):
    """q-quantile of the largest bin count when m events fall into bins with probabilities p (Monte Carlo)."""
    p = np.asarray(p, float)
    p = p / p.sum()
    rng = np.random.default_rng(seed)
    mx = rng.multinomial(int(m), p, size=n).max(1)
    return float(np.quantile(mx, q, method="higher"))
