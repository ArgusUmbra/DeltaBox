"""RF Environmental Monitor (REM) interval records and baselines (Phase 4 Task 003B).  Data model only: no alerts.

One record per analysed interval (CPI), small enough for a phone UI and for evidence export (~1-2 kB JSON).  Fields
are grouped by epistemic status and the groups are never mixed:
  quality       data-quality and synchronisation facts that decide whether anything else may be used
  measured      direct measurements on the recorded IQ (powers, coherence, line levels, map statistics)
  modeled       outputs of the broadcast-explanation model (what the model accounts for; model version)
  hypothetical  quantities that only MIGHT relate to a physical cause (e.g. Doppler of an unresolved slow-band
                residual) - for display with that caveat, never as a detection
  baseline      deviation of selected measured metrics from a frozen baseline (robust z-scores), or null
A baseline is a robust summary (median, MAD, quantiles) of assessable records sharing one configuration fingerprint;
any fingerprint change invalidates it (recalibration trigger).
"""
import hashlib
import json

import numpy as np

SCHEMA = "deltabox.rem.interval/0.1"
BASELINE_SCHEMA = "deltabox.rem.baseline/0.1"
# metrics followed by the baseline (all MEASURED; dB unless noted)
BASELINE_METRICS = ("coherence_db", "residual_db_rel_direct", "mains_ripple_db", "zero_delay_slow_db",
                    "zero_delay_fast_db", "background_near_db", "background_far_db", "static_near_db", "static_far_db",
                    "neg_control_max_z_db", "spectral_line_count")
# fields whose change invalidates a baseline
FINGERPRINT_FIELDS = ("station_hz", "center_hz", "rate", "offset_hz", "gain_tenth_db", "roles", "receivers",
                      "antenna_setup", "position", "processing")
ACQUISITION = {"min_records": 60, "min_span_s": 120.0, "max_gap_s": 3600.0, "min_assessable_fraction": 0.5}


def fingerprint(settings, processing_hash, antenna_setup=None, position=None, receivers=None):
    """Configuration fingerprint (dict + short hash).  antenna_setup / position / receivers are user-declared or
    read from the device (serials); unknown values are recorded as None and still take part in the comparison."""
    fp = {"station_hz": settings.get("station_hz"), "center_hz": settings.get("center_hz"), "rate": settings.get("rate"),
          "offset_hz": settings.get("offset_hz"), "gain_tenth_db": settings.get("gain_tenth_db"),
          "roles": settings.get("roles"), "receivers": receivers, "antenna_setup": antenna_setup, "position": position,
          "processing": processing_hash}
    h = hashlib.sha256(json.dumps(fp, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return fp, h


def _db(x):
    return None if x is None or x <= 0 else round(float(10 * np.log10(x)), 2)


def record(ex, summ, spec, quality, prov, fp_hash, sigma_taus=(2, 8, 24, 40)):
    """REM interval record from discriminate.explain (ex), classify (summ), spectral (spec) and quality facts.
    quality: valid (bool), reasons (list), coherence (|rho| median of the CPI's sync blocks), acf_width, b99_hz."""
    taus, freqs = ex["taus"], ex["freqs"]
    R2 = np.abs(ex["R"]) ** 2
    tl = list(taus)
    z = tl.index(0)
    slow = (np.abs(freqs) >= 0.5) & (np.abs(freqs) <= 3.0)
    fast = (np.abs(freqs) >= 5.0)
    near = (np.abs(taus) >= 3) & (np.abs(taus) <= 8)
    far = np.abs(taus) >= 24
    zd = ex["zero_doppler_profile"] / max(float(ex["zero_doppler_profile"][z]), 1e-300)
    st_near = float(np.max(zd[(taus >= 3) & (taus <= 8)])) if np.any((taus >= 3) & (taus <= 8)) else None
    st_far = float(np.max(zd[taus >= 20])) if np.any(taus >= 20) else None
    rho = quality.get("coherence")
    mains = ex.get("mains_lines_db") or {}
    mains_lin = sum(10 ** (v / 10) for v in mains.values()) if mains else None
    slow_peaks = [f for f in summ.get("_features", []) if f.get("label") == "BROADCAST_COMPATIBLE_UNRESOLVED"
                  and abs(f["tau"]) <= 2 and abs(f["f_hz"]) <= 3.0]
    rec = {
        "schema": SCHEMA, "fingerprint": fp_hash,
        "interval": {k: prov.get(k) for k in ("run_id", "stream_time_s", "blocks", "sync_mode", "started_wall")},
        "quality": {"assessable": not summ.get("unassessable_reasons"), "reasons": summ.get("unassessable_reasons", []),
                    "sync_valid": quality.get("valid"), "coherence": rho, "ref_acf_width_samples": quality.get("acf_width"),
                    "ref_b99_khz": None if quality.get("b99_hz") is None else round(quality["b99_hz"] / 1e3, 1),
                    "model_suppression_db": round(ex["model_info"]["suppression_db"], 2),
                    "mains_hz": None if not ex.get("mains_hz") else round(float(ex["mains_hz"]), 3)},
        "measured": {
            "coherence_db": None if rho is None else round(float(-10 * np.log10(max(1 - rho ** 2, 1e-12))), 2),
            "residual_db_rel_direct": round(float(-ex["model_info"]["suppression_db"]), 2),
            "mains_ripple_db": _db(mains_lin),
            "zero_delay_slow_db": _db(float(np.mean(R2[z, slow]))),
            "zero_delay_fast_db": _db(float(np.mean(R2[z, fast]))),
            "background_near_db": _db(float(np.mean(ex["b"][near]))),
            "background_far_db": _db(float(np.mean(ex["b"][far]))),
            "static_near_db": _db(st_near), "static_far_db": _db(st_far),
            "zero_doppler_profile_db": {str(k): _db(float(zd[tl.index(k)])) for k in sigma_taus if k in tl},
            "neg_control_max_z_db": round(float(10 * np.log10(summ.get("_max_neg", np.nan))), 2)
            if summ.get("_max_neg") else None,
            "spectral_line_count": len(spec["features"]) if spec else None,
        },
        "modeled": {"model": ex["model_cfg"]["version"], "explained_power_fraction": round(ex["model_info"]["explained_fraction"], 6),
                    "feature_labels": {k: summ.get(k, 0) for k in ("BROADCAST_EXPLAINED", "BROADCAST_COMPATIBLE_UNRESOLVED",
                                                                   "DISTINCT_COMPONENT_CANDIDATE", "UNASSESSABLE")},
                    "z_map_db": summ.get("z_map_db")},
        "hypothetical": {"note": "unresolved slow-band Doppler near zero delay; may be wander, multipath change or motion",
                         "slow_band_doppler_hz": [round(f["f_hz"], 2) for f in slow_peaks[:4]]},
        "baseline": None,
    }
    return rec


class Baseline:
    """Robust per-metric baseline from assessable records of ONE fingerprint."""

    def __init__(self, fp_hash, criteria=None):
        self.fp, self.crit = fp_hash, dict(ACQUISITION, **(criteria or {}))
        self.recs, self.n_seen, self.frozen = [], 0, None

    def add(self, rec):
        if rec["fingerprint"] != self.fp:
            raise ValueError("record fingerprint differs from the baseline: recalibration required")
        self.n_seen += 1
        if rec["quality"]["assessable"]:
            self.recs.append(rec)

    def ready(self):
        """(bool, reasons) against the acquisition criteria."""
        why = []
        if len(self.recs) < self.crit["min_records"]:
            why.append(f"{len(self.recs)} < {self.crit['min_records']} assessable records")
        t = sorted(r["interval"]["stream_time_s"][0] for r in self.recs if r["interval"].get("stream_time_s"))
        if t and t[-1] - t[0] < self.crit["min_span_s"]:
            why.append(f"span {t[-1] - t[0]:.0f} s < {self.crit['min_span_s']} s")
        if t and len(t) > 1 and max(np.diff(t)) > self.crit["max_gap_s"]:
            why.append("gap in acquisition longer than allowed")
        if self.n_seen and len(self.recs) / self.n_seen < self.crit["min_assessable_fraction"]:
            why.append(f"assessable fraction {len(self.recs) / self.n_seen:.2f} below {self.crit['min_assessable_fraction']}")
        return not why, why

    def freeze(self):
        ok, why = self.ready()
        if not ok:
            raise ValueError("baseline not ready: " + "; ".join(why))
        out = {}
        for m in BASELINE_METRICS:
            v = np.array([r["measured"][m] for r in self.recs if r["measured"].get(m) is not None], float)
            if len(v) < self.crit["min_records"] // 2:
                continue
            med = float(np.median(v))
            mad = float(np.median(np.abs(v - med)) * 1.4826)
            out[m] = {"median": med, "mad": max(mad, 1e-3), "p01": float(np.percentile(v, 1)),
                      "p99": float(np.percentile(v, 99)), "n": int(len(v))}
        self.frozen = {"schema": BASELINE_SCHEMA, "fingerprint": self.fp, "n_records": len(self.recs),
                       "n_seen": self.n_seen, "metrics": out, "criteria": self.crit}
        return self.frozen


def deviation(rec, baseline):
    """Robust z per baseline metric (None when the record is not assessable or the fingerprint differs)."""
    if rec["fingerprint"] != baseline["fingerprint"]:
        return {"invalid": "fingerprint changed: recalibrate"}
    if not rec["quality"]["assessable"]:
        return None
    z = {}
    for m, st in baseline["metrics"].items():
        v = rec["measured"].get(m)
        if v is not None:
            z[m] = round((v - st["median"]) / st["mad"], 2)
    return z
