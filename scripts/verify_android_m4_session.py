"""Windows-side verification of the Delta Box M4 analysis layer (BES / VPR / detector events / DCE) -- read-only.

Acquisition (the synchronised dual sweep) is verified by verify_android_dual_sweep_session.py (protocol M4-DS1 shares
the M3-DS1 acquisition and criteria); this script verifies the analysis layer and reports both.  Recomputed from the
evidence, never taken from app summaries:
  * RX-A audio provenance: audio_index.jsonl contiguous, its length equals the audio file, every valid span inside
    RX-A's attributed valid bytes for its slot;
  * voice-activity features of every slot from the RECORDED audio (port of m4/Vad.kt), against vad_slots.jsonl;
  * block power from the raw IQ for every block inside the recorded window, against blocks_X.jsonl;
  * BES: per-receiver slot measures, per-frequency distributions and classes (port of m4/Bes.kt), against
    bes_baseline.json, and its source-file hashes against the seal;
  * INVESTIGATION (with --baseline <BES session>): the baseline's SHA-256 and seal, configuration compatibility and the
    floor screen, every VPR result (port of m4/Vpr.kt), every detector event (ids, outcomes, evidence files, hashes and
    ranges) and the DCE candidates (one contribution per correlation group; Delta Index DISABLED).
  * 010U: when the investigation records the VPR calibration layer (deltabox.vpr_calibration/1 or /2, analysis.vpr_calibration),
    every calibrated slot and adjacent-channel group is recomputed (scripts/m4_vpr_calibration.py) -- with the baseline's
    audio history only if the baseline's vad_slots.jsonl hashes to its model's source_files entry -- and compared with
    vpr_calibrated.jsonl and vpr_groups.jsonl.  A session that predates the layer gets the replay as information only.
  * version 2 (010O): the BASELINE ASSESSMENT under the prospectively declared M4.1 baseline policy (POLICY), in separate
    layers -- evidence integrity, acquisition validity (the dual-sweep verifier, recomputed, criteria unchanged),
    frequency coverage, eligibility and, for an investigation, compatibility with it (configuration, setup label, age,
    floor screen).  Intact files and an intact seal never make a failed or ineligible baseline acceptable: a BES verdict
    is PASS only when it is eligible, and an investigation is PASS only against an eligible, compatible baseline.  The
    analysis recomputation is reported on its own (analysis_verdict).

  python scripts/verify_android_m4_session.py <session> [--baseline <BES session>] [--out result.json]"""
import argparse
import bisect
import hashlib
import importlib.util
import json
import math
import os
import sys

import numpy as np

_here = os.path.dirname(os.path.abspath(__file__))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_here, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = _load("verify_dual_for_m4", "verify_android_dual_sweep_session.py")
CAL = _load("m4_vpr_calibration_for_verify", "m4_vpr_calibration.py")
VERSION = "verify_android_m4_session/2"

# M4.1 baseline policy: declared prospectively in Phase 010O for the M4.1 tests; it is NOT a criterion of any earlier
# session (it is applied to the failed 010N BES only as a negative regression).  Any change needs a new id.
POLICY = {
    "id": "M4.1-BASELINE/1",
    "declared": "Phase 010O, prospective: applies to M4.1 (0.4.1-m4 and later) baseline and investigation sessions",
    "source": "a sealed BES session: purpose BASELINE, protocol M4-DS1, recorded on hardware (not simulated)",
    "acquisition": "verify_android_dual_sweep_session.py verdict PASS: the M4-DS1 (= M3-DS1) synchronised-sweep criteria, unchanged",
    "max_insufficient_fraction": 0.05,
    "insufficient_frequencies": "never usable for channel-specific comparison: a VPR result at an INSUFFICIENT frequency is INCONCLUSIVE",
    "max_age_hours": 24.0,
    "must_match": ["sweep_sha256", "dwell_ms", "settle_ms", "sample_rate", "gain_tenth_db_rx_a", "gain_tenth_db_rx_b", "agc",
                   "usb_buf_len", "block_samples", "fft_size", "exclusion_bytes", "tuner_type_rx_a", "tuner_type_rx_b", "setup_label"],
    "floor_shift_db": 3.0,
    "placement_or_rf_change": "requires a new baseline: the operator declares it with a new setup label; a receiver noise floor "
                              "more than floor_shift_db from the baseline reference makes the baseline incompatible",
    "replacement": "a failed BES never replaces the last valid baseline (app registry, BaselineRegistry)",
    "override": "none: an ineligible or incompatible baseline is never accepted",
}
M4_SHA = "b386b888fef88f0afe16835fb9931d9ebc8dda606a58d62e67d8d0df708bae8f"
M4_BES2_SHA = "3c838e259e934210c72f7f2b9dfe85bef559c693feeccff1e6c2c185a8ee9e18"
REGISTERED_M4_PROTOCOLS = {"M4-DS1": M4_SHA, "M4-BES2": M4_BES2_SHA}
POLICY_SHA = hashlib.sha256(D.canonical(POLICY).encode()).hexdigest()
ROLES = ("RX-A", "RX-B")
TOL_DB = 2e-3          # values are rounded to 1e-3 in the evidence
TOL_FEAT = 1e-6


def lines(d, f):
    p = os.path.join(d, f)
    return [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()] if os.path.isfile(p) else None


def db(x):
    return 10 * math.log10(max(x, 1e-20))


def r3(x):
    return None if x is None else math.floor(x * 1000 + 0.5) / 1000.0


def close(a, b, tol=TOL_DB):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= tol * max(1.0, abs(a)) if isinstance(a, float) and tol == TOL_FEAT else abs(a - b) <= tol


# ------------------------------------------------------------------ robust statistics (m4/Bes.kt Stats)
def median(v):
    if not v:
        return None
    s = sorted(v); n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def mad(v):
    m = median(v)
    return None if m is None else median([abs(x - m) for x in v])


def pct(v, p):
    return D.pct(v, p)


def mean_db(v):
    return None if not v else 10 * math.log10(sum(10 ** (x / 10) for x in v) / len(v))


def spread(v):
    m = mad(v)
    return None if m is None else 1.4826 * m


# ------------------------------------------------------------------ VAD (port of m4/Vad.kt)
def vad_features(x, rate):
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n == 0:
        return {"n": 0, "frames": 0, "voiced_frames": 0, "rms_dbfs": db(0), "voiced_fraction": 0.0, "f0_median_hz": 0.0,
                "band_ratio": 0.0, "flatness": 0.0, "acf_peak_median": 0.0}
    y = x - x.sum() / n
    rms = db(float((y * y).sum()) / n)
    L, hop, lmin, lmax, vlo, vhi = rate // 50, rate // 100, rate // 2000, rate // 80, rate // 400, rate // 80
    nf = (n - L) // hop + 1 if n >= L else 0
    f0s, acfs = [], []
    top = min(lmax, L - 1)
    for f in range(nf):
        w = y[f * hop:f * hop + L]
        fe = float((w * w).sum())
        zc = int(np.count_nonzero((w[1:] >= 0) != (w[:-1] >= 0)))
        edb, zcr = db(fe / L), zc / (L - 1)
        c = np.correlate(w, w, "full")[L - 1:]
        cs = np.concatenate([[0.0], np.cumsum(w * w)])
        rs = np.zeros(top + 1)
        for lag in range(lmin, top + 1):
            a = cs[L - lag]; b = cs[L] - cs[lag]
            rs[lag] = c[lag] / math.sqrt(a * b) if a > 0 and b > 0 else 0.0
        mx = rs[lmin:top + 1].max()
        best, bv = -1, -2.0
        for lag in range(lmin, top + 1):
            if rs[lag] >= 0.9 * mx and (lag == lmin or rs[lag] >= rs[lag - 1]) and (lag == top or rs[lag] >= rs[lag + 1]):
                best, bv = lag, rs[lag]
                break
        if edb > -50.0 and zcr <= 0.2 and bv >= 0.55 and vlo <= best <= vhi:
            f0s.append(rate / best); acfs.append(bv)
    nv = len(f0s)
    N = 1
    while N < n and N < 8192:
        N <<= 1
    m = min(n, N)
    win = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(m) / (m - 1 if m > 1 else 1))
    re = np.zeros(N); re[:m] = y[:m] * win
    p = np.abs(np.fft.fft(re)) ** 2
    k = np.arange(1, N // 2); hz = k * rate / N; pk = p[1:N // 2]
    total = float(pk[(hz >= 50) & (hz <= 8000)].sum())
    bmask = (hz >= 300) & (hz <= 3400); band = float(pk[bmask].sum()); nb = int(bmask.sum())
    return {"n": n, "frames": nf, "voiced_frames": nv, "rms_dbfs": rms, "voiced_fraction": nv / nf if nf else 0.0,
            "f0_median_hz": sorted(f0s)[(nv - 1) // 2] if nv else 0.0, "band_ratio": band / total if total > 0 else 0.0,
            "flatness": math.exp(float(np.log(pk[bmask] + 1e-20).sum()) / nb) / (band / nb) if nb and band > 0 else 0.0,
            "acf_peak_median": sorted(acfs)[(nv - 1) // 2] if nv else 0.0}


def vad_class(f, rate):
    if f["n"] < int(0.06 * rate):
        return "TOO_SHORT"
    if f["rms_dbfs"] < -50.0:
        return "SILENT"
    if f["voiced_fraction"] >= 0.4 and f["band_ratio"] >= 0.5 and f["flatness"] <= 0.35 and 80.0 <= f["f0_median_hz"] <= 400.0:
        return "VOICE_LIKE"
    if f["voiced_fraction"] < 0.1 or f["flatness"] > 0.6:
        return "NOT_VOICE_LIKE"
    return "UNCERTAIN"


# ------------------------------------------------------------------ BES (port of m4/Bes.kt)
def rows_lite(rows, ch):
    out = []
    for r in rows:
        st = r["status"]
        if st == "CANCELLED":
            continue
        tuned = st in ("OK", "INITIAL") and r.get("readback_hz") == r.get("planned_hz")
        out.append({"slot": r["slot"], "hz": ch[r["slot"] % len(ch)], "tuned": tuned, "executed": st in ("OK", "RETUNE_FAILED", "INITIAL"),
                    "acc_req": r.get("accepted_at_request") if r.get("accepted_at_request") is not None else -1,
                    "valid_from": r.get("valid_from_accepted") if r.get("valid_from_accepted") is not None else 1 << 62})
    return out


BES_SCHEMA_V1 = "deltabox.bes_baseline/1"
BES_SCHEMA_V2 = "deltabox.bes_baseline/2"
ROBUST_FLOOR_Q = 0.15
ROBUST_INBAND_FRAC = 0.40


def gamma_q15_factor(segs):
    """Quantile-to-mean bias factor for [segs] averaged complex-Gaussian periodograms at q=0.15 (matches dbx_dsp.c)."""
    if segs <= 1:
        return -math.log(1.0 - ROBUST_FLOOR_Q)
    k = 2.0 * segs
    c = 2.0 / (9.0 * k)
    t = 1.0 - c - 1.0364333894937898 * math.sqrt(c)
    return t * t * t if t > 0.0 else 1.0


def block_robust_floor_from_iq(raw_u8, rate, fft_size=1024):
    """Independent recomputation of dbx_dsp.c robust_floor_dbfs and center_over_robust_floor from raw u8 IQ bytes."""
    iq = (np.asarray(raw_u8, dtype=np.float64) - 127.5) / 127.5
    z = iq[0::2] + 1j * iq[1::2]
    segs = len(z) // fft_size
    if segs <= 0:
        return None, None, None
    win = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(fft_size) / fft_size)
    win_pow = float(np.sum(win * win))
    blk = z[:segs * fft_size].reshape(segs, fft_size) * win
    X = np.fft.fft(blk, axis=1)
    bins = np.mean((X.real ** 2 + X.imag ** 2) / win_pow, axis=0) / fft_size
    signed = (np.arange(fft_size) + fft_size // 2) % fft_size - fft_size // 2
    f_abs = np.abs(signed.astype(np.float64) * rate / fft_size)
    inband = np.sort(bins[(np.abs(signed) > 1) & (f_abs <= ROBUST_INBAND_FRAC * rate)])
    if len(inband) == 0:
        return None, None, None
    q_idx = min(len(inband) - 1, int(ROBUST_FLOOR_Q * len(inband)))
    rfloor = db(float(inband[q_idx]) / gamma_q15_factor(segs))
    cmask = (np.abs(signed) > 1) & (f_abs <= 100_000.0)
    center = db(float(np.mean(bins[cmask]))) if np.any(cmask) else None
    rcof = None if center is None else center - rfloor
    return center, rfloor, rcof


def slot_measures(rl, blocks, min_blocks=3):
    ex = sorted((r for r in rl if r["executed"]), key=lambda r: r["slot"])
    bl = sorted((b for b in blocks if b["complete"]), key=lambda b: b["from_accepted"])
    from_acc = [b["from_accepted"] for b in bl]
    out = []
    for i, r in enumerate(ex):
        if not r["tuned"] or r["slot"] == 0:
            continue
        hi = ex[i + 1]["acc_req"] if i + 1 < len(ex) else 1 << 62
        idx = bisect.bisect_left(from_acc, r["valid_from"])
        sel = []
        while idx < len(bl):
            b = bl[idx]
            if b["from_accepted"] > hi:
                break
            if b["to_accepted"] <= hi:
                sel.append(b)
            idx += 1
        if len(sel) < min_blocks:
            continue
        c = [b["center_dbfs_per_bin"] for b in sel if b.get("center_dbfs_per_bin") is not None]
        center = mean_db(c) if len(c) == len(sel) else None
        floor = mean_db([b["noise_floor_dbfs_per_bin"] for b in sel])
        rf = [b["robust_floor_dbfs_per_bin"] for b in sel if b.get("robust_floor_dbfs_per_bin") is not None]
        rfloor = mean_db(rf) if len(rf) == len(sel) else None
        rcof = None if (center is None or rfloor is None) else center - rfloor
        out.append({"slot": r["slot"], "hz": r["hz"], "blocks": len(sel), "power": mean_db([b["power_dbfs"] for b in sel]),
                    "floor": floor, "center": center, "cof": None if center is None else center - floor,
                    "robust_floor": rfloor, "robust_cof": rcof})
    return out


def dist(v):
    return {"n": len(v), "median": r3(median(v)), "mad": r3(mad(v)), "spread": r3(spread(v)), "p10": r3(pct(v, 0.1)),
            "p90": r3(pct(v, 0.9)), "min": r3(min(v)) if v else None, "max": r3(max(v)) if v else None}


def build_baseline(freqs, measures, ab):
    per, counts, floors = [], {"INSUFFICIENT": 0, "OCCUPIED": 0, "QUIET": 0, "UNSTABLE": 0, "UNCERTAIN": 0}, {}
    for hz in freqs:
        rx, stat, cof90 = {}, {}, {}
        for role in ROLES:
            m = [x for x in measures[role] if x["hz"] == hz]
            p = [x["power"] for x in m]; c = [x["cof"] for x in m if x["cof"] is not None]
            rx[role] = {"n_slots": len(m), "power_dbfs": dist(p), "floor_dbfs_median": r3(median([x["floor"] for x in m])),
                        "center_over_floor_db": dist(c)}
            stat[role] = (len(m), spread(p), median(c)); cof90[role] = pct(c, 0.9)
            fm = median([x["floor"] for x in m])
            if fm is not None:
                floors.setdefault(role, []).append(fm)
        a = ab.get(hz, [])
        if any(s[0] < 5 for s in stat.values()) or len(a) < 3:
            cls = "INSUFFICIENT"
        elif any((s[2] if s[2] is not None else -math.inf) >= 10.0 for s in stat.values()):
            cls = "OCCUPIED"
        elif all(v is not None and v < 3.0 for v in cof90.values()) and all((s[1] if s[1] is not None else 99.0) <= 1.5 for s in stat.values()):
            cls = "QUIET"
        elif any((s[1] if s[1] is not None else 0.0) > 3.0 for s in stat.values()):
            cls = "UNSTABLE"
        else:
            cls = "UNCERTAIN"
        counts[cls] += 1
        per.append({"hz": hz, "class": cls, "receivers": rx, "ab_diff_db": dist(a)})
    return per, counts, {r: r3(median(v)) for r, v in floors.items()}


def build_baseline_v2(freqs, measures, ab):
    """Port of m4/Bes.kt buildV2 (deltabox.bes_baseline/2, deltabox.bes_rules/2): uses per-block robust in-band p15 floor."""
    per, counts, floors = [], {"INSUFFICIENT": 0, "OCCUPIED": 0, "QUIET": 0, "UNSTABLE": 0, "UNCERTAIN": 0}, {}
    for hz in freqs:
        rx, stat, cof90 = {}, {}, {}
        for role in ROLES:
            m = [x for x in measures[role] if x["hz"] == hz]
            p = [x["power"] for x in m]
            rf = [x["robust_floor"] for x in m if x.get("robust_floor") is not None]
            c = [x["robust_cof"] for x in m if x.get("robust_cof") is not None]
            fm = median(rf)
            rx[role] = {"n_slots": len(m), "power_dbfs": dist(p), "floor_dbfs_median": r3(fm),
                        "legacy_median_floor_dbfs_median": r3(median([x["floor"] for x in m])),
                        "center_over_floor_db": dist(c)}
            stat[role] = (min(len(m), len(c)), spread(p), median(c)); cof90[role] = pct(c, 0.9)
            if fm is not None:
                floors.setdefault(role, []).append(fm)
        a = ab.get(hz, [])
        if any(s[0] < 5 for s in stat.values()) or len(a) < 3:
            cls = "INSUFFICIENT"
        elif any((s[2] if s[2] is not None else -math.inf) >= 10.0 for s in stat.values()):
            cls = "OCCUPIED"
        elif all(v is not None and v < 3.0 for v in cof90.values()) and all((s[1] if s[1] is not None else 99.0) <= 1.5 for s in stat.values()):
            cls = "QUIET"
        elif any((s[1] if s[1] is not None else 0.0) > 3.0 for s in stat.values()):
            cls = "UNSTABLE"
        else:
            cls = "UNCERTAIN"
        counts[cls] += 1
        per.append({"hz": hz, "class": cls, "receivers": rx, "ab_diff_db": dist(a)})
    return per, counts, {r: r3(median(v)) for r, v in floors.items()}


def _effective_measures(measures, baseline):
    """Match the baseline's floor estimator version: v1 uses median-bin floor; v2 uses robust in-band p15 floor."""
    if not baseline or baseline.get("schema") != BES_SCHEMA_V2:
        return measures
    return {r: [dict(m, floor=m["robust_floor"], cof=m["robust_cof"]) for m in ms] for r, ms in measures.items()}


def compare_dist(a, b):
    return a["n"] == b["n"] and all(close(a[k], b[k]) for k in ("median", "mad", "spread", "p10", "p90", "min", "max"))


# ------------------------------------------------------------------ VPR (port of m4/Vpr.kt)
def vpr(dual, measures, vad, baseline, incompat):
    K, MIN_DIFF, FLOOR = 4.0, 3.0, 0.5
    by_hz = {f["hz"]: f for f in (baseline or {}).get("frequencies", [])}
    ms = {r: {m["slot"]: m for m in measures[r]} for r in ROLES}
    out = []
    for d in dual:
        v = vad.get(d["slot"], "NOT_ANALYSED")
        bl = by_hz.get(d["planned_hz"]); bcls = bl["class"] if bl else None
        floored = []

        def z(role):
            m = ms[role].get(d["slot"])
            ds = (bl or {}).get("receivers", {}).get(role, {}).get("power_dbfs") if bl else None
            if m is None or not ds or ds.get("median") is None or ds.get("spread") is None:
                return None
            if ds["spread"] < FLOOR:
                floored.append(role)
            return (m["power"] - ds["median"]) / max(ds["spread"], FLOOR)
        za, zb = z("RX-A"), z("RX-B")
        ab = (bl or {}).get("ab_diff_db") or {}
        zd = None
        if d["shared_valid"] and d["power_diff_db"] is not None and ab.get("median") is not None and ab.get("spread") is not None:
            if ab["spread"] < FLOOR:
                floored.append("A-B")
            zd = (d["power_diff_db"] - ab["median"]) / max(ab["spread"], FLOOR)
        diff = zd is not None and abs(zd) >= K and abs(d["power_diff_db"] - ab["median"]) >= MIN_DIFF
        common = not diff and za is not None and zb is not None and abs(za) >= K and abs(zb) >= K and (za > 0) == (zb > 0)
        if baseline is None or incompat or not d["shared_valid"] or bl is None or bcls == "INSUFFICIENT" or zd is None:
            outcome = "INCONCLUSIVE"
        elif diff:
            outcome = "POSITIVE"
        elif bcls == "QUIET" and v == "VOICE_LIKE":
            outcome = "POSITIVE"
        elif bcls == "QUIET" and v in ("UNCERTAIN", "TOO_SHORT", "NOT_ANALYSED"):
            outcome = "INCONCLUSIVE"
        else:
            outcome = "NEGATIVE"
        out.append({"slot": d["slot"], "hz": d["planned_hz"], "outcome": outcome, "vad": v, "baseline_class": bcls, "z_a": za, "z_b": zb,
                    "z_diff": zd, "differential": diff, "common_mode": common})
    return out


def incompatibilities(baseline, fp, measures):
    b = baseline["fingerprint"]
    out = [k for k in sorted(set(fp) | set(b)) if k != "app_version" and str(b.get(k)).lower() != str(fp.get(k)).lower()
           and not (isinstance(b.get(k), (int, float)) and isinstance(fp.get(k), (int, float)) and b.get(k) == fp.get(k))]
    out = [f"{k}" for k in out]
    ref = baseline.get("floor_reference_dbfs") or {}
    v2 = baseline.get("schema") == BES_SCHEMA_V2
    for role in ROLES:
        per_hz = {}
        for m in measures[role]:
            if m["floor"] is not None:
                per_hz.setdefault(m["hz"], []).append(m["floor"])
        now = median([median(v) for v in per_hz.values()]); then = ref.get(role)
        if v2 and measures[role] and now is None:
            out.append(f"{role} lacks robust_floor_dbfs required by {BES_SCHEMA_V2}")
        elif now is not None and then is not None and abs(now - then) > 3.0:
            out.append(f"{role} noise floor moved")
    return out


# ------------------------------------------------------------------ the baseline assessment (M4.1 policy)
def coverage_layer(class_counts, n_freqs, insufficient_hz):
    n_ins = int(class_counts.get("INSUFFICIENT", n_freqs))
    frac = n_ins / n_freqs if n_freqs else 1.0
    ok = n_freqs > 0 and frac <= POLICY["max_insufficient_fraction"]
    return {"pass": ok, "frequencies": n_freqs, "insufficient": n_ins, "insufficient_fraction": frac,
            "max_insufficient_fraction": POLICY["max_insufficient_fraction"], "insufficient_hz": sorted(insufficient_hz),
            "reason": None if ok else f"{n_ins}/{n_freqs} frequencies INSUFFICIENT (allowed {POLICY['max_insufficient_fraction']:.0%})"}


def assess_baseline(m, acq, analysis_checks, counts, per, seal, bsha, allow_simulated=False):
    """the layers for one BES session, from independently recomputed results (never from the app's own verdicts)"""
    integrity_keys = ("seal_covers_every_file", "seal_hashes_match", "required_files_present")
    acq_checks = acq.get("checks") or {}
    an_ok = all(analysis_checks.get(k) for k in ("baseline_recomputed_matches", "baseline_fingerprint_is_the_session",
                                                   "baseline_source_files_are_sealed", "baseline_hash_matches_manifest"))
    integ = {"pass": all(acq_checks.get(k) for k in integrity_keys) and an_ok and seal.get("bes_baseline.json", {}).get("sha256") == bsha,
             "seal": {k: acq_checks.get(k) for k in integrity_keys}, "baseline_model_recomputed_and_sealed": an_ok}
    simulated = bool(m.get("simulated"))
    acq_layer = {"pass": acq.get("verdict") == "PASS" and (allow_simulated or not simulated), "dual_verifier": acq.get("verifier"),
                 "dual_verdict": acq.get("verdict"), "dual_problems": (acq.get("problems") or [])[:12], "simulated": simulated,
                 "app_status_claimed": m.get("status"), "note": "recomputed by the dual-sweep verifier; the app's status is not used"}
    cov = coverage_layer(counts, len(per), [p["hz"] for p in per if p["class"] == "INSUFFICIENT"])
    an = m.get("analysis") or {}
    elig_reasons = []
    if not integ["pass"]:
        elig_reasons.append("evidence integrity")
    if acq.get("verdict") != "PASS":
        elig_reasons.append(f"acquisition {acq.get('verdict')} (dual-sweep verifier)")
    if simulated and not allow_simulated:
        elig_reasons.append("simulated session")
    if not cov["pass"]:
        elig_reasons.append("coverage: " + cov["reason"])
    proto_id = (m.get("protocol") or {}).get("id")
    proto_sha = (m.get("protocol") or {}).get("definition_sha256")
    if REGISTERED_M4_PROTOCOLS.get(proto_id) != proto_sha or an.get("purpose") != "BASELINE":
        elig_reasons.append("not a registered M4 BASELINE session (M4-DS1 or M4-BES2)")
    # Phase 4F.3 parity with BaselineGateV4.kt: continuous termination & slot-accounting integrity
    bes_acq = m.get("bes_acquisition") or {}
    if bes_acq.get("duration_mode") == "CONTINUOUS":
        tk = bes_acq.get("termination_kind")
        if tk is not None and tk != "CONTINUOUS_OPERATOR_STOP":
            elig_reasons.append(f"continuous BES termination_kind={tk} is not intentional operator stop")
        dual_m = m.get("dual") or {}
        si, sa = dual_m.get("slots_issued"), dual_m.get("slots_analysed")
        if not isinstance(si, int) or si <= 0:
            elig_reasons.append("continuous BES missing positive dual.slots_issued telemetry")
        elif sa != si:
            elig_reasons.append(f"continuous BES dual.slots_analysed ({sa}) != dual.slots_issued ({si})")
    losses = m.get("loss_accounting") or {}
    if "audio_history_expiration" in losses or (m.get("host") or {}).get("app_version_code", 0) >= 35:
        by_role = losses.get("audio_history_expiration")
        for role in ROLES:
            counts = by_role.get(role) if isinstance(by_role, dict) else None
            if not isinstance(counts, dict) or any(
                type(counts.get(key)) is not int or counts[key] != 0 for key in ("segments", "samples", "duration_ns")
            ):
                elig_reasons.append(f"{role}: audio history expiration loss or invalid accounting: {counts}")
    sweep_m = m.get("sweep") or {}
    rx_m = m.get("receivers") or {}
    for role in ROLES:
        canc = (sweep_m.get(role) or {}).get("slots_cancelled")
        if isinstance(canc, int) and canc > 1:
            elig_reasons.append(f"{role}: slots_cancelled ({canc}) exceeds trailing-stop limit 1")
        sec_ov = ((rx_m.get(role) or {}).get("delivery_timing") or {}).get("per_second_overflow") or {}
        if sec_ov.get("overflow") is True:
            elig_reasons.append(
                f"{role}: per_second delivery telemetry overflowed capacity {sec_ov.get('capacity')} "
                f"(max_second_index={sec_ov.get('max_second_index')}, callbacks={sec_ov.get('callbacks')}, late={sec_ov.get('late')})"
            )
    return {"policy": POLICY["id"], "policy_sha256": POLICY_SHA, "baseline_id": m.get("run_id"), "baseline_sha256": bsha,
            "evidence_integrity": integ, "acquisition_validity": acq_layer, "frequency_coverage": cov,
            "eligibility": {"pass": not elig_reasons, "reasons": elig_reasons}}


def compatibility_layer(baseline_model, inv_manifest, fp, measures):
    reasons = []
    b = baseline_model.get("fingerprint") or {}
    for k in POLICY["must_match"]:
        if str(b.get(k)).lower() != str(fp.get(k)).lower():
            reasons.append(f"{k}: baseline {b.get(k)} != session {fp.get(k)}")
    reasons += [x for x in incompatibilities(baseline_model, fp, measures) if x.endswith("noise floor moved")]
    age = None
    try:
        from datetime import datetime
        t_b = datetime.fromisoformat(baseline_model["created"].replace("Z", "+00:00"))
        t_i = datetime.fromisoformat(inv_manifest["started"].replace("Z", "+00:00"))
        age = (t_i - t_b).total_seconds() / 3600.0
    except (KeyError, TypeError, ValueError):
        pass
    if age is None:
        reasons.append("baseline age unknown")
    elif age < 0:
        reasons.append(f"baseline created {-age:.2f} h after the investigation started")
    elif age > POLICY["max_age_hours"]:
        reasons.append(f"baseline age {age:.1f} h exceeds {POLICY['max_age_hours']:.0f} h")
    return {"pass": not reasons, "age_hours": age, "reasons": reasons}


# ------------------------------------------------------------------ verification
def verify(d, baseline_dir=None, allow_simulated_baseline=False):
    name = os.path.basename(os.path.normpath(d))
    if not os.path.isfile(os.path.join(d, "seal.json")):
        return {"verifier": VERSION, "verdict": "INCOMPLETE", "session": name}
    m = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    seal = json.load(open(os.path.join(d, "seal.json"), encoding="utf-8"))["covers"]
    acq = D.verify(d)
    checks, problems, info = {}, [], {}
    assessment = None
    proto_id = (m.get("protocol") or {}).get("id")
    proto = (m.get("protocol") or {}).get("definition_sha256")
    an = m.get("analysis")
    checks["m4_protocol_registered"] = REGISTERED_M4_PROTOCOLS.get(proto_id) == proto
    if m.get("bes_acquisition") is not None:
        info["bes_acquisition"] = m["bes_acquisition"]
    checks["analysis_present"] = isinstance(an, dict) and "error" not in an
    if not checks["analysis_present"]:
        return {"verifier": VERSION, "verdict": "FAIL", "session": name, "checks": checks, "acquisition_verdict": acq.get("verdict"),
                "problems": ["no M4 analysis section (or analysis failed)"]}
    sp = m["session_plan"]
    purpose = sp.get("purpose")
    checks["purpose_consistent"] = purpose == an.get("purpose") in ("BASELINE", "INVESTIGATION")
    cfg = m["config"]
    rate_audio = m["audio"]["sample_rate"]
    plan = json.load(open(os.path.join(d, "dual_sweep_plan.json"), encoding="utf-8"))
    ch = plan["sweep"]["channels_hz"]
    rows = {r: lines(d, f"timeline_{r[-1]}.jsonl") for r in ROLES}
    blocks = {r: lines(d, f"blocks_{r[-1]}.jsonl") for r in ROLES}
    rl = {r: rows_lite(rows[r], ch) for r in ROLES}

    # audio provenance and VAD recomputed from the recorded audio
    idx = lines(d, "audio_index.jsonl") or []
    audio = np.fromfile(os.path.join(d, "audio_A.s16le"), dtype="<i2")
    contiguous = all(a["sample_to"] == b["sample_from"] for a, b in zip(idx, idx[1:])) and (not idx or idx[0]["sample_from"] == 0)
    checks["audio_index_contiguous_and_complete"] = contiguous and bool(idx) and idx[-1]["sample_to"] == len(audio)
    exA = sorted((r for r in rl["RX-A"] if r["executed"]), key=lambda r: r["slot"])
    win = {}
    for i, r in enumerate(exA):
        if r["tuned"]:
            win[r["slot"]] = (r["valid_from"], exA[i + 1]["acc_req"] if i + 1 < len(exA) else 1 << 62)
    bad_spans = [s for s in idx if s["valid"] and not (s["slot"] in win and win[s["slot"]][0] <= s["from_accepted"] and s["to_accepted"] <= win[s["slot"]][1])]
    checks["valid_audio_inside_rx_a_attributed_bytes"] = not bad_spans
    q = (audio.astype(np.float32) / np.float32(32767)).astype(np.float32)
    per_slot, order = {}, []
    for s in idx:
        if s["valid"] and s["sample_to"] > s["sample_from"]:
            if s["slot"] not in per_slot:
                per_slot[s["slot"]] = []; order.append(s["slot"])
            per_slot[s["slot"]].append(q[s["sample_from"]:s["sample_to"]])
    vad_rows = lines(d, "vad_slots.jsonl") or []
    vad_meta = an.get("vad") or {}
    chunk_long = bool(vad_meta.get("chunk_long_slots", False))
    max_vad_samples = int(vad_meta.get("max_samples_per_window") or 16384)
    vad_bad, vad = [], {}
    if not chunk_long:
        vad_file = {v["slot"]: v for v in vad_rows}
        for slot in order:
            x = np.concatenate(per_slot[slot])[:max_vad_samples]
            lead = int(np.argmax(x != 0)) if np.any(x != 0) else len(x)
            f = vad_features(x[lead:], rate_audio)
            c = vad_class(f, rate_audio)
            vad[slot] = c
            g = vad_file.get(slot)
            if g is None or g["class"] != c or g["leading_zeros_stripped"] != lead or g["features"]["n"] != f["n"] or \
                    g["features"]["voiced_frames"] != f["voiced_frames"] or \
                    any(abs(g["features"][k] - f[k]) > 1e-5 * max(1.0, abs(f[k])) for k in ("rms_dbfs", "band_ratio", "flatness", "f0_median_hz")):
                vad_bad.append(slot)
        for slot, g in vad_file.items():
            if slot not in vad:
                vad[slot] = g["class"]
        checks["vad_recomputed_from_recorded_audio"] = not vad_bad and set(vad_file) <= set(per_slot) | {s for s, g in vad_file.items() if g["class"] == "NOT_ANALYSED"}
    else:
        # Phase 4F.3 chunked long-dwell VAD: verify every (slot, window_index) chunk and collapse per-slot conservatively
        vad_rank = {"VOICE_LIKE": 4, "UNCERTAIN": 3, "NOT_VOICE_LIKE": 2, "SILENT": 1, "TOO_SHORT": 0, "NOT_ANALYSED": -1}
        vad_by_key = {(v["slot"], int(v.get("window_index", 0))): v for v in vad_rows}
        expected_keys = set()
        for slot in order:
            full_x = np.concatenate(per_slot[slot])
            n_tot = len(full_x)
            widx = 0
            off = 0
            best_cls = "NOT_ANALYSED"
            while off < n_tot:
                x = full_x[off:off + max_vad_samples]
                key = (slot, widx)
                expected_keys.add(key)
                lead = int(np.argmax(x != 0)) if np.any(x != 0) else len(x)
                f = vad_features(x[lead:], rate_audio)
                c = vad_class(f, rate_audio)
                if vad_rank.get(c, -1) > vad_rank.get(best_cls, -1):
                    best_cls = c
                g = vad_by_key.get(key)
                if g is None or g["class"] != c or g["leading_zeros_stripped"] != lead or g["features"]["n"] != f["n"] or \
                        g["features"]["voiced_frames"] != f["voiced_frames"] or \
                        any(abs(g["features"][k] - f[k]) > 1e-5 * max(1.0, abs(f[k])) for k in ("rms_dbfs", "band_ratio", "flatness", "f0_median_hz")):
                    vad_bad.append(key)
                off += max_vad_samples
                widx += 1
            vad[slot] = best_cls
        extra_keys = [k for k, g in vad_by_key.items() if k not in expected_keys and g.get("class") != "NOT_ANALYSED"]
        checks["vad_recomputed_from_recorded_audio"] = not vad_bad and not extra_keys
    info["vad_classes"] = {c: sum(1 for v in vad.values() if v == c) for c in sorted(set(vad.values()))}
    if vad_bad:
        problems.append(f"VAD differs at slots {vad_bad[:10]}")

    # block power from the raw IQ, inside the recorded window
    r0, rn = cfg["record_start_bytes"], cfg["record_bytes"]
    blk_bad, blk_n = [], 0
    for role in ROLES:
        raw = np.memmap(os.path.join(d, f"rx_{role[-1]}.iq.u8"), dtype=np.uint8, mode="r")
        for b in blocks[role]:
            if b["complete"] and b["from_accepted"] >= r0 and b["to_accepted"] <= r0 + rn:
                seg = (raw[b["from_accepted"] - r0:b["to_accepted"] - r0].astype(np.float64) - 127.5) / 127.5
                pw = r3(db(float((seg * seg).sum()) / (len(seg) // 2)))
                blk_n += 1
                if abs(pw - b["power_dbfs"]) > 0.0015:
                    blk_bad.append((role, b["index"]))
    checks["block_power_recomputed_from_raw_iq"] = blk_n > 0 and not blk_bad
    info["blocks_checked_against_raw_iq"] = blk_n

    measures = {r: slot_measures(rl[r], blocks[r]) for r in ROLES}
    dual = lines(d, "dual_slots.jsonl") or []
    fp = an["fingerprint"]
    if purpose == "BASELINE":
        model = json.load(open(os.path.join(d, "bes_baseline.json"), encoding="utf-8"))
        excl_ids = {int(k) for k in ((model.get("acquisition_exclusions") or {}).get("excluded_slots") or {}).keys()}
        eff_bes_measures = {r: [x for x in ms if x["slot"] not in excl_ids] for r, ms in measures.items()} if excl_ids else measures
        ab = {}
        for s in dual:
            if s["slot"] in excl_ids:
                continue
            if s["shared_valid"] and s["power_diff_db"] is not None:
                ab.setdefault(s["planned_hz"], []).append(s["power_diff_db"])
        if model.get("schema") == BES_SCHEMA_V2:
            per, counts, floors = build_baseline_v2(ch, eff_bes_measures, ab)
        else:
            per, counts, floors = build_baseline(ch, eff_bes_measures, ab)
        mf = {f["hz"]: f for f in model["frequencies"]}
        diffs = [p["hz"] for p in per if p["hz"] not in mf or mf[p["hz"]]["class"] != p["class"] or not compare_dist(mf[p["hz"]]["ab_diff_db"], p["ab_diff_db"])
                 or any(not compare_dist(mf[p["hz"]]["receivers"][r]["power_dbfs"], p["receivers"][r]["power_dbfs"])
                        or not compare_dist(mf[p["hz"]]["receivers"][r]["center_over_floor_db"], p["receivers"][r]["center_over_floor_db"])
                        or mf[p["hz"]]["receivers"][r]["n_slots"] != p["receivers"][r]["n_slots"] for r in ROLES)]
        checks["baseline_recomputed_matches"] = not diffs and model["class_counts"] == counts and \
            all(close(model["floor_reference_dbfs"].get(r), floors.get(r)) for r in ROLES) and len(per) == len(model["frequencies"])
        checks["baseline_fingerprint_is_the_session"] = model["fingerprint"] == fp
        checks["baseline_source_files_are_sealed"] = all(seal.get(n, {}).get("sha256") == h for n, h in model["source_files"].items())
        bsha = hashlib.sha256(open(os.path.join(d, "bes_baseline.json"), "rb").read()).hexdigest()
        checks["baseline_hash_matches_manifest"] = bsha == (an.get("baseline") or {}).get("sha256") and seal.get("bes_baseline.json", {}).get("sha256") == bsha
        info.update(baseline_sha256=bsha, class_counts=counts)
        if diffs:
            problems.append(f"baseline differs at {diffs[:10]}")
        assessment = assess_baseline(m, acq, checks, counts, per, seal, bsha, allow_simulated_baseline)
    else:
        bl_ok, baseline = None, None
        if baseline_dir:
            bres = verify(baseline_dir, allow_simulated_baseline=allow_simulated_baseline)
            assessment = dict(bres.get("baseline_assessment") or {"eligibility": {"pass": False, "reasons": [
                f"the referenced session is not a verifiable BASELINE ({bres.get('verdict')}: {bres.get('problems')})"]}})
            bseal = json.load(open(os.path.join(baseline_dir, "seal.json"), encoding="utf-8"))["covers"]
            braw = open(os.path.join(baseline_dir, "bes_baseline.json"), "rb").read()
            bsha = hashlib.sha256(braw).hexdigest()
            baseline = json.loads(braw)
            bl_ok = bsha == sp.get("baseline_sha256") == (an.get("baseline_ref") or {}).get("sha256") and bseal.get("bes_baseline.json", {}).get("sha256") == bsha
            checks["baseline_reference_and_seal"] = bl_ok
        elif sp.get("baseline_sha256"):
            problems.append("the session references a baseline: pass --baseline <BES session> to verify it")
            checks["baseline_reference_and_seal"] = False
        eff_measures = _effective_measures(measures, baseline)
        incompat = incompatibilities(baseline, fp, eff_measures) if baseline else []
        if baseline is not None:
            assessment["compatibility"] = compatibility_layer(baseline, m, fp, eff_measures)
            assessment["baseline_reference_and_seal"] = bl_ok
        checks["compatibility_recomputed"] = (len(incompat) > 0) == (len(an.get("incompatibilities") or []) > 0)
        res = vpr(dual, eff_measures, vad, baseline, incompat)
        rf = lines(d, "vpr_results.jsonl") or []
        mism = [a["slot"] for a, b in zip(res, rf) if a["slot"] != b["slot"] or a["outcome"] != b["outcome"] or a["differential"] != b["differential"]
                or a["common_mode"] != b["common_mode"] or not close(r3(a["z_diff"]), b["z_diff"]) or not close(r3(a["z_a"]), b["z_a"])]
        checks["vpr_recomputed_matches"] = len(res) == len(rf) and not mism
        checks["insufficient_frequencies_never_scored"] = all(r["outcome"] == "INCONCLUSIVE" for r in res if r["baseline_class"] == "INSUFFICIENT")
        if mism:
            problems.append(f"VPR differs at slots {mism[:10]}")
        ev = lines(d, "dce_events.jsonl") or []
        run = m["run_id"]
        ev_ok = len(ev) == len(res) and len({e["event_id"] for e in ev}) == len(ev)
        for e, r in zip(ev, res):
            ev_ok &= e["schema"] == "deltabox.detector_event/1" and e["event_id"] == f"vpr:{run}:{r['slot']}" and e["outcome"] == r["outcome"] \
                and e["frequency_hz"] == r["hz"] and e["detector"]["id"] == "VPR"
            for x in e["evidence"]:
                ev_ok &= seal.get(x["file"], {}).get("sha256") == x["sha256"]
                rg = x["range"]
                if x["file"].startswith("rx_") and "file_offset" in rg:
                    ev_ok &= 0 <= rg["file_offset"] and rg["file_offset"] + rg["bytes"] <= seal[x["file"]]["bytes"]
                if x["file"] == "audio_A.s16le":
                    ev_ok &= 0 <= rg["sample_from"] <= rg["sample_to"] and 2 * rg["sample_to"] <= seal[x["file"]]["bytes"]
        checks["detector_events_consistent_with_evidence"] = ev_ok
        cand = lines(d, "delta_candidates.jsonl") or []
        groups = {}
        for e in ev:
            groups.setdefault((e["slot"], e["frequency_hz"]), []).append(e)
        exp = []
        for (slot, hz) in sorted(groups):
            seen = set()
            for e in sorted(groups[(slot, hz)], key=lambda e: e["event_id"]):
                seen |= set(e["correlation_groups"])
            exp.append((slot, hz, len(seen)))
        checks["dce_candidates_recomputed"] = [(c["slot"], c["frequency_hz"], c["independent_evidence_groups"]) for c in cand] == exp and \
            all(c["delta_index"]["status"] == "DISABLED" and c["delta_index"]["score"] is None for c in cand)
        info.update(vpr_outcomes={o: sum(1 for r in res if r["outcome"] == o) for o in ("POSITIVE", "NEGATIVE", "INCONCLUSIVE")},
                    positive_slots=[r["slot"] for r in res if r["outcome"] == "POSITIVE"], incompatibilities=incompat)
        # 010U: the VPR calibration layer
        # 4F.4A-M1: a recorded result is replayed under its own rules version; sessions predating the layer are described under /1
        recorded_cal = an.get("vpr_calibration")
        cal_ver = recorded_cal.get("version") if recorded_cal is not None else CAL.VERSION_1
        cal_known = cal_ver in CAL.RULES_BY_VERSION
        cal_v1 = cal_ver == CAL.VERSION_1
        hist, hist_note, hist_excl = None, "no baseline given", None
        if baseline is not None and baseline_dir:
            vp = os.path.join(baseline_dir, "vad_slots.jsonl")
            want = (baseline.get("source_files") or {}).get("vad_slots.jsonl")
            if os.path.isfile(vp) and want and hashlib.sha256(open(vp, "rb").read()).hexdigest() == want:
                excl = set() if cal_v1 else CAL.excluded_slots(baseline)
                if excl is None:
                    hist_note = "refused: the baseline's acquisition exclusion record is malformed"
                else:
                    hrows = lines(baseline_dir, "vad_slots.jsonl") or []
                    hist = CAL.vad_history(hrows, ch, excl); hist_excl = CAL.exclusion_summary(hrows, excl)
                    hist_note = "authenticated by the baseline model"
            else:
                hist_note = "baseline vad_slots.jsonl missing or not the model's source file"
        if baseline is not None:
            use_hist = hist if (recorded_cal is None or recorded_cal.get("audio_history") == "available") else None
            ms_by = {r: {x["slot"]: x for x in eff_measures[r]} for r in ROLES}
            cs, cg, csum = CAL.calibrate(dual, ms_by, vad, baseline, incompat, ch, m["receivers"]["RX-A"]["readback"]["sample_rate"], use_hist,
                                         {r["slot"]: r["outcome"] for r in res}, version=cal_ver)
            if recorded_cal is not None:
                checks["vpr_calibration_audio_history_authentic"] = recorded_cal.get("audio_history") != "available" or hist is not None
                fs = lines(d, "vpr_calibrated.jsonl") or []; fg = lines(d, "vpr_groups.jsonl") or []
                cmis = [a["slot"] for a, b in zip(cs, fs) if a["slot"] != b["slot"] or a["outcome"] != b["outcome"] or a["classification"] != b["classification"]
                        or a["confidence"] != b["confidence"] or a.get("group") != b.get("group")
                        or [e.split(":")[0] for e in a["explained_by"]] != [e.split(":")[0] for e in b["explained_by"]]
                        or not close(r3((a.get("thresholds") or {}).get("z", {}).get("AB")), (b.get("thresholds") or {}).get("z", {}).get("AB"), 5e-3)]
                gmis = [a["group_id"] for a, b in zip(cg, fg) if a["group_id"] != b["group_id"] or a["slots"] != b["slots"] or a["type"] != b["type"]]
                checks["vpr_calibration_recomputed_matches"] = len(cs) == len(fs) and len(cg) == len(fg) and not cmis and not gmis and \
                    cal_known and recorded_cal.get("outcomes") == csum["outcomes"] and \
                    all(seal.get(f, {}).get("sha256") == hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()
                        for f in ("vpr_calibrated.jsonl", "vpr_groups.jsonl"))
                if not cal_v1:
                    checks["vpr_calibration_history_exclusions_match"] = cal_known and recorded_cal.get("rules") == CAL.RULES_BY_VERSION[cal_ver] and \
                        recorded_cal.get("audio_history_exclusions") == (hist_excl if use_hist is not None else None) and \
                        [x.get("audio_history") for x in cs] == [x.get("audio_history") for x in fs]
                if not cal_known:
                    problems.append(f"unsupported VPR calibration version {cal_ver!r}")
                if cmis or gmis:
                    problems.append(f"VPR calibration differs at slots {cmis[:10]} groups {gmis[:5]}")
            info["vpr_calibration"] = {"source": "recorded and recomputed" if recorded_cal is not None else
                                       "offline replay only: the session predates the calibration layer (information, not a verdict input)",
                                       "audio_history": hist_note if use_hist is not None else "not used",
                                       **{k: csum[k] for k in ("version", "outcomes", "classifications", "positive_slots", "explained_candidates",
                                                               "candidate_events", "groups_by_type")}}
    for k, v in checks.items():
        if not v and not any(k in p for p in problems):
            problems.append(f"check failed: {k}")
    if m.get("dual_audio") is not None or os.path.isfile(os.path.join(d, "audio_B.s16le")):
        da_mod = _load("verify_dual_audio_for_m4", "verify_android_dual_audio.py")
        da_res = da_mod.verify_dual_audio(d)
        checks["dual_audio_verified"] = da_res.get("verdict") == "PASS"
        info["dual_audio"] = {
            "verifier": da_res.get("verifier"),
            "verdict": da_res.get("verdict"),
            "schema": da_res.get("schema"),
            "receivers": da_res.get("receivers"),
            "problems": da_res.get("problems"),
        }
        if not checks["dual_audio_verified"]:
            problems.extend([f"dual_audio: {p}" for p in (da_res.get("problems") or ["verification failed"])])
    analysis_verdict = "PASS" if not problems else "FAIL"
    # the baseline assessment (M4.1 policy): a BES is PASS only if eligible; a VPR only against an eligible, compatible baseline
    policy_problems = []
    if purpose == "BASELINE":
        if not assessment["eligibility"]["pass"]:
            policy_problems.append(f"baseline not eligible under {POLICY['id']}: {assessment['eligibility']['reasons']}")
    else:
        if assessment is None:
            policy_problems.append(f"no baseline assessed: VPR is not accepted without an eligible baseline ({POLICY['id']})")
        else:
            if not assessment["eligibility"]["pass"]:
                policy_problems.append(f"referenced baseline not eligible under {POLICY['id']}: {assessment['eligibility']['reasons']}")
            comp = assessment.get("compatibility")
            if comp is not None and not comp["pass"]:
                policy_problems.append(f"referenced baseline incompatible: {comp['reasons']}")
    return {"verifier": VERSION, "verdict": "PASS" if not problems and not policy_problems else "FAIL", "session": m.get("run_id"),
            "purpose": purpose, "analysis_verdict": analysis_verdict, "baseline_assessment": assessment,
            "analysis_checks": checks, "problems": problems + policy_problems, "info": info,
            "acquisition": {"verifier": acq.get("verifier"), "verdict": acq.get("verdict"), "protocol": acq.get("protocol"),
                            "problems": acq.get("problems")},
            "note": "analysis_verdict covers the recomputation of the BES/VPR evidence only; verdict also requires the baseline "
                    "assessment (M4.1 policy); acquisition itself is graded by the dual-sweep verifier (M4-DS1)"}


def receiver_health_layer(d, baseline_dir, res):
    """R1c (opt-in): receiver_health_rules/1 for this session, and the PROPOSED M4.2-BASELINE/1 assessment of a BES
    (M4.1 eligibility + no confirmed deaf dwell / acquisition hard-limit failure).  Reported next to, never instead of,
    the M4.1 verdict; registry decisions are not affected."""
    rh = _load("receiver_health_rules", "receiver_health_rules.py")
    # a BES is assessed against no baseline; an investigation against its own baseline (DH-2 reference, floors)
    r = rh.assess(d, baseline_dir if res.get("purpose") == "INVESTIGATION" else None)
    layer = {"receiver_health": {k: r[k] for k in ("version", "acquisition", "dh2_reference", "slot_class_counts",
                                                     "receiver_fault_slots", "baseline_promotion")}}
    if res.get("purpose") == "BASELINE":
        m41 = ((res.get("baseline_assessment") or {}).get("eligibility") or {}).get("pass")
        blocked = r["baseline_promotion"]["automatic_promotion_blocked"]
        layer["baseline_assessment_m4_2"] = {
            "policy": "M4.2-BASELINE/1 (PROPOSED, operator policy 2026-11-12; not in force)",
            "m4_1_eligible": m41, "receiver_health_blocks_promotion": blocked,
            "eligible": bool(m41) and not blocked, "review_required": r["baseline_promotion"]["review_required"],
            "reasons": r["baseline_promotion"]["reasons"]}
    return layer


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--baseline")
    ap.add_argument("--out")
    ap.add_argument("--receiver-health", action="store_true",
                    help="R1c: append the receiver_health_rules/1 layer and the proposed M4.2 baseline assessment; "
                         "the existing verdict, criteria and M4.1 assessment are not changed")
    a = ap.parse_args(argv)
    res = verify(a.session, a.baseline)
    if a.receiver_health:
        res.update(receiver_health_layer(a.session, a.baseline, res))
    text = json.dumps(res, indent=1, default=str)
    if a.out:
        with open(a.out, "x", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
