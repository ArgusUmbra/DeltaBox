"""BES v1 measurements on one existing dual capture.  Read-only; every value comes from a recorded file or from an
unchanged, tested component.  A metric the recording does not contain is reported as UNAVAILABLE with a reason,
never estimated or substituted.

Reused components (not modified): capture/dualfile.verify_stream + spectrum_db (stream integrity, carrier-to-floor,
clipping, ADC-floor pinning), analysis/radar_input.open_run (manifest-verified rows/events, recording sources),
analysis/sync_diag.diagnose (synchronisation validity, steps, frozen 003B CPI acceptance), dsp/cpi.build and the
frozen dsp/discriminate chain (explain, assess_quality, self_ambiguity, classify) with the frozen 003B calibration,
dsp/rem.record / Baseline (REM interval records and the robust baseline).
"""
import json
import os

import numpy as np

from ..capture import dualfile as DF
from . import canon

UNAVAILABLE = "UNAVAILABLE"


def na(reason):
    return {"status": UNAVAILABLE, "reason": reason}


def get(d, *path, reason=None):
    """Value at path, or an UNAVAILABLE marker naming the missing field."""
    cur = d
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return na(reason or f"'{'.'.join(map(str, path))}' not recorded by this capture")
        cur = cur[p]
    return cur


def is_na(v):
    return isinstance(v, dict) and v.get("status") == UNAVAILABLE


# ===================================================================== provenance
def verify_manifest(run_dir, manifest):
    """SHA-256 of every file listed in the run manifest (RAW is only read)."""
    out = {}
    for fn in sorted(manifest.get("files", {})):
        rec = manifest["files"][fn]
        p = os.path.join(run_dir, fn)
        if not os.path.exists(p):
            out[fn] = {"ok": False, "why": "missing"}
            continue
        h = DF.sha256_file(p)
        out[fn] = {"ok": h == rec.get("sha256") and os.path.getsize(p) == rec.get("bytes"), "sha256": h,
                   "bytes": os.path.getsize(p)}
    return {"files": out, "all_ok": bool(out) and all(v["ok"] for v in out.values()),
            "n_files": len(out)}


# ===================================================================== receivers
def receivers(meta, manifest):
    """Identity, configuration readback, AGC and loss indicators per receiver, as the recorder logged them."""
    out = {}
    for s in meta.get("streams", []):
        lb = s.get("label")
        di = s.get("device_info", {})
        cfg = s.get("configured", {})
        pre = s.get("precheck", {})
        rec = s.get("recording", {})
        mstream = manifest.get("streams", {}).get(lb, {})
        out[lb] = {
            "function": get(s, "function"), "role": get(s, "role"), "input": get(s, "input"),
            "identity": {"usb_port_path": get(s, "usb_port_path"), "device_index": get(s, "device_index"),
                         "manufacturer": get(di, "manufacturer"), "product": get(di, "product"),
                         "serial": get(di, "serial"), "tuner": get(di, "tuner"),
                         "rtl_xtal_hz": get(di, "rtl_xtal_hz"), "freq_correction_ppm": get(di, "freq_correction_ppm"),
                         "identity_basis": "USB port path (both V3 dongles report the same serial)"},
            "sample_rate": {"requested": get(s, "sample_rate"), "readback": get(cfg, "actual_rate")},
            "center_frequency": {"requested": get(s, "center_freq_hz"), "readback": get(pre, "freq_readback_hz"),
                                 "set_rc": get(cfg, "set_freq_rc")},
            "gain_tenth_db": {"requested": get(s, "requested_gain_tenth_db"), "configured": get(cfg, "gain_tenth_db"),
                              "readback": get(pre, "gain_readback_tenth_db")},
            "agc": {"tuner": get(s, "tuner_agc"), "rtl": get(s, "rtl_agc")},
            "pll_not_locked_after_tune": get(cfg, "tune_pll_not_locked"),
            "setup_warnings": get(s, "setup_warnings"),
            "precheck": {k: get(pre, k) for k in ("ok", "health", "pinned", "clip_frac", "carrier_db", "after_warmup")},
            "loss_indicators": {
                "ram_overflow": get(s, "ram_overflow"), "read_async_rc": get(s, "read_async_rc"),
                "recorder_status": get(rec, "status"), "rejected_bytes": get(rec, "rejected_bytes"),
                "unwritten_bytes": get(rec, "unwritten_bytes"), "counters_agree": get(rec, "counters_agree"),
                "stop_reason": get(mstream, "stop_reason"),
                "usb_transfer_errors": na("not exposed by librtlsdr (recorder note: a failed transfer ends the stream)"),
                "adc_sample_drops_before_usb": na("invisible to the host: dongle FIFO overruns leave no host-side trace")},
        }
    return out


def readback_checks(rx, tuner="R820T"):
    """Positive checks on the recorded readback; an UNAVAILABLE input makes the check UNAVAILABLE, never PASS."""
    def eq(a, b):
        if is_na(a) or is_na(b):
            return None
        return a == b
    out = {}
    for lb, r in rx.items():
        g = r["gain_tenth_db"]
        agc = r["agc"]
        out[lb] = {
            "rate_readback_matches": eq(r["sample_rate"]["requested"], r["sample_rate"]["readback"]),
            "frequency_readback_matches": eq(r["center_frequency"]["requested"], r["center_frequency"]["readback"]),
            "gain_readback_matches": None if any(is_na(g[k]) for k in g) else g["requested"] == g["configured"] == g["readback"],
            "tuner": None if is_na(r["identity"]["tuner"]) else r["identity"]["tuner"] == tuner,
            "agc_off": None if is_na(agc["tuner"]) or is_na(agc["rtl"]) else
            (str(agc["tuner"]).startswith("off") and str(agc["rtl"]).startswith("off")),
            "pll_locked_after_tune": None if is_na(r["pll_not_locked_after_tune"]) else not r["pll_not_locked_after_tune"],
        }
    return out


# ===================================================================== streams
def streams(run_dir, meta, manifest):
    """dualfile.verify_stream per receiver (integrity, timing, 1 s segment levels) reduced to distributions."""
    out = {}
    for s in meta.get("streams", []):
        v = DF.verify_stream(run_dir, s, s["sample_rate"], s["station_offset_hz"], s["buf_len"],
                             manifest_files=manifest.get("files"))
        segs = v.pop("segments")
        t = v["timing"]
        out[s["label"]] = {
            "integrity": {k: v[k] for k in ("file_bytes", "samples", "complete_iq_pairs", "whole_buffers",
                                            "table_contiguous", "table_seq_ordered", "file_matches_table",
                                            "sha256_matches_manifest", "size_matches_manifest")},
            "timing": {k: t.get(k) for k in ("callbacks", "throughput_ratio", "envelope_deficit_samples_est",
                                             "envelope_jitter_ms", "gaps_over_queue", "monotonic_time", "gap_ms")},
            "suspected_interruptions": len(t.get("suspected_interruptions", [])),
            "segments": len(segs),
            "summary": v.get("summary"),
            "carrier_to_floor_db": canon.robust([g["carrier_db"] for g in segs]),
            "rms": canon.robust([g["rms"] for g in segs]),
            "clip_frac": canon.robust([g["clip_frac"] for g in segs]),
            "carrier_peak_offset_hz": canon.robust([g["carrier_peak_offset_hz"] for g in segs]),
        }
    return out


def occupancy(run_dir, meta, cfg):
    """Spectral occupancy of the tuned passband per receiver: fraction of bins more than threshold dB above the
    segment's spectral median (DC and band edges excluded), and the occupied bands of the session-mean spectrum.
    Offsets are relative to the tuned centre (Hz).  A measurement of the passband, not an identification."""
    out = {}
    for s in meta.get("streams", []):
        rate = s["sample_rate"]
        raw = np.memmap(os.path.join(run_dir, f"iq_{s['label']}.u8"), np.uint8, "r")
        seg = int(cfg["segment_s"] * rate) * 2
        fr, acc, n = None, None, 0
        fracs = []
        for k, a in enumerate(range(0, len(raw) - seg + 1, seg)):
            if k % cfg["segment_stride"]:
                continue
            f, p = DF.spectrum_db(raw[a:a + seg], rate, nfft=cfg["nfft"])
            keep = (np.abs(f) > cfg["exclude_dc_hz"]) & (np.abs(f) < cfg["max_abs_offset_fraction_of_rate"] * rate)
            occ = p[keep] > np.median(p[keep]) + cfg["threshold_db_over_median"]
            fracs.append(float(occ.mean()))
            fr = f
            lin = 10 ** (p / 10)
            acc = lin if acc is None else acc + lin
            n += 1
        del raw
        if not n:
            out[s["label"]] = na("recording shorter than one occupancy segment")
            continue
        pm = 10 * np.log10(acc / n)
        keep = (np.abs(fr) > cfg["exclude_dc_hz"]) & (np.abs(fr) < cfg["max_abs_offset_fraction_of_rate"] * rate)
        thr = float(np.median(pm[keep]) + cfg["threshold_db_over_median"])
        occ = keep & (pm > thr)
        bands, i = [], 0
        while i < len(fr):
            if occ[i]:
                j = i
                while j + 1 < len(fr) and occ[j + 1]:
                    j += 1
                bands.append({"lo_hz": round(float(fr[i]), 1), "hi_hz": round(float(fr[j]), 1),
                              "peak_db_over_median": round(float(pm[i:j + 1].max() - np.median(pm[keep])), 2)})
                i = j + 1
            else:
                i += 1
        out[s["label"]] = {"segments_used": n, "occupied_fraction_per_segment": canon.robust(fracs),
                           "mean_spectrum_occupied_fraction": round(float(occ[keep].mean()), 6),
                           "mean_spectrum_bands": bands[:64], "n_bands": len(bands),
                           "bin_hz": round(float(fr[1] - fr[0]), 3)}
    return out


# ===================================================================== synchronisation
def sync(run):
    """sync_diag.diagnose (rows/events only; the IQ was verified separately) plus row-level distributions."""
    from ..analysis import sync_diag as SDG
    from ..dsp import cpi as P
    res = SDG.diagnose(dict(run, rows_source="live monitor (frozen)"), with_iq=False)
    res.pop("_classes", None)
    rows = run["rows"]
    ok = [r for r in rows if P.block_ok(r)]
    t = np.array([r["t_s"] for r in ok], float)
    D = np.array([r["D_hat"] for r in ok], float)
    drift = None
    if len(ok) > 10:
        slope = float(np.polyfit(t - t[0], D, 1)[0])
        drift = {"delay_drift_samples_per_s": round(slope, 6),
                 "relative_clock_ppm": round(slope / run["fs"] * 1e6, 4),
                 "basis": "least-squares slope of the frozen Tracker's D_hat over valid blocks (channel samples)"}
    live = run.get("live_summary") or {}
    return {
        "framework": "dsp.live.LiveSync -> dsp.causal.CausalSync (frozen live monitor rows, 50 ms blocks)",
        "validity": res["validity"], "lock_transitions": res["lock_transitions"],
        "failure_causes": res["failure_causes"], "steps": {k: res["steps"][k] for k in
                                                           ("verified_sample_loss_signature", "not_sample_loss", "per_min")},
        "innovation_screen_flags": res["innovation_screen"]["flags"],
        "cpi_003b_accepted": res["cpi_003b"]["accepted"], "cpi_003b_rejections": res["cpi_003b"]["rejections"],
        "measurement_noise": res["uncertainty"],
        "coherence_abs_rho_valid_blocks": canon.robust([r.get("pred_abs") for r in ok]),
        "peak_to_floor_db_valid_blocks": canon.robust([r.get("p2f_db") for r in ok]),
        "cfo_hat_hz_valid_blocks": canon.robust([r.get("cfo_hat") for r in ok]),
        "clock_drift": drift or na("fewer than 10 valid blocks"),
        "live_monitor": {k: live.get(k, na(f"live summary field '{k}' not recorded"))
                         for k in ("blocks", "valid_blocks", "monitor_data_gaps", "gap_raw_samples", "skipped_blocks",
                                   "buffer_dropped_protected")},
        "producer_dropped_bytes": run.get("producer_dropped_bytes", na("producer drop counters not recorded")),
        "limitations": res["limitations"],
    }, res["cpi_003b"]["starts"]


# ===================================================================== per-CPI frozen processing -> REM records
_W = {}


def _worker_init(run_dir, z_map, fp_hash):
    from ..analysis.radar_input import open_run
    _W.update(run=open_run(run_dir, verify_iq=False), z=z_map, fp=fp_hash)   # IQ verified by the parent


def cpi_job(k0, run=None, z=None, fp_hash=None, T=2.0):
    """One CPI through the frozen chain exactly as Task 003B ran it, then rem.record.  Returns (record, b(tau))."""
    from ..analysis import broadcast_003b as B3
    from ..analysis.radar_input import provenance
    from ..dsp import cpi as P
    from ..dsp import discriminate as D
    from ..dsp import rem as M
    run = run or _W["run"]
    z = _W["z"] if z is None else z
    fp_hash = fp_hash or _W["fp"]
    nblk = int(round(T / 0.05))
    c = P.build(run["src"]["surv"], run["src"]["ref"], run["rows"], k0, nblk, B3.FS, B3.NB, mode="smooth",
                events=run["events"], guard=B3.GUARD, tail=B3.TAIL)
    ex = D.explain(c, B3.FS, B3.CFG)
    q = B3.ref_quality(c)
    rk = {int(r["k"]): r for r in run["rows"]}
    q["coherence"] = float(np.median([rk[k]["pred_abs"] for k in range(k0, k0 + nblk)]))
    q["valid"] = True
    amb = D.self_ambiguity(c, B3.FS, dtau=48)
    why = D.assess_quality(ex, q, B3.CFG)
    feats, summ = D.classify(ex, z, amb, unassessable=why)
    summ["_max_neg"] = D.max_stat(ex, "negative")
    rec = M.record(ex, dict(summ, _features=feats), None, q, provenance(run, c), fp_hash)
    rec["interval"]["T_s"] = T
    rec["interval"]["k0"] = int(k0)
    return canon.plain(rec), canon.plain(np.asarray(ex["b"], float)), canon.plain(np.asarray(ex["taus"]))


def select_starts(starts, max_cpis):
    if not starts:
        return []
    idx = np.unique(np.round(np.linspace(0, len(starts) - 1, min(len(starts), max_cpis))).astype(int))
    return [int(starts[i]) for i in idx]


def cpi_records(run_dir, starts, z_map, fp_hash, workers):
    """REM records for the selected CPIs, in start order (deterministic; single-thread BLAS in every worker)."""
    if not starts:
        return [], [], None
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[k] = "1"
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(workers, initializer=_worker_init, initargs=(run_dir, z_map, fp_hash)) as ex:
        res = list(ex.map(cpi_job, starts))
    return [r[0] for r in res], [r[1] for r in res], res[0][2]


def background_profile(bs, taus):
    """Per-delay background b(tau) across the CPIs (dB): median and MAD per delay row."""
    if not bs:
        return na("no CPI processed")
    B = 10 * np.log10(np.maximum(np.array(bs, float), 1e-300))
    med = np.median(B, axis=0)
    return {"taus": [int(t) for t in taus], "median_db": [round(float(x), 3) for x in med],
            "mad_db": [round(float(x), 3) for x in np.median(np.abs(B - med), axis=0) * 1.4826], "n_cpis": len(bs),
            "label": "MEASURED per-delay background of the frozen model residual; a sensitivity-relevant condition, "
                     "not a detection capability"}


def load_frozen_calibration(root, T=2.0):
    p = os.path.join(root, "results", "processed", "phase4_task003b", "calibrate", "calibration.json")
    with open(p) as f:
        cal = json.load(f)
    return cal[str(T)]["z_map"], DF.sha256_file(p), os.path.relpath(p, root).replace("\\", "/")
