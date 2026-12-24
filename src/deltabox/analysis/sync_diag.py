"""Phase 5 Task 005A-2: offline, read-only synchronisation diagnostics of dual-capture recordings.

    deltabox-bench sync-diag RUN_ID [RUN_ID ...] [--all] [--replay] [--no-iq] [--out DIR]

Inputs are the frozen live-monitor outputs (live_sync_rows.jsonl, live_sync.json) and, unless --no-iq, the recorded IQ.
Every file is checked against the run's manifest SHA-256 before it is read (analysis.radar_input.open_run); IQ is
memmapped read-only.  Nothing is written next to the RAW files: results go to results/processed/sync_diag/<run_id>/
(sync_diag.json, sync_diag.txt) or --out.

What it does NOT do: it changes no sample alignment, no block validity, no CPI acceptance and no threshold.  Block
validity is the unchanged dsp/cpi.block_ok; CPI acceptance is the unchanged dsp/cpi.valid_starts with the frozen 003B
parameters (broadcast_003b: 2 s CPIs, guard 20, 40-block grid).  It uses no new synchroniser or predictor: every
prediction quoted is the one the frozen causal Tracker made and logged (D_hat, innov, phase_resid).

Reported per recording
  * measured validity, longest valid stretch, invalid-episode statistics, lock/unlock transitions by cause
  * failure causes (one class per non-measured block):
      LOW_INFO_CONFIRMED    status unresolved/weak (no timing in the 50 ms block); the first measured block after the
                            episode has |innov| < min(0.25, max(5 sigma_D, 0.05)) samples against the Tracker's coasted
                            prediction, i.e. no delay change >= that bound happened inside the episode
      LOW_INFO_UNCONFIRMED  the same, but the post-episode check failed or was impossible
      REACQUIRED            confident only in the +-20 ms re-acquisition search (whose main-lobe limit is 64 lags,
                            not 8): not a better measurement than a tracking block
      DISCONTINUITY         blocks around a declared step (block_first - 1 .. block_detect)
      TRANSIENT             confident blocks held 'pending' that resolved without a step
      AMBIGUOUS_PEAK        status ambiguous / edge
      MONITOR_GAP           blocks inside an invalid_interval event
      UNEXPLAINED           anything else
  * low-information evidence from the IQ: reference FM deviation, carrier power fraction, recomputed correlation
    main-lobe width (and a determinism check: recomputed status == logged status)
  * steps: VERIFIED_SAMPLE_LOSS_SIGNATURE (declared by the frozen tracker AND consistent with the physical signature:
    whole raw samples plus the predicted mixer phase jump) versus STEP_NOT_SAMPLE_LOSS (declared, signature
    inconsistent).  'Verified' means signature-consistent; it does not prove the cause.
  * innovation screen (diagnostic flags only, see screen()): SUSPECTED_DISCONTINUITY flags, never merged with steps
  * frozen 003B CPI acceptance (count, positions, rejection reasons)
  * measurement uncertainty: model-free delay / phase noise from second differences of measured blocks
"""
import json
import os

import numpy as np

from ..capture import dualfile as DF
from ..dsp import align as A
from ..dsp import cpi as P
from . import broadcast_003b as B3
from .radar_input import RecordingSource, open_run

VERSION = "sync-diag-1.0"
OUT = "sync_diag"
SCREEN = {"id": "deltabox.sync_diag.innovation_screen/1", "k_sigma": 5.0, "min_delay_samples": 0.05,
          "min_phase_rad": 0.05, "warmup_measured_blocks": 10,
          "sigma": "1.4826 x MAD of the logged innov / phase_resid over measured blocks",
          "effect": "FLAG ONLY - no alignment, validity, CPI or threshold is changed"}
CONFIRM = {"max_abs_delay_samples": 0.25, "k_sigma": 5.0, "min_delay_samples": 0.05}
LIMITATIONS = [
    "Post-episode confirmation tests the DELAY only; a carrier-phase change inside a low-information episode is not "
    "tested (that needs a calibrated phase model, which is research-only and not used here).",
    "A confirmed episode excludes delay changes above the stated bound, not smaller ones (003C-C: changes <= 0.05 "
    "samples inside 2-block gaps are undetectable).",
    "'VERIFIED_SAMPLE_LOSS_SIGNATURE' means the declared step matches the physical signature of lost raw samples; "
    "a coincidental match by another cause cannot be excluded.",
    "Innovation-screen flags are suspicions against the frozen Tracker's own prediction and its robust noise scale; "
    "they are not detections of misalignment and change nothing.",
    "Sigma estimates are per recording; recordings shorter than ~10 s give unstable estimates.",
    "Replayed rows (--replay, recordings without live-monitor rows) come from the unchanged live engine run offline; "
    "they are diagnostics only and are never used by a frozen analysis.",
]


# ===================================================================== helpers
def _mad_sigma(x):
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    return float(1.4826 * np.median(np.abs(x - np.median(x)))) if len(x) else float("nan")


def _wrap(x):
    return np.angle(np.exp(1j * np.asarray(x, float)))


def runs_of(mask):
    m = np.concatenate([[False], np.asarray(mask, bool), [False]])
    d = np.diff(m.astype(int))
    s, e = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    return list(zip(s.tolist(), (e - s).tolist()))


def step_blocks(events):
    out = set()
    for e in events:
        if e.get("type") == "step":
            out.update(range(int(e["block_first"]) - 1, int(e["block_detect"]) + 1))
    return out


def gap_blocks(rows, events):
    out = set()
    for e in events:
        if e.get("type") == "invalid_interval":
            for r in rows:
                if e["t_from"] <= float(r["t_s"]) < e["t_to"]:
                    out.add(int(r["k"]))
    return out


def noise(rows, ok):
    """Model-free measurement noise: robust sigma of second differences of consecutive measured blocks / sqrt(6)."""
    out = {}
    k = np.array([int(r["k"]) for r in rows])
    for key in ("D_meas", "Phi_meas"):
        x = np.array([float(r[key]) for r in rows])
        d2 = [x[i + 1] - 2 * x[i] + x[i - 1] for i in range(1, len(x) - 1)
              if ok[i - 1] and ok[i] and ok[i + 1] and k[i + 1] - k[i - 1] == 2]
        d2 = _wrap(d2) if key == "Phi_meas" else np.asarray(d2)
        out[key] = {"sigma": _mad_sigma(d2) / np.sqrt(6) if len(d2) else None, "n": int(len(d2))}
    return {"delay_samples": out["D_meas"]["sigma"], "phase_rad": out["Phi_meas"]["sigma"], "n": out["D_meas"]["n"]}


# ===================================================================== innovation screen (diagnostic only)
def screen(rows, events, ok, params=SCREEN):
    """Flag MEASURED blocks whose logged innovation against the frozen Tracker's prediction is improbable:
    |innov| > max(k sigma_D, min_delay) or |phase_resid| > max(k sigma_P, min_phase).  Blocks around declared steps
    are excluded (the tracker already handles them; they are reported as steps, not flags), and so are the first
    `warmup_measured_blocks` measured blocks after an acquisition or a declared step (the Tracker's 0.5 s history is
    still filling there; its phase prediction rests on a single anchor).  'transient' events
    (pending blocks that resolved without a step) are reported as flags too.  Returns (flags, scale).
    FLAGS ONLY: nothing here changes alignment, block validity or CPI acceptance."""
    innov = np.array([float(r["innov"]) for r in rows])
    ph = np.array([float(r["phase_resid"]) for r in rows])
    k = np.array([int(r["k"]) for r in rows])
    sb = step_blocks(events)
    restart = {int(e["block_detect"]) + 1 for e in events if e.get("type") == "step"}
    t = np.array([float(r["t_s"]) for r in rows])
    for e in events:                                   # later acquisitions (live acquisition retries) restart the history
        if e.get("type") == "lock" and e.get("via") == "acquisition" and (t >= e["t"]).any():
            restart.add(int(k[np.argmax(t >= e["t"])]))
    warm = np.zeros(len(rows), bool)
    c = 0
    for i in range(len(rows)):
        if i == 0 or k[i] in restart:
            c = 0
        warm[i] = c < params["warmup_measured_blocks"]
        c += int(ok[i])
    use = ok & ~np.isin(k, list(sb)) & ~warm
    sD, sP = _mad_sigma(innov[use]), _mad_sigma(_wrap(ph[use]))
    thD = max(params["k_sigma"] * sD, params["min_delay_samples"])
    thP = max(params["k_sigma"] * sP, params["min_phase_rad"])
    flags = []
    for i in np.flatnonzero(use):
        why = []
        if abs(innov[i]) > thD:
            why.append("delay")
        if abs(_wrap(ph[i])) > thP:
            why.append("phase")
        if why:
            flags.append({"type": "SUSPECTED_DISCONTINUITY", "source": "innovation", "k": int(k[i]),
                          "t_s": round(float(rows[i]["t_s"]), 4), "innov_samples": round(float(innov[i]), 5),
                          "phase_resid_rad": round(float(_wrap(ph[i])), 5), "exceeds": why})
    for e in events:
        if e.get("type") == "transient":
            flags.append({"type": "SUSPECTED_DISCONTINUITY", "source": "transient_event", "t_s": round(float(e["t_first"]), 4),
                          "blocks": e.get("blocks"), "max_innov_samples": round(float(e.get("max_innov", 0.0)), 5)})
    return flags, {"sigma_delay_samples": sD, "sigma_phase_rad": sP, "threshold_delay_samples": thD,
                   "threshold_phase_rad": thP, "screened_blocks": int(use.sum())}


def classify_steps(events):
    out = []
    for e in events:
        if e.get("type") != "step":
            continue
        sig = e.get("classification") == "consistent_with_sample_loss"
        out.append({"type": "VERIFIED_SAMPLE_LOSS_SIGNATURE" if sig else "STEP_NOT_SAMPLE_LOSS",
                    "t_s": round(float(e["t_first"]), 4), "size_channel_samples": round(float(e["size"]), 3),
                    "raw_samples": round(float(e.get("raw_samples", 2 * e["size"])), 2), "lost_by": e.get("lost_by"),
                    "via": e.get("via"), "phase_err_rad": e.get("phase_err_rad"),
                    "block_first": int(e["block_first"]), "block_detect": int(e["block_detect"])})
    return out


# ===================================================================== failure taxonomy (logged quantities only)
CLASSES = ("MEASURED", "LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED", "REACQUIRED", "DISCONTINUITY", "TRANSIENT",
           "AMBIGUOUS_PEAK", "MONITOR_GAP", "UNEXPLAINED")


def classify_blocks(rows, events, ok, sigma_delay):
    n = len(rows)
    k = np.array([int(r["k"]) for r in rows])
    st = np.array([r["status"] for r in rows])
    state = np.array([r["state"] for r in rows])
    innov = np.array([float(r["innov"]) for r in rows])
    sb, gb = step_blocks(events), gap_blocks(rows, events)
    cls = np.array(["UNEXPLAINED"] * n, dtype=object)
    for i in range(n):
        if ok[i]:
            cls[i] = "MEASURED"
        elif k[i] in gb:
            cls[i] = "MONITOR_GAP"
        elif k[i] in sb or state[i] == "step_declared":
            cls[i] = "DISCONTINUITY"
        elif state[i] == "reacquired":
            cls[i] = "REACQUIRED"
        elif state[i] == "pending":
            cls[i] = "TRANSIENT"
        elif st[i] in ("ambiguous", "edge"):
            cls[i] = "AMBIGUOUS_PEAK"
    bound = min(CONFIRM["max_abs_delay_samples"], max(CONFIRM["k_sigma"] * sigma_delay, CONFIRM["min_delay_samples"])) \
        if np.isfinite(sigma_delay) else CONFIRM["max_abs_delay_samples"]
    episodes = []
    for s, L in runs_of(~ok):
        idx = range(s, s + L)
        low = [i for i in idx if cls[i] == "UNEXPLAINED" and st[i] in ("unresolved", "weak")]
        if not low:
            continue
        j = s + L
        contiguous = j < n and k[j] == k[s + L - 1] + 1
        conf = bool(contiguous and ok[j] and k[j] not in sb and abs(innov[j]) < bound)
        for i in low:
            cls[i] = "LOW_INFO_CONFIRMED" if conf else "LOW_INFO_UNCONFIRMED"
        episodes.append({"t_s": round(float(rows[s]["t_s"]), 4), "blocks": L, "low_info_blocks": len(low),
                         "confirmed": conf, "post_innov_samples": round(float(innov[j]), 5) if j < n else None})
    return cls, episodes, bound


# ===================================================================== IQ evidence
def iq_features(run, rows, half=64):
    src = run["src"]
    fs, N = run["fs"], run["N"]
    out = {"dev_hz": [], "carrier_db": [], "hw": [], "status_re": [], "ok_index": []}
    for i, r in enumerate(rows):
        p, D, cf = int(r["p"]), float(r["D_hat"]), float(r["cfo_hat"])
        Li = int(round(D))
        try:
            s = src["surv"].get(p, p + N)
            rx = src["ref"].get(p + Li - half, p + Li + N + half)
        except IndexError:
            continue
        pa = A.peak_analysis(np.abs(A.xcorr(A.cfo_rotate(s, p, cf, fs), rx, half)))
        x = rx[half:half + N].astype(np.complex128)
        f = np.angle(x[1:] * np.conj(x[:-1])) * fs / (2 * np.pi)
        X = np.abs(np.fft.fft(x)) ** 2
        fr = np.fft.fftfreq(N, 1 / fs)
        out["dev_hz"].append(float(np.std(f)))
        out["carrier_db"].append(float(10 * np.log10(max(X[np.abs(fr) < 500].sum() / X.sum(), 1e-12))))
        out["hw"].append(int(pa["mainlobe_hw"]))
        out["status_re"].append(pa["status"])
        out["ok_index"].append(i)
    return {k: np.asarray(v) for k, v in out.items()}


def _q(x):
    x = np.asarray(x, float)
    return [round(float(np.percentile(x, q)), 2) for q in (10, 50, 90)] if len(x) else None


# ===================================================================== loading (incl. optional replay)
def load(run_dir, replay=False):
    if os.path.exists(os.path.join(run_dir, "live_sync_rows.jsonl")):
        run = open_run(run_dir, verify_iq=True)
        run["rows_source"] = "live monitor (frozen)"
        return run
    if not replay:
        raise SystemExit(f"{os.path.basename(run_dir)}: no live-monitor rows (use --replay for a diagnostic replay)")
    from ..dsp.live import LiveSync
    man = json.load(open(os.path.join(run_dir, "manifest.json")))
    for fn in ("iq_ref.u8", "iq_surv.u8"):
        if DF.sha256_file(os.path.join(run_dir, fn)) != man["files"][fn]["sha256"]:
            raise SystemExit(f"{fn}: manifest SHA-256 mismatch - stopped")
    meta, st = DF.load_capture(run_dir)
    rate, off = meta["streams"][0]["sample_rate"], meta["streams"][0]["station_offset_hz"]
    raw = {lb: st[lb]["iq"] for lb in ("ref", "surv")}
    n = min(len(raw["ref"]), len(raw["surv"])) // 2 - int(0.2 * rate)
    ls = LiveSync(rate, off, block_s=0.05, hist_s=0.5, max_backlog_s=2.0, buffer_s=4.0, keep_rows=True)
    step_, k = int(0.02 * rate), 0
    while True:
        k += 1
        avail = {lb: min(n, k * step_) for lb in raw}
        ls.poll(raw, avail)
        while ls.can_advance() and ls.poll(raw, avail):
            pass
        if all(v >= n for v in avail.values()):
            break
    src = {lb: RecordingSource(st[lb]["iq"], rate, off) for lb in ("ref", "surv")}
    return {"run_id": meta["run_id"], "dir": run_dir, "meta": meta, "rows": ls.cs.rows, "events": ls.cs.events,
            "src": src, "fs": rate // A.CH_DECIM, "N": int(round(0.05 * rate / A.CH_DECIM)),
            "verified": {"iq_ref.u8": True, "iq_surv.u8": True},
            "rows_source": "REPLAY of the unchanged live engine (diagnostic only)"}


# ===================================================================== main analysis
def diagnose(run, with_iq=True):
    rows, ev = run["rows"], run["events"]
    ok = np.array([P.block_ok(r) for r in rows])
    n = len(rows)
    dur = n * 0.05
    nz = noise(rows, ok)
    flags, scale = screen(rows, ev, ok)
    cls, episodes, bound = classify_blocks(rows, ev, ok, scale["sigma_delay_samples"])
    steps = classify_steps(ev)
    starts, rej = P.valid_starts(rows, int(round(2.0 / 0.05)), B3.NB, ev, B3.FS, guard=B3.GUARD)
    good = runs_of(ok)
    bad = runs_of(~ok)
    lens = np.array([L for _, L in bad], int)
    unl = [e for e in ev if e.get("type") == "unlock"]
    meta = run["meta"]
    res = {"version": VERSION, "run_id": run["run_id"], "rows_source": run["rows_source"], "verified": run["verified"],
           "started_wall": meta.get("started_wall"),
           "gain_db": {s["label"]: s["configured"]["gain_tenth_db"] / 10 for s in meta["streams"]},
           "blocks": n, "duration_s": round(dur, 2),
           "validity": {"measured_valid_fraction": round(float(ok.mean()), 4) if n else None,
                        "longest_valid_blocks": int(max((L for _, L in good), default=0)),
                        "longest_valid_s": round(max((L for _, L in good), default=0) * 0.05, 2),
                        "invalid_episodes": len(bad), "invalid_episodes_per_min": round(len(bad) / (dur / 60), 2) if n else None,
                        "episode_lengths_1_2_3to10_gt10": [int((lens == 1).sum()), int((lens == 2).sum()),
                                                           int(((lens >= 3) & (lens <= 10)).sum()), int((lens > 10).sum())]},
           "lock_transitions": {"lock": sum(1 for e in ev if e.get("type") == "lock"), "unlock": len(unl),
                                "unlock_via": {v: sum(1 for e in unl if e.get("via") == v) for v in sorted({e.get("via") for e in unl})}},
           "failure_causes": {c: int((cls == c).sum()) for c in CLASSES},
           "low_info_episodes": {"n": len(episodes), "confirmed": sum(1 for e in episodes if e["confirmed"]),
                                 "confirmation_bound_samples": round(bound, 4), "unconfirmed": [e for e in episodes if not e["confirmed"]]},
           "reacquisitions": {"blocks": int((cls == "REACQUIRED").sum()),
                              "events": sum(1 for r in rows if r["state"] == "reacquired"),
                              "note": "re-acquisition search accepts main lobes up to 64 lags (tracking: 8)"},
           "steps": {"verified_sample_loss_signature": sum(1 for s in steps if s["type"] == "VERIFIED_SAMPLE_LOSS_SIGNATURE"),
                     "not_sample_loss": sum(1 for s in steps if s["type"] == "STEP_NOT_SAMPLE_LOSS"),
                     "per_min": round(len(steps) / (dur / 60), 2) if n else None, "list": steps},
           "innovation_screen": {**SCREEN, **scale, "flags": len(flags), "flag_list": flags},
           "cpi_003b": {"accepted": len(starts), "starts": starts, "rejections": rej,
                        "rule": "dsp/cpi.valid_starts, T = 2 s (40 blocks), guard 20, hop 40 (frozen 003B)"},
           "uncertainty": {"measurement_noise_delay_samples": nz["delay_samples"], "measurement_noise_phase_rad": nz["phase_rad"],
                           "from_second_differences_n": nz["n"]},
           "limitations": LIMITATIONS}
    if with_iq and n:
        f = iq_features(run, rows)
        ii = f["ok_index"].astype(int)
        cl = cls[ii]
        logged = np.array([rows[i]["status"] for i in ii])
        lowm = np.isin(cl, ["LOW_INFO_CONFIRMED", "LOW_INFO_UNCONFIRMED"])
        res["low_info_evidence"] = {
            "ref_fm_deviation_hz_p10_50_90": {"measured": _q(f["dev_hz"][cl == "MEASURED"]), "low_info": _q(f["dev_hz"][lowm])},
            "carrier_fraction_db_p10_50_90": {"measured": _q(f["carrier_db"][cl == "MEASURED"]), "low_info": _q(f["carrier_db"][lowm])},
            "mainlobe_halfwidth_lags_p10_50_90": {"measured": _q(f["hw"][cl == "MEASURED"]), "low_info": _q(f["hw"][lowm])},
            "blocks_with_deviation_below_15khz": round(float(np.mean(f["dev_hz"] < 15_000)), 4),
            "low_info_blocks_with_deviation_below_15khz": round(float(np.mean(f["dev_hz"][lowm] < 15_000)), 4) if lowm.any() else None,
            "status_reproduced_fraction": round(float(np.mean(logged == f["status_re"])), 5)}
    res["_classes"] = cls.tolist()
    return res


def text(res):
    v, fc, s, sc = res["validity"], res["failure_causes"], res["steps"], res["innovation_screen"]
    nm = sum(c for k, c in fc.items() if k != "MEASURED")
    L = [f"sync-diag {res['version']}  {res['run_id']}  ({res['rows_source']})",
         f"  manifest verified: {all(res['verified'].values())}   blocks {res['blocks']} ({res['duration_s']} s)",
         f"  measured valid {100 * v['measured_valid_fraction']:.2f} %   longest valid {v['longest_valid_s']} s   "
         f"invalid episodes {v['invalid_episodes_per_min']}/min (lengths 1/2/3-10/>10: {v['episode_lengths_1_2_3to10_gt10']})",
         f"  failure causes ({nm} non-measured blocks): " + ", ".join(f"{k} {c}" for k, c in fc.items() if c and k != "MEASURED"),
         f"  low-info episodes {res['low_info_episodes']['n']}, confirmed {res['low_info_episodes']['confirmed']} "
         f"(post-episode |innov| < {res['low_info_episodes']['confirmation_bound_samples']} samples)",
         f"  reacquisition blocks {res['reacquisitions']['blocks']}   lock/unlock {res['lock_transitions']['lock']}/{res['lock_transitions']['unlock']}",
         f"  steps: {s['verified_sample_loss_signature']} sample-loss signature, {s['not_sample_loss']} other ({s['per_min']}/min)",
         f"  innovation screen (flags only): {sc['flags']} SUSPECTED_DISCONTINUITY of {sc['screened_blocks']} measured blocks "
         f"(thresholds {sc['threshold_delay_samples']:.4f} samples / {sc['threshold_phase_rad']:.4f} rad)",
         f"  frozen 003B CPIs accepted: {res['cpi_003b']['accepted']}   rejections {res['cpi_003b']['rejections']}",
         f"  measurement noise: delay {res['uncertainty']['measurement_noise_delay_samples']:.4f} samples, "
         f"phase {res['uncertainty']['measurement_noise_phase_rad']:.4f} rad"]
    if "low_info_evidence" in res:
        e = res["low_info_evidence"]
        L.append(f"  IQ evidence: ref deviation median measured {e['ref_fm_deviation_hz_p10_50_90']['measured'][1] / 1e3:.1f} kHz"
                 + (f", low-info {e['ref_fm_deviation_hz_p10_50_90']['low_info'][1] / 1e3:.1f} kHz" if e['ref_fm_deviation_hz_p10_50_90']['low_info'] else "")
                 + f"; status reproduced {100 * e['status_reproduced_fraction']:.2f} %")
    return "\n".join(L)


def _j(o):
    if isinstance(o, dict):
        return {str(k): _j(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_j(v) for v in o]
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, float) and not np.isfinite(o):
        return None
    return o


def run_ids_all(raw_root, replay):
    out = []
    for d in sorted(os.listdir(raw_root)):
        p = os.path.join(raw_root, d)
        if "dual_capture" not in d or not os.path.exists(os.path.join(p, "iq_ref.u8")):
            continue
        has_rows = os.path.exists(os.path.join(p, "live_sync_rows.jsonl"))
        if has_rows or replay:
            try:
                cap = json.load(open(os.path.join(p, "capture.json")))
            except (OSError, ValueError):
                continue
            ce = cap.get("control_experiment") or {}
            inputs = ce.get("inputs") or {}
            if "terminator" in inputs.values():               # terminated chains carry no station: nothing to sync
                continue
            if has_rows or cap.get("requested_seconds", 0) >= 15:
                out.append(d)
    return out


def cmd_sync_diag(a):
    from ..provenance.runs import PROCESSED, RAW
    ids = run_ids_all(RAW, a.replay) if a.all else a.run_id
    if not ids:
        raise SystemExit("no run ids (give RUN_ID ... or --all)")
    summary = []
    for rid in ids:
        run = load(os.path.join(RAW, rid), replay=a.replay)
        res = diagnose(run, with_iq=not a.no_iq)
        out = os.path.join(a.out or os.path.join(PROCESSED, OUT), rid)
        os.makedirs(out, exist_ok=True)
        cls = res.pop("_classes")
        json.dump(_j(dict(res, block_classes=cls)), open(os.path.join(out, "sync_diag.json"), "w"), indent=1)
        t = text(res)
        open(os.path.join(out, "sync_diag.txt"), "w", encoding="utf-8").write(t + "\n")
        print(t, flush=True)
        summary.append({"run_id": rid, "valid": res["validity"]["measured_valid_fraction"],
                        "cpi_003b": res["cpi_003b"]["accepted"], "flags": res["innovation_screen"]["flags"],
                        "steps_sample_loss": res["steps"]["verified_sample_loss_signature"],
                        "steps_other": res["steps"]["not_sample_loss"], "failure_causes": res["failure_causes"]})
    if len(ids) > 1:
        p = os.path.join(a.out or os.path.join(PROCESSED, OUT), "summary.json")
        json.dump(_j({"version": VERSION, "runs": summary}), open(p, "w"), indent=1)


def register(sub):
    p = sub.add_parser("sync-diag", help="Phase 5 Task 005A-2: offline, read-only synchronisation diagnostics "
                                         "(validity, failure causes, steps, innovation flags, frozen CPI counts)")
    p.add_argument("run_id", nargs="*", help="dual-capture run id(s) under results/raw")
    p.add_argument("--all", action="store_true", help="every antenna-connected dual capture (with live rows, or --replay)")
    p.add_argument("--replay", action="store_true",
                   help="recordings without live-monitor rows: replay the unchanged live engine offline (diagnostic only)")
    p.add_argument("--no-iq", action="store_true", help="skip the IQ evidence (faster; rows and events only)")
    p.add_argument("--out", help="output root (default results/processed/sync_diag)")
    p.set_defaults(func=cmd_sync_diag)
