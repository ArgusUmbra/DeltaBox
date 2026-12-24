package org.deltabox.android.m3

import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * M3 synchronised dual sweep: the protocol definition fixed in the app.  Its canonical JSON hash is written to
 * session_open.json before acquisition and into the sealed manifest; the Windows verifier
 * (verify_android_dual_sweep_session.py) applies criteria only from its own registered copy with that exact hash.
 *
 * Status PROPOSED: the thresholds marked "proposed" are engineering proposals awaiting operator approval and
 * hardware measurement.  Retune p99 is a DIAGNOSTIC here (reported against the historical single-receiver 30 ms
 * reference), not a criterion.
 */
/** A versioned protocol a synchronised dual-sweep session runs under (M3-DS1, M4-DS1). */
interface DualProtocol {
    val ID: String
    val SESSION_SCHEMA: String
    val definition: Map<String, Any?>
    val canonical: String
    val sha256: String
    fun toMap(): Map<String, Any?> = mapOf("id" to ID, "definition_sha256" to sha256, "definition" to definition)
}

object M3Protocol : DualProtocol {
    override val ID = "M3-DS1"
    override val SESSION_SCHEMA = "deltabox.android.m3_dual_sweep/1"

    override val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1",
        "protocol" to ID,
        "status" to "PROPOSED (operator approval required before any verdict is final)",
        "session_schema" to SESSION_SCHEMA,
        "architecture" to "synchronised dual sweep: RX-A and RX-B follow one immutable plan, each retuned by its own worker " +
            "at the same planned instant; independent raw IQ; comparison only where both hold valid samples of the same " +
            "frequency at overlapping times",
        "acquisition" to linkedMapOf(
            "sample_rate" to 1_024_000, "gain_tenth_db" to 37, "agc" to false, "usb_buf_num" to 32, "usb_buf_len" to 32_768,
            "stream_ms" to 60_000, "record_start_bytes" to 20_480_000, "record_bytes" to 40_960_000,
            "sweep" to linkedMapOf("start_hz" to 88_100_000, "stop_hz" to 107_900_000, "step_hz" to 200_000, "dwell_ms" to 200,
                                   "settle_ms" to 10, "order" to "ascending, cyclic", "receivers" to "both"),
            "block_samples" to 10_240, "fft_size" to 1024, "deemphasis_us" to 75.0, "audio_source" to "RX-A"),
        "overlap_rule" to linkedMapOf("exclusion_after_ack" to "2 USB transfers + settle_ms (unchanged from M2)",
            "block_time_guard" to "1 USB transfer", "min_overlap_ms" to 50.0, "min_blocks_per_receiver" to 3,
            "max_start_lateness_ms" to 50.0),
        "criteria" to linkedMapOf(
            "unchanged" to linkedMapOf("min_delivered_ratio" to 0.999, "max_callback_gap_ms" to 30.0, "min_slot_fraction" to 0.95,
                "max_lateness_ms_p99" to 20.0, "min_valid_fraction" to 0.3, "min_block_fraction" to 0.98,
                "min_audio_written_fraction" to 0.9, "dsp_required_x_realtime" to 3.0),
            "proposed" to linkedMapOf("max_request_skew_ms_p99" to 5.0, "max_completion_skew_ms_p99" to 15.0,
                "min_shared_slot_fraction" to 0.9, "min_median_overlap_ms" to 80.0, "max_missed_slots" to 0,
                "max_failed_retunes" to 0)),
        "diagnostics" to linkedMapOf("retune_ms_p99_reference" to 30.0,
            "note" to "single-receiver M2/M2.1 reference; reported per receiver, not a criterion of this protocol"),
        "limitations" to listOf(
            "the receivers have independent sample clocks: no phase coherence or sample-level alignment is established",
            "slot timing is software scheduling on one phone clock; actual retune completion is measured, not assumed",
            "block times are estimated from each receiver's callback anchor (about one USB transfer of uncertainty)",
            "power differences between receivers include antenna, gain, cable, oscillator and USB effects; they do not by " +
                "themselves indicate a source, its distance, or anything beyond ordinary RF propagation"),
        "applies_to" to linkedMapOf("phone_model" to "Pixel 8 Pro", "receivers" to "2 x RTL-SDR Blog V3 (R820T)",
            "usb" to "powered USB hub (operator-declared)"),
    )

    override val canonical: String = Json.write(definition)
    override val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))
}
