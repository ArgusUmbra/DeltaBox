"""Bounded, certified provisional sample-loss localisation for live monitoring (Phase 008U).  SOFTWARE ONLY.

attribution_v2.localise_steps defines upstream sample-loss steps (unchanged; the post-run attribution keeps using
it).  This module computes the SAME steps, without rescanning the whole recording:

levels / steps_from_levels
    localise_steps split in two.  levels() evaluates the per-callback step level with sliding-window minima instead
    of a Python loop; min() selects, it does not round, so every level is bit-identical to the loop's.
    steps_from_levels() is localise_steps' non-maximum suppression, verbatim.
    localise_steps_fast(b, t, rate) == attribution_v2.localise_steps(b, t, rate) for every input (tested on every
    recorded timeline and on synthetic edge cases).

bounded_steps
    The steps for a set of slots from a SLICE of the timeline that starts at absolute callback index i0 and ends at
    the timeline's current end (the same end the 008S/008T spool used).  A level at slice index j equals the
    whole-timeline level when j >= N_LONG (both look-back windows complete) or when i0 == 0.  Non-maximum
    suppression only couples candidates (level >= DISC_FLAG_MS) less than SUPPRESS_REACH callbacks apart, so a
    slot's steps are exactly the whole-timeline steps when every index that can hold one of its steps lies in the
    exact zone and every candidate cluster reaching those indices stays more than SUPPRESS_REACH callbacks clear
    of the inexact zone.  Tied levels are common (a step gives a plateau of equal levels) and np.argsort does not
    fix their order, so the whole-timeline result itself depends on the array's length; cluster_outcomes
    enumerates every suppression outcome over all tie orders, and a slot is certified only if its flag is the same
    in all of them (TIE_AMBIGUOUS otherwise: the definition does not determine it).  Each slot is reported
    certified or not, with a reason; an uncertified slot is never presented as loss-free (live_monitor_v4 withholds
    its measurement).
Cost: O(slice length), independent of the recording's length."""
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from . import attribution_v2 as AV

VERSION = "loss_bounded/1"
N_SIDE = 16
N_LONG = AV.PERSIST_FACTOR * N_SIDE
SUPPRESS_REACH = N_SIDE                 # used[i - n_side:i + n_side] couples candidates at most n_side apart
MAX_OUTCOMES = 4096                     # tie orders explored per cluster before a slot is reported TOO_MANY


def _fwd_min(r, L):
    """m[i] = r[i:min(n, i + L)].min() for i in 0..n-1."""
    return sliding_window_view(np.concatenate([r, np.full(L - 1, np.inf)]), L).min(axis=1)


def _bwd_min(r, L):
    """m[i] = r[max(0, i - L):i].min() for i in 1..n (m[0] = +inf, never used)."""
    p = np.concatenate([np.full(L - 1, np.inf), r])
    m = np.full(len(r) + 1, np.inf)
    m[1:] = sliding_window_view(p, L).min(axis=1)
    return m


def levels(cb_bytes, cb_time, rate, n_side=N_SIDE):
    """The level array of attribution_v2.localise_steps (lev), or None where localise_steps returns [] early."""
    t = np.asarray(cb_time, float)
    if len(t) < 2 * n_side + 2:
        return None
    r = (t - np.asarray(cb_bytes, float) / 2.0 / rate) * 1e3
    n = len(r)
    n_long = AV.PERSIST_FACTOR * n_side
    i = np.arange(n_side, n - n_side + 1)
    sf, sb = _fwd_min(r, n_side), _bwd_min(r, n_side)
    lf, lb = _fwd_min(r, n_long), _bwd_min(r, n_long)
    short = sf[i] - sb[i]
    longer = lf[i] - lb[i]
    lev = np.full(n, -np.inf)
    with np.errstate(invalid="ignore"):
        lev[i] = np.where(longer >= AV.PERSIST_KEEP * short, short, -np.inf)
    return lev


def steps_from_levels(lev, cb_time, n_side=N_SIDE):
    """localise_steps' non-maximum suppression, unchanged."""
    if lev is None:
        return []
    t = np.asarray(cb_time, float)
    n = len(lev)
    out, used = [], np.zeros(n, bool)
    for i in np.argsort(-lev):
        if lev[i] < AV.DISC_FLAG_MS:
            break
        if used[max(0, i - n_side):i + n_side].any():
            continue
        used[i] = True
        out.append({"t_host_after": float(t[i]), "t_host_before": float(t[i - 1]), "ms": float(lev[i]),
                    "callback_index": int(i)})
    return sorted(out, key=lambda x: x["t_host_after"])


def localise_steps_fast(cb_bytes, cb_time, rate, n_side=N_SIDE):
    return steps_from_levels(levels(cb_bytes, cb_time, rate, n_side), cb_time, n_side)


def slot_flags(steps, slots):
    """The 008S/008T provisional rule: the step sizes (ms) touching each slot +- DISC_MARGIN_S."""
    return {s["seq"]: [d["ms"] for d in steps if s["t_start"] - AV.DISC_MARGIN_S <= d["t_host_after"]
                       and d["t_host_before"] <= s["t_end"] + AV.DISC_MARGIN_S] for s in slots}


def _clusters(cand):
    out, cur = [], []
    for j in cand:
        if cur and j - cur[-1] > SUPPRESS_REACH:
            out.append(cur)
            cur = []
        cur.append(j)
    if cur:
        out.append(cur)
    return out


def _blocked(i, acc, n_side):
    return any(i - n_side <= j < i + n_side for j in acc)


def cluster_outcomes(lev, cluster, n_side=N_SIDE, cap=None):
    """Every accepted-step set localise_steps' suppression can produce on one isolated cluster, over all orders of
    tied levels (np.argsort does not fix the order of equal values).  Levels are processed in descending order; within
    a tie group any not-yet-blocked member may come next, and a blocked member stays blocked.  None if more than
    `cap` sets."""
    groups = {}
    for j in cluster:
        groups.setdefault(float(lev[j]), []).append(j)
    order = [groups[v] for v in sorted(groups, reverse=True)]
    cap = MAX_OUTCOMES if cap is None else cap
    seen, out = set(), set()

    def rec(gi, acc):
        if len(out) > cap:
            return
        if gi == len(order):
            out.add(acc)
            return
        avail = [m for m in order[gi] if m not in acc and not _blocked(m, acc, n_side)]
        key = (gi, acc)
        if key in seen:
            return
        seen.add(key)
        if not avail:
            rec(gi + 1, acc)
            return
        for m in avail:
            rec(gi, acc | frozenset([m]))
    rec(0, frozenset())
    return None if len(out) > cap else out


def bounded_steps(cb_bytes, cb_time, rate, i0, slots, n_side=N_SIDE):
    """Slice [i0, end) of the timeline -> (flags {seq: [ms]}, certified {seq: bool}, steps with absolute
    callback_index, diagnostics with reason {seq: EXACT | SLICE_BOUNDARY | SHORT_SLICE | TIE_AMBIGUOUS | TOO_MANY}).
    flags equal slot_flags(localise_steps(whole timeline), slots) for every certified slot: the slot's flag is the
    same for every order of tied levels, so whatever order the whole-timeline argsort takes."""
    t = np.asarray(cb_time, float)
    lev = levels(cb_bytes, t, rate, n_side)
    steps = steps_from_levels(lev, t, n_side)
    flags = slot_flags(steps, slots)
    exact_lo = 0 if i0 == 0 else AV.PERSIST_FACTOR * n_side
    n = len(t)
    cert, reason = {}, {}
    if lev is None:
        # localise_steps returns [] for a short WHOLE timeline only; a short slice of a longer one proves nothing
        for s in slots:
            cert[s["seq"]] = i0 == 0
            reason[s["seq"]] = "EXACT" if i0 == 0 else "SHORT_SLICE"
        return flags, cert, [], {"slice_len": n, "i0": int(i0), "exact_lo": exact_lo, "clusters": 0, "reason": reason}
    cand = [int(j) for j in np.flatnonzero(lev >= AV.DISC_FLAG_MS)]
    clusters = _clusters(cand)
    memo = {}
    for s in slots:
        # indices that can hold a step touching this slot: t[j] >= t_start - margin and t[j-1] <= t_end + margin
        ja = int(np.searchsorted(t, s["t_start"] - AV.DISC_MARGIN_S, "left"))
        jb = int(np.searchsorted(t, s["t_end"] + AV.DISC_MARGIN_S, "right"))          # t[jb - 1] <= limit
        r = "EXACT" if (ja >= max(exact_lo, n_side) or i0 == 0) else "SLICE_BOUNDARY"
        options = [[]]                                          # possible flag lists for this slot
        if r == "EXACT":
            for ci, c in enumerate(clusters):
                if c[-1] < ja - 1 or c[0] > jb:
                    continue
                if i0 != 0 and c[0] < exact_lo + SUPPRESS_REACH + 1:
                    r = "SLICE_BOUNDARY"
                    break
                if ci not in memo:
                    memo[ci] = cluster_outcomes(lev, c, n_side)
                if memo[ci] is None:
                    r = "TOO_MANY"
                    break
                contrib = {tuple(float(lev[j]) for j in sorted(acc)
                                 if s["t_start"] - AV.DISC_MARGIN_S <= t[j] and t[j - 1] <= s["t_end"] + AV.DISC_MARGIN_S)
                           for acc in memo[ci]}
                options = [o + list(x) for o in options for x in contrib]
            if r == "EXACT" and len({tuple(o) for o in options}) > 1:
                r = "TIE_AMBIGUOUS"
        cert[s["seq"]] = r == "EXACT"
        reason[s["seq"]] = r
    for d in steps:
        d["callback_index"] += int(i0)
    return flags, cert, steps, {"slice_len": n, "i0": int(i0), "exact_lo": exact_lo, "clusters": len(clusters),
                                "candidates": len(cand), "reason": reason}
