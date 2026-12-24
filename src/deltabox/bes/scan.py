"""BES v1 orchestration: one existing dual capture + one identifier-only setup record -> one immutable snapshot.

Steps: setup validation -> RAW manifest verification -> receiver facts and readback -> stream integrity and levels ->
spectral occupancy -> synchronisation quality -> per-CPI frozen processing to REM records -> robust session baseline
-> advisory comparison with the latest prior BES of the SAME fingerprint -> verdict by the predeclared rules.
Deterministic: inputs are files, iteration is sorted, windows are sample-index defined, BLAS is single-threaded, and
nothing time-of-scan dependent enters the snapshot (scan time is written to the registry line only).
"""
import datetime as dt
import json
import math
import os
import subprocess

from ..provenance.runs import PROCESSED, RAW, ROOT, code_fingerprint
from . import canon, measure as MS, setup as SU, store

SNAPSHOT_SCHEMA = "deltabox.bes.snapshot/1.1"
METHOD_VERSION = "deltabox.bes.method/1.1"
# configs/bes_v1.json (method 1.0) stays on disk unchanged: the 008C/008D snapshots cite its SHA-256.  Those snapshots
# remain readable and verifiable (store.verify does not depend on the schema); reproducing them byte-for-byte needs the
# source revision recorded in them, because this source writes method 1.1 snapshots only.
CONFIG_PATH = os.path.join(ROOT, "configs", "bes_v1_1.json")
PASS, FAIL, UNAVAILABLE = "PASS", "FAIL", "UNAVAILABLE"
BES_ROOT = os.path.join(PROCESSED, "bes")
CANNOT_ESTABLISH = [
    "An empty environment, or the absence of moving objects or reflectors.",
    "Any target detection, or the absence of targets: lack of a detection is not evidence that nothing was present.",
    "A calibrated false-alarm rate for the slow (|f| <= 3 Hz) region; none exists (007F-D Variant C NO-GO).",
    "Absolute field strength or noise figure: the RTL-SDR V3 receivers are uncalibrated.",
    "The receiver or antenna location (never recorded) or the physical antenna separation (operator declaration only; "
    "never inferred from USB identity).",
    "The physical cause of any residual feature.",
    "Validity for another station, antenna geometry, placement or programme regime.",
]


class ScanError(Exception):
    pass


def load_config(path=CONFIG_PATH):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("method_version") != METHOD_VERSION:
        raise ScanError(f"config method {cfg.get('method_version')!r} is not supported by this source "
                        f"({METHOD_VERSION}); older snapshots are reproduced with the source revision they record")
    return cfg, canon.sha(cfg)


def tri(values):
    """Combine per-receiver tri-state results (True = measured pass, False = measured failure, None = unavailable):
    a measured failure dominates, then unavailability; only all-measured-and-passing gives True."""
    values = list(values)
    if any(v is False for v in values):
        return False
    if any(v is None for v in values) or not values:
        return None
    return True


def status(v):
    return PASS if v is True else (FAIL if v is False else UNAVAILABLE)


def _measured(d, key, test):
    """Tri-state test of d[key]: None (UNAVAILABLE) when d or the value is missing, else bool(test(value))."""
    if not isinstance(d, dict) or d.get(key) is None or MS.is_na(d.get(key)):
        return None
    return bool(test(d[key]))


def software_revision(root=ROOT):
    def git(*a):
        try:
            r = subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, timeout=30)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    st = git("status", "--porcelain", "--", "src", "configs/bes_v1.json")
    return {"git_head": git("rev-parse", "HEAD"), "code_fingerprint_src": code_fingerprint(),
            "src_worktree_status_sha256": None if st is None else canon.sha_bytes(st.encode()),
            "src_worktree_clean": None if st is None else st == ""}


def fingerprint(run_settings, receivers_id, setup, processing_hash):
    """rem.fingerprint with BES's declared fields: any change in receiver identity, port, antenna, cable, placement,
    sweep configuration, rate, frequency, gain or processing gives a new fingerprint and requires a new BES."""
    from ..dsp import rem as M
    antenna = {"hub_id": setup["hub_id"], "antenna_placement_id": setup["antenna_placement_id"],
               "receiver_placement_id": setup["receiver_placement_id"], "sweep_config_id": setup["sweep_config_id"],
               "antenna_separation_declared": setup["antenna_separation_declared"],
               "receivers": {lb: {k: setup["receivers"][lb][k] for k in ("dongle_label", "antenna_id", "cable_id")}
                             for lb in SU.LABELS}}
    return M.fingerprint(run_settings, processing_hash, antenna_setup=antenna,
                         position=setup["antenna_placement_id"], receivers=receivers_id)


def evaluate(rules, checks, sync_valid, baseline_ready, n_assessable):
    """Verdict by the predeclared rules.  A required check that is UNAVAILABLE (None) is never treated as passed."""
    fails, unavailable = [], []
    for name, v in checks.items():
        if v is None:
            unavailable.append(name)
        elif not v:
            fails.append(name)
    reasons = [f"required check failed: {n}" for n in fails] + [f"required check unavailable: {n}" for n in unavailable]
    if fails or unavailable:
        return "NOT_FIT", reasons
    f, c = rules["fit"], rules["caveats"]
    if sync_valid is not None and sync_valid >= f["sync_valid_fraction_min"] and baseline_ready:
        return "FIT", ["all required checks passed; sync validity and baseline acquisition criteria met"]
    if sync_valid is not None and sync_valid >= c["sync_valid_fraction_min"] and n_assessable >= c["assessable_cpis_min"]:
        why = []
        if sync_valid < f["sync_valid_fraction_min"]:
            why.append(f"sync valid fraction {sync_valid:.3f} below {f['sync_valid_fraction_min']}")
        if not baseline_ready:
            why.append("baseline acquisition criteria not met")
        return "FIT_WITH_CAVEATS", why
    return "NOT_FIT", [f"sync valid fraction {sync_valid} or assessable CPIs {n_assessable} below the caveat minimum"]


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def robust_z(value, median, mad):
    """(z, None) or (None, reason).  Zero or non-finite spread, or a non-finite input, gives no score: a zero MAD
    would otherwise turn any difference into infinite certainty, so the score is UNAVAILABLE instead."""
    if not (_finite(value) and _finite(median)):
        return None, "non-finite or missing value"
    if not _finite(mad) or mad <= 0:
        return None, "zero or non-finite spread in the reference baseline: robust z undefined"
    return (value - median) / mad, None


def compare(baseline, prior, rules):
    """Drift SCREEN (policy 1.1) of this session's baseline medians against the latest prior BES of the same
    fingerprint.  Raw medians, MADs and scores are recorded; the threshold is PROVISIONAL; an exceedance never
    establishes drift, never invalidates a baseline and never recommends a new BES by itself.  Physical change is
    UNKNOWN unless declared (a declared change alters the fingerprint, so such sessions are never compared)."""
    common = {"policy": rules["policy"], "threshold_status": rules["threshold_status"],
              "threshold_abs_robust_z": rules["abs_robust_z_threshold"], "drift_established": False,
              "baseline_invalidated": False, "declared_setup_change": "NONE (same fingerprint)",
              "physical_change_status": "UNKNOWN", "effect": rules["effect"]}
    if prior is None:
        return dict(common, status="NO_PRIOR_BES_WITH_THIS_FINGERPRINT", declared_setup_change="NOT APPLICABLE")
    if not baseline or not prior.get("baseline"):
        return dict(common, status="NOT_COMPARABLE", reason="a baseline is missing", prior_bes_id=prior["bes_id"])
    out, flags, unavailable = {}, [], []
    for m in rules["metrics"]:
        a, b = baseline["metrics"].get(m), prior["baseline"]["metrics"].get(m)
        if not a or not b:
            out[m] = MS.na("metric missing in one baseline")
            unavailable.append(m)
            continue
        z, why = robust_z(a.get("median"), b.get("median"), b.get("mad"))
        row = {"this_median": a.get("median"), "prior_median": b.get("median"), "prior_mad": b.get("mad")}
        if z is None:
            out[m] = dict(row, robust_z=MS.na(why), exceeds_provisional_threshold=None)
            unavailable.append(m)
            continue
        exceeds = abs(z) > rules["abs_robust_z_threshold"]
        out[m] = dict(row, robust_z=round(z, 3), exceeds_provisional_threshold=exceeds)
        if exceeds:
            flags.append(m)
    scored = len(rules["metrics"]) - len(unavailable)
    st = ("PROVISIONAL_THRESHOLD_EXCEEDED" if flags else
          "PROVISIONAL_THRESHOLD_NOT_EXCEEDED" if scored else "NOT_COMPARABLE")
    return dict(common, status=st, prior_bes_id=prior["bes_id"], metrics=out, flags=flags,
                scores_unavailable=unavailable)


def prior_for(bes_root, fp_hash, run_id, before_run_id):
    """Latest earlier BES (by recording run id) with the same fingerprint, from the registry."""
    best = None
    for e in store.read_registry(bes_root):
        if e.get("event") != "CREATED" or e.get("fingerprint") != fp_hash or e.get("run_id") == run_id:
            continue
        if e.get("run_id", "") < before_run_id and (best is None or e["run_id"] > best["run_id"]):
            best = e
    if best is None:
        return None
    snap = store.load(bes_root, best["bes_id"])
    return {"bes_id": best["bes_id"], "baseline": snap["baseline"] if snap.get("baseline") else None}


def scan(run_id, setup_rec, raw_root=RAW, bes_root=BES_ROOT, config_path=CONFIG_PATH, cpi_fn=None, write=True):
    """Run BES v1.  cpi_fn(run_dir, starts, z_map, fp_hash, workers) -> (records, b_profiles, taus) may be injected
    (tests use a simulated fixture); the default is the frozen chain via measure.cpi_records."""
    from ..analysis.radar_input import open_run
    from ..dsp import rem as M
    cfg, cfg_sha = load_config(config_path)
    probs = SU.validate(setup_rec)
    if probs:
        raise ScanError("setup record rejected: " + "; ".join(probs))
    run_dir = os.path.join(raw_root, run_id)
    with open(os.path.join(run_dir, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    with open(os.path.join(run_dir, "capture.json"), encoding="utf-8") as f:
        meta = json.load(f)
    raw_check = MS.verify_manifest(run_dir, manifest)
    if not raw_check["all_ok"]:
        raise ScanError("RAW run does not verify against its manifest: scan stopped")
    run = open_run(run_dir, verify_iq=False)                       # every file was hashed by verify_manifest above
    with open(os.path.join(run_dir, "live_sync.json"), encoding="utf-8") as f:
        live = json.load(f)
    run["live_summary"] = live.get("summary")
    lm = meta.get("live_monitor", {})
    run["producer_dropped_bytes"] = lm.get("process", {}).get("producer_dropped_bytes", MS.na("not recorded"))

    rx = MS.receivers(meta, manifest)
    rb = MS.readback_checks(rx, cfg["rules"]["required"]["tuner"])
    st = MS.streams(run_dir, meta, manifest)
    occ = MS.occupancy(run_dir, meta, cfg["occupancy"])
    sy, starts = MS.sync(run)
    setup_probs = SU.against_recording(setup_rec, meta)

    z_map, cal_sha, cal_path = MS.load_frozen_calibration(ROOT, cfg["cpi"]["T_s"])
    from ..analysis import broadcast_003b as B3
    from ..dsp import caf as X
    processing = {"bes_method": cfg["method_version"], "bes_config_sha256": cfg_sha, "frozen_chain": B3.CONFIG,
                  "frozen_calibration_sha256": cal_sha}
    proc_hash = X.config_hash(processing)
    rx_id = sorted([lb, r["identity"]["usb_port_path"], r["identity"]["tuner"], r["identity"]["product"]]
                   for lb, r in rx.items())
    fp, fp_hash = fingerprint(run["settings"], rx_id, setup_rec, proc_hash)

    sel = MS.select_starts(starts, cfg["cpi"]["max_cpis"])
    recs, bs, taus = (cpi_fn or MS.cpi_records)(run_dir, sel, z_map, fp_hash, cfg["workers"])
    bl = M.Baseline(fp_hash)
    for r in recs:
        bl.add(r)
    ready, why_not = bl.ready()
    baseline = bl.freeze() if ready else None
    n_assessable = sum(1 for r in recs if r["quality"]["assessable"])

    req = cfg["rules"]["required"]
    lab = list(rx)
    # tri-state (method 1.1): True = measured pass, False = measured failure, None = UNAVAILABLE (never a pass)
    checks = {
        "raw_manifest_verified": raw_check["all_ok"],
        "recording_status_complete": tri([_measured(meta, "recording_status", lambda v: v == "complete"),
                                          _measured(manifest, "recording_status", lambda v: v == "complete")]),
        "setup_matches_recording": not setup_probs,
        "no_pinned_segments": tri(_measured(st[lb]["summary"], "pinned_segments", lambda v: v == 0) for lb in lab),
        "clip_frac_max": tri(_measured(st[lb]["summary"], "clip_frac_max", lambda v: v <= req["clip_frac_max"])
                             for lb in lab),
        "station_present_all_segments": tri(_measured(st[lb]["summary"], "station_present_all_segments", bool)
                                            for lb in lab),
        "gaps_over_queue_max": tri(_measured(st[lb]["timing"], "gaps_over_queue",
                                             lambda v: v <= req["gaps_over_queue_max"]) for lb in lab),
    }
    for name in ("rate_readback_matches", "frequency_readback_matches", "gain_readback_matches", "tuner", "agc_off",
                 "pll_locked_after_tune"):
        checks[name] = tri(rb[lb][name] for lb in lab)
    checks["no_recorder_loss"] = tri(_no_loss(rx[lb]["loss_indicators"]) for lb in lab)
    pdb = run["producer_dropped_bytes"]
    checks["no_producer_drops"] = (None if MS.is_na(pdb) or not isinstance(pdb, dict) else
                                   tri(None if v is None else v == 0 for v in pdb.values()))
    sync_valid = sy["validity"]["measured_valid_fraction"]
    verdict, reasons = evaluate(cfg["rules"], checks, sync_valid, ready, n_assessable)

    started = meta.get("started_wall")
    snap = {
        "schema": SNAPSHOT_SCHEMA, "method_version": cfg["method_version"],
        "config": {"path": _config_label(config_path), "sha256": cfg_sha, "status": cfg["status"]},
        "session": {"run_id": run_id, "recording_kind": manifest.get("kind"), "simulated": manifest.get("simulated"),
                    "measurement_start_wall": started,
                    "measurement_end_wall": _end_wall(started, meta.get("stopped_s")),
                    "warmup": {k: meta.get("warmup", {}).get(k) for k in ("started_wall", "elapsed_s", "ok")},
                    "timebase": {"wall_clock": "host local time as logged by the recorder (time zone not recorded)",
                                 "sample_index": "logical delivered samples per stream (dualfile); 50 ms sync blocks",
                                 "first_callback_skew_ms": meta.get("first_callback_skew_ms"),
                                 "timing_caveat": meta.get("timing_caveat")}},
        "setup": {"record": setup_rec, "sha256": SU.sha(setup_rec), "problems_against_recording": setup_probs,
                  "antenna_separation": "operator declaration only (setup.antenna_separation_declared); "
                                        "never inferred from USB identity or port paths"},
        "fingerprint": {"fields": fp, "hash": fp_hash},
        "software": software_revision(),
        "provenance": {"raw_manifest_sha256": canon.sha_bytes(open(os.path.join(run_dir, "manifest.json"), "rb").read()),
                       "raw_files": raw_check, "driver": manifest.get("dll", {}).get("sha256"),
                       "recorder_code_fingerprint": manifest.get("code_fingerprint"),
                       "frozen_calibration": {"path": cal_path, "sha256": cal_sha}, "processing_hash": proc_hash},
        "quality": {"receivers": rx, "readback_checks": rb, "streams": st, "sync": sy},
        "measured": {"spectral_occupancy": occ,
                     "reference_carrier_to_floor_db": st.get("ref", {}).get("carrier_to_floor_db"),
                     "surveillance_carrier_to_floor_db": st.get("surv", {}).get("carrier_to_floor_db"),
                     "cross_receiver_coherence_abs_rho": sy["coherence_abs_rho_valid_blocks"],
                     "rem_metric_distributions": {m: canon.robust([r["measured"].get(m) for r in recs
                                                                   if r["quality"]["assessable"]])
                                                  for m in M.BASELINE_METRICS},
                     "background_profile": MS.background_profile(bs, taus) if recs else MS.na("no CPI processed"),
                     "spectral_line_count": MS.na(cfg["cpi"]["spectral_lines_note"])},
        "cpis": {"accepted_by_frozen_grid": len(starts), "selected": sel, "processed": len(recs),
                 "assessable": n_assessable,
                 "unassessable_reasons": _tally([x for r in recs for x in r["quality"]["reasons"]])},
        "baseline": baseline, "baseline_status": "READY" if ready else "INSUFFICIENT_BASELINE",
        "baseline_not_ready_reasons": why_not,
        "checks": checks, "check_status": {k: status(v) for k, v in checks.items()},
        "check_status_legend": "PASS = measured and within the rule; FAIL = measured and outside it; UNAVAILABLE = "
                               "not measured (never treated as a pass)",
        "verdict": verdict, "verdict_reasons": reasons,
        "verdict_status": "PROVISIONAL: acceptance rules are predeclared but not yet operator-approved",
        "uncertainty_and_limitations": {
            "sync_measurement_noise": sy["measurement_noise"],
            "baseline_spread": "per-metric MAD and 1-99 % quantiles in 'baseline' describe within-session variability",
            "unavailable_metrics": _unavailable_paths({"quality": {"receivers": rx}, "measured": {
                "spectral_line_count": MS.na(cfg["cpi"]["spectral_lines_note"])}}),
            "cannot_establish": CANNOT_ESTABLISH},
        "rem_records_sha256": canon.sha_bytes(_jsonl(recs)),
    }
    if write:
        snap["comparison"] = compare(baseline, prior_for(bes_root, fp_hash, run_id, run_id), cfg["rules"]["drift_screen"])
    body = canon.plain(snap)
    bes_id = f"BES1_{run_id[:15]}_{fp_hash[:8]}_{canon.sha(body)[:12]}"
    snap_full = dict(body, bes_id=bes_id)
    if not write:
        return snap_full, recs
    from . import report
    d, event = store.write(bes_root, bes_id, (canon.dumps(snap_full) + "\n").encode(), _jsonl(recs),
                           report.render(snap_full),
                           {"run_id": run_id, "fingerprint": fp_hash, "snapshot_sha256": canon.sha(snap_full),
                            "verdict": verdict,
                            "scanned_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    return snap_full, {"dir": d, "event": event}


def _config_label(path):
    """Repository-relative config path (forward slashes); only the file name for a config outside the repository
    (the SHA-256 beside it is the identity)."""
    rel = os.path.relpath(os.path.abspath(path), ROOT)
    return os.path.basename(path) if rel.startswith("..") or os.path.isabs(rel) else rel.replace(os.sep, "/")


def _no_loss(x):
    """Recorder loss counters of one receiver, tri-state: any measured loss is a FAIL even if other counters are
    missing; otherwise any missing counter makes the result UNAVAILABLE."""
    vals = {k: x.get(k) for k in ("ram_overflow", "rejected_bytes", "unwritten_bytes")}
    got = {k: v for k, v in vals.items() if v is not None and not MS.is_na(v)}
    if got.get("ram_overflow") or any(got.get(k, 0) != 0 for k in ("rejected_bytes", "unwritten_bytes")):
        return False
    return None if len(got) < len(vals) else True


def _jsonl(recs):
    return "".join(canon.dumps(r) + "\n" for r in recs).encode()


def _tally(xs):
    out = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items()))


def _end_wall(started, stopped_s):
    if not started or stopped_s is None:
        return MS.na("start time or stop offset not recorded")
    try:
        t = dt.datetime.fromisoformat(started) + dt.timedelta(seconds=float(stopped_s))
        return t.isoformat(timespec="milliseconds")
    except ValueError:
        return MS.na("start time not parseable")


def _unavailable_paths(o, path=""):
    out = []
    if isinstance(o, dict):
        if o.get("status") == MS.UNAVAILABLE:
            return [f"{path}: {o.get('reason')}"]
        for k, v in o.items():
            out += _unavailable_paths(v, f"{path}.{k}" if path else k)
    return out
