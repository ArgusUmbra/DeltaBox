"""Phase 4 Task 003C: analysis of the controlled RF source-isolation captures (T0-T3).

Separate, explicitly labelled CONTROL path.  The 003B quality gates and model are not changed and are not applied to
terminated inputs:
  * every 003C capture passes the CONTROL GATE (integrity, settings vs the frozen protocol, ADC-floor state);
  * every channel of every capture gets the receiver-null spectral analysis (dsp/rxnull: absolute dBFS/Hz scale,
    lines and their persistence, the preselected +26-27 kHz band B26, station-band leakage);
  * T2 and T3 only (both inputs on antennas): the unchanged 003B delay-Doppler and spectral pipeline with its frozen
    calibration (suppression, labels, negative-delay mirror controls, the 003B B26 band features);
  * the predeclared comparisons A-D of the protocol, each with its evidence.
Terminated-input captures never reach the delay-Doppler classifier; nothing produced here is a detection.

Inputs are only read (hashes checked against each manifest first).  Every analysis writes a NEW directory
results/processed/phase4_task003c/analysis_<timestamp>/ (control_analysis.json, control_spectra.npz, report, figures).
"""
import datetime as dt
import json
import os

import numpy as np

from ..capture import dualfile as DF
from ..control import protocol as PR
from ..dsp import rxnull as R
from ..provenance.runs import PROCESSED, RAW, code_fingerprint

OUT = os.path.join(PROCESSED, "phase4_task003c")
VERSION = "control_003c/1.1"              # 1.1: CPI-gate accounting; INSUFFICIENT_CPIS also for zero CPIs
TAG = {"control": "MEASURED - RECEIVER CONTROL (terminated input): not a passive-radar measurement; no detections",
       "antenna": "MEASURED - antenna-connected; spectral observations only, no physical target labels",
       "synthetic": "SYNTHETIC TEST FIXTURE - not a physical observation"}


def _j(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o))


# ===================================================================== discovery and control gate
def discover(p, raw_root=RAW):
    """Every run directory whose manifest declares this protocol (finalized or not), in run-id order."""
    out = []
    if not os.path.isdir(raw_root):
        return out
    for rid in sorted(os.listdir(raw_root)):
        mp = os.path.join(raw_root, rid, "manifest.json")
        if not os.path.isfile(mp):
            continue
        try:
            with open(mp) as f:
                man = json.load(f)
        except (OSError, ValueError):
            out.append({"run_id": rid, "config_id": None, "manifest": None})
            continue
        exp = (man.get("config") or {}).get("control_experiment") or {}
        if exp.get("protocol_id") == p["protocol_id"]:
            out.append({"run_id": rid, "config_id": exp.get("config_id"), "manifest": man})
    return out


def gate(p, rid, cid, raw_root=RAW, manifest=None):
    """Control gate of one capture: status VALID / INVALID, reasons, warnings and the compact verification."""
    d = os.path.join(raw_root, rid)
    reasons, warns = [], []
    out = {"run_id": rid, "config_id": cid, "status": "INVALID", "reasons": reasons, "warnings": warns}
    try:
        man = manifest or json.load(open(os.path.join(d, "manifest.json")))
    except (OSError, ValueError) as e:
        reasons.append(f"manifest unreadable: {e}")
        return out
    out["simulated"] = bool(man.get("simulated"))
    if not man.get("finished") or not man.get("files"):
        reasons.append("run not finalized (interrupted or failed before the end of the capture); kept, not analysed")
        return out
    if man.get("aborted"):
        reasons.append(f"capture aborted: {man['aborted']}")
        return out
    exp = (man.get("config") or {}).get("control_experiment") or {}
    if exp.get("protocol_sha256") != p["_sha256"]:
        reasons.append("protocol file changed since this capture (hash differs)")
    gone = [fn for fn in ("capture.json", "iq_ref.u8", "iq_surv.u8", "buffers_ref.csv", "buffers_surv.csv")
            if not os.path.isfile(os.path.join(d, fn))]
    if gone:
        reasons.append(", ".join(f"{fn} missing" for fn in gone))
        return out
    try:
        meta, _ = DF.load_capture(d)
    except (OSError, ValueError, KeyError) as e:
        reasons.append(f"capture.json unreadable: {e}")
        return out
    cap_inputs = {s["label"]: s.get("input") for s in meta["streams"]}
    reasons += PR.config_mismatches(p, cid, man.get("config") or {}, cap_inputs)
    for fn in ("live_sync.json", "live_sync_rows.jsonl"):
        rec = man["files"].get(fn)
        if rec is None:
            if p["capture"].get("live_monitor"):
                warns.append(f"{fn} missing (live monitor output)")
        elif DF.sha256_file(os.path.join(d, fn)) != rec["sha256"]:
            reasons.append(f"{fn}: SHA-256 differs from the manifest")
    if meta.get("recording_status") != "complete":
        reasons.append(f"recording {meta.get('recording_status')}")
    if meta.get("early_stop"):
        reasons.append(f"capture stopped early: {meta.get('early_stop_reason') or meta['early_stop']}")
    g = p["control_gate"]
    ver = {}
    for s in meta["streams"]:
        lb = s["label"]
        if not os.path.isfile(os.path.join(d, f"iq_{lb}.u8")):
            reasons.append(f"iq_{lb}.u8 missing")
            continue
        v = DF.verify_stream(d, s, s["sample_rate"], s["station_offset_hz"], s["buf_len"], manifest_files=man["files"])
        sm = v.get("summary", {})
        rec = s.get("recording") or {}
        ok_hash = v.get("sha256_matches_manifest") and v.get("size_matches_manifest")
        if not ok_hash:
            reasons.append(f"iq_{lb}.u8: SHA-256 or size differs from the manifest")
        if rec.get("mode") == "stream" and rec.get("sha256_streamed") != v["sha256"]:
            reasons.append(f"iq_{lb}.u8: differs from the hash taken while writing")
        if not (v["complete_iq_pairs"] and v["file_matches_table"] and v["table_contiguous"]):
            reasons.append(f"iq_{lb}.u8: file does not match its buffer table")
        dur = v["samples"] / s["sample_rate"]
        if dur < g["min_duration_s"]:
            reasons.append(f"{lb}: {dur:.1f} s recorded < {g['min_duration_s']:g} s")
        low = PR.low_input_policy(p, cid, lb) if cid in p["configurations"] else None     # protocol /2, terminated only
        low_input = None
        if low is not None:
            low_input = low_input_segments(v.get("segments", []), low)
            if low_input["invalid_segments"]:
                reasons.append(f"{lb}: {len(low_input['invalid_segments'])} segment(s) of the terminated input fail "
                               f"sample validity ({', '.join(sorted(low_input['failed_conditions']))})")
            if sm.get("pinned_segments", 0):
                warns.append(f"{lb}: {sm['pinned_segments']} of {len(v['segments'])} segment(s) at the ADC floor: "
                             f"{low['classification']} on a terminated input ({low['protocol_id']} rule; "
                             f"deaf state not excluded)")
        elif sm.get("pinned_segments", 0):
            reasons.append(f"{lb}: {sm['pinned_segments']} segment(s) pinned at the ADC floor (deaf state)")
        if sm.get("clip_frac_max", 0) > g["max_clip_fraction"]:
            warns.append(f"{lb}: clip fraction up to {sm['clip_frac_max']:.4f}")
        si = len(v["timing"].get("suspected_interruptions", []))
        if si:
            warns.append(f"{lb}: {si} suspected USB interruption(s) (host timing)")
        ver[lb] = {"sha256": v["sha256"], "sha256_matches_manifest": v.get("sha256_matches_manifest"),
                   "sha256_matches_streamed": rec.get("sha256_streamed") == v["sha256"] if rec.get("mode") == "stream"
                   else None, "bytes": v["file_bytes"], "duration_s": dur,
                   "suspected_interruptions": si, "rms_min": sm.get("rms_min"), "rms_max": sm.get("rms_max"),
                   "clip_frac_max": sm.get("clip_frac_max"), "pinned_segments": sm.get("pinned_segments"),
                   "carrier_db_min": sm.get("carrier_db_min"),
                   "precheck_health": (s.get("precheck") or {}).get("health"), "input": s.get("input"),
                   "precheck_low_input_exception": (s.get("precheck") or {}).get("terminated_input_exception"),
                   "low_input": low_input,
                   "signal_class": ("ANTENNA_SIGNAL" if low is None else
                                    low["classification"] if sm.get("pinned_segments", 0) else "TERMINATED_INPUT")}
    warm = meta.get("warmup") or {}
    cfgw = (man.get("config") or {}).get("warmup_s")
    if cfgw != p["capture"]["warmup_s"]:
        warns.append(f"warm-up {cfgw} s (protocol {p['capture']['warmup_s']:g} s)")
    if warm and not warm.get("ok", True):
        warns.append("warm-up reported a stream problem")
    out["verification"] = ver
    out["capture"] = {"started_wall": meta.get("started_wall"), "warmup_s": cfgw, "warmup_ok": warm.get("ok"),
                      "first_callback_skew_ms": meta.get("first_callback_skew_ms"),
                      "code_fingerprint": man.get("code_fingerprint"), "session": exp.get("session"),
                      "operator_notes": exp.get("operator_notes"), "connections": exp.get("connections"),
                      "setup_revision": (exp.get("setup") or {}).get("revision"),
                      "receivers": {s["label"]: {"role": s["role"], "usb_port_path": s["usb_port_path"],
                                                 "serial": (s.get("device_info") or {}).get("serial"),
                                                 "tuner": (s.get("device_info") or {}).get("tuner"),
                                                 "gain_tenth_db": (s.get("configured") or {}).get("gain_tenth_db"),
                                                 "center_freq_hz": s.get("center_freq_hz"), "sample_rate": s.get("sample_rate"),
                                                 "tuner_agc": s.get("tuner_agc"), "rtl_agc": s.get("rtl_agc"),
                                                 "input": s.get("input")} for s in meta["streams"]}}
    out["status"] = "INVALID" if reasons else "VALID"
    return out


def low_input_segments(segs, low):
    """Protocol /2 terminated-input rule over the 1 s segments of one recording: every segment must pass the
    sample-validity conditions; pinned segments are then counted as the expected low input level, not as failures."""
    mid, off = low["midscale_lsb"], low["max_mean_offset_lsb"]
    bad, failed = [], set()
    for k, s in enumerate(segs):
        f = [n for n, ok in (("unique_values", s["unique_values"] >= low["min_unique_values"]),
                             ("clip_frac", s["clip_frac"] <= low["max_clip_fraction"]),
                             ("mean_i", abs(s["mean_i"] - mid) <= off), ("mean_q", abs(s["mean_q"] - mid) <= off))
             if not ok]
        if f:
            bad.append({"segment": k, "start_sample": s.get("start_sample"), "failed": f, "pinned": s["pinned"],
                        "unique_values": s["unique_values"], "clip_frac": s["clip_frac"], "mean_i": s["mean_i"],
                        "mean_q": s["mean_q"]})
            failed.update(f)
    return {"protocol_id": low["protocol_id"], "classification": low["classification"],
            "segments": len(segs), "pinned_segments": sum(1 for s in segs if s["pinned"]),
            "invalid_segments": bad, "failed_conditions": sorted(failed),
            "exception_applied": not bad and any(s["pinned"] for s in segs),
            "deaf_state_excluded": False, "healthy_antenna_signal": False,
            "rule": {k: low[k] for k in PR.LOW_INPUT_KEYS}}


def select_primary(found, gates):
    """Per configuration: first VALID capture (run-id order) is primary; the rest are repeats or invalid."""
    prim = {}
    for x in found:
        g = gates[x["run_id"]]
        cid = x["config_id"]
        if g["status"] == "VALID" and cid in PR.CONFIG_IDS and cid not in prim:
            prim[cid] = x["run_id"]
            g["role"] = "primary"
        else:
            g["role"] = "repeat" if g["status"] == "VALID" else "excluded"
    return prim


# ===================================================================== per-capture measurements
def longest_valid_run(rows):
    """Longest stretch of consecutive blocks (contiguous on the block grid) that each pass the 003B per-block
    check dsp/cpi.block_ok - the quantity a CPI plus its guard blocks needs.  Skipped blocks advance the block
    index k (CausalSync.skip_to), so consecutive k is consecutive on the grid."""
    from ..dsp.cpi import block_ok
    best = cur = 0
    prev = None
    for r in sorted(rows, key=lambda x: int(x["k"])):
        k = int(r["k"])
        cur = (cur + 1 if cur and k == prev + 1 else 1) if block_ok(r) else 0
        best = max(best, cur)
        prev = k
    return best


def sync_metrics(run_dir, cid, p):
    path = os.path.join(run_dir, "live_sync.json")
    expect = p["configurations"][cid]["sync_expected"]
    if not os.path.isfile(path):
        return {"available": False, "sync_expected": expect}
    with open(path) as f:
        live = json.load(f)
    sm = live.get("summary") or {}
    ev = live.get("events") or []
    blocks, valid = sm.get("blocks") or 0, sm.get("valid_blocks") or 0
    cfg = live.get("config") or {}
    rows_path = os.path.join(run_dir, "live_sync_rows.jsonl")
    longest = None
    if os.path.isfile(rows_path):
        with open(rows_path) as f:
            longest = longest_valid_run([json.loads(x) for x in f if x.strip()])
    unl = {}
    for e in ev:
        if e.get("type") == "unlock":
            unl[e.get("via")] = unl.get(e.get("via"), 0) + 1
    out = {"available": True, "sync_expected": expect, "blocks": blocks, "valid_blocks": valid,
           "valid_fraction": valid / blocks if blocks else 0.0,
           "acquisition_failed": sum(1 for e in ev if e.get("type") == "acquisition_failed"),
           "locks": sum(1 for e in ev if e.get("type") == "lock"), "unlocks_by_cause": unl,
           "steps": sum(1 for e in ev if e.get("type") == "step"),
           "longest_valid_run_blocks": longest,
           "longest_valid_run_s": None if longest is None else longest * cfg.get("block_s", 0.05)}
    if expect:
        out["reading"] = "normal-mode synchronisation metric"
    elif valid:
        out["reading"] = ("UNEXPECTED_LOCK: the broadcast reaches the terminated chain strongly enough to synchronise "
                          "(leakage); a measurement of coupling, not a valid passive-radar interval")
    else:
        out["reading"] = "no lock, as expected without a broadcast in the surveillance chain (not an instrument failure)"
    return out


def analyse_capture(p, rid, cid, raw_root=RAW):
    d = os.path.join(raw_root, rid)
    meta, st = DF.load_capture(d)
    prm = p["analysis"]
    inputs = p["configurations"][cid]["inputs"]
    ch, arrays = {}, {}
    for s in meta["streams"]:
        lb = s["label"]
        res = R.analyse_channel(st[lb]["iq"], s["sample_rate"], s["station_offset_hz"], prm, inputs[lb] == "antenna")
        arrays[lb] = (res.pop("_f"), res.pop("_mean"))
        res["input"] = inputs[lb]
        res["label"] = TAG["antenna"] if inputs[lb] == "antenna" else TAG["control"]
        ch[lb] = res
    del st
    tol = prm["match_tolerance_hz"]
    shared = []
    for ln in ch["ref"]["lines"]:
        m = R.match(ln["f_hz"], ch["surv"]["lines"], tol)
        if m is not None and ln["recurrent"] and m["recurrent"]:
            shared.append({"f_hz": ln["f_hz"], "ref_power_dbfs": ln["power_dbfs"], "surv_power_dbfs": m["power_dbfs"],
                           "reading": "SHARED_FREQUENCY (coupling not established: independent chains with the same "
                                      "tuning can have spurs at the same offset)"})
    s0 = meta["streams"][0]
    return {"run_id": rid, "config_id": cid, "rate": s0["sample_rate"], "station_offset_hz": s0["station_offset_hz"],
            "gain_tenth_db": {s["label"]: (s.get("configured") or {}).get("gain_tenth_db") for s in meta["streams"]},
            "channels": ch, "shared_lines": shared, "sync": sync_metrics(d, cid, p)}, arrays


def channel_gain_db(rate=1_024_000, offset_hz=200_000, station_rel_hz=26_500.0):
    """Power gain of the 003B channel extraction (align.extract_stream) at station + station_rel_hz, measured with a
    synthetic tone: links the 003B residual densities (512 kS/s channel) to the raw dBFS/Hz scale."""
    from ..dsp import align as A
    n = rate
    t = np.arange(n)
    amp = 40.0
    x = amp * np.exp(2j * np.pi * (offset_hz + station_rel_hz) * t / rate)
    raw = np.empty(2 * n, np.uint8)
    raw[0::2] = np.clip(np.round(127.4 + x.real), 0, 255)
    raw[1::2] = np.clip(np.round(127.4 + x.imag), 0, 255)
    y, d = A.extract_stream(raw, 0, n, rate, offset_hz)
    w = len(d.ch_taps) // d.decim + 16
    return float(R.db(np.mean(np.abs(y[w:]) ** 2) / amp ** 2))


# ===================================================================== T2/T3: unchanged 003B pipeline
def _b26_chain(sp, P, win_hz, center_hz, width_hz):
    """003B band detector at B26 for one residual: max band statistic over the B26 window vs the 003B band threshold,
    excess density of a detected band, and the upper-limit density (model density x (threshold - 1)) otherwise."""
    f = np.asarray(sp["f"], np.float64)
    df = float(f[1] - f[0])
    bs = np.asarray(sp["band_stat"], np.float64)
    m = np.abs(f - center_hz) <= width_hz / 2
    k = int(np.flatnonzero(m)[np.argmax(bs[m])])
    model = np.convolve(np.asarray(P, np.float64), np.ones(33) / 33, mode="same")[k] / max(bs[k], 1e-300)
    thr = 10 ** (sp["thr_band_db"] / 10)
    feats = [x for x in sp["features"] if x["kind"] == "band" and win_hz[0] <= x["f_hz"] <= win_hz[1]]
    dens = [x["power_db_rel_s"] - 10 * np.log10(df) - 10 * np.log10(R.FULL_SCALE)
            + 10 * np.log10(max(1 - 10 ** (-x["excess_db"] / 10), 1e-12)) for x in feats]
    return {"feature": bool(feats), "labels": [x["label"] for x in feats], "stat_db": float(R.db(bs[k])),
            "threshold_db": float(sp["thr_band_db"]), "excess_density_dbfs_hz": float(np.median(dens)) if dens else None,
            "upper_limit_density_dbfs_hz": float(R.db(model * (thr - 1) / R.FULL_SCALE))}


def dd_job(args):
    """One CPI: the unchanged 003B per-CPI job, plus (comparison C) the same 003B spectral band detector applied to the
    reference chain's non-FM residual e_r (roles mirrored: e_r is tested, e_s is the other residual).  The band
    threshold depends only on the CPI length, band width and alpha, so it is the same for both residuals."""
    from . import broadcast_003b as B3
    from ..dsp import discriminate as D
    out = B3.real_job(args)
    rid, k0, _, T, _ = args
    c = B3.build(rid, k0, T)
    e_s, e_r, _, rr = D.spectral_residuals(c, B3.FS, out["ex"]["mains_hz"])
    mir = D.spectral_stats(e_r, e_s, B3.FS, r_ref=rr)
    out["mirrored_spectral"] = {"f": mir["f"], "band_stat": mir["band_stat"], "thr_band_db": mir["thr_band_db"],
                                "features": mir["features"], "P": mir["Ps"]}
    return out


def delay_doppler(p, rid, workers=None):
    """003B per-CPI analysis of one antenna-connected capture (2 s CPIs, frozen calibration).  Compact per-CPI list."""
    from . import broadcast_003b as B3
    T = p["analysis"]["delay_doppler"]["T_s"]
    ver = B3.verify_all([rid])
    st, rej = B3.starts_for(rid, T)
    nblk = int(round(T / 0.05))
    gate_acc = {"candidate_positions": len(st) + sum(rej.values()), "accepted": len(st), "rejected_by_reason": rej,
                "required_consecutive_blocks": nblk + 2 * B3.GUARD, "cpi_blocks": nblk, "guard_blocks": B3.GUARD,
                "grid_hop_blocks": nblk, "longest_valid_run_blocks": longest_valid_run(B3._run(rid)["rows"]),
                "rule": "003B validity gate (dsp/cpi.check_span, unchanged): every CPI block and guard block valid "
                        "(confident, tracking), contiguous, no discontinuity event within 0.1 s"}
    out = {"run_id": rid, "verified": ver[rid]["verified"], "valid_cpis": len(st), "rejected": rej, "per_cpi": [],
           "cpi_gate": gate_acc,
           "code": {"versions": B3.CONFIG["versions"], "config_hash": B3.X.config_hash(B3.CONFIG)}}
    if not st:
        out["reading"] = ("NO_ACCEPTED_CPI: no synchronised 2 s CPI passed the 003B validity gate (counts towards "
                          "INSUFFICIENT_CPIS for the configuration)")
        return out
    pr = dict(B3.pairs(st, T, gap_s=4.0))
    jobs = [(rid, k, pr.get(k), T, True) for k in st]
    if workers == 0:
        res = [dd_job(j) for j in jobs]
    else:
        with B3._pool() as ex:
            res = list(ex.map(dd_job, jobs, chunksize=2))
    cal = B3.load("calibrate", "calibration.json")
    z = cal[str(T)]["z_map"]
    b = p["analysis"]["b26"]
    win = b["feature_center_window_hz"]
    for r in res:
        feats, summ = B3.classify_real(r, z)
        sa = r["spectral_arrays"]
        surv_sp = {"f": sa["f"], "band_stat": sa["band_stat"], "features": r["spectral"]["features"],
                   "thr_band_db": r["mirrored_spectral"]["thr_band_db"]}
        chains = {"surv": _b26_chain(surv_sp, sa["Ps"], win, b["station_rel_center_hz"], b["width_hz"]),
                  "ref": _b26_chain(r["mirrored_spectral"], r["mirrored_spectral"]["P"], win, b["station_rel_center_hz"],
                                    b["width_hz"])}
        out["per_cpi"].append({
            "run_id": rid, "k0": r["k0"], "t0_s": r["prov"]["stream_time_s"][0], "coherence": r["quality"]["coherence"],
            "acf_width": r["quality"]["acf_width"], "assessable": not summ["unassessable_reasons"],
            "unassessable_reasons": summ["unassessable_reasons"],
            "suppression_db": r["ex"]["model_info"]["suppression_db"], "obs_suppression_db": r["ex"]["obs_suppression_db"],
            "distinct": summ["DISTINCT_COMPONENT_CANDIDATE"], "unresolved": summ["BROADCAST_COMPATIBLE_UNRESOLVED"],
            "explained": summ["BROADCAST_EXPLAINED"], "control_exceedances": summ["control_exceedances"],
            "unrelated_ref": None if r["control"] is None else {
                "exceed_pos": bool(r["control"]["max_pos"] >= z), "exceed_neg": bool(r["control"]["max_neg"] >= z)},
            "b26_feature": chains["surv"]["feature"], "b26_labels": chains["surv"]["labels"],
            "b26_excess_density_dbfs_hz": chains["surv"]["excess_density_dbfs_hz"], "b26_chain": chains,
            "mains_hz": r["ex"]["mains_hz"]})
    mn = B3.mirror_null(res, cal)
    out["mirror_null"] = next(iter(mn.values())) if mn else None
    out["label"] = TAG["antenna"]
    return out


def historical(p):
    """003B results of the historical 600 s run (read only): per-CPI arrays for comparison D."""
    dd = p["analysis"]["delay_doppler"]
    path = os.path.join(PROCESSED, "phase4_task003b", "real", "real.json")
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        r = json.load(f)
    rid, T = dd["historical_run"], dd["T_s"]
    win = p["analysis"]["b26"]["feature_center_window_hz"]
    lst = [x for x in r["per_cpi"] if x["rid"] == rid and x["T"] == T]
    mn = r["mirror_null"].get(f"{rid[:15]}|T{T}") or {}
    return {"run_id": rid, "source": os.path.relpath(path, os.path.dirname(PROCESSED)), "cpis": len(lst),
            "suppression_db": [x["model"]["suppression_db"] for x in lst],
            "cpis_with_distinct": sum(x["summary"]["DISTINCT_COMPONENT_CANDIDATE"] > 0 for x in lst),
            "cpis_with_control_exceed": sum(x["summary"]["control_exceedances"] > 0 for x in lst),
            "cpis_with_b26": sum(any(f["kind"] == "band" and win[0] <= f["f_hz"] <= win[1]
                                     for f in x["spectral"]["features"]) for x in lst),
            "mirror_cpis": mn.get("cpis"), "cpis_with_mirror_distinct": mn.get("cpis_with_mirror_distinct")}


def pool(dds):
    """CPI-based statistics pool EVERY valid capture of a configuration (none selected or excluded)."""
    dds = [d for d in dds if d]
    if not dds:
        return None
    mn = {}
    for d in dds:
        for k, v in (d.get("mirror_null") or {}).items():
            mn[k] = mn.get(k, 0) + v
    rej = {}
    for d in dds:
        for k, v in (d.get("rejected") or {}).items():
            rej[k] = rej.get(k, 0) + v
    return {"runs": [d["run_id"] for d in dds], "per_cpi": [x for d in dds for x in d.get("per_cpi", [])],
            "valid_cpis": sum(d.get("valid_cpis", 0) for d in dds), "mirror_null": mn,
            "readings": [d["reading"] for d in dds if d.get("reading")], "label": TAG["antenna"],
            "rejected": rej, "cpi_gate": {d["run_id"]: d["cpi_gate"] for d in dds if d.get("cpi_gate")},
            "verified": {d["run_id"]: d["verified"] for d in dds if d.get("verified") is not None}}


def _empty_chain():
    return {"cpis_with_feature": 0, "fraction": None, "excess_density_dbfs_hz_median": None,
            "upper_limit_density_dbfs_hz_median": None, "stat_db_median": None, "threshold_db_median": None}


def dd_summary(dd):
    """Pooled CPI statistics of one configuration.  None only if the 003B pipeline did not run (no pooled entry);
    a pooled entry without any accepted CPI gives an explicit zero-CPI summary (protocol: INSUFFICIENT_CPIS)."""
    if not dd:
        return None
    L = dd.get("per_cpi") or []
    if not L:
        return {"cpis": 0, "assessable": 0, "suppression_db_median": None, "suppression_db_p10_p90": None,
                "cpis_with_distinct": 0, "distinct_total": 0, "cpis_with_mirror_distinct": None,
                "mirror_distinct_total": None, "cpis_with_control_exceed": 0, "unrelated_ref_exceed": 0,
                "cpis_with_b26": 0, "b26_fraction": None, "b26_excess_density_dbfs_hz_median": None,
                "b26_chain": {lb: _empty_chain() for lb in ("surv", "ref")}}
    A = [x for x in L if x["assessable"]]

    def chain(lb):
        xs = [x["b26_chain"][lb] for x in A]
        ex = [x["excess_density_dbfs_hz"] for x in xs if x["excess_density_dbfs_hz"] is not None]
        return {"cpis_with_feature": sum(x["feature"] for x in xs),
                "fraction": sum(x["feature"] for x in xs) / len(xs) if xs else None,
                "excess_density_dbfs_hz_median": float(np.median(ex)) if ex else None,
                "upper_limit_density_dbfs_hz_median": (float(np.median([x["upper_limit_density_dbfs_hz"] for x in xs]))
                                                       if xs else None),
                "stat_db_median": float(np.median([x["stat_db"] for x in xs])) if xs else None,
                "threshold_db_median": float(np.median([x["threshold_db"] for x in xs])) if xs else None}
    sup = [x["suppression_db"] for x in L]
    mn = dd.get("mirror_null") or {}
    return {"cpis": len(L), "assessable": len(A), "suppression_db_median": float(np.median(sup)),
            "suppression_db_p10_p90": [float(np.percentile(sup, 10)), float(np.percentile(sup, 90))],
            "cpis_with_distinct": sum(x["distinct"] > 0 for x in L), "distinct_total": sum(x["distinct"] for x in L),
            "cpis_with_mirror_distinct": mn.get("cpis_with_mirror_distinct"), "mirror_distinct_total": mn.get("mirror_distinct"),
            "cpis_with_control_exceed": sum(x["control_exceedances"] > 0 for x in L),
            "unrelated_ref_exceed": sum(bool(x["unrelated_ref"] and (x["unrelated_ref"]["exceed_pos"] or
                                                                     x["unrelated_ref"]["exceed_neg"])) for x in L),
            "cpis_with_b26": sum(x["b26_feature"] for x in A), "b26_fraction": (sum(x["b26_feature"] for x in A) / len(A))
            if A else None,
            "b26_excess_density_dbfs_hz_median": (float(np.median([x["b26_excess_density_dbfs_hz"] for x in A
                                                                   if x["b26_excess_density_dbfs_hz"] is not None]))
                                                  if any(x["b26_excess_density_dbfs_hz"] is not None for x in A) else None),
            "b26_chain": {lb: chain(lb) for lb in ("surv", "ref")}}


# ===================================================================== predeclared comparisons
def _r(x, nd=2):
    return "-" if x is None else round(float(x), nd)


def _pending(missing):
    return {"outcome": "PENDING", "evidence": [f"capture missing or not valid: {', '.join(missing)}"]}


def _gate_note(entry):
    """One line per run: the 003B CPI-gate accounting of a pooled configuration entry."""
    out = []
    for rid, g in sorted(((entry or {}).get("cpi_gate") or {}).items()):
        rj = ", ".join(f"{k} {v}" for k, v in sorted(g["rejected_by_reason"].items())) or "none"
        out.append(f"{rid}: {g['accepted']} of {g['candidate_positions']} 2 s CPI positions accepted (rejected: {rj}); "
                   f"longest valid stretch {g['longest_valid_run_blocks']} blocks, {g['required_consecutive_blocks']} "
                   f"consecutive valid blocks required (CPI + guards)")
    return out


def _insufficient(counts, need, dd):
    """Protocol v2: fewer than min_assessable_cpis assessable CPIs pooled over every valid capture of a configuration
    (zero included) -> INSUFFICIENT_CPIS, repeat that configuration (new captures are pooled)."""
    low = [c for c, n in counts if n < need]
    ev = [f"{c} has {n} assessable 2 s CPIs (< {need}) over all its valid captures: repeat {c}" for c, n in counts
          if n < need]
    for c in low:
        ev += [f"{c} {x}" for x in _gate_note(dd.get(c))]
    return {"outcome": "INSUFFICIENT_CPIS", "repeat": low, "evidence": ev}


def _recurrent(ch, antenna_outside_band=False):
    return [ln for ln in ch["lines"] if ln["recurrent"] and
            (not antenna_outside_band or ln["context"] == "OUTSIDE_BROADCAST_BAND")]


def termination_checks(per, prm_gate):
    """Terminated chains vs the same chain's antenna-connected station-band power (T3 first, else T2 / T1)."""
    out = {}
    for cid in ("T0", "T1"):
        x = per.get(cid)
        if not x:
            continue
        for lb, ch in x["channels"].items():
            if ch["input"] != "terminator":
                continue
            ref = None
            for cj in ("T3", "T2", "T1"):
                y = per.get(cj)
                if y and y["channels"][lb]["input"] == "antenna":
                    ref = (cj, y["channels"][lb]["station"]["station_band_dbfs_hz"])
                    break
            st = ch["station"]
            thr = max(1.0, 3 * st["spread_db"])
            res = {"station_band_dbfs_hz": st["station_band_dbfs_hz"], "station_excess_db": st["excess_db"],
                   "leakage": "LEAKAGE_MEASURED" if st["excess_db"] >= thr else "NO_LEAKAGE_ABOVE_THRESHOLD",
                   "leakage_threshold_db": thr}
            if ref is None:
                res["termination"] = "TERMINATION_CHECK_PENDING (no antenna-connected capture of this chain yet)"
            else:
                res["antenna_station_band_dbfs_hz"] = ref[1]
                res["antenna_reference_config"] = ref[0]
                res["below_antenna_db"] = ref[1] - st["station_band_dbfs_hz"]
                res["termination"] = ("TERMINATION_SUSPECT" if res["below_antenna_db"] < prm_gate["termination_suspect_margin_db"]
                                      else "TERMINATION_CONSISTENT")
            out[f"{cid}/{lb}"] = res
    return out


def compare_A(per, term, tol):
    miss = [c for c in ("T0", "T1") if c not in per]
    if miss:
        return _pending(miss)
    t0, t1 = per["T0"]["channels"], per["T1"]["channels"]
    if any(v["termination"] == "TERMINATION_SUSPECT" for k, v in term.items() if k.split("/")[0] in ("T0", "T1")):
        return {"outcome": "EXCLUDED", "evidence": ["a terminated chain is TERMINATION_SUSPECT (station band within the "
                                                    "margin of its antenna-connected level): comparison not made"]}
    items = []
    for ln in _recurrent(t0["surv"]):
        m = R.match(ln["f_hz"], t1["surv"]["lines"], tol)
        items.append({"chain": "surv", "f_hz": ln["f_hz"], "t0_power_dbfs": ln["power_dbfs"],
                      "t1_power_dbfs": m["power_dbfs"] if m else None,
                      "label": "RECEIVER_SYSTEM" if m else "NOT_REPEATED"})
    for ln in _recurrent(t1["surv"]):
        if R.match(ln["f_hz"], t0["surv"]["lines"], tol) is None:
            items.append({"chain": "surv", "f_hz": ln["f_hz"], "t0_power_dbfs": None, "t1_power_dbfs": ln["power_dbfs"],
                          "label": "NEEDS_REFERENCE_ANTENNA_CONNECTED"})
    for ln in _recurrent(t0["ref"]):
        m = R.match(ln["f_hz"], t1["ref"]["lines"], tol)
        items.append({"chain": "ref", "f_hz": ln["f_hz"], "t0_power_dbfs": ln["power_dbfs"],
                      "t1_antenna_power_dbfs": m["power_dbfs"] if m else None, "label": "RECEIVER_SYSTEM"})
    for ln in _recurrent(t1["ref"], antenna_outside_band=True):
        if R.match(ln["f_hz"], t0["ref"]["lines"], tol) is None:
            items.append({"chain": "ref", "f_hz": ln["f_hz"], "t0_power_dbfs": None,
                          "t1_antenna_power_dbfs": ln["power_dbfs"], "label": "EXPLORATORY_REFERENCE_ANTENNA_DEPENDENT"})
    cnt = {}
    for it in items:
        cnt[it["label"]] = cnt.get(it["label"], 0) + 1
    return {"outcome": "COMPLETED", "counts": cnt, "items": items,
            "shared_frequency_T0": per["T0"]["shared_lines"],
            "leakage": {k: v for k, v in term.items() if k.split("/")[0] in ("T0", "T1")},
            "evidence": [f"{v} {k}" for k, v in sorted(cnt.items())]}


def compare_B(per, dd, term, prm):
    miss = [c for c in ("T1", "T3") if c not in per]
    if miss:
        return _pending(miss)
    t3 = dd_summary(dd.get("T3"))
    if t3 is None:
        return {"outcome": "UNASSESSABLE", "evidence": ["the 003B delay-Doppler pipeline was not run on T3 "
                                                        "(synthetic fixture or --no-delay-doppler)"]}
    need = prm["delay_doppler"]["min_assessable_cpis"]
    if t3["assessable"] < need:
        return _insufficient([("T3", t3["assessable"])], need, dd)
    if term.get("T1/surv", {}).get("termination") == "TERMINATION_SUSPECT":
        return {"outcome": "EXCLUDED", "evidence": ["T1 surveillance chain is TERMINATION_SUSPECT"]}
    b1 = per["T1"]["channels"]["surv"]["b26"]
    F3, X3 = t3["b26_fraction"], t3["b26_excess_density_dbfs_hz_median"]
    ev = [f"T3: 003B B26 band feature in {t3['cpis_with_b26']}/{t3['assessable']} assessable CPIs (F3 = {F3:.2f}); "
          f"median excess density X3 = {X3 if X3 is None else round(X3, 1)} dBFS/Hz",
          f"T1 terminated surveillance chain: B26 excess {b1['excess_db']:+.2f} dB over neighbours "
          f"(threshold {b1['threshold_db']:.2f} dB), detected {b1['detected']}; excess density "
          f"{b1['excess_density_dbfs_hz']} dBFS/Hz, upper limit {b1['upper_limit_density_dbfs_hz']} dBFS/Hz",
          f"lines inside B26 in T1 surveillance: {len(per['T1']['channels']['surv']['b26_lines'])}"]
    if F3 < 0.2 or X3 is None:
        out = "NOT_REPRODUCED_IN_T3"
    elif b1["detected"] and b1["excess_density_dbfs_hz"] is not None and b1["excess_density_dbfs_hz"] >= X3 - 6.0:
        out = "PRESENT_WITHOUT_SURVEILLANCE_ANTENNA"
    elif not b1["detected"] and b1["upper_limit_density_dbfs_hz"] is not None and \
            b1["upper_limit_density_dbfs_hz"] <= X3 - 6.0:
        out = "NEEDS_SURVEILLANCE_ANTENNA_INPUT"
    else:
        out = "UNRESOLVED"
    note = {"PRESENT_WITHOUT_SURVEILLANCE_ANTENNA": "compatible with a receiver-chain origin (spur or internal "
                                                    "coupling); it does not need the surveillance antenna",
            "NEEDS_SURVEILLANCE_ANTENNA_INPUT": "an RF input on the surveillance port is required; this does NOT identify "
                                                "an external transmitter (input-driven receiver nonlinearity and the "
                                                "antenna/cable assembly itself are not excluded; see comparison C)",
            "NOT_REPRODUCED_IN_T3": "the feature did not recur in T3, so its origin cannot be tested with this set",
            "UNRESOLVED": "the terminated level neither accounts for the T3 feature nor is low enough to exclude it"}[out]
    return {"outcome": out, "reading": note, "F3": F3, "X3_dbfs_hz": X3, "T1_surv_b26": b1, "evidence": ev}


def _limit_power(arr, f_hz, thr_db, half, gap):
    f, p = arr
    k = int(np.argmin(np.abs(f - f_hz)))
    med = R.local_median(p, half, gap)[k]
    return float(R.db(med * (10 ** (thr_db / 10) - 1) * R.HANN_ENBW_BINS * (f[1] - f[0])))


def compare_C(per, arrays, dd, prm):
    miss = [c for c in ("T2", "T3") if c not in per]
    if miss:
        return _pending(miss)
    tol = prm["match_tolerance_hz"]
    g = {lb: per["T3"]["gain_tenth_db"][lb] / 10 for lb in ("ref", "surv")}
    other = {"ref": "surv", "surv": "ref"}
    items = []
    for x in ("ref", "surv"):
        y = other[x]
        for ln in _recurrent(per["T3"]["channels"][x], antenna_outside_band=True):
            same = R.match(ln["f_hz"], per["T2"]["channels"][x]["lines"], tol)
            oth = R.match(ln["f_hz"], per["T2"]["channels"][y]["lines"], tol)
            lim_same = _limit_power(arrays["T2"][x], ln["f_hz"], per["T2"]["channels"][x]["line_threshold_db"],
                                    prm["line_median_half_bins"], prm["line_median_gap_bins"])
            lim_oth = _limit_power(arrays["T2"][y], ln["f_hz"], per["T2"]["channels"][y]["line_threshold_db"],
                                   prm["line_median_half_bins"], prm["line_median_gap_bins"])
            exp_same, exp_oth = ln["power_dbfs"], ln["power_dbfs"] + g[y] - g[x]
            sens_same, sens_oth = lim_same <= exp_same - 3.0, lim_oth <= exp_oth - 3.0
            if same and not oth:
                lab = "FOLLOWS_RECEIVER_CHAIN" if sens_oth else "INSUFFICIENT_SENSITIVITY"
            elif oth and not same:
                lab = "FOLLOWS_ANTENNA_ASSEMBLY" if sens_same else "INSUFFICIENT_SENSITIVITY"
            elif same and oth:
                lab = "PRESENT_IN_BOTH"
            else:
                lab = "NOT_REPEATED" if (sens_same and sens_oth) else "INSUFFICIENT_SENSITIVITY"
            items.append({"t3_chain": x, "f_hz": ln["f_hz"], "t3_power_dbfs": ln["power_dbfs"],
                          "t2_same_chain_dbfs": same["power_dbfs"] if same else None,
                          "t2_other_chain_dbfs": oth["power_dbfs"] if oth else None,
                          "t2_limit_same_dbfs": lim_same, "t2_limit_other_dbfs": lim_oth,
                          "expected_other_dbfs": exp_oth, "label": lab})
    b26 = {"outcome": "UNASSESSABLE", "evidence": ["the 003B delay-Doppler pipeline was not run on T2 and T3 "
                                                   "(synthetic fixture or --no-delay-doppler)"]}
    s3, s2 = dd_summary(dd.get("T3")), dd_summary(dd.get("T2"))
    need = prm["delay_doppler"]["min_assessable_cpis"]
    if s3 and s2 and min(s3["assessable"], s2["assessable"]) < need:
        b26 = _insufficient([("T3", s3["assessable"]), ("T2", s2["assessable"])], need, dd)
    elif s3 and s2:
        c3, c2 = s3["b26_chain"], s2["b26_chain"]
        pres = lambda c: c["fraction"] is not None and c["fraction"] >= 0.2
        ev = [f"{cfg} {name}: 003B band feature in {c['cpis_with_feature']} assessable CPIs (fraction {_r(c['fraction'])}); "
              f"median statistic {_r(c['stat_db_median'])} dB vs threshold {_r(c['threshold_db_median'])} dB; median "
              f"excess density {_r(c['excess_density_dbfs_hz_median'])}, upper limit {_r(c['upper_limit_density_dbfs_hz_median'])} dBFS/Hz"
              for cfg, cc in (("T3", c3), ("T2", c2)) for name, c in (("surveillance e_s", cc["surv"]),
                                                                   ("reference non-FM e_r", cc["ref"]))]
        x3 = c3["surv"]["excess_density_dbfs_hz_median"]
        if not pres(c3["surv"]) or pres(c3["ref"]) or x3 is None:
            out = "NOT_APPLICABLE" if not pres(c3["surv"]) or x3 is None else "PRESENT_IN_BOTH_IN_T3"
            ev.append("the rule needs B26 in the T3 surveillance residual and not in the T3 reference residual")
        else:
            exp_ref = x3 + g["ref"] - g["surv"]                  # level in the reference chain if it follows the assembly
            sens_ref = c2["ref"]["upper_limit_density_dbfs_hz_median"] <= exp_ref - 3
            sens_surv = c2["surv"]["upper_limit_density_dbfs_hz_median"] <= x3 - 3
            p2s, p2r = pres(c2["surv"]), pres(c2["ref"])
            if p2s and not p2r:
                out = "FOLLOWS_RECEIVER_CHAIN" if sens_ref else "INSUFFICIENT_SENSITIVITY"
            elif p2r and not p2s:
                out = "FOLLOWS_ANTENNA_ASSEMBLY" if sens_surv else "INSUFFICIENT_SENSITIVITY"
            elif p2s and p2r:
                out = "PRESENT_IN_BOTH"
            else:
                out = "NOT_REPEATED" if sens_ref and sens_surv else "INSUFFICIENT_SENSITIVITY"
        b26 = {"outcome": out, "evidence": ev}
    cnt = {}
    for it in items:
        cnt[it["label"]] = cnt.get(it["label"], 0) + 1
    return {"outcome": "COMPLETED", "lines": items, "counts": cnt, "b26": b26,
            "gain_note": f"nominal tuner gains ref {g['ref']:.1f} dB, surv {g['surv']:.1f} dB (uncalibrated)",
            "evidence": [f"{v} {k}" for k, v in sorted(cnt.items())] + [f"B26: {b26['outcome']}"]}


def _fisher(a, n, b, m):
    from scipy.stats import fisher_exact
    if n == 0 or m == 0:
        return None
    return float(fisher_exact([[a, n - a], [b, m - b]])[1])


def compare_D(dd, hist, need=10):
    s3 = dd_summary(dd.get("T3"))
    if s3 is None:
        return {"outcome": "PENDING", "evidence": ["no valid T3 capture, or the 003B delay-Doppler pipeline was not "
                                                   "run on it"]}
    if hist is None:
        return {"outcome": "UNASSESSABLE", "evidence": ["historical 003B results not found"]}
    if s3["assessable"] < need:
        return _insufficient([("T3", s3["assessable"])], need, dd)
    h = hist
    lo, hi = np.percentile(h["suppression_db"], [10, 90])
    rows = [{"metric": "suppression (broadcast model), median dB", "t3": s3["suppression_db_median"],
             "historical": float(np.median(h["suppression_db"])), "historical_p10_p90": [float(lo), float(hi)],
             "result": "CONSISTENT" if lo <= s3["suppression_db_median"] <= hi else "DIFFERENT"}]
    for name, a, n, b, m in (
            ("CPIs with a distinct candidate", s3["cpis_with_distinct"], s3["cpis"], h["cpis_with_distinct"], h["cpis"]),
            ("CPIs with a mirror-null distinct candidate", s3["cpis_with_mirror_distinct"] or 0, s3["cpis"],
             h["cpis_with_mirror_distinct"] or 0, h["mirror_cpis"] or 0),
            ("CPIs with a negative-delay control exceedance", s3["cpis_with_control_exceed"], s3["cpis"],
             h["cpis_with_control_exceed"], h["cpis"]),
            ("assessable CPIs with the B26 band feature", s3["cpis_with_b26"], s3["assessable"], h["cpis_with_b26"],
             h["cpis"])):
        pv = _fisher(a, n, b, m)
        rows.append({"metric": name, "t3": f"{a}/{n}", "historical": f"{b}/{m}", "fisher_p": pv,
                     "result": "UNASSESSABLE" if pv is None else ("CONSISTENT" if pv >= 0.05 else "DIFFERENT")})
    return {"outcome": "COMPLETED", "rows": rows, "historical_run": h["run_id"],
            "evidence": [f"{r['metric']}: {r['result']}" for r in rows],
            "caveat": "a few dozen CPIs at most against one historical run: wide intervals; no real-world "
                      "false-positive rate is claimed"}


def follow_ups(cmp):
    """Rule-driven recommendations (text only; nothing is started automatically)."""
    out = []
    b = cmp["B"]["outcome"]
    if b == "PENDING":
        out.append("Complete the missing configurations before interpreting any comparison.")
    if b == "PRESENT_WITHOUT_SURVEILLANCE_ANTENNA":
        out.append("Register B26 as a receiver-chain artefact candidate; confirm by moving the surveillance SDR to another "
                   "hub port and by a different tuning offset (a fixed-baseband spur keeps its offset from the LO).")
    if b == "NEEDS_SURVEILLANCE_ANTENNA_INPUT":
        out.append("Separate antenna/cable pickup from receiver nonlinearity: repeat T3 with 10 dB less surveillance gain "
                   "(a product of receiver nonlinearity changes level non-linearly) and with the surveillance cable "
                   "terminated at the antenna end.")
    rep = {}
    for k, c in (("B", cmp["B"]), ("C (B26)", cmp["C"].get("b26") or {}), ("D", cmp["D"])):
        if c.get("outcome") == "INSUFFICIENT_CPIS":
            for cid in c.get("repeat", []):
                rep.setdefault(cid, []).append(k)
    for cid in sorted(rep):
        out.append(f"INSUFFICIENT_CPIS for comparison(s) {', '.join(rep[cid])}: repeat {cid} under protocol v2 "
                   f"(every valid capture of {cid} is pooled; earlier captures are kept, never replaced). No acceptance "
                   f"criterion is relaxed; the CPI-gate table gives the rejection reasons.")
    if cmp["C"].get("b26", {}).get("outcome") == "FOLLOWS_ANTENNA_ASSEMBLY":
        out.append("B26 follows the surveillance antenna assembly: swap the cable alone (keep the antenna) to localise "
                   "it to the antenna or the cable.")
    if any(v.get("leakage") == "LEAKAGE_MEASURED" for v in (cmp["A"].get("leakage") or {}).values()):
        out.append("Broadcast leakage into a terminated chain was measured: quantify it with the receivers further apart "
                   "and on separate hub ports before using it as a coupling floor for the surveillance channel.")
    if cmp["D"].get("outcome") == "COMPLETED" and any(r["result"] == "DIFFERENT" for r in cmp["D"]["rows"]):
        out.append("T3 differs from the historical run on at least one metric: repeat T3 at another time of day before "
                   "attributing the difference to the hardware change.")
    if not out:
        out.append("No rule-driven follow-up; review the exploratory items.")
    return out


# ===================================================================== orchestration
def analyse(p=None, raw_root=RAW, out_root=OUT, runs=None, with_delay_doppler=True, workers=None, figures=True,
            stamp=None):
    """Full 003C control analysis.  runs: optional {config_id: run_id} override of the primary selection.
    Returns (output directory, result dict)."""
    p = p or PR.load_protocol()
    found = discover(p, raw_root)
    gates = {x["run_id"]: gate(p, x["run_id"], x["config_id"], raw_root, x["manifest"]) for x in found}
    prim = select_primary(found, gates)
    for cid, rid in (runs or {}).items():
        if rid not in gates or gates[rid]["status"] != "VALID" or gates[rid]["config_id"] != cid:
            raise ValueError(f"{cid}={rid}: not a VALID capture of {cid}")
        prim[cid] = rid
    synthetic = any(gates[r].get("simulated") for r in prim.values())
    per, arrays, dd = {}, {}, {}
    for cid, rid in sorted(prim.items()):
        per[cid], arrays[cid] = analyse_capture(p, rid, cid, raw_root)
        if with_delay_doppler and p["configurations"][cid]["delay_doppler_analysis"] and not synthetic:
            valid = [x["run_id"] for x in found if x["config_id"] == cid and gates[x["run_id"]]["status"] == "VALID"]
            dd[cid] = pool([delay_doppler(p, r, workers) for r in valid])     # every valid capture, none selected
    term = termination_checks(per, p["control_gate"])
    hist = historical(p) if not synthetic else None
    cmp = {"A": compare_A(per, term, p["analysis"]["match_tolerance_hz"]),
           "B": compare_B(per, dd, term, p["analysis"]),
           "C": compare_C(per, arrays, dd, p["analysis"]),
           "D": compare_D(dd, hist, p["analysis"]["delay_doppler"]["min_assessable_cpis"])}
    res = {"data_kind": "synthetic" if synthetic else "measured",
           "label": TAG["synthetic"] if synthetic else "MEASURED - controlled RF source-isolation captures",
           "protocol": {"id": p["protocol_id"], "sha256": p["_sha256"]},
           "analysis_version": VERSION, "rxnull_version": R.VERSION, "code_fingerprint": code_fingerprint(),
           "captures": [{"run_id": x["run_id"], "config_id": x["config_id"], "status": gates[x["run_id"]]["status"],
                         "role": gates[x["run_id"]].get("role"), "reasons": gates[x["run_id"]]["reasons"],
                         "warnings": gates[x["run_id"]]["warnings"]} for x in found],
           "primary": prim, "missing": [c for c in PR.CONFIG_IDS if c not in prim],
           "gates": gates, "per_capture": per, "termination": term,
           "delay_doppler": {c: dict(v, summary=dd_summary(v)) for c, v in dd.items() if v},
           "historical": None if hist is None else {k: v for k, v in hist.items() if k != "suppression_db"},
           "channel_gain_db_b26": channel_gain_db(), "comparisons": cmp, "follow_ups": follow_ups(cmp),
           "status": ("003C PREPARED - AWAITING HARDWARE CAPTURES" if not prim else
                      "PARTIAL - configurations missing: " + ", ".join(c for c in PR.CONFIG_IDS if c not in prim)
                      if len(prim) < 4 else "ALL FOUR CONFIGURATIONS ANALYSED")}
    stamp = stamp or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out = os.path.join(out_root, f"analysis_{stamp}")
    os.makedirs(out, exist_ok=False)                      # never overwrite an earlier analysis
    with open(os.path.join(out, "control_analysis.json"), "w") as f:
        json.dump(dict(res, generated=dt.datetime.now().isoformat(timespec="seconds")), f, indent=1, default=_j,
                  sort_keys=True)
    if arrays:
        np.savez_compressed(os.path.join(out, "control_spectra.npz"),
                            **{f"{c}_{lb}_{n}": a for c, v in arrays.items() for lb, fa in v.items()
                               for n, a in zip(("f", "psd"), fa)})
    figs = []
    if figures and arrays:
        from . import control_003c_report as REP
        figs = REP.figures(out, arrays, per, dd, hist, p, synthetic)
    from . import control_003c_report as REP
    REP.write_report(os.path.join(out, "control_report.md"), res, figs)
    return out, res
