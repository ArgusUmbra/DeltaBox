package org.deltabox.android.m4

import org.deltabox.android.record.JsonRead
import java.io.File

/**
 * 010Q: a complete sealed-session manifest that meets every M4-DS1 criterion (the 010P hardware figures, with RX-B's
 * callback gap inside the limit), for the gate tests; [set] changes one field by its path, as the Python consistency
 * test does to the same fields.
 */
object GateFixtures {
    val ROLES = listOf("RX-A", "RX-B")

    fun manifest(id: String, fingerprint: Map<String, Any?>): Map<String, Any?> = linkedMapOf(
        "run_id" to id, "simulated" to false, "status" to "COMPLETE", "aborted" to false, "incomplete_reasons" to emptyList<String>(),
        "seal_sha256" to "5".repeat(64), "protocol" to M4Protocol.toMap(), "config" to mapOf("block_samples" to 10_240L),
        "files" to ROLES.associate { "rx_${it.last()}.iq.u8" to mapOf("sha256" to it.last().toString().repeat(64), "bytes" to 40_960_000L) },
        "receivers" to ROLES.associateWith { r ->
            mapOf("stats" to mapOf("drop_chunks" to 0L, "xfer_lost" to 0L, "submit_failures" to 0L, "max_callback_gap_ns" to 26_387_491L,
                    "state_name" to "STOPPED", "bytes_accepted" to 368_672_768L),
                "derived" to mapOf("delivered_over_expected" to 0.99997, "callback_span_s_phone_clock" to 180.005),
                "recording" to mapOf("file" to "rx_${r.last()}.iq.u8", "sha256" to r.last().toString().repeat(64), "complete" to true, "verified" to true),
                "stopped" to true, "closed" to true) },
        "sweep" to ROLES.associateWith { mapOf("slots_executed" to 899L, "slots_failed" to 0L, "slots_missed" to 0L,
            "request_lateness_ms_p99" to 2.6, "valid_attributed_bytes" to 232_374_272L, "blocks_complete" to 18_001L,
            "blocks_incomplete" to 0L, "monitor_input_chunks_dropped" to 0L) },
        "dual" to mapOf("slots_analysed" to 899L, "shared_valid_fraction" to 1.0, "request_skew_ms" to mapOf("abs_p99" to 1.141),
            "completion_skew_ms" to mapOf("abs_p99" to 6.401), "overlap_ms_p50" to 127.26),
        "audio" to mapOf("input_chunks_dropped" to 0L, "samples_produced" to 5_760_512L, "samples_written" to 5_759_872L),
        "dsp" to mapOf("throughput_preflight" to mapOf("passed" to true, "required_x_realtime" to 3.0, "monitor_x_realtime" to 17.26,
            "fm_x_realtime" to 21.65)),
        "clock" to mapOf("consistent" to true),
        "analysis" to mapOf("purpose" to "BASELINE", "fingerprint" to fingerprint))

    /** a copy of [m] with the field at [path] replaced by [v] */
    @Suppress("UNCHECKED_CAST")
    fun set(m: Map<String, Any?>, path: List<String>, v: Any?): Map<String, Any?> =
        if (path.size == 1) m + (path[0] to v) else m + (path[0] to set(m[path[0]] as Map<String, Any?>, path.drop(1), v))

    /** the same single-field changes the Python consistency test applies to the exported session (path, value) */
    val MUTATIONS: List<Pair<List<String>, Any?>> = listOf(
        listOf("receivers", "RX-B", "stats", "max_callback_gap_ns") to 32_217_977L,   // 010P, RX-B
        listOf("receivers", "RX-B", "stats", "max_callback_gap_ns") to 30_000_000L,   // exactly the limit: passes
        listOf("receivers", "RX-B", "stats", "max_callback_gap_ns") to 30_000_001L,
        listOf("receivers", "RX-A", "stats", "drop_chunks") to 1L,
        listOf("receivers", "RX-A", "stats", "xfer_lost") to 1L,
        listOf("receivers", "RX-B", "stats", "submit_failures") to 2L,
        listOf("receivers", "RX-B", "stats", "state_name") to "LOST",
        listOf("receivers", "RX-A", "derived", "delivered_over_expected") to 0.9989,
        listOf("receivers", "RX-B", "recording", "verified") to false,
        listOf("receivers", "RX-A", "stopped") to false,
        listOf("sweep", "RX-B", "monitor_input_chunks_dropped") to 3L,
        listOf("audio", "input_chunks_dropped") to 1L,
        listOf("audio", "samples_written") to 0L,
        listOf("dsp", "throughput_preflight", "passed") to false,
        listOf("status") to "INCOMPLETE",
        listOf("aborted") to true)

    /** repository evidence for the hardware consistency checks (results/processed is not in Git: absent on other machines) */
    val PROCESSED = File("../../results/processed")
    @Suppress("UNCHECKED_CAST")
    fun json(f: File): Map<String, Any?> = JsonRead.parse(f.readText()) as Map<String, Any?>
}
