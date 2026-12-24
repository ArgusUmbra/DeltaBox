"""Offline spectral observations of hybrid sweep v2 runs (Phase 008P; schema deltabox.sweep.spectral_obs/1).

Reads a COMPLETED v2 run directory and its attribution_v2 output directory (never modifies either; every input
file is hashed before and after) and writes, to a NEW output directory:
  spectral_obs_v1.jsonl       exactly one record per SCHEDULED slot (windows.json order), hash-chained
                              (each record carries the sha256 of the previous record's canonical JSON)
  spectral_obs_summary.json   counts per quality state, input hashes, processor identity, parameters, chain head

Quality states (precedence top to bottom; only the last three carry a measurement):
  NOT_EXECUTED          scheduled but no executed slot (engine abort)
  RETUNE_FAILED         no driver-OK retune for the window
  CONTRADICTED          RF evidence shows another tuning (window or slot level)
  DATA_UNAVAILABLE      no sample span, attribution DATA_UNAVAILABLE, or the IQ file ends inside the span
  RECEIVER_FLOOR        receiver health not SIGNAL / LIVE_QUIET (ADC floor)
  SAMPLE_LOSS           attribution flagged an upstream sample discontinuity in the slot
  INVALID_SLOT          attribution did not validate the slot (readiness, timing, settle, switch guard)
  DC_CONTAMINATED       valid, but the slot is the window centre (offset 0): the RTL DC / IQ-imbalance spike lies
                        inside the channel; measured, flagged, never baseline material
  MEASURED_UNVERIFIED   valid, frequency UNCONFIRMED (driver readback only): measured, frequency.verified False
  MEASURED_VERIFIED     valid, frequency CONFIRMED, not DC
The attribution's own states and audio decision are copied unchanged; nothing here re-judges a sweep.

Measurements (relative, NOT calibrated; never from audio): 8-bit IQ x = (u8 - 127.5) / 127.5 over the slot's own
sample span (events_v2 rf_sample_start/end), whole 1024-point Hann frames, float32 arithmetic (as the 008O probe;
ample for 8-bit data), frame power normalised so that a complex tone of amplitude 127.5 is 0 dBFS.
  channel_dbfs          power within +-75 kHz of the slot frequency (bins summed / ENBW 1.5 bins)
  floor_dbfs_hz         10th percentile of the mean PSD over |f| in 3 kHz .. 0.4 rate, per Hz: a spectral floor of
                        the observed band, NOT thermal noise
  occupancy             fraction of band / channel bins whose mean PSD exceeds that floor by OCCUPANCY_MARGIN_DB
                        (a descriptive parameter, not a detection threshold)
  peak_over_floor_db    strongest channel bin over the floor bin level
  ci68_halfwidth_db     frame bootstrap (BOOT_N resamples, seed derived from the slot sequence number)
Usage: python -m deltabox.sweep.spectral_obs RUN_DIR ATTRIBUTION_DIR OUT_DIR [--wrapper-record JSON] [--setup-id ID]"""
import argparse
import hashlib
import json
import os

import numpy as np

from . import health as HE

SCHEMA = "deltabox.sweep.spectral_obs/1"
VERSION = "1.0.0"
NFFT = 1024
ENBW_BINS = 1.5                      # Hann
CHANNEL_HALF_HZ = 75_000
BAND_INNER_HZ = 3_000                # the DC bin and its neighbours are outside the floor band
BAND_FRACTION = 0.4                  # |f| < 0.4 rate: inside the RTL2832 decimation passband
FLOOR_QUANTILE = 10
OCCUPANCY_MARGIN_DB = 10.0
BOOT_N, BOOT_SEED = 200, 8_000_000
LIVE_HEALTH = ("SIGNAL", "LIVE_QUIET")
MEASURED = ("DC_CONTAMINATED", "MEASURED_UNVERIFIED", "MEASURED_VERIFIED")
QUALITY_STATES = ("NOT_EXECUTED", "RETUNE_FAILED", "CONTRADICTED", "DATA_UNAVAILABLE", "RECEIVER_FLOOR",
                  "SAMPLE_LOSS", "INVALID_SLOT") + MEASURED
RUN_FILES = ("run_v2.json", "slots_v2.jsonl", "windows.json")
ATTR_FILES = ("events_v2.jsonl", "windows_v2.json", "attribution_summary.json")


class IncompatibleInput(Exception):
    """The inputs are not a completed, consistent v2 run plus its attribution: nothing is written."""


def sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def canonical(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str)


def _jl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def _load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------------------------- measurement (pure)
def frame_power(raw_u8):
    """Per-frame normalised power spectra (frames x NFFT, fftshifted) or None if less than one whole frame."""
    a = np.asarray(raw_u8, np.uint8).astype(np.float32) - 127.5
    x = (a[0::2] + 1j * a[1::2]) / 127.5
    m = len(x) // NFFT
    if m < 1:
        return None
    w = np.hanning(NFFT)
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * NFFT].reshape(m, NFFT) * w, axis=1), axes=1)) ** 2
    return s / (np.sum(w) ** 2)


def _db(v):
    return float(10 * np.log10(v))


def measure(raw_u8, offset_hz, rate, seed):
    """Relative spectral measurements of one slot's IQ; None if it holds no whole FFT frame."""
    s = frame_power(raw_u8)
    if s is None:
        return None
    f = np.fft.fftshift(np.fft.fftfreq(NFFT, 1 / rate))
    band = (np.abs(f) > BAND_INNER_HZ) & (np.abs(f) < BAND_FRACTION * rate)
    ch = np.abs(f - offset_hz) <= CHANNEL_HALF_HZ
    per_hz = ENBW_BINS * rate / NFFT
    tot = s[:, ch].sum(1) / ENBW_BINS
    mean = s.mean(0)
    floor_bin = np.percentile(mean[band], FLOOR_QUANTILE)
    rng = np.random.default_rng(BOOT_SEED + int(seed))
    bc, bf = [], []
    for _ in range(BOOT_N):
        i = rng.integers(0, len(s), len(s))
        bc.append(_db(tot[i].mean()))
        bf.append(_db(np.percentile(s[i].mean(0)[band], FLOOR_QUANTILE) / per_hz))
    hw = lambda b: float((np.percentile(b, 84) - np.percentile(b, 16)) / 2)
    over = mean > floor_bin * 10 ** (OCCUPANCY_MARGIN_DB / 10)
    return {"frames": int(len(s)),
            "channel_dbfs": {"value": _db(tot.mean()), "ci68_halfwidth_db": hw(bc), "bandwidth_hz": 2 * CHANNEL_HALF_HZ,
                             "unit": "dBFS (0 dBFS = complex tone of amplitude 127.5 LSB)"},
            "floor_dbfs_hz": {"value": _db(floor_bin / per_hz), "ci68_halfwidth_db": hw(bf),
                              "method": f"p{FLOOR_QUANTILE} of mean-PSD bins, |f| {BAND_INNER_HZ}..{BAND_FRACTION} rate",
                              "unit": "dBFS/Hz"},
            "occupancy": {"band_fraction": float(over[band].mean()), "channel_fraction": float(over[ch].mean()),
                          "margin_db": OCCUPANCY_MARGIN_DB},
            "peak_over_floor_db": _db(mean[ch].max() / floor_bin)}


# ---------------------------------------------------------------------------------------------- classification (pure)
def quality(ev, win, iq_len):
    """(quality state, basis) for one executed slot from its attribution event and window record."""
    st = ev["frequency_state"]
    if st == "RETUNE_FAILED":
        return "RETUNE_FAILED", win.get("state_basis") or "no driver-OK retune"
    if st == "CONTRADICTED" or ev.get("slot_rf_status") == "RF_CONTRADICTED":
        return "CONTRADICTED", "RF evidence contradicts the requested tuning"
    if st == "DATA_UNAVAILABLE" or ev.get("rf_sample_start") is None or ev.get("rf_sample_end") is None:
        return "DATA_UNAVAILABLE", "no sample span for the slot"
    if 2 * ev["rf_sample_end"] > iq_len or ev["rf_sample_start"] < 0:
        return "DATA_UNAVAILABLE", "IQ file ends inside the slot's sample span (truncated)"
    if ev.get("receiver_health") not in LIVE_HEALTH:
        return "RECEIVER_FLOOR", f"receiver health {ev.get('receiver_health')}"
    if ev.get("discontinuity"):
        return "SAMPLE_LOSS", "upstream sample discontinuity inside the slot (attribution flag)"
    if not ev.get("audio_valid"):
        return "INVALID_SLOT", (f"attribution invalid: driver_ready={ev.get('driver_ready')}, "
                                f"timing={ev.get('timing_verdict')}, settle={ev.get('settle_status')}")
    if st not in ("CONFIRMED", "UNCONFIRMED"):
        raise IncompatibleInput(f"slot {ev['seq']}: audio-valid slot in state {st}")
    if ev["offset_hz"] == 0:
        return "DC_CONTAMINATED", "window-centre slot: DC / IQ-imbalance spike inside the channel"
    if st == "CONFIRMED":
        return "MEASURED_VERIFIED", "valid; frequency CONFIRMED by RF evidence (consistency with the request)"
    return "MEASURED_UNVERIFIED", "valid; frequency UNCONFIRMED (driver readback only)"


# ---------------------------------------------------------------------------------------------- inputs
def _inside(p, d):
    p, d = os.path.normcase(os.path.realpath(p)), os.path.normcase(os.path.realpath(d))
    return p == d or p.startswith(d + os.sep)


def load_inputs(run_dir, att_dir):
    for n in RUN_FILES:
        if not os.path.isfile(os.path.join(run_dir, n)):
            raise IncompatibleInput(f"not a v2 run: {n} missing")
    for n in ATTR_FILES:
        if not os.path.isfile(os.path.join(att_dir, n)):
            raise IncompatibleInput(f"attribution output incomplete: {n} missing")
    meta = _load(os.path.join(run_dir, "run_v2.json"))
    if meta.get("schema") != "deltabox.sweep.run/2":
        raise IncompatibleInput(f"unsupported run schema {meta.get('schema')!r}")
    S = _load(os.path.join(att_dir, "attribution_summary.json"))
    if S.get("format") != "v2":
        raise IncompatibleInput(f"attribution format {S.get('format')!r} is not v2")
    roles = meta["roles"]
    files = list(RUN_FILES) + [f"tuning_history_{r}.jsonl" for r in roles] + [f"timeline_{r}.npz" for r in roles] \
        + [f"iq_{r}.u8" for r in roles]
    for n in files:
        if not os.path.isfile(os.path.join(run_dir, n)):
            raise IncompatibleInput(f"run file missing: {n}")
    hashes = {"run": {n: sha_file(os.path.join(run_dir, n)) for n in files},
              "attribution": {n: sha_file(os.path.join(att_dir, n)) for n in ATTR_FILES}}
    man_p = os.path.join(run_dir, "manifest.json")
    manifest = None
    if os.path.isfile(man_p):
        manifest = _load(man_p)
        hashes["run"]["manifest.json"] = sha_file(man_p)
        for n, v in manifest.get("files", {}).items():
            if n in hashes["run"] and hashes["run"][n] != v["sha256"]:
                raise IncompatibleInput(f"{n} does not match the run manifest")
    events = _jl(os.path.join(att_dir, "events_v2.jsonl"))
    slots = _jl(os.path.join(run_dir, "slots_v2.jsonl"))
    if len(events) != len(slots) or S.get("executed_slots") != len(slots):
        raise IncompatibleInput("attribution events do not cover the run's executed slots")
    for e, s in zip(events, slots):
        if (e["seq"], e["requested_hz"], e["rx"], e["window"]) != (s["seq"], s["freq_hz"], s["rx"], s["window"]):
            raise IncompatibleInput(f"slot identity mismatch at seq {s['seq']}")
    wins = _load(os.path.join(run_dir, "windows.json"))
    sched = [(w["index"], f) for w in wins for f in w["positions"]]
    if meta.get("planned_slots") is not None and len(sched) != meta["planned_slots"]:
        raise IncompatibleInput("windows.json does not give the planned number of slots")
    for e in events:
        if e["seq"] >= len(sched) or sched[e["seq"]] != (e["window"], e["requested_hz"]):
            raise IncompatibleInput(f"executed slot {e['seq']} is not at its scheduled position")
    W = {w["window"]: w for w in _load(os.path.join(att_dir, "windows_v2.json"))}
    hist = {r: _jl(os.path.join(run_dir, f"tuning_history_{r}.jsonl")) for r in roles}
    tl = {}
    for r in roles:
        z = np.load(os.path.join(run_dir, f"timeline_{r}.npz"))
        tl[r] = (z["cb_bytes"], z["cb_time"])
    return {"meta": meta, "summary": S, "events": events, "sched": sched, "windows": W, "hist": hist, "tl": tl,
            "manifest": manifest, "hashes": hashes, "wins_plan": wins}


def _identity(I, wrapper, setup_id):
    roles = I["meta"]["roles"]
    port, source = {r: None for r in roles}, "not available"
    if wrapper and wrapper.get("ownership"):
        port = {r: (wrapper["ownership"].get(r) or {}).get("port_path") for r in roles}
        source = "wrapper record ownership"
    else:
        reg = os.path.join(os.path.dirname(__file__), "..", "..", "..", "configs", "devices.json")
        if os.path.isfile(reg):
            roles_map = _load(reg).get("roles", {})
            if any(r in roles_map for r in roles):
                port = {r: roles_map.get(r) for r in roles}
                source = f"registry configs/devices.json sha256 {sha_file(reg)}"
    man = I["manifest"] or {}
    return {"port_path": port, "port_path_source": source, "setup_id": setup_id,
            "driver_sha256": (man.get("dll") or {}).get("sha256"), "engine": man.get("engine"),
            "code_fingerprint": man.get("code_fingerprint")}


def config_key(rx, ident, gain, rate, dwell):
    k = {"rx": rx, "port_path": ident["port_path"].get(rx), "gain_tenth_db": gain, "setup_id": ident["setup_id"],
         "rate": rate, "nfft": NFFT, "window": "hann", "dwell_s": dwell, "driver_sha256": ident["driver_sha256"],
         "code_fingerprint": ident["code_fingerprint"], "processor": f"{SCHEMA}@{VERSION}"}
    complete = all(v is not None for v in k.values())
    return hashlib.sha256(canonical(k).encode()).hexdigest(), k, complete


# ---------------------------------------------------------------------------------------------- processing
def process(run_dir, att_dir, out_dir, wrapper_record=None, setup_id=None):
    if _inside(out_dir, run_dir) or _inside(out_dir, att_dir):
        raise IncompatibleInput("output directory must be outside the run and attribution directories")
    if os.path.exists(out_dir):
        raise IncompatibleInput(f"output directory exists: {out_dir}")
    I = load_inputs(run_dir, att_dir)
    wrapper = _load(wrapper_record) if wrapper_record else None
    meta, rate, dwell, roles = I["meta"], I["meta"]["rate"], I["meta"]["dwell"], I["meta"]["roles"]
    gains = meta.get("gains_tenth_db", {})
    ident = _identity(I, wrapper, setup_id)
    keys = {r: config_key(r, ident, gains.get(r), rate, dwell) for r in roles}
    iq = {r: np.memmap(os.path.join(run_dir, f"iq_{r}.u8"), np.uint8, "r") for r in roles}
    disc = I["summary"].get("discontinuities", {})
    proc_sha = sha_file(os.path.abspath(__file__))
    by_seq = {e["seq"]: e for e in I["events"]}
    utc = {"utc": None, "status": "NOT_RECORDED: the run has no perf_counter/UTC anchor",
           "run_utc_start": (wrapper or {}).get("utc_start"), "run_utc_end": (wrapper or {}).get("utc_end")}
    records, prev = [], None
    for seq, (k, f_hz) in enumerate(I["sched"]):
        e = by_seq.get(seq)
        win = I["windows"].get(k, {})
        rec = {"schema": SCHEMA, "processor": {"version": VERSION, "sha256": proc_sha}, "seq": seq,
               "window": k, "requested_hz": f_hz}
        if e is None:
            rec.update(quality="NOT_EXECUTED", quality_basis="scheduled slot not executed (run aborted or ended)",
                       executed=False, measurement=None, frequency={"state": None, "verified": False})
            rx = None
        else:
            rx = e["rx"]
            q, basis = quality(e, win, len(iq[rx]))
            hrows = [h for h in I["hist"][rx] if h["window"] == k]
            t0, t1 = e["t_start"], e["t_end"]
            steps = [d for d in disc.get(rx, []) if t0 - 0.010 <= d["t_host_after"] <= t1 + 0.010]
            cbt = I["tl"][rx][1]
            inside = cbt[(cbt >= t0) & (cbt <= t1)]
            rec.update(
                executed=True, pass_index=e.get("pass"), pos_index=e.get("pos_index"), rx=rx,
                port_path=ident["port_path"].get(rx), gain_tenth_db=gains.get(rx),
                center_hz=e["center_requested_hz"], offset_hz=e["offset_hz"],
                config_key=keys[rx][0], config_key_complete=keys[rx][2],
                timing={"t_start_perf_s": t0, "t_end_perf_s": t1, "sample_start": e["rf_sample_start"],
                        "sample_end": e["rf_sample_end"], **utc},
                frequency={"state": e["frequency_state"], "slot_rf_status": e.get("slot_rf_status"),
                           "state_basis": e.get("state_basis"), "readback_hz": e.get("readback_hz"),
                           "attributed_hz": e.get("attributed_hz"), "alias_risk": (win.get("rf") or {}).get("alias_risk"),
                           "verified": e["frequency_state"] == "CONFIRMED" and e.get("slot_rf_status") != "RF_CONTRADICTED"},
                retune={"attempts": len(hrows), "outcomes": [h["outcome"] for h in hrows],
                        "recovered_by_retry": len(hrows) > 1 and hrows[-1]["outcome"] in ("OK", "OK_WARN"),
                        "api_ms_max": max((h["api_ms"] for h in hrows if h.get("api_ms") is not None), default=None),
                        "driver_ready": e.get("driver_ready")},
                sample_loss={"discontinuity": bool(e.get("discontinuity")), "steps_ms": [d["ms"] for d in steps],
                             "callback_gap_max_ms": float(np.diff(inside).max() * 1e3) if len(inside) > 1 else None},
                receiver_health={"class": e.get("receiver_health"), "window_stats": win.get("stats")},
                attribution={"audio_valid": e.get("audio_valid"), "timing_verdict": e.get("timing_verdict"),
                             "settle_status": e.get("settle_status")},
                quality=q, quality_basis=basis, measurement=None)
            if q in MEASURED:
                seg = iq[rx][2 * e["rf_sample_start"]:2 * e["rf_sample_end"]]
                m = measure(seg, e["offset_hz"], rate, seq)
                if m is None:
                    rec.update(quality="DATA_UNAVAILABLE", quality_basis="slot span holds no whole FFT frame")
                else:
                    st = HE.raw_stats(seg)
                    rec["receiver_health"]["slot_adc"] = {k2: st[k2] for k2 in ("rms", "clip_frac", "mid_pct", "unique_values")}
                    rec["measurement"] = m
        rec["prev_record_sha256"] = prev
        prev = hashlib.sha256(canonical(rec).encode()).hexdigest()
        records.append(rec)
    after = load_inputs(run_dir, att_dir)["hashes"]
    if after != I["hashes"]:
        raise IncompatibleInput("inputs changed during processing")
    os.makedirs(out_dir, exist_ok=False)
    with open(os.path.join(out_dir, "spectral_obs_v1.jsonl"), "x", encoding="utf-8", newline="\n") as fo:
        for r in records:
            fo.write(canonical(r) + "\n")
    counts = {q: sum(r["quality"] == q for r in records) for q in QUALITY_STATES}
    summary = {"schema": SCHEMA, "processor": {"module": "deltabox.sweep.spectral_obs", "version": VERSION,
                                                "sha256": proc_sha},
               "parameters": {"nfft": NFFT, "window": "hann", "enbw_bins": ENBW_BINS, "channel_half_hz": CHANNEL_HALF_HZ,
                              "band_hz": [BAND_INNER_HZ, BAND_FRACTION * rate], "floor_quantile": FLOOR_QUANTILE,
                              "occupancy_margin_db": OCCUPANCY_MARGIN_DB, "boot_n": BOOT_N, "boot_seed_base": BOOT_SEED,
                              "arithmetic": "float32 frames, as the 008O probe"},
               "run_dir_name": os.path.basename(os.path.normpath(run_dir)), "rate": rate, "dwell_s": dwell,
               "roles": roles, "gains_tenth_db": gains, "identity": ident,
               "config_keys": {r: {"sha256": v[0], "fields": v[1], "complete": v[2]} for r, v in keys.items()},
               "inputs_sha256": I["hashes"], "inputs_unchanged": True,
               "scheduled_slots": len(I["sched"]), "records": len(records), "quality_counts": counts,
               "verified_frequency_records": sum(r["frequency"]["verified"] for r in records),
               "chain_head_sha256": prev}
    with open(os.path.join(out_dir, "spectral_obs_summary.json"), "x", encoding="utf-8", newline="\n") as fo:
        json.dump(summary, fo, indent=1, sort_keys=True)
    return summary, records


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir")
    ap.add_argument("attribution_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--wrapper-record")
    ap.add_argument("--setup-id")
    a = ap.parse_args(argv)
    s, _ = process(a.run_dir, a.attribution_dir, a.out_dir, a.wrapper_record, a.setup_id)
    print(json.dumps({k: s[k] for k in ("records", "scheduled_slots", "quality_counts", "verified_frequency_records",
                                        "chain_head_sha256")}, indent=1))


if __name__ == "__main__":
    main()
