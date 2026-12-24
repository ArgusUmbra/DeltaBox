"""adjacent_channel_test/1 (M1.1): independent test of the adjacent-channel leakage explanation for one fragment.

Declared before use on any recorded data:
  For the fragment's recorded IQ (one receiver, the slot's valid bytes, entirely inside the IQ window): demodulate the
  channel centre and the channels at OFFSETS (+-200, +-400 kHz) of the SAME capture with the same demodulator (derived
  data).  Score = similarity.score(centre audio, offset audio), lag search +-2 ms around 0 (same samples).
  Null = centre audio of the fragment against offset-channel audio of OTHER fragments of the session (slot + d,
  d in +-5, +-10, +-20; same offset), pooled.
  Per receiver: SUPPORTED when some offset scores above the null 99th percentile; NOT SUPPORTED when every offset scores
  at or below the null median; UNKNOWN otherwise; INSUFFICIENT DATA without IQ.
  Per fragment: SUPPORTED when both receivers are SUPPORTED (leakage reaches both); NOT SUPPORTED when both are NOT
  SUPPORTED; INSUFFICIENT DATA when either receiver lacks IQ; UNKNOWN otherwise.
The relative power of each offset channel in the capture is reported descriptively; it is not part of the rule."""
import numpy as np

from . import fmref, similarity
from .select import rx_b_valid_bytes
from .validate_demod import runs_from_index

VERSION = "adjacent_channel_test/1"
OFFSETS = (-400_000, -200_000, 200_000, 400_000)
NULL_OFFSETS = (-20, -10, -5, 5, 10, 20)
SEARCH_MS = 2.0


def _bytes(session, role, slot, runs_a, tlb):
    if role == "RX-A":
        r = runs_a.get(slot)
        return (r[1], r[2]) if r else None
    return rx_b_valid_bytes(tlb, slot)


def _channel_audio(z, rate, off, p):
    if off:
        z = z * np.exp(-2j * np.pi * off * np.arange(len(z)) / rate)
    y = fmref.demod_complex(z, p)
    return y[p.warmup:]


def _band_power_db(z, rate, off):
    spec = np.abs(np.fft.fftshift(np.fft.fft(z))) ** 2
    f = np.fft.fftshift(np.fft.fftfreq(len(z), 1 / rate))
    return 10 * np.log10(max(float(spec[np.abs(f - off) <= 100_000].sum()), 1e-30))


def run(session, slots, offsets=OFFSETS):
    """{role: {slot: result}} for the requested slots (those with IQ), plus the pooled nulls"""
    p = fmref.FmParams.from_manifest(session.manifest)
    rate = p.in_rate
    fs = p.audio_rate
    offsets = tuple(o for o in offsets if abs(o) < rate / 2)        # the offset channel's centre lies inside the capture
    runs_a = {r[0]: r for r in runs_from_index(session.audio_index() or [])[0]}
    tlb = session.timeline("RX-B")
    out = {"version": VERSION, "offsets_hz": offsets, "roles": {}}
    for role in ("RX-A", "RX-B"):
        cache = {}

        def chans(s):
            if s not in cache:
                b = _bytes(session, role, s, runs_a, tlb)
                raw = session.iq_bytes(role, b[0], b[0] + ((b[1] - b[0]) & ~1)) if b else None
                if raw is None:
                    cache[s] = None
                else:
                    z = fmref.iq_to_complex(raw)
                    cache[s] = {"centre": _channel_audio(z, rate, 0, p),
                                "off": {o: _channel_audio(z, rate, o, p) for o in offsets},
                                "power_db": {str(o): _band_power_db(z, rate, o) - _band_power_db(z, rate, 0) for o in offsets}}
            return cache[s]

        null, null_max = [], []
        for s in slots:
            c = chans(s)
            if c is None:
                continue
            for d in NULL_OFFSETS:
                o_ = chans(s + d) if (s + d) in runs_a or role == "RX-B" else None
                if o_ is None:
                    continue
                pair = []
                for o in offsets:
                    sc, _, _ = similarity.score(c["centre"], o_["off"][o], fs, 0, search_ms=SEARCH_MS)
                    if sc is not None:
                        null.append(sc); pair.append(sc)
                if pair:
                    null_max.append(max(pair))
        null = np.array(sorted(null))
        null_max = np.array(sorted(null_max))
        p99 = float(np.percentile(null, 99)) if len(null) else None
        med = float(np.median(null)) if len(null) else None
        p99m = float(np.percentile(null_max, 99)) if len(null_max) else None
        medm = float(np.median(null_max)) if len(null_max) else None
        res = {}
        for s in slots:
            c = chans(s)
            if c is None:
                res[s] = {"status": "INSUFFICIENT DATA", "reason": "fragment valid bytes not inside the recorded IQ window"}
                continue
            scores = {}
            for o in offsets:
                sc, lag, env = similarity.score(c["centre"], c["off"][o], fs, 0, search_ms=SEARCH_MS)
                scores[str(o)] = {"score": sc, "lag": lag, "envelope_corr": env, "relative_power_db": c["power_db"][str(o)]}
            vals = [v["score"] for v in scores.values() if v["score"] is not None]
            if p99 is None or not vals:
                st, why = "UNKNOWN", "no null distribution or no scores"
            elif max(vals) > p99:
                best = max(scores, key=lambda k: scores[k]["score"] or -1)
                st, why = "SUPPORTED", f"centre audio corresponds to the channel at {int(best) / 1e3:+.0f} kHz in the same capture (above the null p99)"
            elif max(vals) <= med:
                st, why = "NOT SUPPORTED", "no offset channel scores above the null median"
            else:
                st, why = "UNKNOWN", "best offset score between the null median and the null p99"
            # adjacent_channel_test/1.1: the same statistic (best of the offsets) in the null as in the test
            if p99m is None or not vals:
                st11, why11 = "UNKNOWN", "no null distribution or no scores"
            elif max(vals) > p99m:
                st11, why11 = "SUPPORTED", "best offset score above the 99th percentile of the best-of-offsets null"
            elif max(vals) <= medm:
                st11, why11 = "NOT SUPPORTED", "best offset score at or below the median of the best-of-offsets null"
            else:
                st11, why11 = "UNKNOWN", "best offset score between the best-of-offsets null median and p99"
            res[s] = {"status": st, "reason": why, "scores": scores, "v1_1": {"status": st11, "reason": why11}}
        out["roles"][role] = {"null": {"n": int(len(null)), "median": med, "p99": p99},
                              "null_best_of_offsets": {"n": int(len(null_max)), "median": medm, "p99": p99m}, "slots": res}
    def combine(a, b):
        if "INSUFFICIENT DATA" in (a, b):
            return "INSUFFICIENT DATA"
        if a == b and a in ("SUPPORTED", "NOT SUPPORTED"):
            return a
        return "UNKNOWN"

    frag = {}
    for s in slots:
        ra, rb = out["roles"]["RX-A"]["slots"][s], out["roles"]["RX-B"]["slots"][s]
        a11 = (ra.get("v1_1") or {}).get("status", ra["status"]); b11 = (rb.get("v1_1") or {}).get("status", rb["status"])
        frag[s] = {"status": combine(ra["status"], rb["status"]), "per_receiver": {"RX-A": ra["status"], "RX-B": rb["status"]},
                   "v1_1": {"status": combine(a11, b11), "per_receiver": {"RX-A": a11, "RX-B": b11}}}
    out["fragments"] = frag
    out["versions"] = {"status": VERSION + " (as declared; best-of-offsets compared with a single-offset null: biased "
                                          "towards SUPPORTED/UNKNOWN, kept unchanged)",
                       "v1_1": "adjacent_channel_test/1.1 (declared 2026-11-12 after adj/1 ran, before adj/1.1 ran: the null "
                               "uses the same best-of-offsets statistic; thresholds unchanged: p99 / median)"}
    out["note"] = "derived channels (shifted captures) are analysis data only; no source location is inferred"
    return out


# ---------------------------------------------------------------------------------------- adjacent_channel_test/2
VERSION_2 = "adjacent_channel_test/2.1"
SOURCE_DB = 10.0              # a neighbour can only be a source if its band is >= 10 dB over the capture floor (bes_rules/1)
LEVELS_DB = (-15.0, -10.0, -6.0, -3.0, 0.0, 3.0)
REQUIRED_LEVEL_DB = -6.0      # leak power relative to the rest of the centre band that the explanation would need
MIN_POWER = 0.8
DEFINITION_2 = (
    "adjacent_channel_test/2 (declared 2026-11-12 after adj/1.1 ran on the D1+D3 VPR, before adj/2 ran on any "
    "recorded data).  Statistic T: the best of the four offset scores (centre audio vs the +-200 / +-400 kHz channel "
    "audio of the same capture, lag search +-2 ms), as adj/1.1.  Null: fragment-specific; the same fragment's centre "
    "audio against the four offset channels of every other slot in the set more than 2 slots away (nearer slots' "
    "offsets share its RF), best of four (same statistic, same number of comparisons, same lag search).  Source: an "
    "offset band >= 10 dB over the capture's median floor (a declared scope criterion: leakage from weaker neighbours "
    "is not tested; see amendment 2 for the filter attenuation that applies); the source condition is checked first "
    "(amended before adj/2 ran on recorded data: on synthetic data a source-free slot exceeded its small-sample null "
    "p99 by chance).  "
    "Power: every slot with a source gets its strongest source moved onto its own centre at each level in LEVELS_DB "
    "(relative to the centre band power), and is 'detected' when T exceeds that slot's null p99; power(L) = detected "
    "fraction.  Per receiver: NOT SUPPORTED when no source exists; otherwise SUPPORTED when T > null p99; NOT "
    "SUPPORTED when power(REQUIRED_LEVEL_DB) >= 0.8 AND this fragment's own injection at that level was detected (so "
    "leakage that strong would have been found here); UNKNOWN otherwise (insufficient power); INSUFFICIENT DATA "
    "without IQ.  Per fragment: as adj/1.  A NOT SUPPORTED only says that audio leakage at or above the required "
    "level is disfavoured; weaker leakage is untested.")
AMENDMENTS_2 = (
    "amendment 1 (2026-11-12, after adj/2 ran on the D1+D3 VPR; version /2.1): 'more than 2 slots away' was implemented "
    "as slot-number distance.  The 100-slot window is discontinuous in frequency twice (slot 149 = 97.9 MHz lies "
    "next to slot 50 = 98.1 MHz; slots 99 = 107.9 MHz and 100 = 88.1 MHz are 19.8 MHz apart), so nulls of the "
    "wrap-edge slots included slots whose offset channels share their RF, and slots 98-101 excluded unrelated "
    "slots.  A null slot is "
    "now excluded when its tuned frequency (timeline requested_hz) lies within NEAR_HZ = max |offset| (400 kHz) of the "
    "fragment's, or is unknown; this equals the declared rule wherever frequency is linear in slot number.  The "
    "/2 results are kept for comparison.",
    "amendment 2 (2026-11-12, wording only; no computation changes): the declared text said a neighbour weaker than "
    "10 dB 'after the channel filter's >= 45 dB core attenuation, lies far below the channel noise'.  That is not "
    "supported.  The app's 31-tap channel filter (fmref h1, 1.024 MS/s) attenuates a +-200 kHz neighbour's +-90 kHz "
    "band by only 9.3 dB at its inner edge (110 kHz), 26.8 dB at 140 kHz (inner edge of its +-60 kHz core) and "
    ">= 50.4 dB from 156 to 290 kHz (worst sidelobe); a +-400 kHz neighbour's band (310-490 kHz) by >= 69.5 dB.  "
    "The 10 dB source criterion is therefore a declared scope limit, not a consequence of the filter: leakage from "
    "neighbours under 10 dB is untested.",
)
NEAR_HZ = max(abs(o) for o in OFFSETS)


def _null_slots(s, slots, hz):
    """slots usable in s's null: tuned more than NEAR_HZ away from s (frequency, not slot number; amendment 1)"""
    f = hz.get(s)
    if f is None:
        return []
    return [t for t in slots if t != s and hz.get(t) is not None and abs(hz[t] - f) > NEAR_HZ]


def _source_db(z, rate, off, half=90_000):
    spec = np.abs(np.fft.fft(z)) ** 2
    f = np.fft.fftfreq(len(z), 1 / rate)
    return float(10 * np.log10(spec[np.abs(f - off) <= half].mean() / np.median(spec)))


def _inject(z, rate, off, level_db, half=90_000):
    """the capture with its band at `off` copied onto the channel centre at level_db relative to the centre band power"""
    Z = np.fft.fft(z)
    f = np.fft.fftfreq(len(z), 1 / rate)
    nb = np.fft.ifft(np.where(np.abs(f - off) <= half, Z, 0)) * np.exp(-2j * np.pi * off * np.arange(len(z)) / rate)
    pc = np.mean(np.abs(np.fft.ifft(np.where(np.abs(f) <= half, Z, 0))) ** 2)
    pn = np.mean(np.abs(nb) ** 2)
    return z + nb * np.sqrt(10 ** (level_db / 10) * pc / pn)


def _best(cb, offs, w):
    """max over offsets and lags |lag| <= w of similarity.score's statistic, on pre-banded audio: (A, |A|) pairs"""
    A, na = cb
    best = None
    for B, nb in offs:
        if na == 0 or nb == 0:
            continue
        for lag in range(-w, w + 1):
            if lag >= 0:
                n = min(len(A) - lag, len(B)); v = float(np.dot(A[lag:lag + n], B[:n]))
            else:
                n = min(len(A), len(B) + lag); v = float(np.dot(A[:n], B[-lag:-lag + n]))
            v /= na * nb
            if best is None or v > best:
                best = v
    return best


def run_v2(session, slots, offsets=OFFSETS, required_level_db=REQUIRED_LEVEL_DB, levels=LEVELS_DB):
    """adjacent_channel_test/2 for the requested slots (see DEFINITION_2)"""
    p = fmref.FmParams.from_manifest(session.manifest)
    rate, fs = p.in_rate, p.audio_rate
    w = int(SEARCH_MS * fs / 1000)
    offsets = tuple(o for o in offsets if abs(o) < rate / 2)
    levels = tuple(sorted(set(levels) | {required_level_db}))
    runs_a = {r[0]: r for r in runs_from_index(session.audio_index() or [])[0]}
    tlb = session.timeline("RX-B")

    def banded(y):
        B = similarity.band(y, fs)
        return B, float(np.linalg.norm(B))

    out = {"version": VERSION_2, "definition": DEFINITION_2, "amendments": AMENDMENTS_2, "near_hz": NEAR_HZ,
           "offsets_hz": offsets, "required_level_db": required_level_db, "levels_db": levels, "min_power": MIN_POWER,
           "lag_search_ms": SEARCH_MS, "roles": {}}
    for role in ("RX-A", "RX-B"):
        tl = session.timeline(role) or {}
        hz = {s: (tl.get(s) or {}).get("requested_hz") for s in slots}
        data = {}
        for s in slots:
            b = _bytes(session, role, s, runs_a, tlb)
            raw = session.iq_bytes(role, b[0], b[0] + ((b[1] - b[0]) & ~1)) if b else None
            if raw is None:
                continue
            z = fmref.iq_to_complex(raw)
            data[s] = {"z": z, "centre": banded(_channel_audio(z, rate, 0, p)),
                       "off": [banded(_channel_audio(z, rate, o, p)) for o in offsets],
                       "source_db": {o: _source_db(z, rate, o) for o in offsets}}
        res = {}
        for s, d in data.items():
            null = np.array([x for x in (_best(d["centre"], data[t]["off"], w) for t in _null_slots(s, list(data), hz)) if x is not None])
            d["p99"] = float(np.percentile(null, 99)) if len(null) else None
            d["null"] = {"n": int(len(null)), "median": float(np.median(null)) if len(null) else None, "p99": d["p99"]}
            d["T"] = _best(d["centre"], d["off"], w)
            src = [o for o in offsets if d["source_db"][o] >= SOURCE_DB]
            d["sources"] = src
            d["detected"] = {}
            if src and d["p99"] is not None:
                o = max(src, key=lambda x: d["source_db"][x])
                for L in levels:
                    t_inj = _best(banded(_channel_audio(_inject(d["z"], rate, o, L), rate, 0, p)), d["off"], w)
                    d["detected"][L] = bool(t_inj is not None and t_inj > d["p99"])
        power = {}
        for L in levels:
            det = [d["detected"][L] for d in data.values() if L in d["detected"]]
            power[L] = {"n": len(det), "power": float(np.mean(det)) if det else None}
        for s in slots:
            d = data.get(s)
            if d is None:
                res[s] = {"status": "INSUFFICIENT DATA", "reason": "fragment valid bytes not inside the recorded IQ window"}
                continue
            pw = power[required_level_db]["power"]
            base = {"T": d["T"], "null": d["null"], "sources_hz": d["sources"],
                    "source_db": {str(o): round(v, 2) for o, v in d["source_db"].items()},
                    "own_injection_detected": {str(L): v for L, v in d["detected"].items()},
                    "power_at_required_level": pw, "n_comparisons_per_value": len(offsets) * (2 * w + 1)}
            if not d["sources"]:          # checked first: without a source a high score is chance, never leakage
                st, why = "NOT SUPPORTED", f"no neighbouring emission >= {SOURCE_DB} dB over the capture floor: no leakage source"
            elif d["T"] is None or d["p99"] is None:
                st, why = "UNKNOWN", "no null distribution or no score"
            elif d["T"] > d["p99"]:
                st, why = "SUPPORTED", "best offset score above this fragment's best-of-offsets null p99"
            elif pw is not None and pw >= MIN_POWER and d["detected"].get(required_level_db):
                st, why = "NOT SUPPORTED", (f"leakage at {required_level_db} dB would have been detected (population power {pw:.2f}, "
                                            f"detected in this fragment's own injection), and the observed score is at or below the null p99")
            else:
                st, why = "UNKNOWN", (f"insufficient power at {required_level_db} dB (population power {pw}, own injection "
                                      f"{'detected' if d['detected'].get(required_level_db) else 'not detected'})")
            res[s] = dict(base, status=st, reason=why)
        out["roles"][role] = {"power_curve": {str(L): v for L, v in power.items()}, "slots": res}

    def combine(a, b):
        if "INSUFFICIENT DATA" in (a, b):
            return "INSUFFICIENT DATA"
        return a if a == b and a in ("SUPPORTED", "NOT SUPPORTED") else "UNKNOWN"
    out["fragments"] = {s: {"status": combine(out["roles"]["RX-A"]["slots"][s]["status"], out["roles"]["RX-B"]["slots"][s]["status"]),
                            "per_receiver": {r: out["roles"][r]["slots"][s]["status"] for r in ("RX-A", "RX-B")}} for s in slots}
    out["interpretation_limits"] = [
        "tests audio leakage of a neighbouring channel's programme only; in-band emissions of a neighbour (e.g. digital "
        "sidebands), co-channel signals and front-end products are other explanations, tested elsewhere",
        "NOT SUPPORTED never raises any unusualness measure; it only removes one ordinary explanation",
        "timing: same capture for centre and offsets (no inter-receiver timing); lag search +-2 ms covers filter delays"]
    return out
