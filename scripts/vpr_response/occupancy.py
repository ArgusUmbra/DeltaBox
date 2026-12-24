"""fragment_class/2 (011A-M1.3): RF occupancy of each slot's channel from the recorded IQ, before and independent of
any audio comparison.  fragment_class/1 is kept unchanged beside it.

Declared before evaluation on held-out sessions (2026-11-12).  Inputs per receiver: the slot's valid IQ bytes, the
receiver-health class (receiver_health_rules/1, when available) and the ADC byte statistics.  Never an input: any
cross-receiver demodulated-audio similarity (that is an independent explanation test downstream).

Measurements, per receiver (single-receiver evidence; each receiver stands on its own):
  noise template  per frequency bin, the 10th percentile across all window slots of that receiver's Welch PSD (1 kHz
                  bins).  Bin f of slot s is RF f_s + f, so a bin is noise in most slots even in a crowded band; fixed
                  receiver structure (passband shape, spurs, DC) is in the template.  It is scaled by c = the 25th
                  percentile over bins of (per-bin median / per-bin 10th percentile) across slots, the noise-only
                  spread, so that receiver noise reads ~0 dB.  The floor therefore comes from the session's quiet
                  bins, not from the slot's own capture median, which is inflated in crowded captures.
  energy          centre band |f| <= 75 kHz without |f| <= 3 kHz: mean of PSD / template in dB, with a 95 % interval
                  from the bin-to-bin spread (n_eff = bins / 2, Hann 50 % overlap); the lower bound is never below
                  that of the same mean without the top 2 % of bins (a dominant line skews the spread).
  narrowband      highest single-bin excess in |f| <= 90 kHz (DC excluded) minus the band excess.
  stereo pilot    discriminator composite (the app's channel filter, mid rate): the 19 kHz line (max of 3 bins) over
                  the median of bins 4-12 away, in dB.
  digital sideband a neighbour's IBOC sideband inside the channel: one-sided excess at +-(5..65) kHz whose lower bound
                  is >= 1.0 dB and exceeds the opposite side's upper bound by >= 1.0 dB, with the same neighbour's far
                  sideband (200 kHz + 135..195 kHz) lower bound also >= 1.0 dB.
  acquisition     IQ present, not constant, ADC clipping <= 1 % of bytes; health class not ACQUISITION_INVALID,
                  RECEIVER_FAULT or INSUFFICIENT_DATA.  DEGRADED_EVIDENCE is usable and flagged.
Supporting, never required: cross-receiver IQ coherence over the centre band after time alignment on a strong
station (alignment correlation >= 0.3), against the same data misaligned (matched null).  Shared RF is reported
separately from occupancy; a failed alignment is "not available", never counter-evidence.

Decision, over the usable receivers U:
  ACQUISITION_INVALID       U empty.
  BROADCAST_BEARING         any receiver in U: pilot >= 6 dB, or a neighbour digital sideband, or a strong wideband
                            carrier (energy lower bound >= 10 dB with >= 50 kHz of centre bins each >= 10 dB over the
                            template: the bes_rules/1 occupied level; an FM-band assignment inference, stated as
                            such).
  RF_OCCUPIED_UNIDENTIFIED  otherwise, any receiver in U with energy lower bound >= 1.0 dB or a narrowband line
                            (one bin >= 10 dB over the band mean), or shared RF (centre coherence > 3 x its matched
                            null).
  NOISE_ONLY                otherwise, every receiver in U has energy upper bound <= 0.5 dB, no pilot or line, and
                            shared RF is absent or not available.
  INDETERMINATE             everything else (energy between the limits, no template), always with the reason.
One healthy receiver is enough for any class; the record says which receivers carried the evidence.  An occupied
class says only that RF is present: it is neither agreement between receivers nor anything unusual.
BROADCAST_BEARING means broadcast-like characteristics were observed (pilot, digital sideband or a strong FM-raster
carrier); it is NOT a confirmed source.  Shared IQ coherence alone never gives BROADCAST_BEARING.  Record schema
fragment_class_record/2 (additive; the class rules are unchanged) keeps four separate fields: rf_occupied (RF energy or
structure present), shared_rf (both receivers saw common RF), broadcast_characteristics (what was observed, where) and
source_identity (always NOT VERIFIED here: no source verification exists in fragment_class/2).
Revised during synthetic development, before any recorded evaluation: the sideband asymmetry was a fixed 3 dB (it
missed a clear 3 dB sideband by 0.04 dB) and the narrowband line also required band energy (a lone carrier adds
little band energy); both now use the occupancy limit's own statistics.  Revised after the development run on the
VPR (not held out), mechanism only: the strong-carrier bandwidth counted bins above 10 % of the peak excess, which
collapses when a strong FM carrier is unmodulated (a line dominates); it now counts bins >= 10 dB over the template.
Revised during the synthetic tests (before held-out evaluation), statistics only: with one dominant line the normal
lower bound of the band mean was -inf; the trimmed-mean bound above replaces it there.
After the declaration (robustness only, no effect at 1.024 MS/s): alignment references outside the capture (e.g. +-400
kHz at 256 kS/s) are skipped instead of producing an empty mean."""
import numpy as np
from scipy import signal

from . import fmref
from .select import rx_b_valid_bytes
from .validate_demod import runs_from_index

VERSION = "fragment_class/2"
RECORD_SCHEMA = "fragment_class_record/2"     # /1 (implicit): the M1.3 outputs; /2 adds the four separate fields below
NPER = 1024
CENTRE_HZ, DC_HZ, NB_HZ = 75_000, 3_000, 90_000
TEMPLATE_PCT, SPREAD_PCT, MIN_TEMPLATE_SLOTS = 10, 25, 10
OCC_DB, NOISE_DB, STRONG_DB, STRONG_BW_HZ, NB_DB = 1.0, 0.5, 10.0, 50_000, 10.0
PILOT_DB, PILOT_NPER = 6.0, 4096
IBOC_NEAR, IBOC_FAR = (5_000, 65_000), (135_000, 195_000)
CLIP_MAX = 0.01
TRIM = 0.02
COH_FACTOR, MIN_ALIGN_CORR = 3.0, 0.3
BAD_HEALTH = ("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA")
RULES = {"version": VERSION, "nper": NPER, "centre_hz": CENTRE_HZ, "dc_hz": DC_HZ, "template_pct": TEMPLATE_PCT,
         "spread_pct": SPREAD_PCT, "min_template_slots": MIN_TEMPLATE_SLOTS, "occ_db": OCC_DB, "noise_db": NOISE_DB,
         "strong_db": STRONG_DB, "strong_bw_hz": STRONG_BW_HZ, "nb_db": NB_DB, "pilot_db": PILOT_DB,
         "iboc_near_hz": IBOC_NEAR, "iboc_far_hz": IBOC_FAR, "clip_max": CLIP_MAX,
         "coh_factor": COH_FACTOR, "min_align_corr": MIN_ALIGN_CORR, "trim": TRIM}


def psd(z, rate, nper=NPER):
    f, p = signal.welch(z, rate, nperseg=nper, return_onesided=False, detrend=False)
    o = np.argsort(f)
    return f[o], p[o]


def template(psds):
    """noise template from a list of same-length PSDs of one receiver: per-bin 10th percentile, scaled by the
    noise-only percentile spread (see the module text); None with fewer than MIN_TEMPLATE_SLOTS slots"""
    if len(psds) < MIN_TEMPLATE_SLOTS:
        return None
    x = np.vstack(psds)
    lo = np.percentile(x, TEMPLATE_PCT, axis=0)
    c = float(np.percentile(np.median(x, axis=0) / lo, SPREAD_PCT))
    return lo * c


def _ci(r):
    n_eff = max(len(r) / 2.0, 1.0)
    m = float(r.mean())
    se = float(r.std(ddof=1)) / np.sqrt(n_eff) if len(r) > 1 else float("inf")
    return m, m - 1.96 * se, m + 1.96 * se


def _mean_ci(r):
    """band mean of PSD / template in dB with a 95 % interval.  The lower bound is the larger of the normal bound and
    the normal bound of the mean without the top TRIM of bins: one dominant line makes the bin spread too skewed for a
    normal interval, and trimming only lowers the estimate, so it stays a conservative lower bound"""
    m, lo, hi = _ci(r)
    k = int(np.ceil(len(r) * (1 - TRIM)))
    if 2 < k < len(r):
        lo = max(lo, _ci(np.sort(r)[:k])[1])
    db = lambda v: float(10 * np.log10(v)) if v > 0 else float("-inf")
    return db(m), db(lo), db(hi)


def pilot_db(z, p):
    """19 kHz line over neighbouring bins of the single-receiver FM composite (dB)"""
    h = p.h1[::-1]
    y = np.convolve(z, h)[:len(z)][p.d1 - 1::p.d1]
    c = np.angle(y[1:] * np.conj(y[:-1]))
    if len(c) < PILOT_NPER:
        return None
    f, s = signal.welch(c, p.mid_rate, nperseg=PILOT_NPER)
    k = int(np.argmin(np.abs(f - 19_000.0)))
    nb = np.r_[np.arange(k - 12, k - 3), np.arange(k + 4, k + 13)]
    return float(10 * np.log10(s[k - 1:k + 2].max() / np.median(s[nb])))


def measure(z, rate, tmpl, p, raw=None):
    """single-receiver measurements of one slot (z complex IQ, tmpl the receiver's noise template or None)"""
    out = {"n_samples": int(len(z))}
    if raw is not None:
        v = np.asarray(raw)
        out["clip_fraction"] = float(np.mean((v == 0) | (v == 255)))
    out["constant"] = bool(len(z) == 0 or float(np.std(z)) == 0.0)
    if out["constant"] or len(z) < 4 * NPER:
        return out
    f, s = psd(z, rate)
    out["pilot_db"] = pilot_db(z, p)
    if tmpl is None or len(tmpl) != len(s):
        out["template"] = "not available"
        return out
    r = s / tmpl
    nodc = np.abs(f) > DC_HZ
    cb = nodc & (np.abs(f) <= CENTRE_HZ)
    e, lo, hi = _mean_ci(r[cb])
    out["energy_db"], out["energy_ci95_db"] = e, [lo, hi]
    nb = nodc & (np.abs(f) <= NB_HZ)
    pk = int(np.argmax(np.where(nb, r, -np.inf)))
    out["narrowband_db"] = float(10 * np.log10(r[pk] / r[cb].mean()))
    out["narrowband_hz"] = float(f[pk])
    out["occupied_bw_hz"] = float((cb & (r >= 10 ** (STRONG_DB / 10))).sum() * (f[1] - f[0]))
    sides = {}
    for side in (1, -1):
        near = (side * f >= IBOC_NEAR[0]) & (side * f <= IBOC_NEAR[1])
        opp = (-side * f >= IBOC_NEAR[0]) & (-side * f <= IBOC_NEAR[1])
        far = (side * f >= 200_000 + IBOC_FAR[0]) & (side * f <= 200_000 + IBOC_FAR[1])
        if not far.any():
            continue
        n_db, n_lo, _ = _mean_ci(r[near])
        o_db, _, o_hi = _mean_ci(r[opp])
        _, f_lo, _ = _mean_ci(r[far])
        sides["+" if side > 0 else "-"] = {"near_db": n_db, "near_lo_db": n_lo, "opposite_db": o_db, "opposite_hi_db": o_hi,
                                           "far_lo_db": f_lo,
                                           "detected": bool(n_lo >= OCC_DB and n_lo - o_hi >= OCC_DB and f_lo >= OCC_DB)}
    out["neighbour_sideband"] = sides
    return out


def receiver_status(m, health_class):
    """(usable, reasons) for one receiver"""
    why = []
    if health_class in BAD_HEALTH:
        why.append(f"receiver health {health_class}")
    if m is None:
        why.append("no IQ for this slot")
    else:
        if m.get("constant"):
            why.append("IQ constant (no samples or a dead stream)")
        if (m.get("clip_fraction") or 0.0) > CLIP_MAX:
            why.append(f"ADC clipping {m['clip_fraction']:.3f} > {CLIP_MAX}")
        if not m.get("constant") and m.get("n_samples", 0) < 4 * NPER:
            why.append("too few IQ samples")
    return (not why), why


def decide(meas, health=None, shared=None):
    """meas {role: measure() or None}; health {role: class or None}; shared: coherence record or None"""
    health = health or {}
    usable, ev, notes = {}, {"broadcast": [], "occupied": [], "noise": [], "uncertain": []}, []
    for role, m in meas.items():
        ok, why = receiver_status(m, health.get(role))
        if not ok:
            notes.append(f"{role} not usable: " + "; ".join(why))
            continue
        usable[role] = m
        if health.get(role) == "DEGRADED_EVIDENCE":
            notes.append(f"{role} health DEGRADED_EVIDENCE (usable, review)")
        if health.get(role) is None:
            notes.append(f"{role} health not evaluated")
    if not usable:
        return {"class": "ACQUISITION_INVALID", "reasons": notes or ["no usable receiver"], "record_schema": RECORD_SCHEMA,
                "rf_occupied": None, "broadcast_characteristics": [], "source_identity": {"status": "NOT VERIFIED"},
                "usable": [], "evidence": ev, "shared_rf": None, "version": VERSION}
    per = {}
    for role, m in usable.items():
        e = m.get("energy_ci95_db")
        pil = m.get("pilot_db")
        iboc = [k for k, v in (m.get("neighbour_sideband") or {}).items() if v["detected"]]
        strong = e is not None and e[0] >= STRONG_DB and m.get("occupied_bw_hz", 0) >= STRONG_BW_HZ
        line = (m.get("narrowband_db") or 0) >= NB_DB
        occ = e is not None and e[0] >= OCC_DB
        quiet = e is not None and e[1] <= NOISE_DB
        per[role] = {"pilot": pil is not None and pil >= PILOT_DB, "neighbour_sideband": iboc, "strong_wideband": strong,
                     "narrowband_line": line, "energy": occ, "quiet": quiet}
        if per[role]["pilot"]:
            ev["broadcast"].append(f"{role}: stereo pilot {pil:.1f} dB over neighbouring bins")
        for k in iboc:
            ev["broadcast"].append(f"{role}: digital sideband of the {k}200 kHz neighbour inside the channel")
        if strong:
            ev["broadcast"].append(f"{role}: strong wideband carrier ({e[0]:.1f} dB lower bound, "
                                   f"{m['occupied_bw_hz'] / 1e3:.0f} kHz; FM-band assignment inference)")
        if occ:
            ev["occupied"].append(f"{role}: centre energy {m['energy_db']:.2f} dB (95 % {e[0]:.2f}..{e[1]:.2f}) over the noise template")
        if line:
            ev["occupied"].append(f"{role}: narrowband line {m['narrowband_db']:.1f} dB at {m['narrowband_hz'] / 1e3:+.0f} kHz")
        if quiet:
            ev["noise"].append(f"{role}: centre energy upper bound {e[1]:.2f} dB <= {NOISE_DB}")
        elif e is None:
            ev["uncertain"].append(f"{role}: no noise template")
        elif not occ:
            ev["uncertain"].append(f"{role}: centre energy {m['energy_db']:.2f} dB (95 % {e[0]:.2f}..{e[1]:.2f}) between the limits")
    sh = None
    if shared is not None and shared.get("alignment_ok"):
        sh = bool(shared["centre_coherence"] > COH_FACTOR * shared["null_mean"])
        if sh:
            ev["occupied"].append(f"shared RF: centre coherence {shared['centre_coherence']:.3f} > "
                                  f"{COH_FACTOR} x null {shared['null_mean']:.4f}")
    elif shared is not None:
        notes.append("cross-receiver alignment failed: shared RF not available (not counter-evidence)")
    if ev["broadcast"]:
        cls = "BROADCAST_BEARING"
    elif any(x["energy"] or x["narrowband_line"] for x in per.values()) or sh:
        cls = "RF_OCCUPIED_UNIDENTIFIED"
    elif all(x["quiet"] and not x["pilot"] for x in per.values()) and not sh:
        cls = "NOISE_ONLY"
    else:
        cls = "INDETERMINATE"
    occupied_by = sorted(r for r, x in per.items() if x["energy"] or x["narrowband_line"] or x["pilot"]
                         or x["neighbour_sideband"] or x["strong_wideband"])
    bc = []
    for role, x in per.items():
        if x["pilot"]:
            bc.append({"kind": "stereo_pilot", "receiver": role, "db": usable[role]["pilot_db"]})
        for k in x["neighbour_sideband"]:
            bc.append({"kind": "neighbour_digital_sideband", "receiver": role, "neighbour": f"{k}200 kHz"})
        if x["strong_wideband"]:
            bc.append({"kind": "strong_wideband_carrier", "receiver": role, "note": "FM-band assignment inference"})
    rf = True if cls in ("BROADCAST_BEARING", "RF_OCCUPIED_UNIDENTIFIED") else False if cls == "NOISE_ONLY" else None
    return {"class": cls, "reasons": ev["broadcast"] + ev["occupied"] + ev["noise"] + ev["uncertain"] + notes,
            "record_schema": RECORD_SCHEMA, "rf_occupied": rf, "broadcast_characteristics": bc,
            "source_identity": {"status": "NOT VERIFIED", "note": "fragment_class/2 observes characteristics only"},
            "usable": sorted(usable), "occupied_receivers": occupied_by,
            "single_receiver": len(usable) == 1 or (cls in ("BROADCAST_BEARING", "RF_OCCUPIED_UNIDENTIFIED")
                                                    and len(occupied_by) == 1 and not sh),
            "shared_rf": sh, "per_receiver": per, "evidence": ev, "version": VERSION}


# ------------------------------------------------------------------------------------------- cross-receiver support
def _band(z, off, half, rate):
    Z = np.fft.fft(z)
    f = np.fft.fftfreq(len(z), 1 / rate)
    Z[np.abs(f - off) > half] = 0
    return np.fft.ifft(Z)


def _overlap(a, b, lag):
    if lag >= 0:
        n = min(len(a), len(b) - lag)
        return a[:n], b[lag:lag + n]
    n = min(len(a) + lag, len(b))
    return a[-lag:-lag + n], b[:n]


def _coherence(a, b, rate, nper=NPER):
    kw = dict(nperseg=nper, return_onesided=False, detrend=False)
    f, saa = signal.welch(a, rate, **kw)
    _, sbb = signal.welch(b, rate, **kw)
    _, sab = signal.csd(a, b, rate, **kw)
    o = np.argsort(f)
    return f[o], (np.abs(sab) ** 2 / (saa * sbb))[o]


def shared_rf(za, zb, rate, coarse=0, max_lag=20_000, refs=(0, -400_000, -200_000, 200_000, 400_000)):
    """centre-band coherence of the two receivers after alignment on the strongest reference channel whose
    instantaneous-frequency correlation reaches MIN_ALIGN_CORR (M1.2 method), with its misaligned matched null"""
    best = None
    refs = tuple(o for o in refs if abs(o) + 60_000 < rate / 2)          # references inside the capture only
    fa_, pa = psd(za, rate)
    _, pb = psd(zb, rate)
    order = sorted(refs, key=lambda o: -float(np.mean((pa * pb)[np.abs(fa_ - o) <= 60_000])))
    for ref in order:
        ea, eb = _band(za, ref, 60_000, rate), _band(zb, ref, 60_000, rate)
        ia = np.angle(ea[1:] * np.conj(ea[:-1])); ib = np.angle(eb[1:] * np.conj(eb[:-1]))
        ia -= ia.mean(); ib -= ib.mean()
        n = min(len(ia), len(ib))
        c = signal.correlate(ib[:n], ia[:n], mode="full", method="fft")
        lags = np.arange(-(n - 1), n)
        k = int(np.argmax(np.where(np.abs(lags - coarse) <= max_lag, c, -np.inf)))
        pk = float(c[k] / (np.linalg.norm(ia[:n]) * np.linalg.norm(ib[:n]) + 1e-30))
        if best is None or pk > best[1]:
            best = (int(lags[k]), pk, ref)
        if pk >= MIN_ALIGN_CORR:
            break
    lag, pk, ref = best
    a, b = _overlap(za, zb, lag)
    ea, eb = _band(a, ref, 60_000, rate), _band(b, ref, 60_000, rate)
    P = np.abs(np.fft.fft(ea * np.conj(eb), 8 * len(ea)))
    df = float(np.fft.fftfreq(8 * len(ea), 1 / rate)[int(np.argmax(P))])
    b = b * np.exp(2j * np.pi * df * np.arange(len(b)) / rate)
    f, coh = _coherence(a, b, rate)
    m = (np.abs(f) > DC_HZ) & (np.abs(f) <= CENTRE_HZ)
    nulls = []
    for sft in (-40_000, -25_000, 25_000, 40_000):
        if len(a) > abs(sft) + 4 * NPER:
            aa, bb = (a[:-sft], b[sft:]) if sft > 0 else (a[-sft:], b[:sft])
            nulls.append(float(_coherence(aa, bb, rate)[1][m].mean()))
    return {"alignment_ok": pk >= MIN_ALIGN_CORR and bool(nulls), "lag": lag, "df_hz": round(df, 1), "ref_offset_hz": ref,
            "ref_instfreq_corr": round(pk, 3), "centre_coherence": float(coh[m].mean()),
            "null_mean": float(np.mean(nulls)) if nulls else None, "n": int(len(a))}


# --------------------------------------------------------------------------------------------------- session runner
def _t_of(row, p, rate):
    return row["t_ack_ns"] + (p - row["accepted_at_ack"]) * 1e9 / (2 * rate)


def run(session, slots=None, health_rules=None, with_shared=True):
    """fragment_class/2 for the IQ-window slots of a session (read-only): {"slots": {slot: decision + measurements}}"""
    p = fmref.FmParams.from_manifest(session.manifest)
    rate = p.in_rate
    runs_a = {r[0]: r for r in runs_from_index(session.audio_index() or [])[0]}
    tla, tlb = session.timeline("RX-A") or {}, session.timeline("RX-B") or {}
    wa, wb = session.iq_window("RX-A"), session.iq_window("RX-B")

    def valid(role, s):
        if role == "RX-A":
            r = runs_a.get(s)
            v = (r[1], r[2]) if r else None
            w = wa
        else:
            v = rx_b_valid_bytes(tlb, s)
            w = wb
        if v is None or w is None or v[0] < w[0] or v[1] > w[1]:
            return None
        return v[0] + (v[0] & 1), v[1] - (v[1] & 1)

    if slots is None:
        slots = sorted(s for s in runs_a if valid("RX-A", s) or valid("RX-B", s))
    raw, z, ps = {}, {}, {"RX-A": [], "RX-B": []}
    for s in slots:
        for role in ("RX-A", "RX-B"):
            v = valid(role, s)
            b = session.iq_bytes(role, v[0], v[1]) if v else None
            if b is None:
                continue
            raw[(role, s)] = np.frombuffer(b, dtype=np.uint8) if isinstance(b, (bytes, bytearray)) else np.asarray(b)
            z[(role, s)] = fmref.iq_to_complex(raw[(role, s)])
            if len(z[(role, s)]) >= 4 * NPER and float(np.std(z[(role, s)])) > 0:
                ps[role].append(psd(z[(role, s)], rate)[1])
    tmpl = {role: template(ps[role]) for role in ps}
    hs = (health_rules or {}).get("slots", {})
    out = {"version": VERSION, "record_schema": RECORD_SCHEMA, "rules": RULES, "session": session.run_id, "seal_sha256": session.seal_sha256,
           "template_slots": {r: len(ps[r]) for r in ps}, "health_rules": (health_rules or {}).get("version"), "slots": {}}
    for s in slots:
        meas = {role: (measure(z[(role, s)], rate, tmpl[role], p, raw[(role, s)]) if (role, s) in z else None)
                for role in ("RX-A", "RX-B")}
        health = {role: ((hs.get(str(s)) or {}).get(role) or {}).get("class") for role in ("RX-A", "RX-B")} if hs else {}
        sh = None
        if with_shared and ("RX-A", s) in z and ("RX-B", s) in z and s in tla and s in tlb:
            va, vb = valid("RX-A", s), valid("RX-B", s)
            coarse = 0
            try:
                coarse = int(round((_t_of(tla[s], va[0], rate) - _t_of(tlb[s], vb[0], rate)) * rate / 1e9))
            except (KeyError, TypeError):
                pass
            sh = shared_rf(z[("RX-A", s)], z[("RX-B", s)], rate, coarse)
        d = decide(meas, health, sh)
        d.update({"slot": s, "hz": (tla.get(s) or {}).get("requested_hz"), "health": health, "measurements": meas,
                  "shared_rf_record": sh})
        out["slots"][s] = d
    return out
