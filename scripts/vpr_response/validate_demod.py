"""Validate the Python demodulator (fmref) against recorded RX-A audio (L2) of a sealed session.

Replays audio_index.jsonl in order.  A "run" is a maximal sequence of consecutive valid rows with contiguous bytes; the
app starts every run from reset (silence() resets after each muted span).  A run is comparable only when every one of
its bytes lies inside the recorded RX-A IQ window; runs cut by the window edges are not compared (their state at the
cut is unknown) and are counted as such.  For each comparable run: demodulate from reset, quantise as the app does,
compare with the recorded samples of the run.

Acceptance (declared before use on hardware evidence): every comparable run has the same sample count, max |delta| <= 1
LSB and >= 99.9 % identical samples.  Otherwise the port is NOT VALIDATED and must not be used to interpret RX-B."""
import numpy as np

from . import fmref

VERSION = "validate_demod/1"
MAX_LSB = 1
MIN_IDENTICAL = 0.999


FLOAT_TOL = 1e-6          # the M21 DSP equivalence tolerance for audio samples (android/docs/M21_DSP_EQUIVALENCE.md)


def check_kotlin_reference(fixture_dir):
    """Replays the Kotlin DSP-equivalence fixture (DspEquivalenceTest export: iq.u8, ops.txt, fm_ref.f32): FMP = process
    [off, off+len) continuing the current run, FMS = silence(bytes) -> zeros (count from the demodulator counters) then
    reset, FMR = reset.  Compares every output with the Kotlin float reference and every per-op count."""
    import os
    iq = np.fromfile(os.path.join(fixture_dir, "iq.u8"), dtype=np.uint8)
    ref = np.fromfile(os.path.join(fixture_dir, "fm_ref.f32"), dtype="<f4")
    ops = [l.split() for l in open(os.path.join(fixture_dir, "ops.txt")) if l.strip()]
    rate = int(ops[0][1]) if ops and ops[0][0] == "CFG" else 1_024_000
    p = fmref.FmParams(in_rate=rate)
    out, counts_bad, run, run_counts = [], [], [], []

    def flush():
        if not run:
            return 0, 0
        y = fmref.demod_run(np.concatenate([iq[o:o + n] for o, n, _ in run]), p).astype(np.float32)
        k, nin = 0, 0
        for o, n, c in run:
            nin += n // 2
            upto = (nin // p.d1) // p.d2
            got = upto - k
            if got != c:
                counts_bad.append(("FMP", o, n, c, got))
            out.extend(y[k:upto]); k = upto
        nin_total = sum(n // 2 for _, n, _ in run)
        return nin_total % p.d1, (nin_total // p.d1) % p.d2

    for op in ops[1:]:
        if op[0] == "FMP":
            run.append((int(op[1]), int(op[2]), int(op[3])))
        elif op[0] in ("FMS", "FMR"):
            c1, c2 = flush()
            run.clear()
            if op[0] == "FMS":
                b, c = int(op[1]), int(op[2])
                n = (b // 2 + c1 + c2 * p.d1) // (p.d1 * p.d2)
                if n != c:
                    counts_bad.append(("FMS", b, c, n))
                out.extend([np.float32(0)] * n)
        elif op[0] == "END":
            flush(); run.clear()
    y = np.asarray(out, dtype=np.float32)
    same_len = len(y) == len(ref)
    d = np.abs(y.astype(np.float64) - ref.astype(np.float64)) if same_len else None
    mx = float(d.max()) if same_len and len(d) else None
    return {"fixture": os.path.basename(os.path.normpath(fixture_dir)), "outputs_ref": int(len(ref)), "outputs_port": int(len(y)),
            "count_mismatches": counts_bad, "max_abs_diff": mx, "tolerance": FLOAT_TOL,
            "verdict": "PASS" if same_len and not counts_bad and mx is not None and mx <= FLOAT_TOL else "FAIL"}


def runs_from_index(rows):
    """[(slot, byte_from, byte_to, sample_from, sample_to, [row indices])] of valid runs; also reports gaps/odd rows"""
    runs, cur, problems = [], None, []
    for i, r in enumerate(rows):
        if r["valid"] and r["to_accepted"] > r["from_accepted"]:
            if cur and r["from_accepted"] == cur[2] and r["sample_from"] == cur[4] and r["slot"] == cur[0]:
                cur = (cur[0], cur[1], r["to_accepted"], cur[3], r["sample_to"], cur[5] + [i])
            else:
                if cur:
                    runs.append(cur)
                    if r["slot"] == cur[0] and r["from_accepted"] != cur[2]:
                        problems.append(f"slot {r['slot']}: valid rows not contiguous at byte {cur[2]}")
                cur = (r["slot"], r["from_accepted"], r["to_accepted"], r["sample_from"], r["sample_to"], [i])
        else:
            if cur:
                runs.append(cur)
                cur = None
    if cur:
        runs.append(cur)
    return runs, problems


def validate(session, role="RX-A", params=None):
    rows = session.audio_index()
    if rows is None or session.audio_samples() is None:
        return {"version": VERSION, "verdict": "NOT EVALUABLE", "reason": "no recorded audio (audio_A.s16le / audio_index.jsonl)"}
    p = params or fmref.FmParams.from_manifest(session.manifest)
    gaps = (session.manifest.get("audio") or {}).get("input_gaps", 0)
    runs, problems = runs_from_index(rows)
    window = session.iq_window(role)
    res, skipped = [], {"outside_window": 0, "cut_by_window": 0}
    for slot, b0, b1, s0, s1, idx in runs:
        if window is None or b1 <= window[0] or b0 >= window[1]:
            skipped["outside_window"] += 1
            continue
        if b0 < window[0]:
            skipped["cut_by_window"] += 1               # the state at the window start is unknown: not comparable
            continue
        prefix = b1 > window[1]
        hi = min(b1, window[1]) & ~1
        iq = session.iq_bytes(role, b0, hi)
        got = fmref.to_int16(fmref.demod_run(iq, p))
        # causal: a run that starts inside the window from reset is exact on the outputs whose inputs were recorded
        rec = session.audio_samples(s0, s0 + len(got)) if prefix else session.audio_samples(s0, s1)
        if prefix and s0 + len(got) > s1:
            got, rec = got[:s1 - s0], session.audio_samples(s0, s1)
        n_ok = len(got) == len(rec) and (prefix or len(got) == s1 - s0)
        if n_ok:
            d = np.abs(got.astype(np.int32) - rec.astype(np.int32))
            mx, ident = int(d.max()) if len(d) else 0, float((d == 0).mean()) if len(d) else 1.0
        else:
            mx, ident = None, None
        res.append({"slot": slot, "bytes": [b0, b1], "samples": [s0, s1], "compared": "PREFIX" if prefix else "FULL",
                    "n_recorded": int(len(rec)), "n_port": int(len(got)),
                    "count_match": n_ok, "max_abs_lsb": mx, "identical_fraction": ident,
                    "pass": bool(n_ok and mx <= MAX_LSB and ident >= MIN_IDENTICAL)})
    comparable = len(res)
    passed = sum(r["pass"] for r in res)
    verdict = "VALIDATED" if comparable > 0 and passed == comparable and gaps == 0 and not problems else "NOT VALIDATED"
    reasons = []
    if comparable == 0:
        reasons.append("no comparable run inside the IQ window")
    if passed < comparable:
        reasons.append(f"{comparable - passed} of {comparable} runs outside tolerance")
    if gaps:
        reasons.append(f"{gaps} DSP input gaps (resets) not modelled")
    reasons += problems
    allv = [r["max_abs_lsb"] for r in res if r["max_abs_lsb"] is not None]
    return {"version": VERSION, "port": fmref.VERSION, "params": p.to_map(), "session": session.run_id,
            "role": role, "iq_window_bytes": window, "acceptance": {"max_abs_lsb": MAX_LSB, "min_identical_fraction": MIN_IDENTICAL},
            "runs_total": len(runs), "runs_compared": comparable, "runs_passed": passed, "runs_skipped": skipped,
            "max_abs_lsb_overall": max(allv) if allv else None,
            "identical_fraction_min": min((r["identical_fraction"] for r in res if r["identical_fraction"] is not None), default=None),
            "samples_compared": int(sum(r["n_recorded"] for r in res)),
            "verdict": verdict, "reasons": reasons, "runs": res}
