"""Mandatory Environmental Neutrality regression tests for the independent Python verifier pipeline.

Exercises raw u8 IQ -> verify_android_m4_session.block_robust_floor_from_iq() -> slot_measures()
-> build_baseline_v2() -> baseline_gate_v4.compute_exclusions() -> evaluate_gate_v4(), plus VAD
history verification via vad_features()/vad_class().
"""
import math
import os
import sys
import unittest
import numpy as np

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(_REPO, "scripts"))

import baseline_gate_v4 as G4
import verify_android_m4_session as M4


RATE = 1_024_000
BLOCK_SAMPLES = 10_240
FFT_SIZE = 1024
CHANNELS = [88_100_000 + i * 200_000 for i in range(10)]
CYCLES = 9


def _synth_iq_block(noise_sigma, carriers, rng):
    """Synthesize one 10 ms u8 IQ block (2 * BLOCK_SAMPLES bytes)."""
    t = np.arange(BLOCK_SAMPLES, dtype=np.float64) / RATE
    re = rng.normal(0.0, noise_sigma, BLOCK_SAMPLES)
    im = rng.normal(0.0, noise_sigma, BLOCK_SAMPLES)
    for k, (off_hz, amp) in enumerate(carriers):
        # Instantaneous phase for FM-modulated carrier
        ph = 2.0 * np.pi * off_hz * t - (75_000.0 / 1_000.0) * np.cos(2.0 * np.pi * 1_000.0 * t + k * 0.5)
        re += amp * np.cos(ph)
        im += amp * np.sin(ph)
    iq = np.empty(2 * BLOCK_SAMPLES, dtype=np.float64)
    iq[0::2] = re
    iq[1::2] = im
    return np.clip(np.floor(127.5 + 127.5 * iq), 0, 255).astype(np.uint8)


def _block_from_iq(raw_u8, from_acc, to_acc):
    iq = (raw_u8.astype(np.float64) - 127.5) / 127.5
    z = iq[0::2] + 1j * iq[1::2]
    power_db = M4.db(float(np.mean(z.real ** 2 + z.imag ** 2)))
    center, rfloor, rcof = M4.block_robust_floor_from_iq(raw_u8, RATE, FFT_SIZE)
    return {
        "from_accepted": from_acc,
        "to_accepted": to_acc,
        "complete": True,
        "power_dbfs": power_db,
        "noise_floor_dbfs_per_bin": rfloor,
        "robust_floor_dbfs_per_bin": rfloor,
        "center_dbfs_per_bin": center,
        "center_over_floor_db": rcof,
        "center_over_robust_floor_db": rcof,
    }


def _healthy_manifest(run_id, n_scored):
    secs = (n_scored * 200) // 1000 + 1
    dt = {
        "source": "test",
        "late_threshold_ms": 30,
        "seconds": secs,
        "late_total": 0,
        "late_seconds": [],
        "per_second": {
            "columns": ["callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"],
            "rows": [[62, 18.2, 13.8, 0, 0] for _ in range(secs)],
        },
        "late_callback_events": {
            "schema": "deltabox.late_callback_events/1",
            "capacity": 64, "total_observed": 0, "recorded": 0, "overflow": False, "overflow_count": 0,
        },
    }
    rx = {}
    for role in ("RX-A", "RX-B"):
        rx[role] = {
            "stats": {
                "drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0,
                "max_callback_gap_ns": 22_000_000, "state_name": "STOPPED",
                "bytes_accepted": n_scored * 409_600,
                "first_callback_ns": 1_000_000_000, "last_callback_ns": 1_000_000_000 + secs * 1_000_000_000,
            },
            "derived": {"delivered_over_expected": 0.99998, "callback_span_s_phone_clock": float(secs)},
            "recording": {"file": f"rx_{role[-1]}.iq.u8", "sha256": role[-1] * 64, "complete": True, "verified": True},
            "delivery_timing": dt,
            "stopped": True, "closed": True,
        }
    return {
        "run_id": run_id, "simulated": False, "status": "COMPLETE", "aborted": False,
        "incomplete_reasons": [], "seal_sha256": "5" * 64,
        "protocol": {"id": "M4-DS1", "definition_sha256": M4.M4_SHA},
        "config": {"block_samples": BLOCK_SAMPLES, "stream_ms": n_scored * 200},
        "files": {"rx_A.iq.u8": {"sha256": "A" * 64}, "rx_B.iq.u8": {"sha256": "B" * 64}},
        "receivers": rx,
        "sweep": {
            r: {
                "slots_executed": n_scored, "slots_failed": 0, "slots_missed": 0,
                "max_consecutive_missed_or_failed": 0,
                "request_lateness_ms_p99": 2.1, "valid_attributed_bytes": n_scored * 250_000,
                "blocks_complete": n_scored * 20, "blocks_incomplete": 0, "blocks_incomplete_trailing_only": True,
                "monitor_input_chunks_dropped": 0,
            } for r in ("RX-A", "RX-B")
        },
        "dual": {
            "slots_analysed": n_scored, "shared_valid_fraction": 1.0,
            "request_skew_ms": {"abs_p99": 1.1}, "completion_skew_ms": {"abs_p99": 5.8}, "overlap_ms_p50": 127.0,
        },
        "audio": {"input_chunks_dropped": 0, "samples_produced": 500_000, "samples_written": 500_000},
        "dsp": {"throughput_preflight": {"passed": True, "required_x_realtime": 3.0, "monitor_x_realtime": 14.0, "fm_x_realtime": 20.0}},
        "clock": {"consistent": True},
        "analysis": {"purpose": "BASELINE", "fingerprint": {"dwell_ms": 200, "setup_label": "env-neutrality"}},
    }


def _run_python_bes_pipeline(run_id, signal_fn, num_cycles=CYCLES, timeline_mutator=None, manifest_mutator=None):
    n_scored = len(CHANNELS) * num_cycles
    blocks_per_slot = 4  # >= 3 blocks per slot
    bytes_per_block = BLOCK_SAMPLES * 2
    stride = (blocks_per_slot + 2) * bytes_per_block
    rng = np.random.default_rng(12345)

    timelines = {}
    measures = {}
    for role in ("RX-A", "RX-B"):
        tl = [{"slot": 0, "status": "INITIAL", "planned_hz": CHANNELS[0], "readback_hz": CHANNELS[0],
               "accepted_at_request": 0, "valid_from_accepted": bytes_per_block, "t_request_ns": 1_000_000_000,
               "clock_bracket_ok": True, "pll": {"status": "LOCKED"}}]
        blocks = []
        slot = 1
        for cyc in range(num_cycles):
            for ci, hz in enumerate(CHANNELS):
                req_b = slot * stride
                val_b = req_b + bytes_per_block
                t_req = 1_000_000_000 + slot * 200_000_000
                st, rb, pll = ("OK", hz, "LOCKED") if timeline_mutator is None else timeline_mutator(role, slot, hz)
                tl.append({
                    "slot": slot, "status": st, "planned_hz": hz, "readback_hz": rb,
                    "accepted_at_request": req_b, "valid_from_accepted": val_b, "t_request_ns": t_req,
                    "clock_bracket_ok": True, "pll": {"status": pll},
                })
                sigma, carriers = signal_fn(role, cyc, ci)
                for b_idx in range(blocks_per_slot):
                    raw = _synth_iq_block(sigma, carriers, rng)
                    b0 = val_b + b_idx * bytes_per_block
                    blocks.append(_block_from_iq(raw, b0, b0 + bytes_per_block))
                slot += 1
        timelines[role] = tl
        rl = M4.rows_lite(tl, CHANNELS)
        measures[role] = M4.slot_measures(rl, blocks, min_blocks=3)

    manifest = _healthy_manifest(run_id, n_scored)
    if manifest_mutator is not None:
        manifest = manifest_mutator(manifest)

    excl = G4.compute_acquisition_exclusions(manifest["receivers"], timelines)
    excl_ids = set(excl["excluded_slots"].keys())

    # Filter out acquisition-excluded slots before BES build
    filt_measures = {r: [m for m in ms if m["slot"] not in excl_ids] for r, ms in measures.items()}
    by_a = {m["slot"]: m for m in filt_measures["RX-A"]}
    by_b = {m["slot"]: m for m in filt_measures["RX-B"]}
    ab = {}
    for s in range(1, n_scored + 1):
        if s in by_a and s in by_b:
            ab.setdefault(by_a[s]["hz"], []).append(by_a[s]["power"] - by_b[s]["power"])

    per, counts, floors = M4.build_baseline_v2(CHANNELS, filt_measures, ab)
    for f in per:
        f["coverage"] = {"coverage_label": "INSUFFICIENT" if f["class"] == "INSUFFICIENT" else "FULL"}

    model = {
        "schema": M4.BES_SCHEMA_V2,
        "rules": {"version": "deltabox.bes_rules/2"},
        "baseline_id": run_id,
        "created": "2026-12-22T06:00:00Z",
        "fingerprint": {"dwell_ms": 200, "setup_label": "env-neutrality"},
        "class_counts": counts,
        "floor_reference_dbfs": floors,
        "frequencies": per,
        "acquisition_exclusions": {
            "schema": "deltabox.bes_acquisition_exclusions/1",
            "basis": "acquisition_integrity_telemetry_only",
            "excluded_slot_count": len(excl_ids),
            "planned_scored_slots": n_scored,
            "late_second_exclusions_applied": True,
            "excluded_slots": {str(k): v for k, v in excl["excluded_slots"].items()},
        },
    }
    res = G4.evaluate_gate_v4(manifest, model)
    return model, excl, res


class EnvironmentalNeutralityPythonTests(unittest.TestCase):
    def test_100_percent_occupied_raw_iq_is_eligible(self):
        model, excl, res = _run_python_bes_pipeline(
            "PY_OCCUPIED",
            lambda role, cyc, ci: (0.015, [(0.0, 0.16), (-200_000.0, 0.10), (200_000.0, 0.10)]),
        )
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(model["class_counts"]["OCCUPIED"], len(CHANNELS))
        self.assertEqual(model["class_counts"]["INSUFFICIENT"], 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")

    def test_100_percent_quiet_raw_iq_is_eligible(self):
        model, excl, res = _run_python_bes_pipeline(
            "PY_QUIET",
            lambda role, cyc, ci: (0.012, []),
        )
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(model["class_counts"]["QUIET"], len(CHANNELS))
        self.assertEqual(model["class_counts"]["INSUFFICIENT"], 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")

    def test_bandwide_noise_floor_shift_during_bes_is_eligible(self):
        model, excl, res = _run_python_bes_pipeline(
            "PY_FLOOR_SHIFT",
            lambda role, cyc, ci: (0.010 if cyc < 4 else 0.032, []),
        )
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(model["class_counts"]["INSUFFICIENT"], 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")

    def test_legitimate_18db_receiver_difference_is_learned_and_eligible(self):
        ratio = 10.0 ** (-18.0 / 20.0)
        model, excl, res = _run_python_bes_pipeline(
            "PY_18DB_DIFF",
            lambda role, cyc, ci: (0.040, [(0.0, 0.25)]) if role == "RX-A" else (0.040 * ratio, [(0.0, 0.25 * ratio)]),
        )
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(model["class_counts"]["INSUFFICIENT"], 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")
        for f in model["frequencies"]:
            self.assertAlmostEqual(f["ab_diff_db"]["median"], 18.0, delta=1.5)

    def test_100_percent_unstable_fading_ramp_raw_iq_is_eligible(self):
        model, excl, res = _run_python_bes_pipeline(
            "PY_UNSTABLE",
            lambda role, cyc, ci: (0.008 * (10.0 ** ((cyc * 2.4) / 20.0)), []),
        )
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(model["class_counts"]["UNSTABLE"], len(CHANNELS))
        self.assertEqual(model["class_counts"]["INSUFFICIENT"], 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")

    def test_persistent_voice_like_audio_verified_and_bes_eligible(self):
        ar = 32_000
        t = np.arange(int(0.12 * ar), dtype=np.float64) / ar
        pcm = (
            0.14 * np.sin(2 * np.pi * 180 * t)
            + 0.25 * np.sin(2 * np.pi * 360 * t)
            + 0.22 * np.sin(2 * np.pi * 540 * t)
            + 0.16 * np.sin(2 * np.pi * 720 * t)
            + 0.10 * np.sin(2 * np.pi * 900 * t)
        )
        self.assertEqual(M4.vad_class(M4.vad_features(pcm, ar), ar), "VOICE_LIKE")
        model, excl, res = _run_python_bes_pipeline("PY_SPEECH", lambda role, cyc, ci: (0.012, []))
        self.assertEqual(len(excl["excluded_slots"]), 0)
        self.assertEqual(res["verdict"], "ELIGIBLE")

    def test_two_materially_different_environments_both_qualify(self):
        m_quiet, _, r_quiet = _run_python_bes_pipeline("PY_ENV1", lambda role, cyc, ci: (0.010, []))
        m_occ, _, r_occ = _run_python_bes_pipeline("PY_ENV2", lambda role, cyc, ci: (0.040, [(0.0, 0.35)]))
        self.assertEqual(r_quiet["verdict"], "ELIGIBLE")
        self.assertEqual(r_occ["verdict"], "ELIGIBLE")
        self.assertEqual(m_quiet["class_counts"]["QUIET"], len(CHANNELS))
        self.assertEqual(m_occ["class_counts"]["OCCUPIED"], len(CHANNELS))
        self.assertGreater(m_occ["floor_reference_dbfs"]["RX-A"] - m_quiet["floor_reference_dbfs"]["RX-A"], 8.0)

    def test_equivalent_occupied_signal_with_genuine_instrument_failures_rejected(self):
        occ = lambda role, cyc, ci: (0.015, [(0.0, 0.16), (-200_000.0, 0.10), (200_000.0, 0.10)])

        # 1. USB sample drop
        _, _, r_drop = _run_python_bes_pipeline(
            "PY_FAIL_DROP", occ,
            manifest_mutator=lambda m: (m["receivers"]["RX-A"]["stats"].__setitem__("drop_chunks", 1) or m),
        )
        self.assertEqual(r_drop["verdict"], "INELIGIBLE")

        # 2. PLL NOT_LOCKED on 3/90 slots (> 2% exclusion cap)
        _, excl_pll, r_pll = _run_python_bes_pipeline(
            "PY_FAIL_PLL", occ,
            timeline_mutator=lambda role, slot, hz: ("OK", hz, "NOT_LOCKED") if (role == "RX-B" and slot in (1, 2, 3)) else ("OK", hz, "LOCKED"),
        )
        self.assertEqual(len(excl_pll["excluded_slots"]), 3)
        self.assertEqual(r_pll["verdict"], "INELIGIBLE")

        # 3. Insufficient coverage (< 5 cycles)
        m_low, _, r_low = _run_python_bes_pipeline("PY_FAIL_COV", occ, num_cycles=4)
        self.assertEqual(m_low["class_counts"]["INSUFFICIENT"], len(CHANNELS))
        self.assertEqual(r_low["verdict"], "INELIGIBLE")


if __name__ == "__main__":
    unittest.main()
