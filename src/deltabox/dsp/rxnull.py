"""Receiver-null / control spectral analysis (Phase 4 Task 003C).

Measures one raw channel on an ABSOLUTE scale, so levels stay interpretable when the broadcast disappears (terminated
inputs) - unlike the 003B quantities, which are relative to the direct path or the surveillance power:
  PSD in dBFS/Hz, 0 dBFS = full-scale complex tone (I,Q amplitude 127.5 -> power 127.5^2 LSB^2); samples are the raw
  RTL2832U bytes minus 127.4 with no other scaling (the DC offset is kept, so the DC/LO-leakage line is measured).
Frequencies are raw baseband offsets from the tuned centre; station-relative = baseband - station offset.

Bounded and portable (numpy + scipy; reads a memmapped uint8 file one segment at a time): per 1 s segment one Welch
PSD (nfft 4096, Hann, 50 % overlap); the whole run is kept as n_segments x nfft float32 (60 s: ~1 MB).

Statistics (all thresholds come from the frozen 003C protocol, never from the data):
  lines     PSD over its running median of +-half bins (centre +-gap excluded); the ratio is ~ Gamma(K_eff, 1/K_eff) for
            a noise-like spectrum; threshold max(family-wise alpha over the analysed bins, min_db).  A line's power is
            (P - median) x ENBW (Hann: 1.5 bins); scalloping can lower it by up to 1.4 dB.  Persistence = fraction of
            persistence blocks (5 s) in which the same bin (+-1) exceeds that block's own threshold.
  bands     mean PSD of a band against the median of neighbouring bands of the same width; detection threshold
            max(min_db, spread_factor x the neighbours' spread in dB).  Excess density = band - neighbour median.
  station   mean PSD over station +-half_hz against the median PSD outside station +-exclusion and DC.
Nothing here labels a line or band as a signal, a transmitter or a detection: they are spectral observations.
"""
import numpy as np
from scipy import ndimage, signal, stats

VERSION = "rxnull/1"
FULL_SCALE = 127.5 ** 2
OFFSET = 127.4
HANN_ENBW_BINS = 1.5


def db(x):
    return 10 * np.log10(np.maximum(np.asarray(x, dtype=np.float64), 1e-30))


def segment_psd(raw, n0, n1, rate, nfft=4096):
    """Welch PSD (two-sided, fftshifted, dBFS scale as a linear ratio per Hz) of raw samples [n0, n1)."""
    a = np.asarray(raw[2 * n0:2 * n1]).astype(np.float32) - OFFSET
    x = a[0::2] + 1j * a[1::2]
    f, p = signal.welch(x, fs=rate, window="hann", nperseg=nfft, noverlap=nfft // 2, return_onesided=False,
                        detrend=False, scaling="density")
    return np.fft.fftshift(f), (np.fft.fftshift(p) / FULL_SCALE).astype(np.float32)


def run_spectra(raw, rate, segment_s=1.0, nfft=4096, max_segments=None):
    """Per-segment PSDs of a whole recording (only whole segments).  Returns f, P (n_seg x nfft), K per segment."""
    n = len(raw) // 2
    seg = int(round(segment_s * rate))
    m = n // seg if max_segments is None else min(n // seg, max_segments)
    if m < 1:
        raise ValueError(f"recording shorter than one {segment_s:g} s segment")
    P = np.empty((m, nfft), np.float32)
    f = None
    for i in range(m):
        f, P[i] = segment_psd(raw, i * seg, (i + 1) * seg, rate, nfft)
    return f, P, 2 * seg // nfft - 1


def analysed_mask(f, rate, band_frac=0.45, dc_hz=1000.0):
    return (np.abs(f) <= band_frac * rate) & (np.abs(f) > dc_hz)


def local_median(p, half=32, gap=2):
    fp = np.ones(2 * half + 1, bool)
    fp[half - gap:half + gap + 1] = False
    return ndimage.median_filter(np.asarray(p, np.float64), footprint=fp, mode="nearest")


def gamma_threshold(k_eff, alpha, n_tests):
    k = max(1.0, float(k_eff))
    return float(stats.gamma.isf(alpha / max(1, n_tests), k, scale=1 / k))


def find_lines(f, p, mask, k_eff, alpha=0.01, min_db=3.0, half=32, gap=2):
    """Local maxima of p / running median inside mask above max(Gamma family-wise threshold, min_db)."""
    med = local_median(p, half, gap)
    ratio = p / np.maximum(med, 1e-30)
    thr = max(gamma_threshold(k_eff, alpha, int(mask.sum())), 10 ** (min_db / 10))
    hit = mask & (ratio >= thr)
    df = float(f[1] - f[0])
    lines = []
    lab, n = ndimage.label(hit)
    for j in range(1, n + 1):
        idx = np.flatnonzero(lab == j)
        k = int(idx[np.argmax(ratio[idx])])
        lines.append({"bin": k, "f_hz": float(f[k]), "excess_db": float(db(ratio[k])),
                      "power_dbfs": float(db(max(p[k] - med[k], 0.0) * HANN_ENBW_BINS * df)),
                      "floor_dbfs_hz": float(db(med[k])), "width_bins": int(len(idx))})
    return lines, float(db(thr)), med


def block_ratio_at(P_blocks, bins, half=32, gap=2):
    """For each block PSD: max over bin-1..bin+1 of PSD / running median, per requested bin (n_blocks x n_bins)."""
    out = np.empty((len(P_blocks), len(bins)))
    for i, p in enumerate(P_blocks):
        r = p / np.maximum(local_median(p, half, gap), 1e-30)
        for j, k in enumerate(bins):
            out[i, j] = r[max(0, k - 1):k + 2].max()
    return out


def blocks(P, per_block):
    m = len(P) // per_block
    if m == 0:
        return P.mean(0, keepdims=True), 1
    return P[:m * per_block].reshape(m, per_block, -1).mean(1), per_block


def band_mean(f, p, f0, bw):
    m = np.abs(f - f0) <= bw / 2
    return float(np.mean(p[m])) if m.any() else float("nan")


def band_excess(f, p, f0, bw, offsets=(-4, -3, -2, 2, 3, 4), min_db=1.0, spread_factor=3.0):
    """Band f0 +- bw/2 against neighbouring bands f0 + k bw.  Densities are dBFS/Hz."""
    pb = band_mean(f, p, f0, bw)
    nb = np.array([band_mean(f, p, f0 + k * bw, bw) for k in offsets])
    nb = nb[np.isfinite(nb)]
    med = float(np.median(nb))
    spread = float(np.std(db(nb / med), ddof=1)) if len(nb) > 2 else float("nan")
    thr = max(min_db, spread_factor * spread) if np.isfinite(spread) else float("inf")
    ex = float(db(pb / med))
    det = bool(ex >= thr)
    return {"f0_hz": float(f0), "width_hz": float(bw), "band_dbfs_hz": float(db(pb)), "neighbour_dbfs_hz": float(db(med)),
            "excess_db": ex, "threshold_db": float(thr), "neighbour_spread_db": spread, "detected": det,
            "excess_density_dbfs_hz": float(db(pb - med)) if pb > med else None,
            "upper_limit_density_dbfs_hz": float(db(med * (10 ** (thr / 10) - 1))) if np.isfinite(thr) else None}


def station_band(f, p, station_off_hz, half_hz, excl_hz, mask):
    """Mean PSD over station +-half_hz vs the median PSD of the analysed band outside station +-excl_hz."""
    sb = np.abs(f - station_off_hz) <= half_hz
    off = mask & (np.abs(f - station_off_hz) > excl_hz)
    ps, po = float(np.mean(p[sb])), float(np.median(p[off]))
    return {"station_band_dbfs_hz": float(db(ps)), "off_station_floor_dbfs_hz": float(db(po)),
            "station_band_power_dbfs": float(db(ps * sb.sum() * (f[1] - f[0]))),
            "excess_db": float(db(ps / po)), "spread_db": float(np.std(db(p[off] / po)))}


def floor_profile(f, p, mask, n_points=64):
    """Coarse floor shape: running median (129 bins) sampled at n_points frequencies inside the analysed band."""
    sm = ndimage.median_filter(np.asarray(p, np.float64), size=129, mode="nearest")
    idx = np.flatnonzero(mask)
    pick = idx[np.linspace(0, len(idx) - 1, n_points).astype(int)]
    return {"f_hz": f[pick].tolist(), "dbfs_hz": db(sm[pick]).round(3).tolist()}


def pilot_sideline(f_hz, station_off_hz, pilot_hz=19000.0, harmonics=5, tol_hz=500.0):
    """k for which f is station + k * pilot (|k| = 0..harmonics) within tol, else None.  k = 0 is the carrier; the RF
    spectrum of an FM broadcast with a stereo pilot has Bessel sidelines at k != 0: broadcast-model predictions, not
    extra signals."""
    k = int(round((f_hz - station_off_hz) / pilot_hz))
    if abs(k) <= harmonics and abs(f_hz - station_off_hz - k * pilot_hz) <= tol_hz:
        return k
    return None


def analyse_channel(raw, rate, station_off_hz, prm, antenna):
    """All 003C control statistics of one recorded channel.  prm: protocol 'analysis' section."""
    f, P, K = run_spectra(raw, rate, prm["segment_s"], prm["nfft"])
    k_eff = K * prm["k_eff_factor"]
    mask = analysed_mask(f, rate, prm["analysed_band_frac"], prm["dc_exclusion_hz"])
    mean = P.mean(0)
    n_seg = len(P)
    lines, thr_db, med = find_lines(f, mean, mask, k_eff * n_seg, prm["line_alpha"], prm["line_min_db"],
                                    prm["line_median_half_bins"], prm["line_median_gap_bins"])
    per = max(1, int(round(prm["persistence_block_s"] / prm["segment_s"])))
    Pb, used = blocks(P, per)
    thr_b = max(gamma_threshold(k_eff * used, prm["line_alpha"], int(mask.sum())), 10 ** (prm["line_min_db"] / 10))
    if lines:
        R = block_ratio_at(Pb, [ln["bin"] for ln in lines], prm["line_median_half_bins"], prm["line_median_gap_bins"])
        pers = (R >= thr_b).mean(0)
    else:
        pers = []
    sb = station_band(f, mean, station_off_hz, prm["station_band_half_hz"], prm["station_exclusion_half_hz"], mask)
    floor = float(np.median(mean[mask & (np.abs(f - station_off_hz) > prm["station_exclusion_half_hz"])]))
    smooth = ndimage.median_filter(np.asarray(mean, np.float64), size=129, mode="nearest")
    for ln, q in zip(lines, pers):
        ln["persistence"] = float(q)
        ln["recurrent"] = bool(q >= prm["recurrent_min_persistence"])
        ln["station_rel_hz"] = ln["f_hz"] - station_off_hz
        in_band = abs(ln["station_rel_hz"]) <= prm["station_band_half_hz"]
        k = pilot_sideline(ln["f_hz"], station_off_hz, prm["pilot_hz"], prm["pilot_harmonics"], prm["match_tolerance_hz"])
        if antenna and k is not None:
            ln["context"] = ("BROADCAST_PREDICTED (station carrier)" if k == 0 else
                             f"BROADCAST_PREDICTED (stereo-pilot sideline k={k:+d})")
        elif antenna and in_band:
            ln["context"] = "IN_BROADCAST_BAND_UNRESOLVED"
        elif smooth[ln["bin"]] >= floor * 10 ** 0.6:
            ln["context"] = "ON_BROADBAND_SIGNAL"      # another broadcast / wideband emission (or its leakage)
        else:
            ln["context"] = "OUTSIDE_BROADCAST_BAND" if antenna else "TERMINATED_INPUT"
        del ln["bin"]
    b = prm["b26"]
    f0 = station_off_hz + b["station_rel_center_hz"]
    b26 = band_excess(f, mean, f0, b["width_hz"], tuple(b["neighbour_offsets"]), b["min_excess_db"], b["spread_factor"])
    b26_blocks = [band_excess(f, pb, f0, b["width_hz"], tuple(b["neighbour_offsets"]), b["min_excess_db"],
                              b["spread_factor"]) for pb in Pb]
    b26["block_excess_db"] = [round(x["excess_db"], 3) for x in b26_blocks]
    b26["block_detected_fraction"] = float(np.mean([x["detected"] for x in b26_blocks]))
    b26_lines = [ln for ln in lines if abs(ln["f_hz"] - f0) <= b["width_hz"] / 2]
    dc = int(np.argmin(np.abs(f)))
    return {"version": VERSION, "segments": n_seg, "segment_s": prm["segment_s"], "welch_segments_per_segment": K,
            "k_eff_whole_run": k_eff * n_seg, "line_threshold_db": thr_db, "block_threshold_db": float(db(thr_b)),
            "noise_floor_dbfs_hz": float(db(floor)),
            "total_power_dbfs": float(db(mean.sum() * (f[1] - f[0]))),
            "dc_line_dbfs": (float(db((mean[dc] - med[dc]) * HANN_ENBW_BINS * (f[1] - f[0]))) if mean[dc] > med[dc]
                             else None),
            "station": sb, "lines": lines, "recurrent_lines": sum(ln["recurrent"] for ln in lines),
            "b26": b26, "b26_lines": b26_lines, "floor_profile": floor_profile(f, mean, mask),
            "_f": f, "_mean": mean}


def match(f_hz, lines, tol_hz):
    """Closest line within tol_hz (or None)."""
    best = None
    for ln in lines:
        d = abs(ln["f_hz"] - f_hz)
        if d <= tol_hz and (best is None or d < abs(best["f_hz"] - f_hz)):
            best = ln
    return best
