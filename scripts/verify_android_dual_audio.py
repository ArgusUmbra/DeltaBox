"""Independent Windows-side verifier for DeltaBox Phase 3 continuous dual-receiver audio (RX-A + RX-B) -- read-only.

Validates both audio_A.s16le and audio_B.s16le independently from sealed session evidence:
  * manifest dual_audio metadata (deltabox.dual_audio/1), non-mixing, speaker=RX-A, independent-clock disclosure;
  * cryptographic seal coverage and SHA-256 / byte-size consistency for all RX-A and RX-B audio/index/VAD files;
  * sample-count and byte-count consistency (16-bit signed LE mono PCM) vs. manifest counters and index totals;
  * contiguous, complete audio_index coverage and receiver identity per receiver;
  * frequency attribution against dual_sweep_plan.json and per-receiver timeline_A / timeline_B valid byte windows;
  * retune and exclusion muting (every valid==False span contains exact zero PCM samples);
  * VAD window completeness and independent feature/class recomputation from recorded PCM (both M4 single-window
    and SB-DS1 chunked long-dwell modes);
  * independent FM demodulation recomputation (scripts/vpr_response/fmref.py) from each receiver's own raw IQ
    window (rx_A.iq.u8 -> audio_A.s16le, rx_B.iq.u8 -> audio_B.s16le), proving non-mixing and no substitution;
  * graceful handling of manual-stop / partial sealed sessions (status == INCOMPLETE).

Usage:
  python scripts/verify_android_dual_audio.py <session_dir> [--out result.json]
"""
import argparse
import hashlib
import importlib.util
import json
import os
import sys

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def _load(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, rel_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FMREF = _load("fmref_for_dual_audio", os.path.join("vpr_response", "fmref.py"))
M4 = _load("m4_for_dual_audio", "verify_android_m4_session.py")

VERSION = "verify_android_dual_audio/1"
DUAL_AUDIO_SCHEMA = "deltabox.dual_audio/1"
ROLES = ("RX-A", "RX-B")
ROLE_FILES = {
    "RX-A": ("audio_A.s16le", "audio_index.jsonl", "vad_slots.jsonl", "rx_A.iq.u8", "timeline_A.jsonl"),
    "RX-B": ("audio_B.s16le", "audio_index_B.jsonl", "vad_slots_B.jsonl", "rx_B.iq.u8", "timeline_B.jsonl"),
}


def _sha256_file(path):
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def _read_jsonl(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _valid_byte_windows(timeline_rows, channels_hz):
    rl = M4.rows_lite(timeline_rows, channels_hz)
    executed = sorted((r for r in rl if r["executed"]), key=lambda r: r["slot"])
    windows = {}
    for i, r in enumerate(executed):
        if r["tuned"]:
            hi = executed[i + 1]["acc_req"] if i + 1 < len(executed) else (1 << 62)
            windows[r["slot"]] = (r["valid_from"], hi, r["hz"])
    return windows


def _contiguous_valid_runs(idx_rows):
    """Group consecutive valid spans that are contiguous in accepted bytes and sample indices.

    FmDemod resets on every muted span and on any dropped DSP input chunk (gap in accepted bytes),
    so each contiguous valid run begins from a clean reset state.
    """
    runs = []
    cur = None
    for row in idx_rows:
        if not row.get("valid"):
            if cur is not None:
                runs.append(cur)
                cur = None
            continue
        if (
            cur is not None
            and row["from_accepted"] == cur["to_accepted"]
            and row["sample_from"] == cur["sample_to"]
        ):
            cur["to_accepted"] = row["to_accepted"]
            cur["sample_to"] = row["sample_to"]
            cur["slots"].append(row["slot"])
        else:
            if cur is not None:
                runs.append(cur)
            cur = {
                "from_accepted": row["from_accepted"],
                "to_accepted": row["to_accepted"],
                "sample_from": row["sample_from"],
                "sample_to": row["sample_to"],
                "slots": [row["slot"]],
            }
    if cur is not None:
        runs.append(cur)
    return [r for r in runs if r["sample_to"] > r["sample_from"]]


def _verify_vad_for_receiver(idx_rows, audio_i16, vad_rows, rate_audio, role, channels_hz, vad_meta):
    q = (audio_i16.astype(np.float32) / np.float32(32767)).astype(np.float32)
    chunk_long = bool((vad_meta or {}).get("chunk_long_slots", False))
    max_vad_samples = int((vad_meta or {}).get("max_samples_per_window") or 16384)
    dropped_slots = int((vad_meta or {}).get("dropped_slots") or 0)

    # Reconstruct expected VAD jobs in exact M4AudioRecorder.onSegment order
    expected_jobs = []
    cur_slot = None
    buf_parts = []
    buf_len = 0
    cur_win_idx = 0
    cur_win_off = 0
    cur_slot_total = 0
    cur_slot_trunc = False

    def flush_slot():
        nonlocal buf_parts, buf_len
        if cur_slot is not None and buf_len > 0:
            data = np.concatenate(buf_parts)[:buf_len]
            expected_jobs.append((cur_slot, cur_win_idx, cur_win_off, cur_slot_total, cur_slot_trunc, data))
        buf_parts = []
        buf_len = 0

    for s in idx_rows:
        n = s["sample_to"] - s["sample_from"]
        if not s.get("valid") or n <= 0:
            continue
        slot = s["slot"]
        seg = q[s["sample_from"]:s["sample_to"]]
        if slot != cur_slot:
            flush_slot()
            cur_slot = slot
            cur_slot_total = 0
            cur_slot_trunc = False
            cur_win_idx = 0
            cur_win_off = 0
        cur_slot_total += n
        if chunk_long:
            off = 0
            while off < n:
                take = min(n - off, max_vad_samples - buf_len)
                buf_parts.append(seg[off:off + take])
                buf_len += take
                off += take
                if buf_len == max_vad_samples:
                    data = np.concatenate(buf_parts)[:buf_len]
                    expected_jobs.append((cur_slot, cur_win_idx, cur_win_off, cur_slot_total, False, data))
                    cur_win_idx += 1
                    cur_win_off += buf_len
                    buf_parts = []
                    buf_len = 0
        else:
            take = min(n, max_vad_samples - buf_len)
            if take < n and not cur_slot_trunc:
                cur_slot_trunc = True
            if take > 0:
                buf_parts.append(seg[:take])
                buf_len += take
    flush_slot()

    # Map recorded VAD rows by (slot, window_index)
    recorded_map = {}
    receiver_mismatch = []
    freq_mismatch = []
    dup_keys = []
    for row in vad_rows:
        slot = row["slot"]
        widx = int(row.get("window_index", 0))
        key = (slot, widx)
        if key in recorded_map:
            dup_keys.append(key)
        recorded_map[key] = row
        if "receiver" in row and row["receiver"] != role:
            receiver_mismatch.append(slot)
        if "frequency_hz" in row and channels_hz:
            exp_hz = channels_hz[slot % len(channels_hz)]
            if row["frequency_hz"] != exp_hz:
                freq_mismatch.append(slot)

    missing_windows = []
    bad_windows = []
    class_counts = {}
    checked_keys = set()
    for slot, widx, _off, _tot, _trunc, data in expected_jobs:
        key = (slot, widx)
        checked_keys.add(key)
        lead = int(np.argmax(data != 0)) if np.any(data != 0) else len(data)
        feat = M4.vad_features(data[lead:], rate_audio)
        cls = M4.vad_class(feat, rate_audio)
        rec = recorded_map.get(key)
        if rec is None:
            missing_windows.append(key)
            continue
        class_counts[cls] = class_counts.get(cls, 0) + 1
        gf = rec.get("features") or {}
        ok = (
            rec.get("class") == cls
            and rec.get("leading_zeros_stripped") == lead
            and rec.get("samples") == len(data)
            and gf.get("n") == feat["n"]
            and gf.get("voiced_frames") == feat["voiced_frames"]
            and all(
                abs(gf[k] - feat[k]) <= 1e-5 * max(1.0, abs(feat[k]))
                for k in ("rms_dbfs", "band_ratio", "flatness", "f0_median_hz")
            )
        )
        if not ok:
            bad_windows.append(key)

    extra_windows = [k for k in recorded_map if k not in checked_keys]
    # Missing windows are only allowed up to dropped_slots when queue dropped VAD jobs
    completeness_ok = (len(missing_windows) == dropped_slots) and not extra_windows and not dup_keys
    recompute_ok = not bad_windows and not receiver_mismatch and not freq_mismatch
    return {
        "ok": completeness_ok and recompute_ok,
        "completeness_ok": completeness_ok,
        "recompute_ok": recompute_ok,
        "expected_windows": len(expected_jobs),
        "recorded_windows": len(vad_rows),
        "missing_windows": len(missing_windows),
        "dropped_slots_reported": dropped_slots,
        "extra_windows": len(extra_windows),
        "duplicate_windows": len(dup_keys),
        "mismatched_windows": bad_windows[:10],
        "receiver_mismatch_slots": receiver_mismatch[:10],
        "frequency_mismatch_slots": freq_mismatch[:10],
        "classes": class_counts,
    }


def _verify_receiver(session_dir, manifest, seal_covers, plan, role):
    audio_file, index_file, vad_file, iq_file, tl_file = ROLE_FILES[role]
    checks = {}
    problems = []
    info = {"role": role, "files": {"audio": audio_file, "index": index_file, "vad": vad_file}}

    manifest_files = manifest.get("files") or {}
    dual_audio = manifest.get("dual_audio") or {}
    rx_meta = (dual_audio.get("receivers") or {}).get(role) or {}
    channels_hz = (plan.get("sweep") or {}).get("channels_hz") or []
    cfg = manifest.get("config") or {}
    partial = manifest.get("status") != "COMPLETE"

    # 1. File presence, seal hashes, and manifest file entries
    files_ok = True
    disk_sizes = {}
    for fname in (audio_file, index_file, vad_file):
        fpath = os.path.join(session_dir, fname)
        if not os.path.isfile(fpath):
            files_ok = False
            problems.append(f"{role}: missing file {fname}")
            continue
        sha, sz = _sha256_file(fpath)
        disk_sizes[fname] = sz
        seal_entry = seal_covers.get(fname)
        man_entry = manifest_files.get(fname)
        if not seal_entry or seal_entry.get("sha256") != sha or seal_entry.get("bytes") != sz:
            files_ok = False
            problems.append(f"{role}: seal mismatch for {fname}")
        if not man_entry or man_entry.get("sha256") != sha or man_entry.get("bytes") != sz:
            files_ok = False
            problems.append(f"{role}: manifest files entry mismatch for {fname}")
    checks["files_sealed_and_intact"] = files_ok
    if not files_ok:
        return {"checks": checks, "problems": problems, "info": info}

    # 2. Sample-count and byte-count consistency
    audio_bytes = disk_sizes[audio_file]
    even_bytes = (audio_bytes % 2) == 0
    audio_i16 = np.fromfile(os.path.join(session_dir, audio_file), dtype="<i2") if even_bytes else np.zeros(0, dtype="<i2")
    n_samples = int(len(audio_i16))
    idx_rows = _read_jsonl(os.path.join(session_dir, index_file)) or []
    vad_rows = _read_jsonl(os.path.join(session_dir, vad_file)) or []

    valid_samples = sum(r["sample_to"] - r["sample_from"] for r in idx_rows if r.get("valid"))
    muted_samples = sum(r["sample_to"] - r["sample_from"] for r in idx_rows if not r.get("valid"))
    valid_spans = sum(1 for r in idx_rows if r.get("valid"))
    muted_spans = sum(1 for r in idx_rows if not r.get("valid"))

    counts_ok = (
        even_bytes
        and audio_bytes == 2 * n_samples
        and rx_meta.get("role") == role
        and rx_meta.get("audio_file") == audio_file
        and rx_meta.get("index_file") == index_file
        and rx_meta.get("vad_file") == vad_file
        and rx_meta.get("samples_recorded") == n_samples
        and rx_meta.get("bytes_recorded") == audio_bytes
        and rx_meta.get("valid_samples") == valid_samples
        and rx_meta.get("muted_samples") == muted_samples
        and rx_meta.get("valid_spans") == valid_spans
        and rx_meta.get("muted_spans") == muted_spans
        and (valid_samples + muted_samples) == n_samples
    )
    checks["sample_and_byte_counts_consistent"] = counts_ok
    if not counts_ok:
        problems.append(
            f"{role}: sample/byte count mismatch (disk={audio_bytes}B/{n_samples}s, "
            f"manifest={rx_meta.get('bytes_recorded')}B/{rx_meta.get('samples_recorded')}s)"
        )

    # 3. Contiguous and complete index coverage + receiver identity
    if not idx_rows:
        contiguous = (n_samples == 0)
    else:
        contiguous = (
            idx_rows[0]["sample_from"] == 0
            and idx_rows[-1]["sample_to"] == n_samples
            and all(r["sample_to"] >= r["sample_from"] and r["to_accepted"] >= r["from_accepted"] for r in idx_rows)
            and all(
                a["sample_to"] == b["sample_from"] and b["from_accepted"] >= a["to_accepted"]
                for a, b in zip(idx_rows, idx_rows[1:])
            )
        )
    checks["index_contiguous_and_complete"] = contiguous and (bool(idx_rows) or partial)
    if not checks["index_contiguous_and_complete"]:
        problems.append(f"{role}: audio index not contiguous or incomplete")

    bad_receiver_rows = [i for i, r in enumerate(idx_rows) if "receiver" in r and r["receiver"] != role]
    bad_kind_rows = [
        i for i, r in enumerate(idx_rows)
        if "interval_kind" in r
        and r["interval_kind"] not in (("valid",) if r.get("valid") else ("muted_retune_or_exclusion", "muted_history_expired"))
    ]
    checks["receiver_identity_consistent"] = (not bad_receiver_rows) and (not bad_kind_rows) and (rx_meta.get("role") == role)
    if not checks["receiver_identity_consistent"]:
        problems.append(f"{role}: receiver identity or interval_kind mismatch in {index_file}")

    # 4. Frequency attribution and retune muting
    tl_rows = _read_jsonl(os.path.join(session_dir, tl_file)) or []
    valid_windows = _valid_byte_windows(tl_rows, channels_hz)
    bad_valid_spans = []
    bad_freq_spans = []
    bad_muted_spans = []
    for i, r in enumerate(idx_rows):
        slot = r["slot"]
        if r.get("valid"):
            w = valid_windows.get(slot)
            if w is None or r["from_accepted"] < w[0] or r["to_accepted"] > w[1]:
                bad_valid_spans.append((i, slot))
            if "frequency_hz" in r and channels_hz:
                if r["frequency_hz"] != channels_hz[slot % len(channels_hz)]:
                    bad_freq_spans.append((i, slot))
        else:
            if r["sample_to"] > r["sample_from"]:
                seg = audio_i16[r["sample_from"]:r["sample_to"]]
                if np.any(seg != 0):
                    bad_muted_spans.append((i, slot, int(np.max(np.abs(seg)))))
    checks["frequency_and_valid_window_attribution"] = (not bad_valid_spans) and (not bad_freq_spans)
    checks["retune_muting_exact_zeros"] = not bad_muted_spans
    if bad_valid_spans or bad_freq_spans:
        problems.append(f"{role}: invalid span/frequency attribution (spans={bad_valid_spans[:5]}, freqs={bad_freq_spans[:5]})")
    if bad_muted_spans:
        problems.append(f"{role}: non-zero samples found in muted/retune spans {bad_muted_spans[:5]}")

    # 5. VAD completeness and independent recomputation
    rate_audio = int(rx_meta.get("sample_rate") or dual_audio.get("sample_rate_hz") or (manifest.get("audio") or {}).get("sample_rate") or 32000)
    losses = manifest.get("loss_accounting") or {}
    expired = [r for r in idx_rows if r.get("interval_kind") == "muted_history_expired"]
    if expired or "audio_history_expiration" in losses or (manifest.get("host") or {}).get("app_version_code", 0) >= 35:
        samples = sum(r["sample_to"] - r["sample_from"] for r in expired)
        expected = {"segments": len(expired), "samples": samples, "duration_ns": samples * 1_000_000_000 // rate_audio}
        by_role = losses.get("audio_history_expiration")
        actual = by_role.get(role) if isinstance(by_role, dict) else None
        checks["audio_history_accounting"] = (
            isinstance(actual, dict)
            and all(type(actual.get(k)) is int and actual[k] == v for k, v in expected.items())
            and all(r.get("valid") is False and r.get("slot") == -1 and r.get("frequency_hz") is None for r in expired)
            and all(r.get("interval_kind") for r in idx_rows)
        )
        if not checks["audio_history_accounting"]:
            problems.append(f"{role}: history expiration accounting mismatch, index expects {expected}, manifest has {actual}")
        checks["no_audio_history_expiration"] = not expired
        if expired:
            problems.append(f"{role}: audio attribution lost to history expiration: {expected}")
    vad_res = _verify_vad_for_receiver(idx_rows, audio_i16, vad_rows, rate_audio, role, channels_hz, rx_meta.get("vad"))
    checks["vad_complete_and_recomputed"] = vad_res["ok"]
    if not vad_res["ok"]:
        problems.append(
            f"{role}: VAD check failed (missing={vad_res['missing_windows']}, dropped={vad_res['dropped_slots_reported']}, "
            f"mismatched={vad_res['mismatched_windows'][:5]})"
        )

    # 6. Independent FM demodulation recomputation from this receiver's own raw IQ window
    iq_path = os.path.join(session_dir, iq_file)
    r0 = int(cfg.get("record_start_bytes") or 0)
    fm_params = FMREF.FmParams.from_manifest(manifest)
    runs = _contiguous_valid_runs(idx_rows)
    iq_runs_checked = 0
    iq_samples_checked = 0
    max_abs_diff = 0
    iq_mismatches = []
    if os.path.isfile(iq_path) and os.path.getsize(iq_path) >= 2:
        raw = np.memmap(iq_path, dtype=np.uint8, mode="r")
        raw_end = r0 + len(raw)
        for run in runs:
            if run["from_accepted"] >= r0 and run["to_accepted"] <= raw_end:
                iq_slice = raw[run["from_accepted"] - r0:run["to_accepted"] - r0]
                if len(iq_slice) < 2 or (len(iq_slice) % 2) != 0:
                    iq_mismatches.append({"run": run["slots"][:3], "reason": "odd_or_empty_iq_slice"})
                    continue
                ref_i16 = FMREF.to_int16(FMREF.demod_run(iq_slice, fm_params))
                rec_i16 = audio_i16[run["sample_from"]:run["sample_to"]]
                if len(ref_i16) != len(rec_i16):
                    iq_mismatches.append({
                        "run": run["slots"][:3],
                        "reason": f"length_mismatch ref={len(ref_i16)} rec={len(rec_i16)}",
                    })
                    continue
                diff = int(np.max(np.abs(ref_i16.astype(np.int32) - rec_i16.astype(np.int32)))) if len(rec_i16) else 0
                if diff > max_abs_diff:
                    max_abs_diff = diff
                if diff > 0:
                    iq_mismatches.append({"run": run["slots"][:3], "max_abs_diff": diff})
                iq_runs_checked += 1
                iq_samples_checked += len(rec_i16)
        del raw

    # In COMPLETE sessions with valid audio overlapping the recorded IQ window, at least one run must be verified.
    # In partial / manual-stop sessions (status != COMPLETE), zero overlapping IQ runs is permissible if raw IQ is truncated.
    overlapping_possible = os.path.isfile(iq_path) and os.path.getsize(iq_path) >= 2 and any(
        run["from_accepted"] >= r0 and run["to_accepted"] <= r0 + os.path.getsize(iq_path) for run in runs
    )
    iq_ok = (not iq_mismatches) and (iq_runs_checked > 0 or (partial and not overlapping_possible))
    checks["fm_demod_recomputed_from_own_iq"] = iq_ok
    if not iq_ok:
        problems.append(
            f"{role}: independent FM demod recomputation failed (runs_checked={iq_runs_checked}, "
            f"max_abs_diff={max_abs_diff}, mismatches={iq_mismatches[:5]})"
        )

    info.update({
        "samples_recorded": n_samples,
        "bytes_recorded": audio_bytes,
        "valid_samples": valid_samples,
        "muted_samples": muted_samples,
        "valid_spans": valid_spans,
        "muted_spans": muted_spans,
        "index_rows": len(idx_rows),
        "contiguous_valid_runs": len(runs),
        "iq_runs_verified": iq_runs_checked,
        "iq_samples_verified": iq_samples_checked,
        "iq_max_abs_i16_diff": max_abs_diff,
        "vad": vad_res,
    })
    return {"checks": checks, "problems": problems, "info": info}


def verify_dual_audio(session_dir):
    name = os.path.basename(os.path.normpath(session_dir))
    seal_path = os.path.join(session_dir, "seal.json")
    manifest_path = os.path.join(session_dir, "manifest.json")
    plan_path = os.path.join(session_dir, "dual_sweep_plan.json")
    if not os.path.isfile(seal_path) or not os.path.isfile(manifest_path):
        return {"verifier": VERSION, "verdict": "INCOMPLETE", "session": name, "problems": ["missing seal.json or manifest.json"]}

    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    with open(seal_path, encoding="utf-8") as f:
        seal_covers = json.load(f).get("covers") or {}
    if os.path.isfile(plan_path):
        with open(plan_path, encoding="utf-8") as f:
            plan = json.load(f)
    else:
        plan = {}

    checks = {}
    problems = []
    dual_audio = manifest.get("dual_audio")
    checks["dual_audio_manifest_present"] = isinstance(dual_audio, dict)
    if not isinstance(dual_audio, dict):
        return {
            "verifier": VERSION,
            "verdict": "FAIL",
            "session": manifest.get("run_id") or name,
            "session_status": manifest.get("status"),
            "partial_session": manifest.get("status") != "COMPLETE",
            "checks": checks,
            "problems": ["manifest lacks dual_audio section"],
        }

    checks["dual_audio_schema_valid"] = (
        dual_audio.get("schema") == DUAL_AUDIO_SCHEMA
        and dual_audio.get("format") == "pcm_s16le_mono"
        and dual_audio.get("mixed") is False
        and dual_audio.get("speaker_output_receiver") == "RX-A"
        and isinstance(dual_audio.get("independent_clocks_note"), str)
        and len(dual_audio.get("independent_clocks_note") or "") > 0
    )
    if not checks["dual_audio_schema_valid"]:
        problems.append("dual_audio schema, non-mixing, speaker=RX-A, or independent-clocks disclosure check failed")

    # Verify manifest.json itself matches seal.json
    man_sha, man_sz = _sha256_file(manifest_path)
    man_seal = seal_covers.get("manifest.json") or {}
    checks["manifest_sealed"] = man_seal.get("sha256") == man_sha and man_seal.get("bytes") == man_sz
    if not checks["manifest_sealed"]:
        problems.append("manifest.json does not match seal.json")

    receivers_out = {}
    for role in ROLES:
        res = _verify_receiver(session_dir, manifest, seal_covers, plan, role)
        receivers_out[role] = res
        for k, v in res["checks"].items():
            checks[f"{role}:{k}"] = v
        problems.extend(res["problems"])

    verdict = "PASS" if all(checks.values()) and not problems else "FAIL"
    return {
        "verifier": VERSION,
        "verdict": verdict,
        "session": manifest.get("run_id") or name,
        "session_status": manifest.get("status"),
        "partial_session": manifest.get("status") != "COMPLETE",
        "schema": dual_audio.get("schema"),
        "checks": checks,
        "receivers": {r: receivers_out[r]["info"] for r in ROLES},
        "problems": problems,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Independent read-only verifier for DeltaBox Phase 3 dual-receiver audio")
    ap.add_argument("session", help="Path to sealed session directory")
    ap.add_argument("--out", help="Optional output JSON report path")
    args = ap.parse_args(argv)
    res = verify_dual_audio(args.session)
    text = json.dumps(res, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    sys.exit(0 if res["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    main()
