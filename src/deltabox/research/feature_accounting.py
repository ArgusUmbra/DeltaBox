"""EXPERIMENTAL (Phase 5 Task 006A): overflow-safe feature accounting for discriminate.classify.

Development path only.  Nothing in the frozen Phase 4 code or the registered v0.2 analysis imports this module, and
it changes no detector behaviour: classify_accounted() calls the frozen discriminate.classify unchanged and returns
its features and summary exactly as produced (the summary gains one key, "accounting").

Where the cap acts (frozen discriminate.classify, max_features=200): the candidate set (local maxima of the observed
map O or of the residual map R with Z >= z_map) is computed over the whole map, ordered by residual power
(np.argsort of -max(P_res, 0)) and then sliced to max_features.  The cap is therefore a retained-output limit, not a
computation limit.  Truncation is silent: the frozen summary has no total, no discard count and no flag, and the v0.2
analysis can only test len(features) >= cap.

Why a cap can be harmless, and when it is not: classify labels features in that order.  A feature's sidelobe
attribution only uses features processed before it (stronger residual power), so a discarded candidate can never
change the label of a retained one through that rule.  The only cross-feature rule that can see discarded
candidates is the control rule, which counts negative-delay control-region features that are not
BROADCAST_EXPLAINED / UNASSESSABLE; a feature with Z_res < z_map is always BROADCAST_EXPLAINED (or UNASSESSABLE).
Hence, if every discarded candidate has Z_res < z_map, then:
  (i)  the retained features and their labels are identical to those of an untruncated classify, and
  (ii) no exceedance (Z_res >= z_map, any label) is lost,
so the truncation is provably without detection loss.  If any discarded candidate has Z_res >= z_map, or the inputs
are not finite, or the score at the cut is tied, the map is reported NOT safe; nothing is assumed.
"""
import numpy as np

from ..dsp import discriminate as D

VERSION = "feature-accounting-0.1-experimental"
CAP = 200                       # discriminate.classify default max_features (the registered v0.2 FEATURE_CAP)

COMPLETE = "complete"                         # no truncation
TRUNCATED_SAFE = "truncated_no_detection_loss"
TRUNCATED_UNSAFE = "truncated_detection_loss_possible"
INVALID = "invalid_input"


def _scores(ex, z_map):
    """The frozen candidate definition and ordering key, recomputed read-only (no copies of the maps are kept)."""
    Po, Pr = np.abs(np.asarray(ex["O"])) ** 2, np.abs(np.asarray(ex["R"])) ** 2
    Zo = Po / np.asarray(ex["b_obs"])[:, None]
    Zr = Pr / np.asarray(ex["b"])[:, None]
    co = D._local_max(Po) & (Zo >= z_map)
    cr = D._local_max(Pr) & (Zr >= z_map)
    return Po, Pr, Zo, Zr, co, cr


def _db(x):
    return float(10 * np.log10(x)) if np.isfinite(x) and x > 0 else (float("-inf") if x == 0 else None)


def account(ex, z_map, max_features=CAP, retained=None, ctrl_mask=None):
    """Overflow accounting of one map, without classifying anything.

    Returns a JSON-serialisable dict: n_candidates (before truncation), n_retained, n_discarded, truncated, the
    strongest discarded candidate (by the ranking key, P_res) with its Z_res / Z_obs, the maximum Z_res among
    discarded candidates, how many discarded candidates reach z_map (and how many of those lie in the control region
    when ctrl_mask is given), boundary-tie and finiteness checks, an optional consistency check against the retained
    features of the frozen classify, and a verdict (COMPLETE / TRUNCATED_SAFE / TRUNCATED_UNSAFE / INVALID).
    Memory: O(number of candidates) indices and scores; no discarded feature records are built."""
    if not (isinstance(max_features, (int, np.integer)) and max_features >= 0):
        raise ValueError(f"max_features must be a non-negative integer, got {max_features!r}")
    if not (np.isfinite(z_map) and z_map > 0):
        raise ValueError(f"z_map must be finite and positive, got {z_map!r}")
    out = {"version": VERSION, "cap": int(max_features), "z_map_db": float(10 * np.log10(z_map)), "problems": []}
    arrays = {k: np.asarray(ex[k]) for k in ("O", "R", "b", "b_obs")}
    shp = arrays["O"].shape
    if arrays["R"].shape != shp or arrays["b"].shape != shp[:1] or arrays["b_obs"].shape != shp[:1]:
        out["problems"].append(f"shape mismatch: O {shp}, R {arrays['R'].shape}, b {arrays['b'].shape}, "
                               f"b_obs {arrays['b_obs'].shape}")
        out["verdict"] = INVALID
        return out
    nonfinite = {k: int(np.size(v) - np.count_nonzero(np.isfinite(v))) for k, v in arrays.items()}
    nonpos = {k: int(np.count_nonzero(~(arrays[k] > 0))) for k in ("b", "b_obs")}
    out["nonfinite_values"] = nonfinite
    out["nonpositive_background_rows"] = nonpos
    if any(nonfinite.values()) or any(nonpos.values()):
        out["problems"].append("non-finite map values or non-positive background: candidate set not certifiable")
    with np.errstate(divide="ignore", invalid="ignore"):
        Po, Pr, Zo, Zr, co, cr = _scores(ex, z_map)
    cand = co | cr
    idx = np.argwhere(cand)
    key = -np.maximum(Pr[idx[:, 0], idx[:, 1]], 0)
    order = np.argsort(key)                                   # identical call to the frozen classify
    idx, key = idx[order], key[order]
    n = len(idx)
    k = min(n, int(max_features))
    out.update(n_candidates=int(n), n_candidates_obs_only=int(np.count_nonzero(co & ~cr)),
               n_candidates_res=int(np.count_nonzero(cr)), n_retained=int(k), n_discarded=int(n - k),
               truncated=bool(n > k))
    # determinism: a tie in the ranking key across the cut makes the retained set depend on the sort algorithm
    tie = bool(n > k > 0 and key[k - 1] == key[k])
    out["tie_at_cut"] = tie
    out["n_tied_keys"] = int(n - len(np.unique(key))) if n else 0
    if retained is not None:
        taus, freqs = np.asarray(ex["taus"]), np.asarray(ex["freqs"])
        exp = [(int(taus[i]), float(freqs[j])) for i, j in idx[:k]]
        got = [(int(f["tau"]), float(f["f_hz"])) for f in retained]
        out["consistent_with_classify"] = exp == got
        if exp != got:
            out["problems"].append("retained features differ from the frozen candidate ordering")
    zd = float(10 * np.log10(z_map))
    if n > k:
        d = idx[k:]
        zr_d = Zr[d[:, 0], d[:, 1]]
        zo_d = Zo[d[:, 0], d[:, 1]]
        top = d[0]                                            # strongest discarded by the ranking key (P_res)
        taus, freqs = np.asarray(ex["taus"]), np.asarray(ex["freqs"])
        above = zr_d >= z_map
        out["strongest_discarded"] = {"tau": int(taus[top[0]]), "f_hz": float(freqs[top[1]]),
                                      "Z_res_db": _db(Zr[top[0], top[1]]), "Z_obs_db": _db(Zo[top[0], top[1]]),
                                      "from_residual_map": bool(cr[top[0], top[1]])}
        out["max_discarded_Z_res_db"] = _db(float(np.nanmax(zr_d))) if np.isfinite(zr_d).any() else None
        out["max_discarded_Z_obs_db"] = _db(float(np.nanmax(zo_d))) if np.isfinite(zo_d).any() else None
        out["discarded_residual_candidates"] = int(np.count_nonzero(cr[d[:, 0], d[:, 1]]))
        out["discarded_above_threshold"] = int(np.count_nonzero(above))
        out["discarded_margin_db"] = (zd - out["max_discarded_Z_res_db"]) if out["max_discarded_Z_res_db"] is not None \
            else None
        if ctrl_mask is not None:
            cm = np.asarray(ctrl_mask, bool)
            out["discarded_above_threshold_in_control"] = int(np.count_nonzero(above & cm[d[:, 0], d[:, 1]]))
        if out["discarded_above_threshold"]:
            out["problems"].append(f"{out['discarded_above_threshold']} discarded candidate(s) at or above z_map")
        if tie:
            out["problems"].append("tied ranking score across the truncation boundary")
    else:
        out.update(strongest_discarded=None, max_discarded_Z_res_db=None, max_discarded_Z_obs_db=None,
                   discarded_residual_candidates=0, discarded_above_threshold=0, discarded_margin_db=None)
    if any(nonfinite.values()) or any(nonpos.values()) or out.get("consistent_with_classify") is False:
        out["verdict"] = INVALID
    elif not out["truncated"]:
        out["verdict"] = COMPLETE
    elif out["discarded_above_threshold"] == 0 and not tie:
        out["verdict"] = TRUNCATED_SAFE
    else:
        out["verdict"] = TRUNCATED_UNSAFE
    return out


def classify_accounted(ex, z_map, amb=None, unassessable=(), cfg=None, max_features=CAP):
    """The frozen discriminate.classify, unchanged, plus overflow accounting in summary["accounting"].  Features and
    every existing summary key are exactly those of the frozen call."""
    feats, summ = D.classify(ex, z_map, amb, unassessable=unassessable, cfg=cfg, max_features=max_features)
    ctrl = D.search_mask(ex, "negative", cfg)
    summ = dict(summ, accounting=account(ex, z_map, max_features, retained=feats, ctrl_mask=ctrl))
    return feats, summ


def evaluable(accounting):
    """Whether a map's feature list can be used as complete for exceedance counting: no truncation, or truncation
    proven free of detection loss.  INVALID and TRUNCATED_UNSAFE are never evaluable."""
    return accounting.get("verdict") in (COMPLETE, TRUNCATED_SAFE)
