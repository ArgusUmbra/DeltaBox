"""Broadcast-source discrimination for one CPI (Phase 4 Task 003B).  Offline, bounded, numpy/scipy only.

Two branches, because the cross-ambiguity function only sees what is correlated with the reference:

A. Reference-correlated structure (delay-Doppler).  Three maps on a COMMON normalisation (sqrt(E_s E_r), E_s = the
   corrected surveillance before any cancellation, so cells read as power relative to the direct path):
     observed   O   CAF after the Task 003A standard cancellation (LS taps -8..16, whole CPI)
     residual   R   CAF after the broadcast model (broadcast.BroadcastModel: static paths over the whole map span +
                    measured mains-ripple lines) and, outside the parent delays, after zero-delay leakage cleaning
                    (broadcast.parent_clean); at the parent delays R is the model residual
     predicted  O - R   (the part of the observed map the broadcast model accounts for; exact, the CAF is linear)
   Statistics per cell are Z = |map|^2 / b(tau), b = per-delay robust background of R (|f| >= 5 Hz).  A feature is a
   local maximum with Z >= z_map, the whole-map threshold for a predeclared per-map false-alarm probability (see
   threshold()).  Every feature gets one label with its evidence (classify()).

B. Reference-uncorrelated structure (spectrum).  A carrier or independently modulated signal is NOT localised by the
   CAF (it is spread over all delays at the floor level); it is found as excess power in the residual spectrum of the
   surveillance after the broadcast model, and compared with the reference channel's own non-FM residual (cross-
   coherence) to say whether it reaches one antenna or both (spectral()).

Labels (never a source identification):
  BROADCAST_EXPLAINED               consistent with the measured broadcast and a modelled propagation / instrument /
                                    waveform mechanism (static path, mains ripple, zero-delay leakage, sidelobe of a
                                    stronger component)
  BROADCAST_COMPATIBLE_UNRESOLVED   significant after modelling, but in a region where ordinary broadcast behaviour
                                    cannot be excluded with this model (slow band, near-zero delay, symmetric partner,
                                    within model error, uncalibrated map)
  DISTINCT_COMPONENT_CANDIDATE      survives the model, the integrity checks and the statistical controls; it is NOT
                                    a claim of a non-broadcast, independent or anomalous source
  UNASSESSABLE                      quality prevents a judgement (validity gate, reference coverage, model failure)
"""
import numpy as np
from scipy import signal, stats

from . import broadcast as B
from . import caf as X

VERSION = "discriminate-1.0"
LABELS = ("BROADCAST_EXPLAINED", "BROADCAST_COMPATIBLE_UNRESOLVED", "DISTINCT_COMPONENT_CANDIDATE", "UNASSESSABLE")

DEFAULT = {
    "taus": [-48, 48], "L": 256, "win": "hann", "pad": 4, "fmax": 50.0,
    "obs_taps": [-8, 16],                       # Task 003A standard cancellation (observed map)
    "static_taps": [-48, 48], "mains_h": 24, "mains_nominal": [50.0, 60.0],
    "parents": [-1, 0, 1],                      # zero-delay leakage parents: gain/phase (0) and timing (+-1) wander
    "parent_band_hz": 3.0,                      # wander band cleaned (= slow_hz: the band that is unresolved anyway)
    "bg_f_excl": 5.0,
    "alpha_map": 0.01,                          # predeclared per-map false-alarm probability (positive-delay search)
    "slow_hz": 3.0,                             # |f| <= slow_hz: propagation change / wander / slow mover: unresolved
    "near_delay": 3,                            # |tau| <= near_delay: inside the zero-delay resolution cell (measured
                                                # ACF -3 dB width 3.5 samples median, 4.2 p90; 003A zero-delay class)
    "min_retention_db": -3.0,                   # rows where cleaning would remove > 3 dB of a real component
    "model_error_db": -20.0,                    # residual must exceed this fraction of the explained power
    "partner_z": 4.6,                           # per-cell p = 0.01 for the (-tau, -f) symmetric partner
    "sidelobe_margin_db": 3.0,
    "min_suppression_db": 15.0, "max_acf_width": 8.0, "min_b99_hz": 60e3,
    "edge_guard": True,                         # map edges: delay rows within near_delay of +-max tau and Doppler
                                                # cells within 2/T of +-fmax receive spill from outside the modelled
                                                # span (added after the first real-data pass, Task 003B section 9)
}


def _taus(cfg):
    return np.arange(cfg["taus"][0], cfg["taus"][1] + 1)


# ------------------------------------------------------------------ branch A: delay-Doppler explanation
def explain(c, fs, cfg=None, mains_hz="auto", keep_signals=False):
    """Observed / residual / predicted maps of one aligned CPI (dict with s, r_ext, o, N[, n0]).
    Requires r_ext to cover the largest |tau| on both sides (cpi.build(..., tail >= max tau))."""
    cfg = dict(DEFAULT, **(cfg or {}))
    s, r_ext, o, N = c["s"], c["r_ext"], c["o"], c["N"]
    n0 = int(c.get("n0", 0))
    taus = _taus(cfg)
    L = cfg["L"]
    kw = dict(L=L, win=cfg["win"], fmax=cfg["fmax"], pad=cfg["pad"], n0=n0)
    Es = B.window_energy(s, L, cfg["win"])
    Er = B.window_energy(np.asarray(r_ext[o:o + N]), L, cfg["win"])
    # observed (Task 003A standard)
    e_obs, inf_obs = X.cancel(s, r_ext, o, taps=tuple(range(cfg["obs_taps"][0], cfg["obs_taps"][1] + 1)))
    Yo = B.caf_batches(e_obs, r_ext, o, taus, L)
    O, freqs = B.batches_to_map(Yo, Es, Er, fs, **kw)
    # broadcast model: static, then mains measured on the static residual
    st = tuple(range(cfg["static_taps"][0], cfg["static_taps"][1] + 1))
    mains_info = None
    if mains_hz == "auto":
        # line search on the residual of a small static fit (the lines are multiplicative on the direct path)
        q = B.relative_residual(B.BroadcastModel(r_ext, o, N, fs, n0=n0, static_taps=(-2, -1, 0, 1, 2)).fit(s).e,
                                r_ext, o, s)
        mains_hz, mains_info = B.mains_frequency(q, n0, fs, nominal=tuple(cfg["mains_nominal"]))
    model = B.BroadcastModel(r_ext, o, N, fs, n0=n0, static_taps=st, mains_hz=mains_hz if cfg["mains_h"] else None,
                             mains_h=cfg["mains_h"])
    fit = model.fit(s)
    # measured zero-Doppler delay profile of the UNCANCELLED surveillance (direct path, static multipath and the
    # waveform's correlation sidelobes; the per-tap model weights are not identifiable for a band-limited reference)
    w_b = X.window(cfg["win"], N // L)
    zd = np.abs(B.caf_batches(s, r_ext, o, taus, L) @ w_b) ** 2 / (Es * Er)
    Y1 = B.caf_batches(fit.e, r_ext, o, taus, L)
    T = N / fs
    tl = list(taus)
    ret_map = np.zeros((len(taus), len(freqs)))
    groups = []

    def leak(Y, rows, fc, band):
        band = B.effective_band(band, T)       # never narrower than the Doppler main lobe (and never 0 = full band)
        Yc, _, ret = B.parent_clean(Y, r_ext, o, N, taus, rows, band, L, fs, f_center=fc)
        own = np.isin(taus, rows)
        Yc[own] = Y[own]                       # the group's own rows are its input, not explained by it
        ret[own] = 0.0
        cols = np.abs(freqs - fc) <= B.effective_band(band, T) + 2.0 / T
        ret_map[:, cols] = np.minimum(ret_map[:, cols], ret[:, None])
        groups.append({"rows": [int(x) for x in rows], "f_center_hz": float(fc), "band_hz": float(band)})
        return Yc
    Y2 = leak(Y1, list(cfg["parents"]), 0.0, cfg["parent_band_hz"]) if cfg["parents"] else Y1
    R, _ = B.batches_to_map(Y2, Es, Er, fs, **kw)
    Pr = np.abs(R) ** 2
    b = B.delay_background(Pr, freqs, cfg["bg_f_excl"])
    ret = ret_map.min(1)
    out = {"version": VERSION, "cfg": cfg, "fs": fs, "taus": taus, "freqs": freqs, "O": O, "R": R, "Pred": O - R, "b": b,
           "b_obs": B.delay_background(np.abs(O) ** 2, freqs, cfg["bg_f_excl"]), "retention_db": ret,
           "retention_map": ret_map, "leakage_groups": groups,
           "Es": Es, "Er": Er, "N": N, "n0": n0, "mains_hz": mains_hz, "mains_info": mains_info,
           "model_cfg": model.cfg, "model_info": fit.info, "obs_suppression_db": inf_obs["suppression_db"],
           "zero_doppler_profile": zd, "mains_lines_db": fit.mains_lines(),
           "floor_white_db": float(-10 * np.log10(B.window_energy(np.ones(N), L, cfg["win"]) ** 2
                                                  / np.sum(X.window(cfg["win"], N // L) ** 2) / L))}
    if keep_signals:
        out["_fit"], out["_e_obs"], out["_model"] = fit, e_obs, model
    return out


def apply_component(ex, c, t, fs):
    """Maps of an ADDED component t (length N) through exactly the same operators as explain() (linearity):
    returns (O_t, R_t) on the same normalisation, so O(s + a t) = O(s) + a O_t and likewise for R.
    The leakage groups are fixed by the configuration (zero-delay parents), so the operator is exactly linear."""
    cfg = ex["cfg"]
    taus, L = ex["taus"], cfg["L"]
    kw = dict(L=L, win=cfg["win"], fmax=cfg["fmax"], pad=cfg["pad"], n0=ex["n0"])
    r_ext, o, N = c["r_ext"], c["o"], c["N"]
    can = X.Canceller(r_ext, o, N, taps=tuple(range(cfg["obs_taps"][0], cfg["obs_taps"][1] + 1)))
    eo, _ = can.apply(t)
    Ot, _ = B.batches_to_map(B.caf_batches(eo, r_ext, o, taus, L), ex["Es"], ex["Er"], fs, **kw)
    et = ex["_fit"].apply(t)
    Y2 = B.caf_batches(et, r_ext, o, taus, L)
    for g in ex["leakage_groups"]:                 # same leakage operators, same order (linear for fixed groups)
        Yc, _, _ = B.parent_clean(Y2, r_ext, o, N, taus, g["rows"], g["band_hz"], L, fs, f_center=g["f_center_hz"])
        own = np.isin(taus, g["rows"])
        Yc[own] = Y2[own]
        Y2 = Yc
    Rt, _ = B.batches_to_map(Y2, ex["Es"], ex["Er"], fs, **kw)
    return Ot, Rt


def self_ambiguity(c, fs, dtau=96, fmax=100.0, L=256, win="hann", pad=4):
    """|A_n(dtau, df)|^2 of the aligned reference, normalised to 1 at (0, 0): the sidelobe template of a single
    component anchored anywhere in the map (stationarity over the CPI assumed)."""
    r_ext, o, N = c["r_ext"], c["o"], c["N"]
    lim = min(dtau, o, len(r_ext) - o - N)
    taus = np.arange(-lim, lim + 1)
    m = X.caf(np.asarray(r_ext[o:o + N]), r_ext, o, taus, fs, L=L, win=win, fmax=fmax, pad=pad)
    p = m["power"] / m["power"][list(taus).index(0)].max()
    return {"taus": taus, "freqs": m["freqs"], "P": p}


def threshold(alpha, m_eff):
    """Whole-map threshold on Z (exponential cells): P(max of m_eff independent Exp(1) > z) = alpha."""
    return float(-np.log(1.0 - (1.0 - alpha) ** (1.0 / m_eff)))


def fit_meff(max_z):
    """Effective number of independent cells from control-map maxima (MLE of P(max <= z) = (1 - e^-z)^M)."""
    z = np.asarray(max_z, float)
    u = -np.sum(np.log1p(-np.exp(-z)))
    return float(len(z) / max(u, 1e-12))


def _sidelobe_power(a, t, f, Pr, taus, freqs, amb, pad=4):
    """Predicted leakage power at (t, f) from anchor feature a: the anchor's main-lobe patch of the residual map
    (delay +-1; Doppler +-2/T, or the whole slow band for a slow-band anchor) summed incoherently against the measured
    reference self-ambiguity |A(dtau, df)|^2.  A single-cell anchor underestimates the leakage of a component that
    spreads over several Doppler cells (by 3-5 dB in the Task 003B synthetic scenes)."""
    tl = list(taus)
    rows = [x for x in (a["tau"] - 1, a["tau"], a["tau"] + 1) if x in tl]
    if a["slow"]:
        cols = np.where(np.abs(freqs) <= a["band"])[0]
    else:
        cols = np.where(np.abs(freqs - a["f_hz"]) <= a["half"])[0]
    tot = 0.0
    for rr in rows:
        dt = t - rr
        ai = np.searchsorted(amb["taus"], dt)
        if not (0 <= ai < len(amb["taus"]) and amb["taus"][ai] == dt):
            continue
        dfs = f - freqs[cols]
        ok = np.abs(dfs) <= amb["freqs"][-1]
        if not ok.any():
            continue
        aj = np.clip(np.round((dfs[ok] - amb["freqs"][0]) / (amb["freqs"][1] - amb["freqs"][0])).astype(int), 0,
                     len(amb["freqs"]) - 1)
        tot += float(np.sum(Pr[tl.index(rr), cols[ok]] * amb["P"][ai, aj]))
    # the patch is sampled on the zero-padded Doppler grid (pad cells per resolution cell): count each cell once
    return tot / pad


def FS_OF(ex):
    return ex["fs"]


def _local_max(P):
    pad = np.pad(P, 1, constant_values=-np.inf)
    nb = np.max(np.stack([pad[1 + i:1 + i + P.shape[0], 1 + j:1 + j + P.shape[1]]
                          for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]), 0)
    return P >= nb


def assess_quality(ex, quality, cfg=None):
    """CPI-level UNASSESSABLE reasons (empty list = assessable).  quality: dict with optional 'valid' (validity gate),
    'acf_width', 'b99_hz' of the reference."""
    cfg = dict(DEFAULT, **(cfg or {}))
    why = []
    if quality.get("valid") is False:
        why.append(f"validity gate: {quality.get('reason', 'rejected')}")
    if quality.get("acf_width") is not None and quality["acf_width"] > cfg["max_acf_width"]:
        why.append(f"reference coverage: ACF -3 dB width {quality['acf_width']:.1f} > {cfg['max_acf_width']} samples")
    if quality.get("b99_hz") is not None and quality["b99_hz"] < cfg["min_b99_hz"]:
        why.append(f"reference coverage: 99 % bandwidth {quality['b99_hz'] / 1e3:.0f} kHz < {cfg['min_b99_hz'] / 1e3:.0f} kHz")
    if ex is not None and ex["model_info"]["suppression_db"] < cfg["min_suppression_db"]:
        why.append(f"broadcast model suppression {ex['model_info']['suppression_db']:.1f} dB < {cfg['min_suppression_db']} dB")
    return why


def classify(ex, z_map, amb=None, unassessable=(), cfg=None, max_features=200):
    """Label every feature of one CPI.  z_map: whole-map threshold on Z (threshold() with a calibrated m_eff).
    amb: self_ambiguity() of the CPI's reference (enables the sidelobe rule).  Returns (features, summary)."""
    cfg = dict(DEFAULT, **(cfg or {}))
    taus, freqs, b = ex["taus"], ex["freqs"], ex["b"]
    slow = B.effective_band(cfg["slow_hz"], ex["N"] / FS_OF(ex))
    Po, Pr, Pp = np.abs(ex["O"]) ** 2, np.abs(ex["R"]) ** 2, np.abs(ex["Pred"]) ** 2
    Zo = Po / ex["b_obs"][:, None]
    Zr = Pr / b[:, None]
    cand = (_local_max(Po) & (Zo >= z_map)) | (_local_max(Pr) & (Zr >= z_map))
    idx = np.argwhere(cand)
    order = np.argsort(-np.maximum(Pr[idx[:, 0], idx[:, 1]], 0))
    idx = idx[order][:max_features]
    tl = list(taus)
    ctrl_mask = search_mask(ex, "negative", cfg)
    feats, accepted = [], []
    for i, j in idx:
        t, f = int(taus[i]), float(freqs[j])
        ev = {"tau": t, "f_hz": f, "Z_obs_db": float(10 * np.log10(Zo[i, j])), "Z_res_db": float(10 * np.log10(Zr[i, j])),
              "res_power_db_rel_direct": float(10 * np.log10(max(Pr[i, j], 1e-30))),
              "explained_fraction": float(1 - min(Pr[i, j] / max(Po[i, j], 1e-300), 1.0)),
              "retention_db": float(ex["retention_map"][i, j])}
        pi = tl.index(-t) if -t in tl else None
        jm = int(np.argmin(np.abs(freqs + f)))
        ev["partner_Z_db"] = float(10 * np.log10(np.max(Zr[pi, max(0, jm - 1):jm + 2]))) if pi is not None else None
        if unassessable:
            lab, why = "UNASSESSABLE", list(unassessable)
        elif Zr[i, j] < z_map:
            lab, why = "BROADCAST_EXPLAINED", ["residual below the whole-map threshold after the broadcast model"]
        else:
            lab, why = None, []
            if amb is not None:
                for a in accepted:
                    side = _sidelobe_power(a, t, f, Pr, taus, freqs, amb, cfg["pad"]) * 10 ** (cfg["sidelobe_margin_db"] / 10)
                    if Pr[i, j] <= side:
                        lab = "BROADCAST_EXPLAINED"
                        why = [f"self-ambiguity sidelobe of the stronger residual feature at ({a['tau']}, "
                               f"{a['f_hz']:+.2f} Hz): predicted {10 * np.log10(side / Pr[i, j]):+.1f} dB re observed "
                               f"(incl. {cfg['sidelobe_margin_db']:g} dB margin)"]
                        break
            if lab is None:
                if t < -cfg["near_delay"]:
                    why.append("non-physical (negative) delay: control-region exceedance, model incomplete here")
                if abs(t) <= cfg["near_delay"]:
                    why.append("inside the zero-delay resolution cell (direct-path modulation vs nearby reflector)")
                if abs(f) <= slow:
                    why.append(f"slow band |f| <= {slow:g} Hz (propagation change / wander / slow mover)")
                if ev["retention_db"] < cfg["min_retention_db"]:
                    why.append(f"not resolvable from a modelled leakage source (retention {ev['retention_db']:.1f} dB)")
                if cfg.get("edge_guard") and (_edge_rows(taus, cfg)[i] or _edge_cols(freqs, ex["N"] / FS_OF(ex), cfg)[j]):
                    why.append("map edge: receives spill from components outside the modelled delay / Doppler span")
                if Pr[i, j] < 10 ** (cfg["model_error_db"] / 10) * Pp[i, j]:
                    why.append("within model error of a strong explained component")
                if ev["partner_Z_db"] is not None and ev["partner_Z_db"] >= 10 * np.log10(cfg["partner_z"]) and t > 0:
                    why.append("symmetric (-tau, -f) partner present (self-ambiguity signature)")
                lab = "BROADCAST_COMPATIBLE_UNRESOLVED" if why else "DISTINCT_COMPONENT_CANDIDATE"
                if not why:
                    why = ["residual exceeds the whole-map threshold; outside every unresolved region; no symmetric "
                           "partner"]
            modelled = t in cfg["parents"] and abs(f) <= B.effective_band(cfg["parent_band_hz"], ex["N"] / FS_OF(ex))
            if (lab != "BROADCAST_EXPLAINED" or not why[0].startswith("self")) and not modelled:
                # (an anchor whose leakage the zero-delay model already removed must not explain anything twice)
                accepted.append({"tau": t, "f_hz": f, "slow": abs(f) <= slow, "half": 2.0 / (ex["N"] / FS_OF(ex)),
                                 "band": slow})
        ev["label"], ev["evidence"] = lab, why
        ev["_ctrl"] = bool(ctrl_mask[i, j])
        feats.append(ev)
    # control rule (after sidelobe attribution): unexplained exceedances in the mirror control region mean the
    # model is incomplete for this map, so no positive-delay residual in it can be a distinct candidate
    ctrl_exceed = sum(f["_ctrl"] and f["label"] != "BROADCAST_EXPLAINED" and f["label"] != "UNASSESSABLE" for f in feats)
    for f in feats:
        f.pop("_ctrl")
        if ctrl_exceed and f["label"] == "DISTINCT_COMPONENT_CANDIDATE":
            f["label"] = "BROADCAST_COMPATIBLE_UNRESOLVED"
            f["evidence"] = [f"map not calibrated: {ctrl_exceed} unexplained negative-delay control exceedance(s)"]
        elif f["label"] == "DISTINCT_COMPONENT_CANDIDATE":
            f["evidence"][0] += "; control region clean"
    summ = {lab: sum(f["label"] == lab for f in feats) for lab in LABELS}
    summ.update(n_features=len(feats), control_exceedances=ctrl_exceed, z_map_db=float(10 * np.log10(z_map)),
                unassessable_reasons=list(unassessable))
    return feats, summ


def search_mask(ex, region="positive", cfg=None):
    """Cells of the positive search region (tau > near_delay) or its mirror control region (tau < -near_delay), both
    restricted to |f| > slow band and to cells whose predicted retention is >= min_retention_db (cells next to a
    leakage group in delay and Doppler are not resolvable from it, on either side, so they are excluded symmetrically)."""
    cfg = dict(DEFAULT, **(cfg or {}))
    taus, freqs = ex["taus"], ex["freqs"]
    rows = (taus > cfg["near_delay"]) if region == "positive" else (taus < -cfg["near_delay"])
    cols = np.abs(freqs) > B.effective_band(cfg["slow_hz"], ex["N"] / FS_OF(ex))
    if cfg.get("edge_guard"):
        rows &= ~_edge_rows(taus, cfg)
        cols &= ~_edge_cols(freqs, ex["N"] / FS_OF(ex), cfg)
    return rows[:, None] & cols[None, :] & (np.asarray(ex["retention_map"]) >= cfg["min_retention_db"])


def _edge_rows(taus, cfg):
    return np.abs(taus) > np.abs(taus).max() - cfg["near_delay"]


def _edge_cols(freqs, T, cfg):
    return np.abs(freqs) > np.abs(freqs).max() - 2.0 / T


def max_stat(ex, region="positive", cfg=None):
    """Largest Z of the residual map in the search (positive) or control (negative) region (search_mask)."""
    Z = np.abs(ex["R"]) ** 2 / ex["b"][:, None]
    return float(Z[search_mask(ex, region, cfg)].max())


def region_cells(ex, cfg=None):
    return int(search_mask(ex, "positive", cfg).sum())


# ------------------------------------------------------------------ branch B: reference-uncorrelated spectrum
def fm_reconstruct(r, fs, band_hz=60e3, ntap=255):
    """Broadcast-model reference: constant-envelope FM re-modulated from the low-passed unwrapped phase of r.
    Removes the in-phase half of anything additive and the out-of-band half of its phase projection."""
    r = np.asarray(r).astype(np.complex128)
    ph = np.unwrap(np.angle(r))
    h = signal.firwin(ntap, band_hz, fs=fs, window=("kaiser", 8.0))
    pf = np.convolve(ph, h, mode="same")
    return np.mean(np.abs(r)) * np.exp(1j * pf)


def spectral_residuals(c, fs, mains_hz=None, mains_h=24, taps=(-8, 24)):
    """Residuals for the analysis of reference-UNCORRELATED structure in one CPI (branch B).
    The surveillance model uses the FM-reconstructed reference r_hat (fm_reconstruct) as regressor, not the raw
    reference: the raw reference carries its own receiver noise and anything else it picks up, which a canceller
    would copy into the surveillance residual (making the two residuals coherent everywhere) or use to cancel a
    component that reaches both antennas.  Residuals:
      e_s = s - [static taps + mains lines](r_hat)        surveillance content not explained by the broadcast
      e_r = r_al - g r_hat_al                              the reference channel's own non-FM content
      line test: Welch power vs running median of +-line_win bins; the ratio is ~ Gamma(K_eff, 1/K_eff) under H0;
      threshold at per-spectrum family-wise alpha (Bonferroni over the analysed bins), AND at least min_excess_db
      (the real residual is not stationary within a CPI, so the Gamma law alone is too permissive: Task 003B), AND
      the excess must persist in both halves of the CPI (each half over its own Gamma threshold).
      coherence: |C(e_s, e_r)|^2 per bin; H0 (independent) threshold 1 - alpha_bin^(1/(K_eff-1)); a component
      common to both antennas must also reach half the coherence its two excess ratios imply."""
    r_ext, o, N = c["r_ext"], c["o"], c["N"]
    rr_ext = fm_reconstruct(r_ext, fs).astype(np.complex64)
    model = B.BroadcastModel(rr_ext, o, N, fs, n0=int(c.get("n0", 0)), static_taps=tuple(range(taps[0], taps[1] + 1)),
                             mains_hz=mains_hz, mains_h=mains_h if mains_hz else 0)
    fit = model.fit(c["s"])
    e_s = fit.e.astype(np.complex128)
    r = np.asarray(r_ext[o:o + N]).astype(np.complex128)
    rr = rr_ext[o:o + N].astype(np.complex128)
    g = np.vdot(rr, r) / np.vdot(rr, rr)
    e_r = r - g * rr
    return e_s, e_r, fit, rr


def spectral(c, fs, mains_hz=None, mains_h=24, taps=(-8, 24), unassessable=(), **kw):
    """spectral_residuals + spectral_stats for one CPI."""
    e_s, e_r, fit, rr = spectral_residuals(c, fs, mains_hz, mains_h, taps)
    out = spectral_stats(e_s, e_r, fs, r_ref=rr, unassessable=unassessable, **kw)
    out.update(surv_model_suppression_db=fit.info["suppression_db"], model_cfg=fit.model.cfg)
    return out


def _welch(x, fs, nperseg):
    f, p = signal.welch(x, fs=fs, nperseg=nperseg, return_onesided=False, detrend=False, window="hann")
    return np.fft.fftshift(f), np.fft.fftshift(p)


def band_reference_fraction(e_s, r_ref, fs, f0, bw, min_dof=20, spectra=None):
    """Fraction of the surveillance residual's energy in the band f0 +- bw/2 that a per-segment complex gain times the
    band-limited broadcast-model reference explains.  Within a narrow band every small delay is a phase, so a
    time-varying propagation path of the broadcast (multipath change, slow echo, residual synchronisation error) is
    explained almost completely, while a component independent of the broadcast is not (only ~1/dof by chance).
    Segments are max(10 ms, min_dof / bw) long.  spectra: precomputed (fft(e_s), fft(r_ref)).  Returns
    (fraction, dof per segment)."""
    n = len(e_s)
    Es_f, Rr_f = spectra if spectra is not None else (np.fft.fft(e_s), np.fft.fft(np.asarray(r_ref).astype(np.complex128)))
    F = np.fft.fftfreq(n, 1 / fs)
    m = np.abs(F - f0) <= bw / 2
    eb = np.fft.ifft(Es_f * m)
    rb = np.fft.ifft(Rr_f * m)
    seg = int(max(0.010, min_dof / bw) * fs)
    k = n // seg
    E = eb[:k * seg].reshape(k, seg)
    Rr = rb[:k * seg].reshape(k, seg)
    g = np.sum(E * Rr.conj(), 1) / np.maximum(np.sum(np.abs(Rr) ** 2, 1), 1e-300)
    res = E - g[:, None] * Rr
    return float(1 - np.sum(np.abs(res) ** 2) / max(np.sum(np.abs(E) ** 2), 1e-300)), float(bw * seg / fs)


def excess_reference_share(e_s, r_ref, fs, f0, bw, X, spectra=None, offsets=(-4, -3, -2, 2, 3, 4), min_dof=50):
    """Reference-correlated share of the EXCESS in a band, controlling for the background: the band's fraction b0
    contains the background (share 1/X of the band energy) with its own reference-correlated fraction rho_bg,
    measured as the median fraction of neighbouring bands (f0 + k bw).  share = (b0 - rho_bg / X) / (1 - 1/X),
    clipped to [0, 1]; its uncertainty sigma = std(neighbours) / X / (1 - 1/X) (the in-band background is only known
    to the spread of its neighbours).  Returns (share, b0, rho_bg, sigma)."""
    b0, _ = band_reference_fraction(e_s, r_ref, fs, f0, bw, min_dof=min_dof, spectra=spectra)
    nb = [band_reference_fraction(e_s, r_ref, fs, f0 + k * bw, bw, min_dof=min_dof, spectra=spectra)[0] for k in offsets
          if abs(f0 + k * bw) < fs / 2 - bw]
    rho = float(np.median(nb)) if nb else 1.0
    sd = float(np.std(nb, ddof=1)) if len(nb) > 1 else 1.0
    share = (b0 - rho / X) / max(1 - 1 / X, 1e-6)
    return float(np.clip(share, 0.0, 1.0)), b0, rho, sd / X / max(1 - 1 / X, 1e-6)


def spectral_stats(e_s, e_r, fs, r_ref=None, nperseg=4096, line_win=33, band_w=33, alpha=0.01,
                   band_hz=(-100e3, 100e3), min_excess_db=3.0, min_band_excess_db=2.5, line_ref_db=6.0, unassessable=(),
                   raw_rate=1_024_000):
    """Excess-power statistics of the surveillance residual e_s against the reference's non-FM residual e_r.
    r_ref: the BROADCAST MODEL reference (FM-reconstructed, spectral_residuals' 4th output), not the raw reference
    channel: a component reaching both antennas is in the raw reference and must not count as broadcast.
      lines: Welch power over the running median of +-line_win bins, evaluated on the whole CPI and on each half
        (a burst may occupy one half); Gamma(K_eff) thresholds at family-wise alpha (Bonferroni over bins x 3 spectra)
        and at least min_excess_db (the real residual is not stationary within a CPI: Task 003B).
      bands: the residual PSD averaged over band_w bins (~4 kHz) against a 3-parameter physical model of the expected
        residual, a S_r(f) + b |H_ch(f)|^2 + c (multiplicative leakage of the broadcast, channel-filtered receiver
        noise, white noise; non-negative LS, refitted once without bins > 1.8 dB above the first fit), threshold from
        the Gamma law of the averaged statistic (Hann bins: band_w / 1.5 independent) and >= min_band_excess_db.
        (A running median follows neither the FM-shaped residual nor a wide band: Task 003B.)
      broadcast lines: bins where the REFERENCE itself has a local line >= line_ref_db (carrier of a quiet programme,
        pilot sidebands) are not resolvable from model error of the broadcast: unresolved.
      reference-correlated excess: excess_reference_share (band fraction minus the neighbouring-background control);
        an excess explained by a per-segment gain on the band-limited broadcast reference is a time-varying
        propagation path of the broadcast (explained: share >= 0.5 and share - 2 sigma >= 0.2); distinct needs the
        share to be confidently low (share + 2 sigma < 0.2); anything between is unresolved (Task 003B: time-varying
        multipath and residual sync wander otherwise make bands).
      coherence |C(e_s, e_r)|^2 decides one antenna vs both (see the label rules).
    unassessable: CPI-level reasons; every spectral feature then carries UNASSESSABLE."""
    e_s = np.asarray(e_s).astype(np.complex128)
    e_r = np.asarray(e_r).astype(np.complex128)
    kw = dict(fs=fs, nperseg=nperseg, return_onesided=False, detrend=False, window="hann")
    f, Ps = _welch(e_s, fs, nperseg)
    _, Pr_ = _welch(e_r, fs, nperseg)
    _, Csr = signal.csd(e_s, e_r, **kw)
    Csr = np.fft.fftshift(Csr)
    coh = np.abs(Csr) ** 2 / np.maximum(Ps * Pr_, 1e-300)
    K = 2 * len(e_s) // nperseg - 1                    # Welch 50 % overlap segments
    K_eff = max(1, int(K * 0.53))                      # Hann, 50 % overlap: ~0.53 K equivalent independent segments
    half = len(e_s) // 2
    K2 = max(1, int((2 * half // nperseg - 1) * 0.53))
    band = (f >= band_hz[0]) & (f <= band_hz[1])
    nb = int(band.sum())
    pbin = alpha / max(3 * nb, 1)
    thr_line = stats.gamma.ppf(1 - pbin, K_eff, scale=1.0 / K_eff)
    thr_half = stats.gamma.ppf(1 - pbin, K2, scale=1.0 / K2)
    thr_coh = 1 - (alpha / max(nb, 1)) ** (1.0 / max(K_eff - 1, 1))

    def excess(P, k, win):
        return P / np.maximum(signal.medfilt(P, win) / (1 - 1 / (9 * k)) ** 3, 1e-300)
    xs, xr = excess(Ps, K_eff, line_win), excess(Pr_, K_eff, line_win)
    xh = [excess(_welch(seg, fs, nperseg)[1], K2, line_win) for seg in (e_s[:half], e_s[half:])]
    floor = 10 ** (min_excess_db / 10)
    hit_full = xs >= max(thr_line, floor)
    hit_half = (xh[0] >= max(thr_half, floor)) | (xh[1] >= max(thr_half, floor))
    line_stat = np.maximum(xs, np.maximum(xh[0], xh[1]))
    hit = band & (hit_full | hit_half)
    # band (wideband / modulated) statistic, full and halves
    ker = np.ones(band_w) / band_w
    nind = max(1.0, band_w / 1.5)

    sm = lambda x: np.convolve(x, ker, mode="same")
    H2 = None
    if r_ref is not None:
        from .align import channel_design
        _, h = signal.freqz(channel_design(raw_rate).ch_taps, worN=f, fs=raw_rate)
        H2 = np.abs(h) ** 2
        r_ref = np.asarray(r_ref).astype(np.complex128)

    def bstat(P, rpart):
        """Smoothed residual PSD over the fitted physical model, with the reference PSD of the SAME span (the
        programme, hence the leakage spectrum, changes within a CPI)."""
        if H2 is None:
            return np.ones(len(P))
        from scipy.optimize import nnls
        Xm = np.stack([sm(_welch(rpart, fs, nperseg)[1]), H2, np.ones(len(f))], 1)
        y = sm(P)
        use = band.copy()
        for _ in range(2):
            co, _ = nnls(Xm[use] / y[use, None], np.ones(use.sum()))
            mdl = np.maximum(Xm @ co, 1e-300)
            use = band & (y / mdl <= 1.5)
        return y / mdl
    nbands = max(3 * nb / band_w, 1)
    thr_b = max(stats.gamma.ppf(1 - alpha / nbands, K_eff * nind, scale=1.0 / (K_eff * nind)), 10 ** (min_band_excess_db / 10))
    thr_bh = max(stats.gamma.ppf(1 - alpha / nbands, K2 * nind, scale=1.0 / (K2 * nind)), 10 ** (min_band_excess_db / 10))
    rp = (r_ref, r_ref[:half], r_ref[half:]) if r_ref is not None else (None, None, None)
    bs = [bstat(Ps, rp[0])] + [bstat(_welch(seg, fs, nperseg)[1], rr) for seg, rr in ((e_s[:half], rp[1]), (e_s[half:], rp[2]))]
    bhit = band & ((bs[0] >= thr_b) | (bs[1] >= thr_bh) | (bs[2] >= thr_bh))
    bhit &= ~(np.convolve(hit, np.ones(band_w), mode="same") > 0)        # a strong line is reported as a line
    ref_line = np.zeros(len(f), bool)
    if r_ref is not None:
        _, Pref = _welch(np.asarray(r_ref).astype(np.complex128), fs, nperseg)
        ref_line = np.convolve(excess(Pref, K_eff, line_win) >= 10 ** (line_ref_db / 10), np.ones(5), mode="same") > 0

    def label(k, both_x, coh_k, xs_k, xr_k, bfrac=None):
        if unassessable:
            return "UNASSESSABLE", list(unassessable)
        if bfrac is not None and bfrac[0] >= 0.5 and bfrac[0] - 2 * bfrac[3] >= 0.2:
            return "BROADCAST_EXPLAINED", [f"the excess is reference-correlated within the band ({100 * bfrac[0]:.0f} % of "
                                           f"the excess; band {100 * bfrac[1]:.0f} %, neighbouring background "
                                           f"{100 * bfrac[2]:.0f} %): a time-varying propagation path of the broadcast"]
        if bfrac is not None and bfrac[0] + 2 * bfrac[3] >= 0.2:
            return "BROADCAST_COMPATIBLE_UNRESOLVED", [f"reference correlation of the excess not excluded "
                                                       f"({100 * bfrac[0]:.0f} +- {200 * bfrac[3]:.0f} % (2 sigma) after "
                                                       f"the neighbouring-background control; distinct needs < 20 %): "
                                                       f"propagation change and an independent component cannot be "
                                                       f"separated"]
        if ref_line[k]:
            return "BROADCAST_COMPATIBLE_UNRESOLVED", ["coincides with a line of the broadcast itself (carrier / pilot): "
                                                      "not resolvable from broadcast-model error"]
        expect = max(0.0, (1 - 1 / xs_k) * (1 - 1 / max(xr_k, 1.0)))
        if both_x and coh_k >= max(thr_coh, 0.5 * expect):
            return "DISTINCT_COMPONENT_CANDIDATE", ["excess in the surveillance residual, coherent with an excess in "
                                                    "the reference's non-FM residual (reaches both antennas)"]
        if both_x:
            return "BROADCAST_COMPATIBLE_UNRESOLVED", ["excess at the same frequency in both receivers but not coherent: "
                                                       "receiver-intrinsic spur or independent components"]
        return "DISTINCT_COMPONENT_CANDIDATE", ["excess in the surveillance residual only (not resolvable from a "
                                                "surveillance-receiver spur without a terminated-input control)"]
    feats = []
    bstat_max = np.max(bs, 0)
    spectra = (np.fft.fft(e_s), np.fft.fft(r_ref)) if r_ref is not None else None
    for kind, mask, stat in (("line", hit, line_stat), ("band", bhit, bstat_max)):
        w = 1 if kind == "line" else band_w // 2
        for k in np.where(mask)[0]:
            lo, hi = max(0, k - w), k + w + 1
            if stat[k] < stat[lo:hi][mask[lo:hi]].max():
                continue                                   # one feature per local maximum
            if kind == "line":
                both = xr[k] >= max(thr_line, floor)
                ck = float(coh[k])
                xr_k = xr[k]
            else:
                sl = slice(lo, hi)
                xr_k = float(bstat(Pr_, r_ref)[k]) if H2 is not None else 1.0
                both = xr_k >= thr_b
                ck = float(np.abs(np.mean(Csr[sl])) ** 2 / max(np.mean(Ps[sl]) * np.mean(Pr_[sl]), 1e-300))
            bfrac = (excess_reference_share(e_s, r_ref, fs, float(f[k]), (f[1] - f[0]) * (3 if kind == "line" else band_w),
                                            max(stat[k], 1.0001), spectra=spectra) if r_ref is not None else None)
            lab, why = label(k, both, ck, max(stat[k], 1.0001), max(xr_k, 1.0001), bfrac)
            feats.append({"kind": kind, "f_hz": float(f[k]), "excess_db": float(10 * np.log10(stat[k])),
                          "reference_fraction": None if bfrac is None else bfrac[0],
                          "band_reference_fraction": None if bfrac is None else bfrac[1],
                          "background_reference_fraction": None if bfrac is None else bfrac[2],
                          "reference_fraction_sigma": None if bfrac is None else bfrac[3],
                          "in_half_only": bool(kind == "line" and not hit_full[k]),
                          "power_db_rel_s": float(10 * np.log10(Ps[k] * (f[1] - f[0]))),
                          "ref_excess_db": float(10 * np.log10(xr_k)), "coherence": ck,
                          "label": lab, "evidence": why})
    return {"f": f, "Ps": Ps, "Pr": Pr_, "coh": coh, "excess_s": xs, "band_stat": bs[0],
            "K_segments": K, "K_eff": K_eff, "thr_line_db": float(10 * np.log10(max(thr_line, floor))),
            "thr_band_db": float(10 * np.log10(thr_b)), "thr_coh": float(thr_coh),
            "features": feats, "residual_power_db": float(10 * np.log10(np.sum(np.abs(e_s) ** 2))),
            "ref_nonfm_power_db": float(10 * np.log10(np.sum(np.abs(e_r) ** 2)))}
