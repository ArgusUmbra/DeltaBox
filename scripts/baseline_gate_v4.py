"""Independent Python implementation of deltabox.baseline_gate/4 (Phase 2.2).

Mirrors android/app/src/main/kotlin/org/deltabox/android/m4/BaselineGateV4.kt exactly so
Kotlin and Python parity can be cross-checked on synthetic edge cases and all historical BES
sessions without modifying frozen evidence or legacy gate/3 decisions.

Core scientific principle:
  Exclusions depend EXCLUSIVELY on acquisition integrity telemetry (USB callback timing,
  retune status, clock brackets, PLL lock), NEVER RF power, noise floor, channel occupancy,
  environmental instability (spread), or voice-activity classifications.
"""
import argparse
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import verify_android_dual_sweep_session as D
import verify_android_m4_session as M4

VERSION = "deltabox.baseline_gate/4"
DERIVED_SCHEMA = "deltabox.baseline_gate_v4_derived_assessment/1"
ROLES = ("RX-A", "RX-B")

# Provisional Level 1 / Level 4 hard limits (mirror of BaselineGateV4.kt)
LATE_GAP_MS = 30.0
MAX_CALLBACK_GAP_MS = 80.0
MAX_LATE_SECOND_FRACTION = 0.02
MAX_COMBINED_MISSED_FAILED_FRACTION = 0.01
MAX_CONSECUTIVE_MISSED_FAILED = 2
MAX_TRAILING_INCOMPLETE_BLOCKS = 2
MAX_INSUFFICIENT_FREQ_FRACTION = 0.05
MAX_EXCLUDED_SLOT_FRACTION = 0.02


def _has_consecutive(sorted_ints):
    return any(sorted_ints[i] == sorted_ints[i - 1] + 1 for i in range(1, len(sorted_ints)))


def extract_late_seconds(receiver_section):
    dt = (receiver_section or {}).get("delivery_timing")
    if not isinstance(dt, dict):
        return None
    ps = dt.get("per_second")
    if not isinstance(ps, dict):
        return None
    cols = [str(c) for c in (ps.get("columns") or [])]
    rows = ps.get("rows") or []
    if not rows:
        return None
    late_idx = cols.index("late") if "late" in cols else -1
    max_gap_idx = cols.index("max_gap_ms") if "max_gap_ms" in cols else -1
    if late_idx < 0 and max_gap_idx < 0:
        return None
    late_secs = []
    for k, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        late_cnt = int(row[late_idx]) if 0 <= late_idx < len(row) and row[late_idx] is not None else 0
        max_gap = float(row[max_gap_idx]) if 0 <= max_gap_idx < len(row) and row[max_gap_idx] is not None else 0.0
        if late_cnt > 0 or max_gap > LATE_GAP_MS:
            late_secs.append(k)
    return late_secs, len(rows)


def max_consecutive_missed_or_failed(timeline_rows):
    scored = sorted(
        (r for r in timeline_rows if (r.get("slot") or 0) >= 1 and r.get("status") != "CANCELLED"),
        key=lambda r: r["slot"],
    )
    cur = best = 0
    prev_slot = -2
    for r in scored:
        st = r.get("status")
        rb = r.get("readback_hz")
        pl = r.get("planned_hz")
        bad = st in ("MISSED_DEADLINE", "RETUNE_FAILED") or (st == "OK" and rb is not None and rb != pl)
        if bad:
            cur = cur + 1 if r["slot"] == prev_slot + 1 else 1
            if cur > best:
                best = cur
            prev_slot = r["slot"]
        else:
            cur = 0
            prev_slot = -2
    return best


def incomplete_blocks_trailing_only(blocks, reported_incomplete):
    if reported_incomplete == 0:
        return True
    s = sorted(blocks, key=lambda b: b["from_accepted"])
    inc_idx = [i for i, b in enumerate(s) if not b.get("complete")]
    if len(inc_idx) != reported_incomplete:
        return False
    comp_idx = [i for i, b in enumerate(s) if b.get("complete")]
    if not comp_idx:
        return False
    first_c, last_c = comp_idx[0], comp_idx[-1]
    return all(i < first_c or i > last_c for i in inc_idx)


def compute_acquisition_exclusions(receivers, timelines):
    """Exact Python mirror of BesAcquisitionExclusions.compute()."""
    reasons = {}
    late_by_role = {}
    total_by_role = {}
    max_cons = {}
    all_per_sec = True

    for role in ROLES:
        rec = (receivers or {}).get(role) or {}
        stats = rec.get("stats") or {}
        first_ns = stats.get("first_callback_ns")
        last_ns = stats.get("last_callback_ns")
        extracted = extract_late_seconds(rec)
        if extracted is None or first_ns is None:
            all_per_sec = False
            late_by_role[role] = []
            total_by_role[role] = 0
        else:
            late_by_role[role], total_by_role[role] = extracted

        rows = sorted(
            (r for r in (timelines.get(role) or []) if r.get("status") != "CANCELLED"),
            key=lambda r: r["slot"],
        )
        max_cons[role] = max_consecutive_missed_or_failed(rows)

        for r in rows:
            slot = r.get("slot")
            st = r.get("status")
            if slot is None or slot <= 0 or st == "INITIAL":
                continue
            if st == "MISSED_DEADLINE":
                reasons.setdefault(slot, set()).add(f"{role}: missed_slot")
            elif st == "RETUNE_FAILED":
                reasons.setdefault(slot, set()).add(f"{role}: retune_failed")
            elif st == "OK" and r.get("readback_hz") is not None and r.get("readback_hz") != r.get("planned_hz"):
                reasons.setdefault(slot, set()).add(f"{role}: readback_mismatch")
            if r.get("clock_bracket_ok") is False:
                reasons.setdefault(slot, set()).add(f"{role}: clock_bracket_violation")
            if ((r.get("pll") or {}).get("status")) == "NOT_LOCKED":
                reasons.setdefault(slot, set()).add(f"{role}: pll_not_locked")

        late_secs = late_by_role[role]
        if late_secs and first_ns is not None:
            executed = sorted((r for r in rows if r.get("t_request_ns") is not None), key=lambda r: r["slot"])
            for k in late_secs:
                t_lo = first_ns + k * 1_000_000_000
                t_hi = first_ns + (k + 1) * 1_000_000_000
                for i, r in enumerate(executed):
                    slot = r["slot"]
                    if slot <= 0:
                        continue
                    s_lo = r["t_request_ns"]
                    if i + 1 < len(executed) and executed[i + 1].get("t_request_ns") is not None:
                        s_hi = executed[i + 1]["t_request_ns"]
                    else:
                        s_hi = last_ns if last_ns is not None else s_lo + 1
                    if s_lo < t_hi and s_hi > t_lo:
                        reasons.setdefault(slot, set()).add(f"{role}: late_callback_second_{k} (> 30.0 ms)")

    excluded_sorted = {s: sorted(reasons[s]) for s in sorted(reasons)}
    return {
        "excluded_slots": excluded_sorted,
        "late_seconds_by_role": late_by_role,
        "total_seconds_by_role": total_by_role,
        "max_consecutive_missed_or_failed": max_cons,
        "per_second_telemetry_complete": all_per_sec,
    }


def build_v2_with_coverage(freqs, measures, ab_by_hz, excl_slots, planned_per_hz, planned_scored, excl_meta):
    """Exact Python mirror of Bes.buildV2() with Level 2 exclusions and Level 3 coverage."""
    excl_ids = set(excl_slots.keys())
    eff_measures = {r: [m for m in ms if m["slot"] not in excl_ids] for r, ms in measures.items()}
    per, counts, floors = M4.build_baseline_v2(freqs, eff_measures, ab_by_hz)

    excl_by_hz = {}
    for s in excl_ids:
        hz = None
        for r in ROLES:
            for m in measures[r]:
                if m["slot"] == s:
                    hz = m["hz"]
                    break
            if hz is not None:
                break
        if hz is not None:
            excl_by_hz[hz] = excl_by_hz.get(hz, 0) + 1

    cov_counts = {"FULL": 0, "REDUCED": 0, "INSUFFICIENT": 0}
    for entry in per:
        hz = entry["hz"]
        cls = entry["class"]
        n_a = min(entry["receivers"]["RX-A"]["n_slots"], entry["receivers"]["RX-A"]["center_over_floor_db"]["n"])
        n_b = min(entry["receivers"]["RX-B"]["n_slots"], entry["receivers"]["RX-B"]["center_over_floor_db"]["n"])
        n_ab = entry["ab_diff_db"]["n"]
        n_excl = excl_by_hz.get(hz, 0)
        planned = (planned_per_hz or {}).get(hz) or max(n_a + n_excl, n_b + n_excl, n_ab + n_excl, 1)
        cov_frac = max(0.0, min(1.0, min(n_a, n_b, n_ab) / float(planned)))
        cov_label = "INSUFFICIENT" if cls == "INSUFFICIENT" else ("FULL" if cov_frac >= 0.85 else "REDUCED")
        cov_counts[cov_label] += 1
        entry["coverage"] = {
            "planned_visits": planned,
            "valid_visits_rx_a": n_a,
            "valid_visits_rx_b": n_b,
            "valid_shared_visits": n_ab,
            "excluded_visits_acquisition": n_excl,
            "valid_coverage_fraction": M4.r3(cov_frac),
            "coverage_label": cov_label,
            "note": "coverage reflects valid visit completeness after acquisition-only exclusions, not statistically calibrated confidence",
        }
    cov_summary = {
        "frequencies_total": len(freqs),
        "full": cov_counts["FULL"],
        "reduced": cov_counts["REDUCED"],
        "insufficient": cov_counts["INSUFFICIENT"],
        "insufficient_fraction": 1.0 if not freqs else M4.r3(cov_counts["INSUFFICIENT"] / float(len(freqs))),
        "excluded_slots_total": len(excl_ids),
        "planned_scored_slots": planned_scored,
        "excluded_slot_fraction": M4.r3(len(excl_ids) / float(planned_scored)) if planned_scored else None,
    }
    return per, counts, floors, cov_summary, excl_meta


def evaluate_gate_v4(manifest, model, timelines=None, blocks_by_role=None):
    """Exact Python mirror of BaselineGateV4.evaluate()."""
    l1, l4, warnings = [], [], []
    if model is None:
        return {
            "gate": VERSION, "verdict": "INELIGIBLE", "eligible": False,
            "level1_failures": ["no baseline model was produced"], "level4_failures": [],
            "reasons": ["no baseline model was produced"], "warnings": [],
            "excluded_slot_count": 0, "planned_scored_slots": 0, "excluded_slot_fraction": 0.0,
            "excluded_slots": {}, "coverage_summary": {}, "speaker_playback_warning": None,
        }

    if manifest.get("seal_sha256") is None:
        l1.append("session not sealed")
    if manifest.get("simulated") is not False:
        l1.append(f"simulated session (simulated={manifest.get('simulated')}): never a baseline")
    if manifest.get("status") != "COMPLETE" or manifest.get("aborted") is True:
        l1.append(f"acquisition {manifest.get('status')}: {manifest.get('incomplete_reasons')}")
    an = manifest.get("analysis") or {}
    if an.get("purpose") != "BASELINE":
        l1.append("not a BASELINE session")
    if an and an.get("fingerprint") != model.get("fingerprint"):
        l1.append("model fingerprint differs from the session's")
    schema = model.get("schema")
    rv = (model.get("rules") or {}).get("version")
    if not ((schema == M4.BES_SCHEMA_V1 and rv == "deltabox.bes_rules/1") or
            (schema == M4.BES_SCHEMA_V2 and rv == "deltabox.bes_rules/2")):
        l1.append(f"unsupported baseline schema/rules {schema} {rv}")
    if (manifest.get("clock") or {}).get("consistent") is not True:
        l1.append("clock domains inconsistent")

    dwell = (model.get("fingerprint") or {}).get("dwell_ms")
    proto_id = (manifest.get("protocol") or {}).get("id") or (manifest.get("protocol") or {}).get("protocol")
    proto_sha = (manifest.get("protocol") or {}).get("definition_sha256")
    reg = D.REGISTRY.get(proto_id) if proto_id in ("M3-DS1", "M4-DS1") else None
    if dwell is None or dwell <= 0:
        l1.append("model fingerprint has no plan dwell")
    if reg is None or (proto_sha and proto_sha not in (D.REGISTERED_SHA.get("M3-DS1"), D.REGISTERED_SHA.get("M4-DS1"), M4.M4_SHA)):
        # allow registered M4/M3 hashes verified via D.REGISTRY
        if reg is None:
            l1.append(f"protocol definition {proto_sha} is not registered: no criteria can be applied")

    cfg = manifest.get("config") or {}
    files = manifest.get("files") or {}
    rxm = manifest.get("receivers") or {}
    sweep = manifest.get("sweep") or {}
    dual = manifest.get("dual") or {}
    block_samples = int(cfg.get("block_samples") or 0)
    stream_ms = cfg.get("stream_ms")
    if stream_ms is not None and dwell and dwell > 0:
        planned_scored = max(1, int(stream_ms // dwell) - 1)
    elif (dual.get("slots_analysed") or 0) > 0:
        planned_scored = int(dual["slots_analysed"])
    else:
        planned_scored = 0

    any_late = False
    speaker_warning = None

    if reg is not None and dwell and dwell > 0:
        u = reg["unchanged"]
        p = reg["proposed"]
        for role in ROLES:
            r = rxm.get(role) or {}
            s = r.get("stats") or {}
            rec = r.get("recording") or {}
            sw = sweep.get(role) or {}

            ratio = (r.get("derived") or {}).get("delivered_over_expected")
            if ratio is None or ratio < u["min_delivered_ratio"]:
                l1.append(f"acquisition criterion {role}: delivered_over_expected_ge_0.999 ({ratio})")
            if s.get("drop_chunks") != 0:
                l1.append(f"acquisition criterion {role}: no_ring_drops ({s.get('drop_chunks')})")
            if s.get("xfer_lost") != 0 or s.get("submit_failures") != 0:
                l1.append(f"acquisition criterion {role}: no_usb_transfer_loss")
            if not (rec.get("complete") is True and rec.get("verified") is True and rec.get("sha256") is not None and
                    (files.get(rec.get("file")) or {}).get("sha256") == rec.get("sha256")):
                l1.append(f"acquisition criterion {role}: recording_complete_and_verified")
            if not (r.get("stopped") is True and r.get("closed") is True and s.get("state_name") == "STOPPED"):
                l1.append(f"acquisition criterion {role}: clean_stop")
            if sw.get("monitor_input_chunks_dropped") != 0:
                l1.append(f"acquisition criterion {role}: no_monitor_input_loss")

            span_s = float((r.get("derived") or {}).get("callback_span_s_phone_clock") or 0.0)
            allowed = max(1, int(span_s * 1000 / dwell) - 1)
            accepted = int(s.get("bytes_accepted") or 0)
            b_allowed = max(1, accepted // (2 * block_samples) if block_samples > 0 else 0)
            executed = sw.get("slots_executed")
            if executed is None or executed < u["min_slot_fraction"] * allowed:
                l1.append(f"acquisition criterion {role}: slots_executed_ge_95pct")
            late_p99 = sw.get("request_lateness_ms_p99")
            if late_p99 is None or late_p99 > u["max_lateness_ms_p99"]:
                l1.append(f"acquisition criterion {role}: request_lateness_p99_le_20ms ({late_p99})")
            valid_bytes = int(sw.get("valid_attributed_bytes") or 0)
            if (valid_bytes / accepted if accepted > 0 else 0.0) < u["min_valid_fraction"]:
                l1.append(f"acquisition criterion {role}: valid_attributed_fraction_ge_0.30")
            if (sw.get("blocks_complete") or 0) < u["min_block_fraction"] * b_allowed:
                l1.append(f"acquisition criterion {role}: complete_blocks_ge_98pct")

            inc_blk = sw.get("blocks_incomplete")
            if inc_blk is None:
                l1.append(f"acquisition criterion {role}: missing blocks_incomplete telemetry")
            elif inc_blk > MAX_TRAILING_INCOMPLETE_BLOCKS:
                l1.append(f"acquisition criterion {role}: blocks_incomplete ({inc_blk}) exceeds limit {MAX_TRAILING_INCOMPLETE_BLOCKS}")
            elif inc_blk > 0:
                trailing = sw.get("blocks_incomplete_trailing_only")
                if trailing is None and blocks_by_role and role in blocks_by_role:
                    trailing = incomplete_blocks_trailing_only(blocks_by_role[role], inc_blk)
                if trailing is not True:
                    l1.append(f"acquisition criterion {role}: {inc_blk} incomplete block(s) not demonstrably trailing/boundary")
                else:
                    warnings.append(f"{role}: {inc_blk} trailing/boundary incomplete block(s) explicitly excluded")

            missed = sw.get("slots_missed")
            failed = sw.get("slots_failed")
            if missed is None or failed is None:
                l1.append(f"acquisition criterion {role}: missing slots_missed/slots_failed telemetry")
            else:
                combined = missed + failed
                if combined > 0:
                    if planned_scored <= 0:
                        l1.append(f"acquisition criterion {role}: cannot evaluate missed/failed fraction without planned_scored_slots")
                    elif combined / float(planned_scored) > MAX_COMBINED_MISSED_FAILED_FRACTION:
                        l1.append(f"acquisition criterion {role}: combined missed/failed slots ({combined}/{planned_scored}) exceeds 1%")
                    max_cons = None
                    if timelines and role in timelines:
                        max_cons = max_consecutive_missed_or_failed(timelines[role])
                    elif sw.get("max_consecutive_missed_or_failed") is not None:
                        max_cons = int(sw["max_consecutive_missed_or_failed"])
                    elif combined <= MAX_CONSECUTIVE_MISSED_FAILED:
                        max_cons = int(combined)
                    if max_cons is None:
                        l1.append(f"acquisition criterion {role}: inadequate telemetry to verify max consecutive missed/failed slots <= {MAX_CONSECUTIVE_MISSED_FAILED} (combined={combined})")
                    elif max_cons > MAX_CONSECUTIVE_MISSED_FAILED:
                        l1.append(f"acquisition criterion {role}: max consecutive missed/failed slots ({max_cons}) exceeds {MAX_CONSECUTIVE_MISSED_FAILED}")
                    else:
                        warnings.append(f"{role}: {combined} localized missed/failed slot(s) (missed={missed}, failed={failed}, max_consecutive={max_cons}) excluded")

            gap_ns = s.get("max_callback_gap_ns")
            if gap_ns is None:
                l1.append(f"acquisition criterion {role}: missing max_callback_gap_ns telemetry")
            else:
                gap_ms = gap_ns / 1e6
                if gap_ms > MAX_CALLBACK_GAP_MS:
                    l1.append(f"acquisition criterion {role}: max_callback_gap_le_80ms ({gap_ms:.3f} ms)")
                elif gap_ms > LATE_GAP_MS:
                    any_late = True
                    extracted = extract_late_seconds(r)
                    first_ns = s.get("first_callback_ns")
                    late_ev_meta = (r.get("delivery_timing") or {}).get("late_callback_events") or {}
                    overflow = late_ev_meta.get("overflow") is True
                    if extracted is None or first_ns is None:
                        l1.append(f"acquisition criterion {role}: max_callback_gap ({gap_ms:.3f} ms > 30 ms) lacks delivery_timing.per_second telemetry for localized exclusion")
                    else:
                        late_secs, total_secs = extracted
                        if not late_secs:
                            l1.append(f"acquisition criterion {role}: max_callback_gap ({gap_ms:.3f} ms > 30 ms) inconsistent with 0 late seconds in delivery_timing")
                        else:
                            if overflow:
                                l1.append(f"acquisition criterion {role}: late_callback_events telemetry overflow ({late_ev_meta.get('total_observed')} observed > capacity {late_ev_meta.get('capacity')})")
                            frac = len(late_secs) / float(total_secs)
                            if frac > MAX_LATE_SECOND_FRACTION:
                                l1.append(f"acquisition criterion {role}: late-second fraction {len(late_secs)}/{total_secs} ({frac * 100:.2f}%) exceeds 2%")
                            if _has_consecutive(late_secs):
                                l1.append(f"acquisition criterion {role}: consecutive late seconds detected ({late_secs})")
                            if frac <= MAX_LATE_SECOND_FRACTION and not _has_consecutive(late_secs) and not overflow:
                                warnings.append(f"{role}: localized callback gap {gap_ms:.3f} ms in {len(late_secs)}/{total_secs} s (sec {late_secs}); overlapping slots excluded")

        analysed = (manifest.get("clock") or {}).get("consistent") is True and manifest.get("aborted") is not True and (dual.get("slots_analysed") or 0) > 0
        req_skew = (dual.get("request_skew_ms") or {}).get("abs_p99")
        ack_skew = (dual.get("completion_skew_ms") or {}).get("abs_p99")
        shared_frac = dual.get("shared_valid_fraction")
        ov_p50 = dual.get("overlap_ms_p50")
        if not (analysed and req_skew is not None and req_skew <= p["max_request_skew_ms_p99"]):
            l1.append(f"acquisition criterion synchronisation: request_skew_abs_p99_le_5ms ({req_skew})")
        if not (analysed and ack_skew is not None and ack_skew <= p["max_completion_skew_ms_p99"]):
            l1.append(f"acquisition criterion synchronisation: completion_skew_abs_p99_le_15ms ({ack_skew})")
        if not (analysed and shared_frac is not None and shared_frac >= p["min_shared_slot_fraction"]):
            l1.append(f"acquisition criterion synchronisation: shared_valid_slots_ge_90pct ({shared_frac})")
        if not (analysed and ov_p50 is not None and ov_p50 >= p["min_median_overlap_ms"]):
            l1.append(f"acquisition criterion synchronisation: median_overlap_ge_80ms ({ov_p50})")

        au = manifest.get("audio") or {}
        if au.get("input_chunks_dropped") != 0:
            l1.append("acquisition criterion audio: no_dsp_input_loss")
        dual_audio = manifest.get("dual_audio") or {}
        if dual_audio:
            rx_b_audio = (dual_audio.get("receivers") or {}).get("RX-B") or {}
            if rx_b_audio.get("input_chunks_dropped") != 0:
                l1.append("acquisition criterion audio RX-B: no_dsp_input_loss")
        produced = int(au.get("samples_produced") or 0)
        written = int(au.get("samples_written") or 0)
        min_audio = u["min_audio_written_fraction"]
        if produced <= 0 or written < min_audio * produced:
            pct_str = f"{100.0 * written / produced:.1f}%" if produced > 0 else "0.0%"
            speaker_warning = f"speaker playback warning: AudioTrack wrote {written}/{produced} samples ({pct_str} < {int(min_audio * 100)}%); recorded audio, VAD and BES RF eligibility unaffected"
            warnings.append(speaker_warning)

        dp = (manifest.get("dsp") or {}).get("throughput_preflight") or {}
        need = u["dsp_required_x_realtime"]
        if not (dp.get("passed") is True and dp.get("required_x_realtime") == need and
                min(float(dp.get("monitor_x_realtime") or 0.0), float(dp.get("fm_x_realtime") or 0.0)) >= need):
            l1.append("acquisition criterion dsp: preflight_passed_both_monitors_and_fm")

    # Level 2 & Level 4
    model_excl = model.get("acquisition_exclusions") or {}
    excl_from_model = {}
    for k, v in (model_excl.get("excluded_slots") or {}).items():
        excl_from_model[int(k)] = [str(x) for x in (v or [])]
    computed_excl = compute_acquisition_exclusions(rxm, timelines) if timelines is not None else None
    effective_excl = excl_from_model if excl_from_model else (computed_excl["excluded_slots"] if computed_excl else {})

    if any_late:
        applied_flag = model_excl.get("late_second_exclusions_applied") is True
        has_late_reason = any(any("late_callback_second_" in r for r in rs) for rs in effective_excl.values())
        covers_computed = computed_excl is None or set(computed_excl["excluded_slots"].keys()).issubset(set(excl_from_model.keys()))
        if not applied_flag or not covers_computed or (not has_late_reason and (computed_excl is None or bool(computed_excl["excluded_slots"]))):
            l4.append("late-callback (> 30 ms) session model lacks verified Level 2 late-second slot exclusions")

    excl_count = len(effective_excl)
    excl_frac = excl_count / float(planned_scored) if planned_scored > 0 else 0.0
    if planned_scored > 0 and excl_frac > MAX_EXCLUDED_SLOT_FRACTION:
        l4.append(f"excluded scored slots {excl_count}/{planned_scored} ({excl_frac * 100:.2f}%) exceeds 2% cap")

    freqs = model.get("frequencies") or []
    freq_count = len(freqs)
    insufficient = int((model.get("class_counts") or {}).get("INSUFFICIENT", freq_count))
    insuff_frac = insufficient / float(freq_count) if freq_count > 0 else 1.0
    if freq_count == 0 or insuff_frac > MAX_INSUFFICIENT_FREQ_FRACTION:
        l4.append(f"coverage: {insufficient}/{freq_count} frequencies INSUFFICIENT (allowed {int(MAX_INSUFFICIENT_FREQ_FRACTION * 100)} %)")
    elif insufficient > 0:
        warnings.append(f"partial frequency coverage: {insufficient}/{freq_count} frequencies INSUFFICIENT (VPR refuses conclusions on INSUFFICIENT channels)")

    full_cov = sum(1 for f in freqs if ((f.get("coverage") or {}).get("coverage_label")) == "FULL")
    red_cov = sum(1 for f in freqs if ((f.get("coverage") or {}).get("coverage_label")) == "REDUCED")
    cov_summary = {
        "frequencies_total": freq_count,
        "full": full_cov if (full_cov + red_cov + insufficient == freq_count) else (freq_count - insufficient),
        "reduced": red_cov,
        "insufficient": insufficient,
        "insufficient_fraction": M4.r3(insuff_frac),
        "excluded_slots_total": excl_count,
        "planned_scored_slots": planned_scored,
        "excluded_slot_fraction": M4.r3(excl_frac),
    }

    all_reasons = l1 + l4
    if all_reasons:
        verdict = "INELIGIBLE"
    elif warnings or excl_count > 0 or insufficient > 0:
        verdict = "ELIGIBLE_WITH_WARNINGS"
    else:
        verdict = "ELIGIBLE"

    return {
        "gate": VERSION,
        "verdict": verdict,
        "eligible": verdict != "INELIGIBLE",
        "level1_failures": l1,
        "level4_failures": l4,
        "reasons": all_reasons,
        "warnings": warnings,
        "excluded_slot_count": excl_count,
        "planned_scored_slots": planned_scored,
        "excluded_slot_fraction": M4.r3(excl_frac),
        "excluded_slots": {str(k): effective_excl[k] for k in sorted(effective_excl)},
        "coverage_summary": cov_summary,
        "speaker_playback_warning": speaker_warning,
    }


def derived_reassess_session(session_dir):
    """Read-only derived gate/4 reassessment of a sealed BES session (never mutates original files)."""
    man = json.load(open(os.path.join(session_dir, "manifest.json"), encoding="utf-8"))
    seal_path = os.path.join(session_dir, "seal.json")
    seal_sha = hashlib.sha256(open(seal_path, "rb").read()).hexdigest() if os.path.isfile(seal_path) else None
    man_with_seal = dict(man, seal_sha256=seal_sha)
    plan = json.load(open(os.path.join(session_dir, "dual_sweep_plan.json"), encoding="utf-8"))
    ch = plan["sweep"]["channels_hz"]
    orig_model = json.load(open(os.path.join(session_dir, "bes_baseline.json"), encoding="utf-8"))
    tl = {r: M4.lines(session_dir, f"timeline_{r[-1]}.jsonl") or [] for r in ROLES}
    bl = {r: M4.lines(session_dir, f"blocks_{r[-1]}.jsonl") or [] for r in ROLES}
    dual = M4.lines(session_dir, "dual_slots.jsonl") or []
    rl = {r: M4.rows_lite(tl[r], ch) for r in ROLES}
    measures = {r: M4.slot_measures(rl[r], bl[r]) for r in ROLES}

    excl = compute_acquisition_exclusions(man.get("receivers") or {}, tl)
    excl_ids = set(excl["excluded_slots"].keys())
    planned_scored = max(0, int(plan.get("slots") or 0) - 1)
    planned_per_hz = {}
    for row in (plan.get("slot_table") or []):
        if row[0] >= 1:
            planned_per_hz[row[1]] = planned_per_hz.get(row[1], 0) + 1
    ab = {}
    for d in dual:
        if d["slot"] in excl_ids:
            continue
        if d.get("shared_valid") and d.get("power_diff_db") is not None:
            ab.setdefault(d["planned_hz"], []).append(d["power_diff_db"])

    excl_meta = {
        "schema": "deltabox.bes_acquisition_exclusions/1",
        "basis": "acquisition_integrity_telemetry_only",
        "excluded_slot_count": len(excl_ids),
        "planned_scored_slots": planned_scored,
        "excluded_slot_fraction": M4.r3(len(excl_ids) / float(planned_scored)) if planned_scored else None,
        "late_seconds_by_role": excl["late_seconds_by_role"],
        "late_second_exclusions_applied": excl["per_second_telemetry_complete"],
        "excluded_slots": {str(k): excl["excluded_slots"][k] for k in sorted(excl["excluded_slots"])},
    }

    if orig_model.get("schema") == M4.BES_SCHEMA_V2:
        per, counts, floors, cov_summary, _ = build_v2_with_coverage(
            ch, measures, ab, excl["excluded_slots"], planned_per_hz, planned_scored, excl_meta
        )
    else:
        eff_m = {r: [m for m in ms if m["slot"] not in excl_ids] for r, ms in measures.items()}
        per, counts, floors = M4.build_baseline(ch, eff_m, ab)
        cov_summary = {
            "frequencies_total": len(ch),
            "full": len(ch) - counts["INSUFFICIENT"],
            "reduced": 0,
            "insufficient": counts["INSUFFICIENT"],
            "insufficient_fraction": M4.r3(counts["INSUFFICIENT"] / float(len(ch))) if ch else 1.0,
            "excluded_slots_total": len(excl_ids),
            "planned_scored_slots": planned_scored,
            "excluded_slot_fraction": M4.r3(len(excl_ids) / float(planned_scored)) if planned_scored else None,
        }

    derived_model = dict(orig_model)
    derived_model["frequencies"] = per
    derived_model["class_counts"] = counts
    derived_model["floor_reference_dbfs"] = floors
    derived_model["coverage_summary"] = cov_summary
    derived_model["acquisition_exclusions"] = excl_meta

    assessment = evaluate_gate_v4(man_with_seal, derived_model, timelines=tl, blocks_by_role=bl)
    orig_by_hz = {f["hz"]: f["class"] for f in orig_model["frequencies"]}
    cls_changes = [f["hz"] for f in per if f["class"] != orig_by_hz.get(f["hz"])]
    return {
        "schema": DERIVED_SCHEMA,
        "session": os.path.basename(os.path.abspath(session_dir)),
        "note": "Read-only derived gate/4 reassessment; original evidence and historical gate/3 verdicts remain untouched.",
        "original_schema": orig_model.get("schema"),
        "original_class_counts": orig_model.get("class_counts"),
        "derived_class_counts": counts,
        "class_changes_hz": cls_changes,
        "gate_v4": assessment,
    }


def main():
    ap = argparse.ArgumentParser(description="Read-only deltabox.baseline_gate/4 evaluation and derived reassessment")
    ap.add_argument("paths", nargs="+", help="One or more sealed BES session directories")
    args = ap.parse_args()
    out = [derived_reassess_session(p) for p in args.paths]
    print(json.dumps(out[0] if len(out) == 1 else out, indent=2))


if __name__ == "__main__":
    main()
