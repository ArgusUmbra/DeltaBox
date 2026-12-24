"""EXPERIMENTAL (Phase 5 Task 006B): broadcast-programme leakage - identification and a candidate mitigation.

Development path only.  No frozen Phase 4 module, no registered 005B v0.2 module and the Task 006A module are not
modified; nothing registered imports this file.  Every function returns the frozen output unchanged next to the
experimental one (bypass = the frozen object itself).

Mechanism (Task 006B diagnostics X1/X2, POST-VALIDATION EXPLORATORY):
  * The batch-domain CAF of any direct-path residual left after the static fit reaches the rows tau != 0 through the
    reference lag products A_k[tau, b] = sum_{n in b} r[n - k] conj(r[n - tau]), whose phase follows the FM programme's
    instantaneous frequency.  Their batch-to-batch variation therefore carries the programme audio as Doppler lines.
    Rows tau = +-1 next to the zero-delay residual show symmetric +-f_audio lines; tau = 0 does not (constant-envelope
    FM: A_0[0, b] is the batch energy).
  * The frozen zero-delay parent model (rows -1, 0, 1; gains band-limited to |nu| <= 3 Hz) predicts and removes most of
    that spread through the measured lag products, but leaves its own rows and any residual at taps |k| >= 2.  The
    surviving spread forms Doppler ridges at the programme frequencies across delay.
Candidate mitigation (explain_nearcell): the SAME frozen parent model (frozen parent_clean, frozen band, f_center 0)
with the parent set widened to the whole near-zero-delay cell |k| <= near_delay (default 3), i.e. only rows the frozen
classifier already treats as unresolved.  It is a model-based subtraction of predicted leakage, not a frequency
notch and not a symmetric-pair rejection; its cost is the larger predicted loss (self_retention) of slow components
in the rows next to the cell, which the frozen min_retention rule then marks.
Identification (programme_lines / annotate) is reported separately and never changes a label.
"""
import numpy as np
import scipy.fft as sfft

from ..dsp import broadcast as BR
from ..dsp import discriminate as D

VERSION = "programme-leakage-0.1-experimental"
AUDIO_BLK = 2048                      # 4 ms blocks at 512 kS/s (Nyquist 125 Hz)
AUDIO_BAND = (20.0, 110.0)
MIN_AUDIO_DB = 10.0                   # an audio line must stand >= 10 dB above the 20-110 Hz median (identification)
PAIR_TOL_HZ = 0.5                     # +f and -f components of a pair: |f+ + f-| <= 2 * PAIR_TOL_HZ
AUDIO_TOL_HZ = 1.0                    # pair frequency vs audio line


# ===================================================================== identification evidence
def audio_spectrum(c, fs, blk=AUDIO_BLK):
    """Programme audio of the reference: FM-demodulated instantaneous frequency averaged over blk-sample blocks,
    Hann-windowed power spectrum.  Returns (freqs_hz, power_db_over_median_in_AUDIO_BAND)."""
    r = np.asarray(c["r_ext"][c["o"]:c["o"] + c["N"]]).astype(np.complex128)
    inst = np.angle(r[1:] * np.conj(r[:-1])) * fs / (2 * np.pi)
    n = len(inst) // blk
    a = inst[:n * blk].reshape(n, blk).mean(1)
    a = a - a.mean()
    X = np.abs(sfft.rfft(a * np.hanning(n))) ** 2
    nu = sfft.rfftfreq(n, blk / fs)
    band = (nu >= AUDIO_BAND[0]) & (nu <= AUDIO_BAND[1])
    floor = np.median(X[band]) if band.any() else 1.0
    return nu, 10 * np.log10(np.maximum(X, 1e-300) / max(floor, 1e-300))


def parent_pairs(ex, z_map, rows=(-1, 1), fmin=6.0):
    """Symmetric (+f, -f) local maxima on the rows next to zero delay of the residual map (both >= z_map):
    [(f_pair_hz, min_Z_db, tau)], strongest first, one entry per frequency."""
    taus, freqs = list(ex["taus"]), np.asarray(ex["freqs"])
    Pr = np.abs(np.asarray(ex["R"])) ** 2
    Z = Pr / np.asarray(ex["b"])[:, None]
    lm = D._local_max(Pr)
    out = []
    for t in rows:
        i = taus.index(t)
        pk = [(freqs[j], Z[i, j]) for j in np.where(lm[i] & (Z[i] >= z_map) & (np.abs(freqs) > fmin))[0]]
        pos = [p for p in pk if p[0] > 0]
        neg = [p for p in pk if p[0] < 0]
        for fp, zp in pos:
            for fn, zn in neg:
                if abs(fp + fn) <= 2 * PAIR_TOL_HZ:
                    out.append(((fp - fn) / 2, float(10 * np.log10(min(zp, zn))), t))
    out.sort(key=lambda x: -x[1])
    uniq = []
    for p in out:
        if all(abs(p[0] - q[0]) > 2 * PAIR_TOL_HZ for q in uniq):
            uniq.append(p)
    return uniq


def programme_lines(c, ex, z_map, fs, min_audio_db=MIN_AUDIO_DB):
    """Programme-coherent lines: a symmetric pair next to zero delay (parent_pairs) whose frequency matches a line of
    the reference programme audio (>= min_audio_db over the median, within AUDIO_TOL_HZ).  Identification only.
    Returns a list of audit records (pairs without an audio match are kept with coherent=False)."""
    nu, pdb = audio_spectrum(c, fs)
    out = []
    for f, zdb, t in parent_pairs(ex, z_map):
        w = np.abs(nu - f) <= AUDIO_TOL_HZ
        lvl = float(pdb[w].max()) if w.any() else None
        out.append({"f_hz": float(f), "pair_Z_db": zdb, "pair_row": int(t), "audio_db_over_median": lvl,
                    "coherent": bool(lvl is not None and lvl >= min_audio_db)})
    return out


def annotate(feats, lines, tol_hz=AUDIO_TOL_HZ):
    """Per-feature identification flag (never changes a label): the feature's |f| lies within tol_hz of a
    programme-coherent line.  Returns a list parallel to feats: None or the matching line frequency."""
    co = [ln["f_hz"] for ln in lines if ln["coherent"]]
    return [next((fl for fl in co if abs(abs(f["f_hz"]) - fl) <= tol_hz), None) for f in feats]


# ===================================================================== candidate mitigation
def nearcell_parents(cfg, near=None):
    near = cfg["near_delay"] if near is None else near
    return tuple(range(-near, near + 1))


def _clean(Y1, ex, c, parents, A=None):
    """The frozen parent model (frozen parent_clean, frozen band, f_center 0) for a parent set; own rows uncleaned."""
    cfg, taus = ex["cfg"], ex["taus"]
    band = BR.effective_band(cfg["parent_band_hz"], ex["N"] / ex["fs"])
    Yc, pred, ret = BR.parent_clean(Y1, c["r_ext"], c["o"], c["N"], taus, list(parents), band, cfg["L"], ex["fs"], A=A)
    own = np.isin(taus, parents)
    Yc[own] = Y1[own]
    pred[own] = 0.0
    return Yc, pred, np.where(own, 0.0, ret), band


def _variant(ex, c, Y1, parents, near_rows="frozen"):
    """near_rows='frozen' (default): rows of the widened parent set keep their FROZEN values (frozen parent model), so
    the near-zero-delay cell the frozen classifier sees is unchanged and only rows outside it get the widened model.
    near_rows='uncleaned': the widened set's own rows are left uncleaned (the plain parent-model convention).  Task
    006B B1 (DEV CPI S3 900): with 'uncleaned', programme lines in rows +-2, +-3 became sidelobe anchors in the frozen
    classifier and labelled real injected echoes on those lines BROADCAST_EXPLAINED; 'frozen' avoids creating them."""
    cfg = ex["cfg"]
    taus = ex["taus"]
    T = ex["N"] / ex["fs"]
    Yc, pred, ret, band = _clean(Y1, ex, c, parents)
    own = np.isin(taus, parents)
    if near_rows == "frozen" and tuple(parents) != tuple(cfg["parents"]):
        Yf, _, retf, _ = _clean(Y1, ex, c, cfg["parents"])
        Yc[own] = Yf[own]
        ret = np.where(own, retf, ret)
    elif near_rows not in ("frozen", "uncleaned"):
        raise ValueError(f"near_rows must be 'frozen' or 'uncleaned', got {near_rows!r}")
    kw = dict(L=cfg["L"], win=cfg["win"], fmax=cfg["fmax"], pad=cfg["pad"], n0=ex["n0"])
    R, _ = BR.batches_to_map(Yc, ex["Es"], ex["Er"], ex["fs"], **kw)
    rmap = np.zeros(R.shape)
    cols = np.abs(np.asarray(ex["freqs"])) <= band + 2.0 / T
    rmap[:, cols] = np.minimum(rmap[:, cols], ret[:, None])
    b = BR.delay_background(np.abs(R) ** 2, ex["freqs"], cfg["bg_f_excl"])
    exv = dict(ex, R=R, Pred=np.asarray(ex["O"]) - R, b=b, retention_db=ret, retention_map=rmap,
               leakage_groups=[{"rows": [int(x) for x in parents], "f_center_hz": 0.0, "band_hz": float(band)}],
               near_rows=near_rows, frozen_parents=[int(x) for x in cfg["parents"]],
               cfg=dict(cfg, parents=[int(x) for x in (cfg["parents"] if near_rows == "frozen" else parents)]))
    pred_pow = np.sum(np.abs(pred) ** 2, 1)
    y1_pow = np.sum(np.abs(Y1) ** 2, 1)
    return exv, {"parents": [int(x) for x in parents], "band_hz": float(band), "near_rows": near_rows,
                 "removed_fraction_db_by_row": {int(t): float(10 * np.log10(max(p, 1e-300) / max(y, 1e-300)))
                                                for t, p, y in zip(taus, pred_pow, y1_pow) if not np.isin(t, parents)},
                 "retention_db_by_row": {int(t): float(r) for t, r in zip(taus, ret)}}


def explain_nearcell(c, fs, cfg, parents=None, ex=None, near_rows="frozen"):
    """(ex_frozen, ex_variant, audit).  ex_frozen is the frozen discriminate.explain output (computed with
    keep_signals, or passed in); ex_variant replaces only R / Pred / b / retention / leakage groups by the near-cell
    parent model (cfg['parents'] stays frozen with near_rows='frozen', so the classifier's parent rule is unchanged).
    The audit records the parent set, the per-row removed leakage and the per-row retention, and verifies that
    re-running the frozen parent set reproduces the frozen R."""
    if ex is None or "_fit" not in ex:
        ex = D.explain(c, fs, cfg, keep_signals=True)
    parents = tuple(parents) if parents is not None else nearcell_parents(ex["cfg"])
    Y1 = BR.caf_batches(ex["_fit"].e, c["r_ext"], c["o"], ex["taus"], ex["cfg"]["L"])
    ex0, _ = _variant(ex, c, Y1, tuple(ex["cfg"]["parents"]))
    exv, audit = _variant(ex, c, Y1, parents, near_rows)
    audit.update(version=VERSION, frozen_reproduced=bool(np.allclose(ex0["R"], ex["R"], rtol=1e-9, atol=0)),
                 suppression_db=float(ex["model_info"]["suppression_db"]))
    exv["_Y1"] = Y1
    return ex, exv, audit


def injection_operator(ex, c, fs, variants=()):
    """t -> (O_t, {"frozen": R_t, name: R_t, ...}) for an added component t through exactly the operators of the
    frozen explain (O and R; = discriminate.apply_component) and of each variant ex (same static-model residual, then
    the variant's parent model and near-row convention).  Shared pieces (canceller, static residual, CAF batches,
    reference lag products) are computed once per component / once per CPI.  variants: {name: ex_variant}."""
    cfg, taus = ex["cfg"], ex["taus"]
    L = cfg["L"]
    r_ext, o, N = c["r_ext"], c["o"], c["N"]
    kw = dict(L=L, win=cfg["win"], fmax=cfg["fmax"], pad=cfg["pad"], n0=ex["n0"])
    can = D.X.Canceller(r_ext, o, N, taps=tuple(range(cfg["obs_taps"][0], cfg["obs_taps"][1] + 1)))
    rows = set(cfg["parents"])
    for v in dict(variants).values():
        rows |= set(v["leakage_groups"][0]["rows"])
    A = {k: BR.lag_products(r_ext, o, N, taus, k, L) for k in sorted(rows)}

    def clean(Y, parents):
        Yc, _, _, _ = _clean(Y, ex, c, parents, A={k: A[k] for k in parents})
        return Yc

    def op(t):
        eo, _ = can.apply(t)
        Ot = BR.batches_to_map(BR.caf_batches(eo, r_ext, o, taus, L), ex["Es"], ex["Er"], fs, **kw)[0]
        Y = BR.caf_batches(ex["_fit"].apply(t), r_ext, o, taus, L)
        Yf = clean(Y, tuple(cfg["parents"]))
        out = {"frozen": BR.batches_to_map(Yf, ex["Es"], ex["Er"], fs, **kw)[0]}
        for name, v in dict(variants).items():
            par = tuple(v["leakage_groups"][0]["rows"])
            Yv = clean(Y, par)
            if v.get("near_rows", "frozen") == "frozen":
                own = np.isin(taus, par)
                Yv[own] = Yf[own]
            out[name] = BR.batches_to_map(Yv, ex["Es"], ex["Er"], fs, **kw)[0]
        return Ot, out
    return op


def variant_operator(exv, c, fs, ex=None):
    """t -> R_t for one variant (see injection_operator); ex: the frozen explain (defaults to exv's own fit)."""
    base = ex if ex is not None else exv
    base = dict(base, cfg=dict(base["cfg"], parents=exv.get("frozen_parents", base["cfg"]["parents"])))
    op = injection_operator(base, c, fs, {"v": exv})
    return lambda t: op(t)[1]["v"]


def compare(f_frozen, f_variant, z_map, lines=(), tol_tau=1, tol_f=0.5):
    """Audit trail between the frozen and the variant feature lists (both kept intact).  For every frozen exceedance
    (Z_res >= z_map): its counterpart in the variant (same cell within tolerance), the Z change, the label change and
    whether it lies on a programme-coherent line.  Also lists variant exceedances with no frozen counterpart."""
    zd = 10 * np.log10(z_map)
    near = lambda F, t, f: [x for x in F if abs(x["tau"] - t) <= tol_tau and abs(x["f_hz"] - f) <= tol_f]   # noqa: E731
    co = [ln["f_hz"] for ln in lines if ln.get("coherent")]
    out = {"frozen_exceedances": [], "new_in_variant": []}
    for f in f_frozen:
        if f["Z_res_db"] < zd:
            continue
        m = near(f_variant, f["tau"], f["f_hz"])
        best = max(m, key=lambda x: x["Z_res_db"]) if m else None
        out["frozen_exceedances"].append({
            "tau": f["tau"], "f_hz": f["f_hz"], "Z_frozen_db": f["Z_res_db"], "label_frozen": f["label"],
            "Z_variant_db": best["Z_res_db"] if best else None, "label_variant": best["label"] if best else None,
            "still_exceeds": bool(best and best["Z_res_db"] >= zd),
            "on_programme_line": any(abs(abs(f["f_hz"]) - fl) <= AUDIO_TOL_HZ for fl in co),
            "reason": None if best and best["Z_res_db"] >= zd else
            "residual below z_map after the near-cell parent leakage model (predicted leakage subtracted)"})
    for f in f_variant:
        if f["Z_res_db"] >= zd and not near([x for x in f_frozen if x["Z_res_db"] >= zd], f["tau"], f["f_hz"]):
            out["new_in_variant"].append({"tau": f["tau"], "f_hz": f["f_hz"], "Z_variant_db": f["Z_res_db"],
                                          "label_variant": f["label"]})
    return out
