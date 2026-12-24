"""Unit tests for independent Python deltabox.baseline_gate/4 implementation and Kotlin parity."""
import os
import sys
import unittest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(_REPO, "scripts"))

import baseline_gate_v4 as G4
import verify_android_m4_session as M4


def _per_sec(total_seconds=181, late_map=None, overflow=False):
    late_map = late_map or {}
    rows = []
    for k in range(total_seconds):
        if k in late_map:
            rows.append([63, late_map[k], 0.107, 1, 32768])
        else:
            rows.append([62, 18.2, 13.8, 0, 0])
    return {
        "source": "test",
        "late_threshold_ms": 30,
        "seconds": total_seconds,
        "late_total": len(late_map),
        "late_seconds": sorted(late_map.keys()),
        "per_second": {
            "columns": ["callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"],
            "rows": rows,
        },
        "late_callback_events": {
            "schema": "deltabox.late_callback_events/1",
            "capacity": 64,
            "total_observed": 70 if overflow else len(late_map),
            "recorded": 64 if overflow else len(late_map),
            "overflow": overflow,
            "overflow_count": 6 if overflow else 0,
        },
    }


def _manifest(gap_b_ns=24_000_000, late_b=None, total_seconds=181, include_per_sec=True, overflow=False):
    fp = {"dwell_ms": 200, "setup_label": "bench"}
    rx = {}
    for role in ("RX-A", "RX-B"):
        gap = gap_b_ns if role == "RX-B" else 22_000_000
        entry = {
            "stats": {
                "drop_chunks": 0, "xfer_lost": 0, "submit_failures": 0,
                "max_callback_gap_ns": gap, "state_name": "STOPPED",
                "bytes_accepted": 368_672_768,
                "first_callback_ns": 1_000_000_000, "last_callback_ns": 181_000_000_000,
            },
            "derived": {"delivered_over_expected": 0.99997, "callback_span_s_phone_clock": 180.005},
            "recording": {"file": f"rx_{role[-1]}.iq.u8", "sha256": role[-1] * 64, "complete": True, "verified": True},
            "stopped": True, "closed": True,
        }
        if include_per_sec:
            entry["delivery_timing"] = _per_sec(total_seconds, late_b if role == "RX-B" else None, overflow if role == "RX-B" else False)
        rx[role] = entry
    return {
        "run_id": "TEST_BES", "simulated": False, "status": "COMPLETE", "aborted": False,
        "incomplete_reasons": [], "seal_sha256": "5" * 64,
        "protocol": {"id": "M4-DS1", "definition_sha256": M4.M4_SHA},
        "config": {"block_samples": 10240, "stream_ms": 180000},
        "files": {"rx_A.iq.u8": {"sha256": "A" * 64}, "rx_B.iq.u8": {"sha256": "B" * 64}},
        "receivers": rx,
        "sweep": {
            r: {
                "slots_executed": 899, "slots_failed": 0, "slots_missed": 0,
                "max_consecutive_missed_or_failed": 0,
                "request_lateness_ms_p99": 2.6, "valid_attributed_bytes": 232_374_272,
                "blocks_complete": 18001, "blocks_incomplete": 0, "blocks_incomplete_trailing_only": True,
                "monitor_input_chunks_dropped": 0,
            } for r in ("RX-A", "RX-B")
        },
        "dual": {
            "slots_analysed": 899, "shared_valid_fraction": 1.0,
            "request_skew_ms": {"abs_p99": 1.2}, "completion_skew_ms": {"abs_p99": 6.4}, "overlap_ms_p50": 127.0,
        },
        "audio": {"input_chunks_dropped": 0, "samples_produced": 5_760_512, "samples_written": 5_759_872},
        "dsp": {"throughput_preflight": {"passed": True, "required_x_realtime": 3.0, "monitor_x_realtime": 15.0, "fm_x_realtime": 20.0}},
        "clock": {"consistent": True},
        "analysis": {"purpose": "BASELINE", "fingerprint": fp},
    }


def _model(insufficient=0, excl_slots=None, late_applied=True):
    excl_slots = excl_slots or {}
    freqs = []
    for i in range(100):
        cls = "INSUFFICIENT" if i < insufficient else "QUIET"
        freqs.append({
            "hz": 88_100_000 + i * 200_000,
            "class": cls,
            "coverage": {"coverage_label": "INSUFFICIENT" if cls == "INSUFFICIENT" else "FULL"},
        })
    m = {
        "schema": M4.BES_SCHEMA_V2, "rules": {"version": "deltabox.bes_rules/2"},
        "baseline_id": "TEST_BES", "created": "2026-12-10T06:45:00Z",
        "fingerprint": {"dwell_ms": 200, "setup_label": "bench"},
        "class_counts": {"INSUFFICIENT": insufficient, "OCCUPIED": 33, "QUIET": 67 - insufficient, "UNSTABLE": 0, "UNCERTAIN": 0},
        "frequencies": freqs,
    }
    if excl_slots or late_applied:
        m["acquisition_exclusions"] = {
            "schema": "deltabox.bes_acquisition_exclusions/1",
            "basis": "acquisition_integrity_telemetry_only",
            "excluded_slot_count": len(excl_slots),
            "planned_scored_slots": 899,
            "late_second_exclusions_applied": late_applied,
            "excluded_slots": {str(k): v for k, v in excl_slots.items()},
        }
    return m


class BaselineGateV4PythonTests(unittest.TestCase):
    def test_callback_gap_boundaries_and_missing_telemetry(self):
        self.assertEqual(G4.evaluate_gate_v4(_manifest(30_000_000), _model())["verdict"], "ELIGIBLE")
        excl = {s: ["RX-B: late_callback_second_170 (> 30.0 ms)"] for s in range(850, 856)}
        res33 = G4.evaluate_gate_v4(_manifest(33_296_428, {170: 33.296}), _model(excl_slots=excl))
        self.assertEqual(res33["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertEqual(res33["excluded_slot_count"], 6)
        self.assertEqual(G4.evaluate_gate_v4(_manifest(80_000_000, {100: 80.0}), _model(excl_slots={500: ["RX-B: late_callback_second_100 (> 30.0 ms)"]}))["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(80_001_000, {100: 80.001}), _model(excl_slots={500: ["RX-B: late_callback_second_100 (> 30.0 ms)"]}))["verdict"], "INELIGIBLE")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(33_296_428, include_per_sec=False), _model(excl_slots=excl))["verdict"], "INELIGIBLE")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(35_000_000, {50: 35.0}, overflow=True), _model(excl_slots={250: ["RX-B: late_callback_second_50 (> 30.0 ms)"]}))["verdict"], "INELIGIBLE")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(33_296_428, {170: 33.296}), _model(excl_slots={}, late_applied=False))["verdict"], "INELIGIBLE")

    def test_late_fraction_consecutive_sample_loss_and_playback_independence(self):
        # 3/150 = 2.00% non-consecutive passes with warning; 4/181 fails; consecutive fails
        self.assertEqual(G4.evaluate_gate_v4(
            _manifest(35_000_000, {10: 35.0, 50: 34.0, 100: 33.0}, total_seconds=150),
            _model(excl_slots={50: ["RX-B: late_callback_second_10 (> 30.0 ms)"]}),
        )["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertEqual(G4.evaluate_gate_v4(
            _manifest(35_000_000, {10: 35.0, 40: 34.0, 80: 33.0, 120: 32.0}),
            _model(excl_slots={50: ["RX-B: late_callback_second_10 (> 30.0 ms)"]}),
        )["verdict"], "INELIGIBLE")
        self.assertEqual(G4.evaluate_gate_v4(
            _manifest(35_000_000, {20: 35.0, 21: 34.0}),
            _model(excl_slots={100: ["RX-B: late_callback_second_20 (> 30.0 ms)"]}),
        )["verdict"], "INELIGIBLE")

        # Actual sample loss always INELIGIBLE
        m_drop = _manifest()
        m_drop["receivers"]["RX-A"]["stats"]["drop_chunks"] = 1
        self.assertEqual(G4.evaluate_gate_v4(m_drop, _model())["verdict"], "INELIGIBLE")

        # Speaker playback loss -> warning only; DSP input drop -> INELIGIBLE
        m_spk = _manifest()
        m_spk["audio"]["samples_written"] = 0
        r_spk = G4.evaluate_gate_v4(m_spk, _model())
        self.assertEqual(r_spk["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertIsNotNone(r_spk["speaker_playback_warning"])
        m_spk["audio"]["input_chunks_dropped"] = 1
        self.assertEqual(G4.evaluate_gate_v4(m_spk, _model())["verdict"], "INELIGIBLE")

    def test_missed_failed_trailing_blocks_and_exclusion_caps(self):
        m = _manifest()
        m["sweep"]["RX-A"]["slots_missed"] = 5
        m["sweep"]["RX-A"]["slots_failed"] = 3
        m["sweep"]["RX-A"]["max_consecutive_missed_or_failed"] = 2
        self.assertEqual(G4.evaluate_gate_v4(m, _model())["verdict"], "ELIGIBLE_WITH_WARNINGS")
        m["sweep"]["RX-A"]["max_consecutive_missed_or_failed"] = 3
        self.assertEqual(G4.evaluate_gate_v4(m, _model())["verdict"], "INELIGIBLE")
        m["sweep"]["RX-A"]["max_consecutive_missed_or_failed"] = 2
        m["sweep"]["RX-A"]["slots_missed"] = 6  # 9/899 > 1%
        self.assertEqual(G4.evaluate_gate_v4(m, _model())["verdict"], "INELIGIBLE")

        # Trailing incomplete blocks
        m2 = _manifest()
        m2["sweep"]["RX-B"]["blocks_incomplete"] = 2
        m2["sweep"]["RX-B"]["blocks_incomplete_trailing_only"] = True
        self.assertEqual(G4.evaluate_gate_v4(m2, _model())["verdict"], "ELIGIBLE_WITH_WARNINGS")
        m2["sweep"]["RX-B"]["blocks_incomplete_trailing_only"] = False
        self.assertEqual(G4.evaluate_gate_v4(m2, _model())["verdict"], "INELIGIBLE")
        m2["sweep"]["RX-B"]["blocks_incomplete"] = 3
        m2["sweep"]["RX-B"]["blocks_incomplete_trailing_only"] = True
        self.assertEqual(G4.evaluate_gate_v4(m2, _model())["verdict"], "INELIGIBLE")

        # Exclusion cap 17/899 ok vs 18/899 fail; INSUFFICIENT 5% ok vs 6% fail
        self.assertEqual(G4.evaluate_gate_v4(_manifest(), _model(excl_slots={i: ["RX-A: missed_slot"] for i in range(1, 18)}))["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(), _model(excl_slots={i: ["RX-A: missed_slot"] for i in range(1, 19)}))["verdict"], "INELIGIBLE")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(), _model(insufficient=5))["verdict"], "ELIGIBLE_WITH_WARNINGS")
        self.assertEqual(G4.evaluate_gate_v4(_manifest(), _model(insufficient=6))["verdict"], "INELIGIBLE")

    def test_dual_audio_rx_b_input_drop_rejected(self):
        m_ok = _manifest()
        m_ok["dual_audio"] = {
            "schema": "deltabox.dual_audio/1",
            "receivers": {"RX-A": {"input_chunks_dropped": 0}, "RX-B": {"input_chunks_dropped": 0}},
        }
        self.assertEqual(G4.evaluate_gate_v4(m_ok, _model())["verdict"], "ELIGIBLE")
        m_ok["dual_audio"]["receivers"]["RX-B"]["input_chunks_dropped"] = 1
        res = G4.evaluate_gate_v4(m_ok, _model())
        self.assertEqual(res["verdict"], "INELIGIBLE")
        self.assertTrue(any("audio RX-B: no_dsp_input_loss" in r for r in res["level1_failures"]))


if __name__ == "__main__":
    unittest.main()
