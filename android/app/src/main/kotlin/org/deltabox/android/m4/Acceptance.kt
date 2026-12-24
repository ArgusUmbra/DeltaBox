package org.deltabox.android.m4

import org.deltabox.android.m2.M2Status
import org.deltabox.android.m3.DualProtocol
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead

/**
 * 010Q: the M3-DS1 / M4-DS1 acceptance criteria evaluated from a sealed session's manifest, with the names, the
 * formulas and the registered thresholds of the independent verifier (verify_android_dual_sweep_session.py,
 * "acceptance criteria").  The thresholds are read only from the protocol definition the manifest names by hash.
 *
 * The verifier recomputes every figure from the timelines, blocks and raw IQ and checks the manifest against them; the
 * app can only read the manifest.  A pass here is necessary, not sufficient: the verifier stays authoritative.
 */
object DualAcceptance {
    const val VERSION = "deltabox.dual_acceptance/1"
    val ROLES = listOf("RX-A", "RX-B")
    private val REGISTERED: List<DualProtocol> = listOf(M3Protocol, M4Protocol, M4BesExtendedProtocol)

    data class Result(val protocol: String?, val criteria: Map<String, Map<String, Boolean>>, val problems: List<String>) {
        val pass: Boolean get() = problems.isEmpty()
        fun toMap(): Map<String, Any?> = mapOf("version" to VERSION, "protocol" to protocol, "criteria" to criteria, "problems" to problems)
    }

    /**
     * 010S: the manifest as it is sealed on the drive.  The app holds it in memory with Kotlin types (the status is an
     * [M2Status], numbers may be Int or Long); the verifier reads the JSON.  Every decision is taken on the serialised
     * form, so the in-memory and the on-disk manifest are judged identically (0.4.2/0.4.3 compared the enum with a string
     * and refused every session on "status_complete").
     */
    @Suppress("UNCHECKED_CAST")
    fun canonical(m: Map<String, Any?>): Map<String, Any?> = JsonRead.parse(Json.write(m)) as Map<String, Any?>

    /** the session status, type-safe: null for anything that is not one of [M2Status] */
    fun statusOf(m: Map<String, Any?>): M2Status? = when (val s = m["status"]) {
        is M2Status -> s
        is String -> M2Status.entries.firstOrNull { it.name == s }
        else -> null
    }

    /** the registered protocol a manifest names by its definition hash, or null */
    fun protocolOf(manifest: Map<String, Any?>): DualProtocol? {
        val sha = (manifest["protocol"] as? Map<*, *>)?.get("definition_sha256")
        return REGISTERED.firstOrNull { it.sha256 == sha }
    }

    /** every criterion by group (RX-A, RX-B, synchronisation, audio, dsp, session); [dwellMs] is the session's plan dwell */
    fun evaluate(manifest: Map<String, Any?>, dwellMs: Int): Result {
        val m = canonical(manifest)
        val proto = protocolOf(m)
            ?: return Result(null, emptyMap(), listOf("protocol definition ${(m["protocol"] as? Map<*, *>)?.get("definition_sha256")} " +
                "is not registered: no criteria can be applied"))
        val crit = proto.definition["criteria"] as Map<*, *>
        val u = crit["unchanged"] as Map<*, *>; val p = crit["proposed"] as Map<*, *>
        fun d(x: Any?) = (x as? Number)?.toDouble()
        fun l(x: Any?) = (x as? Number)?.toLong()
        fun map(x: Any?) = (x as? Map<*, *>).orEmpty()
        val cfg = map(m["config"]); val files = map(m["files"]); val rxm = map(m["receivers"]); val sweep = map(m["sweep"])
        val blockSamples = l(cfg["block_samples"]) ?: 0L
        val out = LinkedHashMap<String, Map<String, Boolean>>()
        for (role in ROLES) {
            val r = map(rxm[role]); val s = map(r["stats"]); val rec = map(r["recording"]); val sw = map(sweep[role])
            val ratio = d(map(r["derived"])["delivered_over_expected"])
            val spanS = d(map(r["derived"])["callback_span_s_phone_clock"]) ?: 0.0
            val allowed = maxOf(1L, (spanS * 1000 / dwellMs).toLong() - 1)
            val accepted = l(s["bytes_accepted"]) ?: 0L
            val bAllowed = maxOf(1L, if (blockSamples > 0) accepted / (2 * blockSamples) else 0L)
            val executed = l(sw["slots_executed"]); val lateP99 = d(sw["request_lateness_ms_p99"])
            val valid = l(sw["valid_attributed_bytes"]) ?: 0L
            val gap = l(s["max_callback_gap_ns"])
            out[role] = linkedMapOf(
                "delivered_over_expected_ge_0.999" to (ratio != null && ratio >= d(u["min_delivered_ratio"])!!),
                "no_ring_drops" to (l(s["drop_chunks"]) == 0L),
                "no_usb_transfer_loss" to (l(s["xfer_lost"]) == 0L && l(s["submit_failures"]) == 0L),
                "max_callback_gap_le_30ms" to (gap != null && gap <= d(u["max_callback_gap_ms"])!! * 1e6),
                "recording_complete_and_verified" to (rec["complete"] == true && rec["verified"] == true && rec["sha256"] != null &&
                    map(files[rec["file"]])["sha256"] == rec["sha256"]),
                "clean_stop" to (r["stopped"] == true && r["closed"] == true && s["state_name"] == "STOPPED"),
                "slots_executed_ge_95pct" to (executed != null && executed >= d(u["min_slot_fraction"])!! * allowed),
                "no_failed_retunes" to ((l(sw["slots_failed"]) ?: Long.MAX_VALUE) <= l(p["max_failed_retunes"])!!),
                "no_missed_slots" to ((l(sw["slots_missed"]) ?: Long.MAX_VALUE) <= l(p["max_missed_slots"])!!),
                "request_lateness_p99_le_20ms" to (lateP99 != null && lateP99 <= d(u["max_lateness_ms_p99"])!!),
                "valid_attributed_fraction_ge_0.30" to ((if (accepted > 0) valid.toDouble() / accepted else 0.0) >= d(u["min_valid_fraction"])!!),
                "complete_blocks_ge_98pct" to ((l(sw["blocks_complete"]) ?: 0L) >= d(u["min_block_fraction"])!! * bAllowed),
                "no_incomplete_blocks" to (l(sw["blocks_incomplete"]) == 0L),
                "no_monitor_input_loss" to (l(sw["monitor_input_chunks_dropped"]) == 0L))
        }
        // as the verifier: no dual analysis exists for a session with an inconsistent clock or an aborted one
        val dual = map(m["dual"])
        val analysed = map(m["clock"])["consistent"] == true && m["aborted"] != true && (l(dual["slots_analysed"]) ?: 0L) > 0
        val req = d(map(dual["request_skew_ms"])["abs_p99"]); val ack = d(map(dual["completion_skew_ms"])["abs_p99"])
        val shared = d(dual["shared_valid_fraction"]); val ov = d(dual["overlap_ms_p50"])
        out["synchronisation"] = linkedMapOf(
            "request_skew_abs_p99_le_5ms" to (analysed && req != null && req <= d(p["max_request_skew_ms_p99"])!!),
            "completion_skew_abs_p99_le_15ms" to (analysed && ack != null && ack <= d(p["max_completion_skew_ms_p99"])!!),
            "shared_valid_slots_ge_90pct" to (analysed && shared != null && shared >= d(p["min_shared_slot_fraction"])!!),
            "median_overlap_ge_80ms" to (analysed && ov != null && ov >= d(p["min_median_overlap_ms"])!!))
        val au = map(m["audio"]); val produced = l(au["samples_produced"]) ?: 0L
        out["audio"] = linkedMapOf(
            "no_dsp_input_loss" to (l(au["input_chunks_dropped"]) == 0L),
            "written_ge_90pct_of_produced" to (produced > 0 && (l(au["samples_written"]) ?: 0L) >= d(u["min_audio_written_fraction"])!! * produced))
        val dp = map(map(m["dsp"])["throughput_preflight"]); val need = d(u["dsp_required_x_realtime"])!!
        out["dsp"] = linkedMapOf("preflight_passed_both_monitors_and_fm" to (dp["passed"] == true && d(dp["required_x_realtime"]) == need &&
            minOf(d(dp["monitor_x_realtime"]) ?: 0.0, d(dp["fm_x_realtime"]) ?: 0.0) >= need))
        out["session"] = linkedMapOf("status_complete" to (statusOf(m) == M2Status.COMPLETE), "not_aborted" to (m["aborted"] == false))
        return Result(proto.ID, out, out.flatMap { (g, cs) -> cs.filterValues { !it }.keys.map { "$g: $it" } })
    }
}
