"""RX-A (recorded L2) vs RX-B (re-derived) audio per slot, with mismatched-fragment negative controls.

Per slot with both fragments: the warm-up zeros are stripped; both are band-limited to 300-3400 Hz (FFT mask, on copies);
the expected lag comes from each receiver's byte -> time anchors (t_ack, accepted_at_ack; each about +-1 USB transfer);
the score is the normalised cross-correlation maximum within +-32 ms of the expected lag; the envelope correlation
(5 ms frame RMS) is taken at that lag.  The null distribution is the same score for RX-A slot s against RX-B slots
s + d, d in {+-5, +-10, +-20} (different stations, >= 1 MHz apart, different times).

Provisional decision rule m1/1 (declared before use; not validated): SUPPORTED (corresponding audio) when the score
exceeds the 99th percentile of the pooled null; NOT SUPPORTED when it is at or below the null median; UNKNOWN between,
and UNKNOWN when either fragment has no usable energy (< -50 dBFS).  Differences never imply a source location."""
import importlib.util
import math
import os

import numpy as np

VERSION = "similarity/1 (rule m1/1)"
BAND = (300.0, 3400.0)
SEARCH_MS = 32.0
NULL_OFFSETS = (-20, -10, -5, 5, 10, 20)
MIN_RMS_DBFS = -50.0
WARMUP = 10


def _m4():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "verify_android_m4_session.py")
    spec = importlib.util.spec_from_file_location("verify_android_m4_session", p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def band(x, fs):
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / fs)
    X[(f < BAND[0]) | (f > BAND[1])] = 0
    return np.fft.irfft(X, len(x))


def rms_dbfs(x):
    return 10 * math.log10(max(float(np.mean(np.asarray(x, dtype=np.float64) ** 2)), 1e-20))


def score(a, b, fs, expected_lag, search_ms=None):
    """max normalised cross-correlation of band-limited a, b for lags within +-SEARCH_MS of expected_lag
    (b[i] ~ a[i + lag]: lag > 0 when the RX-B fragment starts later in the broadcast content than the RX-A fragment;
    content that reaches RX-B D samples later gives lag = -D); returns (score, lag, envelope_corr)"""
    A, B = band(a, fs), band(b, fs)
    na, nb = np.linalg.norm(A), np.linalg.norm(B)
    if na == 0 or nb == 0:
        return None, None, None
    c = np.correlate(A, B, "full") / (na * nb)
    lags = np.arange(-(len(B) - 1), len(A))
    w = int((SEARCH_MS if search_ms is None else search_ms) * fs / 1000)
    m = (lags >= expected_lag - w) & (lags <= expected_lag + w)
    if not m.any():
        return None, None, None
    k = int(np.argmax(np.where(m, c, -np.inf)))
    lag = int(lags[k])
    if lag >= 0:
        aa, bb = A[lag:lag + len(B)], B[:max(0, len(A) - lag)]
    else:
        aa, bb = A[:len(B) + lag], B[-lag:-lag + len(A)]
    n = min(len(aa), len(bb)) // 160 * 160
    env = None
    if n >= 160 * 4:
        ea = np.sqrt((aa[:n].reshape(-1, 160) ** 2).mean(1)); eb = np.sqrt((bb[:n].reshape(-1, 160) ** 2).mean(1))
        if ea.std() > 0 and eb.std() > 0:
            env = float(np.corrcoef(ea, eb)[0, 1])
    return float(c[k]), lag, env


def t_of(row, p, rate):
    return row["t_ack_ns"] + (p - row["accepted_at_ack"]) * 1e9 / (2 * rate)


def compare(session, derived_b, fs=None):
    """{slot: result} for slots with recorded RX-A audio and derived RX-B audio, plus the pooled null"""
    from .validate_demod import runs_from_index
    m4 = _m4()
    fs = fs or session.audio_rate()
    rate = int(session.manifest["config"]["sample_rate"])
    tla, tlb = session.timeline("RX-A"), session.timeline("RX-B")
    runs = {r[0]: r for r in runs_from_index(session.audio_index())[0]}
    dual = session.by_slot("dual_slots.jsonl") or {}
    cal = session.by_slot("vpr_calibrated.jsonl") or {}
    vad_a = session.by_slot("vad_slots.jsonl") or {}
    frag_a, frag_b, exp = {}, {}, {}
    for s, (rb, pcm_b) in derived_b.items():
        if s not in runs:
            continue
        slot, b0, b1, s0, s1, _ = runs[s]
        a = session.audio_samples(s0, s1).astype(np.float64)[WARMUP:] / 32767.0
        b = pcm_b.astype(np.float64)[WARMUP:] / 32767.0
        frag_a[s], frag_b[s] = a, b
        exp[s] = int(round((t_of(tlb[s], rb["bytes"][0], rate) - t_of(tla[s], b0, rate)) * fs / 1e9))
    null = []
    for s in frag_a:
        for d in NULL_OFFSETS:
            if s + d in frag_b:
                sc, _, _ = score(frag_a[s], frag_b[s + d], fs, exp[s])
                if sc is not None:
                    null.append(sc)
    null = np.array(sorted(null))
    p99 = float(np.percentile(null, 99)) if len(null) else None
    med = float(np.median(null)) if len(null) else None
    res = {}
    for s in frag_a:
        a, b = frag_a[s], frag_b[s]
        ra, rb_ = rms_dbfs(a), rms_dbfs(b)
        sc, lag, env = score(a, b, fs, exp[s]) if min(ra, rb_) >= MIN_RMS_DBFS else (None, None, None)
        if sc is None:
            st, why = "UNKNOWN", "no usable audio energy on one or both receivers" if min(ra, rb_) < MIN_RMS_DBFS else "no overlap in the lag window"
        elif p99 is not None and sc > p99:
            st, why = "SUPPORTED", "score above the 99th percentile of mismatched-fragment controls"
        elif med is not None and sc <= med:
            st, why = "NOT SUPPORTED", "score at or below the median of mismatched-fragment controls"
        else:
            st, why = "UNKNOWN", "score between the control median and the control 99th percentile"
        fb = m4.vad_features(b, fs)
        d = dual.get(s) or {}
        c = cal.get(s) or {}
        vb = m4.vad_class(fb, fs)
        va = (vad_a.get(s) or {}).get("class")
        if st != "SUPPORTED" and c.get("baseline_class") == "QUIET" and va == "NOT_VOICE_LIKE" and vb == "NOT_VOICE_LIKE":
            why += ("; note: BES-QUIET channel with non-voice audio on both receivers, where each receiver demodulates its own "
                    "noise and low correspondence is expected")
        res[s] = {"slot": s, "hz": tla[s]["planned_hz"], "n_a": len(a), "n_b": len(b), "rms_dbfs": {"A": ra, "B": rb_},
                  "expected_lag_samples": exp[s], "measured_lag_samples": lag,
                  "lag_difference_ms": None if lag is None else (lag - exp[s]) * 1000.0 / fs,
                  "alignment_uncertainty_ms": "expected lag from byte->time anchors: about +-16 ms per receiver (one USB transfer)",
                  "score": sc, "envelope_corr": env, "null_percentile": float((null < sc).mean() * 100) if sc is not None and len(null) else None,
                  "status": st, "reason": why,
                  "vad": {"A_recorded": va, "B_derived": vb},
                  "rf": {"a_power_dbfs": d.get("a_power_dbfs"), "b_power_dbfs": d.get("b_power_dbfs"), "ab_diff_db": d.get("power_diff_db"),
                         "ab_baseline_median_db": ((c.get("baseline") or {}).get("AB") or {}).get("median"),
                         "ab_change_db": (c.get("change_db") or {}).get("AB"), "baseline_class": c.get("baseline_class")}}
    return {"version": VERSION, "null": {"n": int(len(null)), "median": med, "p99": p99, "offsets": NULL_OFFSETS,
                                         "values": [float(x) for x in null]}, "slots": res}
