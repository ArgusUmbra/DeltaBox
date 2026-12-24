"""Unit tests for Phase 3 independent dual-audio verifier (scripts/verify_android_dual_audio.py)."""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(_REPO, "scripts"))

import verify_android_dual_audio as DA
import verify_android_m4_session as M4
from vpr_response import fmref


def _sha256_file(path):
    with open(path, "rb") as f:
        data = f.read()
    return hashlib.sha256(data).hexdigest(), len(data)


def _fm_iq_u8(n_complex, rate, tone_hz, dev_hz=15_000.0):
    t = np.arange(n_complex, dtype=np.float64)
    beta = dev_hz / tone_hz
    phi = beta * np.sin(2.0 * np.pi * tone_hz * t / rate)
    iq = np.empty(2 * n_complex, dtype=np.uint8)
    iq[0::2] = np.clip(np.floor(127.5 + 90.0 * np.cos(phi)), 0, 255).astype(np.uint8)
    iq[1::2] = np.clip(np.floor(127.5 + 90.0 * np.sin(phi)), 0, 255).astype(np.uint8)
    return iq


def _write_seal(session_dir, manifest, file_names):
    files_map = {}
    for fname in file_names:
        p = os.path.join(session_dir, fname)
        if os.path.isfile(p):
            sha, sz = _sha256_file(p)
            files_map[fname] = {"bytes": sz, "sha256": sha}
    manifest["files"] = files_map
    with open(os.path.join(session_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    covers = dict(files_map)
    msha, msz = _sha256_file(os.path.join(session_dir, "manifest.json"))
    covers["manifest.json"] = {"bytes": msz, "sha256": msha}
    seal = {"schema": "deltabox.android.session_seal/1", "run_id": manifest["run_id"], "covers": covers}
    with open(os.path.join(session_dir, "seal.json"), "w", encoding="utf-8") as f:
        json.dump(seal, f, indent=2)


def _build_dual_audio_session(
    root,
    status="COMPLETE",
    chunk_long_slots=False,
    max_vad_samples=16384,
    truncate_iq=False,
):
    rate = 64_000
    audio_rate = rate // 32  # 2000 Hz
    params = fmref.FmParams(in_rate=rate, deemphasis_us=75.0)
    channels = [88_100_000, 88_300_000]
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "dual_sweep_plan.json"), "w", encoding="utf-8") as f:
        json.dump({"sweep": {"channels_hz": channels}, "slots": 3}, f)

    # Generate independent IQ streams: RX-A has 200 Hz FM tone, RX-B has 550 Hz FM tone
    # 3 slots, each 16384 bytes muted (retune/settle) + 32768 bytes valid -> 49152 bytes/slot -> 147456 total
    slot_muted_b = 4096
    slot_valid_b = 32768
    slot_total_b = slot_muted_b + slot_valid_b
    total_bytes = 3 * slot_total_b
    iq_by_role = {
        "RX-A": _fm_iq_u8(total_bytes // 2, rate, tone_hz=200.0, dev_hz=6_000.0),
        "RX-B": _fm_iq_u8(total_bytes // 2, rate, tone_hz=550.0, dev_hz=6_000.0),
    }

    rx_meta = {}
    all_files = ["dual_sweep_plan.json"]
    for role, suffix, a_file, i_file, v_file in (
        ("RX-A", "A", "audio_A.s16le", "audio_index.jsonl", "vad_slots.jsonl"),
        ("RX-B", "B", "audio_B.s16le", "audio_index_B.jsonl", "vad_slots_B.jsonl"),
    ):
        iq = iq_by_role[role]
        iq_name = f"rx_{suffix}.iq.u8"
        tl_name = f"timeline_{suffix}.jsonl"
        with open(os.path.join(root, iq_name), "wb") as f:
            if not truncate_iq:
                f.write(iq.tobytes())
        tl_rows = []
        idx_rows = []
        vad_rows = []
        pcm_parts = []
        sample_cursor = 0
        valid_samples = 0
        muted_samples = 0
        valid_spans = 0
        muted_spans = 0
        for slot in range(3):
            hz = channels[slot % len(channels)]
            acc_req = slot * slot_total_b
            valid_from = acc_req + slot_muted_b
            slot_end = (slot + 1) * slot_total_b
            tl_rows.append({
                "slot": slot,
                "status": "INITIAL" if slot == 0 else "OK",
                "planned_hz": hz,
                "readback_hz": hz,
                "accepted_at_request": acc_req,
                "valid_from_accepted": valid_from,
            })
            # Muted span
            n_muted = slot_muted_b // (2 * params.d1 * params.d2)
            pcm_parts.append(np.zeros(n_muted, dtype="<i2"))
            idx_rows.append({
                "receiver": role,
                "frequency_hz": hz,
                "slot": slot,
                "valid": False,
                "interval_kind": "muted_retune_or_exclusion",
                "from_accepted": acc_req,
                "to_accepted": valid_from,
                "sample_from": sample_cursor,
                "sample_to": sample_cursor + n_muted,
            })
            sample_cursor += n_muted
            muted_samples += n_muted
            muted_spans += 1

            # Valid span split into two contiguous chunks (verifying contiguous-run reassembly!)
            mid_b = valid_from + slot_valid_b // 2
            full_ref = fmref.to_int16(fmref.demod_run(iq[valid_from:slot_end], params))
            n1 = (slot_valid_b // 2) // (2 * params.d1 * params.d2)
            n2 = len(full_ref) - n1
            pcm_parts.append(full_ref)
            for c_from, c_to, c_n in ((valid_from, mid_b, n1), (mid_b, slot_end, n2)):
                idx_rows.append({
                    "receiver": role,
                    "frequency_hz": hz,
                    "slot": slot,
                    "valid": True,
                    "interval_kind": "valid",
                    "from_accepted": c_from,
                    "to_accepted": c_to,
                    "sample_from": sample_cursor,
                    "sample_to": sample_cursor + c_n,
                })
                sample_cursor += c_n
                valid_samples += c_n
                valid_spans += 1

            # VAD rows from quantized float32 PCM
            qf = (full_ref.astype(np.float32) / np.float32(32767)).astype(np.float32)
            if chunk_long_slots:
                off = 0
                widx = 0
                while off < len(qf):
                    chunk = qf[off:off + max_vad_samples]
                    lead = int(np.argmax(chunk != 0)) if np.any(chunk != 0) else len(chunk)
                    feat = M4.vad_features(chunk[lead:], audio_rate)
                    cls = M4.vad_class(feat, audio_rate)
                    vad_rows.append({
                        "receiver": role, "frequency_hz": hz, "slot": slot, "class": cls,
                        "leading_zeros_stripped": lead, "samples": len(chunk), "features": feat,
                        "window_index": widx, "sample_offset": off, "vad_max_samples": max_vad_samples, "truncated": False,
                    })
                    off += len(chunk)
                    widx += 1
            else:
                chunk = qf[:max_vad_samples]
                lead = int(np.argmax(chunk != 0)) if np.any(chunk != 0) else len(chunk)
                feat = M4.vad_features(chunk[lead:], audio_rate)
                cls = M4.vad_class(feat, audio_rate)
                vad_rows.append({
                    "receiver": role, "frequency_hz": hz, "slot": slot, "class": cls,
                    "leading_zeros_stripped": lead, "samples": len(chunk), "features": feat,
                })

        pcm = np.concatenate(pcm_parts)
        with open(os.path.join(root, a_file), "wb") as f:
            f.write(pcm.tobytes())
        with open(os.path.join(root, i_file), "w", encoding="utf-8") as f:
            for r in idx_rows:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(root, v_file), "w", encoding="utf-8") as f:
            for r in vad_rows:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(root, tl_name), "w", encoding="utf-8") as f:
            for r in tl_rows:
                f.write(json.dumps(r) + "\n")
        all_files.extend([iq_name, tl_name, a_file, i_file, v_file])
        rx_meta[role] = {
            "role": role,
            "audio_file": a_file,
            "index_file": i_file,
            "vad_file": v_file,
            "sample_rate": audio_rate,
            "samples_recorded": int(len(pcm)),
            "bytes_recorded": int(len(pcm) * 2),
            "valid_samples": valid_samples,
            "muted_samples": muted_samples,
            "valid_spans": valid_spans,
            "muted_spans": muted_spans,
            "input_chunks_dropped": 0,
            "vad": {
                "receiver": role,
                "max_samples_per_window": max_vad_samples,
                "chunk_long_slots": chunk_long_slots,
                "dropped_slots": 0,
                "windows_analyzed": len(vad_rows),
            },
        }

    manifest = {
        "run_id": "SYNTH_DUAL",
        "status": status,
        "config": {"sample_rate": rate, "deemphasis_us": 75.0, "record_start_bytes": 0, "record_bytes": total_bytes},
        "audio": {"sample_rate": audio_rate, "input_chunks_dropped": 0},
        "dual_audio": {
            "schema": DA.DUAL_AUDIO_SCHEMA,
            "format": "pcm_s16le_mono",
            "sample_rate_hz": audio_rate,
            "deemphasis_us": 75.0,
            "speaker_output_receiver": "RX-A",
            "mixed": False,
            "independent_clocks_note": "Independent RTL-SDR clocks; not sample-synchronised.",
            "receivers": rx_meta,
        },
    }
    _write_seal(root, manifest, all_files)
    return manifest, all_files


class DualAudioVerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dbx_dual_audio_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_dual_audio_passes_with_bit_exact_iq_recomputation(self):
        d = os.path.join(self.tmp, "valid")
        _build_dual_audio_session(d)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "PASS", res.get("problems"))
        for role in ("RX-A", "RX-B"):
            self.assertEqual(res["receivers"][role]["iq_runs_verified"], 3)
            self.assertEqual(res["receivers"][role]["iq_max_abs_i16_diff"], 0)

    def test_history_expiration_recomputed_from_sealed_index(self):
        d = os.path.join(self.tmp, "expired")
        manifest, files = _build_dual_audio_session(d)
        manifest["host"] = {"app_version_code": 35}
        _write_seal(d, manifest, files)
        self.assertEqual(DA.verify_dual_audio(d)["verdict"], "FAIL")
        zero = dict(segments=0, samples=0, duration_ns=0)
        counts = {"RX-A": zero.copy(), "RX-B": zero.copy()}
        manifest["loss_accounting"] = {"audio_history_expiration": counts, "display_history_expired_queries": {"RX-B": 9}}
        _write_seal(d, manifest, files)
        self.assertEqual(DA.verify_dual_audio(d)["verdict"], "PASS")
        path = os.path.join(d, "audio_index_B.jsonl")
        with open(path) as f:
            rows = [json.loads(line) for line in f]
        row = rows[0]
        row.update(interval_kind="muted_history_expired", slot=-1)
        del row["frequency_hz"]
        with open(path, "w") as f:
            for item in rows:
                f.write(json.dumps(item) + "\n")
        _write_seal(d, manifest, files)
        result = DA.verify_dual_audio(d)
        self.assertFalse(result["checks"]["RX-B:audio_history_accounting"])
        n = row["sample_to"] - row["sample_from"]
        rate = manifest["audio"]["sample_rate"]
        counts["RX-B"] = dict(segments=1, samples=n, duration_ns=n * 1_000_000_000 // rate)
        _write_seal(d, manifest, files)
        result = DA.verify_dual_audio(d)
        self.assertTrue(result["checks"]["RX-B:audio_history_accounting"])
        self.assertTrue(result["checks"]["RX-A:no_audio_history_expiration"])
        self.assertFalse(result["checks"]["RX-B:no_audio_history_expiration"])
        self.assertEqual(result["verdict"], "FAIL")

    def test_chunked_sb_ds1_long_dwell_vad_passes(self):
        d = os.path.join(self.tmp, "sb_chunked")
        _build_dual_audio_session(d, chunk_long_slots=True, max_vad_samples=256)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "PASS", res.get("problems"))
        self.assertGreater(res["receivers"]["RX-A"]["vad"]["recorded_windows"], 3)
        self.assertGreater(res["receivers"]["RX-B"]["vad"]["recorded_windows"], 3)

    def test_swapped_or_mixed_rx_b_audio_fails_independent_iq_recomputation(self):
        d = os.path.join(self.tmp, "swapped")
        man, files = _build_dual_audio_session(d)
        # Overwrite audio_B.s16le with audio_A.s16le and re-seal (simulates accidental substitution!)
        shutil.copyfile(os.path.join(d, "audio_A.s16le"), os.path.join(d, "audio_B.s16le"))
        _write_seal(d, man, files)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertFalse(res["checks"]["RX-B:fm_demod_recomputed_from_own_iq"])
        self.assertTrue(res["checks"]["RX-A:fm_demod_recomputed_from_own_iq"])

    def test_nonzero_sample_in_muted_retune_span_fails(self):
        d = os.path.join(self.tmp, "unmuted")
        man, files = _build_dual_audio_session(d)
        p = os.path.join(d, "audio_B.s16le")
        arr = np.fromfile(p, dtype="<i2").copy()
        arr[5] = 1234  # inside slot 0 muted span
        arr.tofile(p)
        _write_seal(d, man, files)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertFalse(res["checks"]["RX-B:retune_muting_exact_zeros"])

    def test_index_gap_fails_contiguity(self):
        d = os.path.join(self.tmp, "gap")
        man, files = _build_dual_audio_session(d)
        idx_path = os.path.join(d, "audio_index_B.jsonl")
        rows = [json.loads(x) for x in open(idx_path, encoding="utf-8") if x.strip()]
        rows[2]["sample_from"] += 1
        with open(idx_path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        _write_seal(d, man, files)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertFalse(res["checks"]["RX-B:index_contiguous_and_complete"])

    def test_receiver_identity_mismatch_fails(self):
        d = os.path.join(self.tmp, "wrong_rx")
        man, files = _build_dual_audio_session(d)
        idx_path = os.path.join(d, "audio_index_B.jsonl")
        rows = [json.loads(x) for x in open(idx_path, encoding="utf-8") if x.strip()]
        rows[0]["receiver"] = "RX-A"
        with open(idx_path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        _write_seal(d, man, files)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertFalse(res["checks"]["RX-B:receiver_identity_consistent"])

    def test_tampered_audio_without_reseal_fails_seal_check(self):
        d = os.path.join(self.tmp, "tamper")
        _build_dual_audio_session(d)
        p = os.path.join(d, "audio_B.s16le")
        with open(p, "r+b") as f:
            f.seek(0)
            f.write(b"\x01\x00")
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertFalse(res["checks"]["RX-B:files_sealed_and_intact"])

    def test_manual_stop_partial_session_with_truncated_iq_passes(self):
        d = os.path.join(self.tmp, "partial")
        _build_dual_audio_session(d, status="INCOMPLETE", truncate_iq=True)
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "PASS", res.get("problems"))
        self.assertTrue(res["partial_session"])
        self.assertEqual(res["receivers"]["RX-A"]["iq_runs_verified"], 0)
        self.assertEqual(res["receivers"]["RX-B"]["iq_runs_verified"], 0)

    def test_missing_seal_returns_incomplete(self):
        d = os.path.join(self.tmp, "unsealed")
        _build_dual_audio_session(d)
        os.remove(os.path.join(d, "seal.json"))
        res = DA.verify_dual_audio(d)
        self.assertEqual(res["verdict"], "INCOMPLETE")


if __name__ == "__main__":
    unittest.main()
