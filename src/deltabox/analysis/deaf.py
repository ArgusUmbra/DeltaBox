"""Deaf-sample diagnostics: what do suspect IQ intervals actually contain?

Categories (Phase 2, Task 1):
  ADC_FLOOR          fresh, continuous samples pinned at mid-scale (127/128) far below the
                     same receiver's own empty-channel noise at the same gain and rate
  NORMAL_NO_STATION  fresh, continuous noise at a level comparable to that receiver's
                     healthy quiet intervals; simply nothing being broadcast
  STALE_OR_MISSING   repeated/replayed buffers, constant filler, byte deficit or delivery gaps
  AMBIGUOUS          the data cannot support a stronger conclusion

Works on the raw interleaved uint8 IQ written by Delta Box, plus the per-callback
timeline (cumulative bytes, arrival time).  Read-only; nothing is copied.
"""
import hashlib

import numpy as np

FULL_SCALE = 127.5          # 8-bit offset binary; 0 dBFS = full-scale power on one component
MIDSCALE = (127, 128)


def component_stats(raw):
    """Per-component statistics of an interleaved uint8 IQ segment."""
    a = np.asarray(raw)
    i, q = a[0::2].astype(np.float64), a[1::2].astype(np.float64)
    mid_i, mid_q = np.isin(a[0::2], MIDSCALE), np.isin(a[1::2], MIDSCALE)
    p = (i.var() + q.var()) / 2
    vals, counts = np.unique(a, return_counts=True)
    return {"n_samples": int(len(i)),
            "mean_i": float(i.mean()), "mean_q": float(q.mean()),
            "rms_i": float(i.std()), "rms_q": float(q.std()),
            "var_i": float(i.var()), "var_q": float(q.var()),
            "pct_iq_both_127_128": float(100 * np.mean(mid_i & mid_q)),
            "unique_values": int(len(vals)),
            "top_values": {int(v): int(c) for v, c in sorted(zip(vals, counts), key=lambda vc: -vc[1])[:4]},
            "power_dbfs": float(10 * np.log10(p / FULL_SCALE ** 2 + 1e-12))}


def station_excess_db(raw, nfft=1024):
    """Strongest narrow peak above the median spectral level (central 80 %, DC bin excluded).
    Broadcast FM in the window gives tens of dB; a flat floor gives a few dB."""
    a = np.asarray(raw).astype(np.float32) - 127.5
    x = a[0::2] + 1j * a[1::2]
    m = len(x) // nfft
    if m < 2:
        return None
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    p = 10 * np.log10(s.mean(0) + 1e-12)
    keep = np.ones(nfft, bool)
    keep[nfft // 2 - 1:nfft // 2 + 2] = False
    keep[:nfft // 10] = keep[-nfft // 10:] = False
    return float(p[keep].max() - np.median(p[keep]))


def buffer_table(raw_mm, cb_bytes):
    """Hash every delivered USB buffer (boundaries = cumulative byte counts from the callback timeline)."""
    starts = np.concatenate([[0], cb_bytes[:-1]])
    out = []
    for k, (s, e) in enumerate(zip(starts, cb_bytes)):
        buf = np.asarray(raw_mm[s:e])
        out.append({"k": k, "start": int(s), "end": int(e),
                    "hash": hashlib.blake2b(buf.tobytes(), digest_size=12).hexdigest(),
                    "constant": bool(buf.min() == buf.max()) if len(buf) else True})
    return out


def repeated_buffers(table):
    """Indices of buffers byte-identical to ANY earlier buffer in the capture."""
    seen, rep = {}, set()
    for b in table:
        if b["hash"] in seen:
            rep.add(b["k"])
        else:
            seen[b["hash"]] = b["k"]
    return rep


def replay_score(raw_mm, table, ks, max_lag=32):
    """Max fraction of identical bytes between a buffer and any of the previous max_lag buffers,
    and the fraction expected by chance from the buffer's own value histogram."""
    best, chance = 0.0, 0.0
    for k in ks:
        cur = np.asarray(raw_mm[table[k]["start"]:table[k]["end"]])
        _, c = np.unique(cur, return_counts=True)
        chance = max(chance, float(np.sum((c / c.sum()) ** 2)))
        for lag in range(1, min(max_lag, k) + 1):
            prev = np.asarray(raw_mm[table[k - lag]["start"]:table[k - lag]["end"]])
            if len(prev) == len(cur):
                best = max(best, float(np.mean(prev == cur)))
    return best, chance


def continuity(cb_bytes, cb_time, rate, t0, t1, buf_len):
    """Delivery health of the buffers that ARRIVED in [t0, t1] (host perf_counter seconds)."""
    m = (cb_time >= t0) & (cb_time <= t1)
    idx = np.nonzero(m)[0]
    if len(idx) < 3:
        return {"buffers": int(len(idx))}
    sizes = np.diff(np.concatenate([[cb_bytes[idx[0] - 1] if idx[0] else 0], cb_bytes[idx]]))
    span = cb_time[idx[-1]] - cb_time[idx[0]]
    delivered = cb_bytes[idx[-1]] - cb_bytes[idx[0]]
    gaps = np.diff(cb_time[idx])
    return {"buffers": int(len(idx)), "uniform_sizes": bool(np.all(sizes == buf_len)),
            "throughput_ratio": float(delivered / (span * rate * 2)) if span > 0 else None,
            "max_gap_ms": float(gaps.max() * 1e3), "median_gap_ms": float(np.median(gaps) * 1e3),
            "nominal_buffer_ms": buf_len / 2 / rate * 1e3}


def classify(s, cont, repeats, replay, chance, ref_floor_rms, ref_same_freq=None,
             floor_rms=0.75, floor_pct=90.0, floor_unique=6, floor_margin_db=10.0, normal_margin_db=6.0,
             station_db=12.0, min_deficit=0.99):
    """Return (label, reasons).  ref_floor_rms: low percentile of per-component RMS over the
    same receiver's HEALTHY intervals at the same gain and sample rate (its empty-channel noise).
    ref_same_freq: healthy stats for the same frequency/window, if any.
    cont should span >= ~0.5 s (pass a padded window): over a few 8 ms buffers the throughput
    estimate is dominated by delivery jitter, not by missing data.
    A visible station peak (>= station_db) proves RF reaches the ADC, so such intervals are
    never ADC_FLOOR and never 'no station'."""
    why = []
    stale = []
    if repeats:
        stale.append(f"{repeats} buffer(s) byte-identical to earlier buffers")
    if replay is not None and replay > max(0.95, chance + 0.2):
        stale.append(f"buffer replay: {replay:.2f} of bytes match a recent buffer (chance {chance:.2f})")
    if cont.get("buffers", 0) >= 3:
        if not cont["uniform_sizes"]:
            stale.append("non-uniform buffer sizes")
        if cont["throughput_ratio"] is not None and cont["throughput_ratio"] < min_deficit:
            stale.append(f"byte deficit (throughput {cont['throughput_ratio']:.3f})")
        if cont["max_gap_ms"] > 4 * cont["nominal_buffer_ms"] + 20:
            stale.append(f"delivery gap {cont['max_gap_ms']:.0f} ms")
    if stale:
        return "STALE_OR_MISSING", stale
    why.append(f"fresh: no repeated buffers, replay {replay:.2f} vs chance {chance:.2f}, "
               f"throughput {cont.get('throughput_ratio', float('nan')):.4f}, max gap {cont.get('max_gap_ms', float('nan')):.1f} ms")
    rms = (s["rms_i"] + s["rms_q"]) / 2
    pinned = rms < floor_rms and s["pct_iq_both_127_128"] >= floor_pct and s["unique_values"] <= floor_unique
    exc = s.get("station_excess_db")
    rf_present = exc is not None and exc >= station_db
    why.append(f"rms {rms:.2f}; {s['unique_values']} values; {s['pct_iq_both_127_128']:.0f} % at 127/128; "
               f"strongest spectral peak {exc:.1f} dB above median" if exc is not None else f"rms {rms:.2f}")
    below_db = below_same_db = None
    if ref_floor_rms:
        below_db = 20 * np.log10(ref_floor_rms / max(rms, 1e-6))
        why.append(f"{below_db:+.1f} dB vs this receiver's healthy quiet level ({ref_floor_rms:.2f} rms, same gain/rate)")
    if ref_same_freq is not None:
        below_same_db = 20 * np.log10(ref_same_freq["rms"] / max(rms, 1e-6))
        why.append(f"same frequency when healthy: rms {ref_same_freq['rms']:.1f} ({below_same_db:+.1f} dB), "
                   f"peak {ref_same_freq['station_excess_db']:.0f} dB")
    if below_db is None and below_same_db is None:
        why.append("no healthy reference at this gain/rate")
        return "AMBIGUOUS", why
    if rf_present:
        if (below_same_db is not None and below_same_db >= floor_margin_db) or \
                (below_db is not None and below_db >= floor_margin_db):
            why.append("RF is present but faint: >= 10 dB below this receiver's healthy level - abnormal "
                       "attenuation (not an empty channel, not a clean ADC floor)")
        else:
            why.append("RF is present (station peak visible) at a level consistent with healthy low-gain reception")
        return "AMBIGUOUS", why
    far_below = (below_db is not None and below_db >= floor_margin_db) or \
                (below_same_db is not None and below_same_db >= floor_margin_db)
    if pinned and far_below:
        return "ADC_FLOOR", why
    if not pinned and below_db is not None and below_db <= normal_margin_db:
        if ref_same_freq is None or ref_same_freq["station_excess_db"] < station_db:
            return "NORMAL_NO_STATION", why
        why.append("same frequency carried a station when healthy")
    return "AMBIGUOUS", why
