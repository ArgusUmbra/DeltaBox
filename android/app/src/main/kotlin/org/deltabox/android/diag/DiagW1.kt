package org.deltabox.android.diag

import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualProtocol
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * Phase 010W DIAG-W1: an isolated, operator-controlled diagnostic of the RX-B transient deaf dwell (90.3 -> 90.5 MHz).
 * It is a synchronised dual sweep (the unchanged [org.deltabox.android.m3.DualSweepSession]: same tuner programming,
 * gain 37/37, AGC off, 200 ms dwell, 10 ms settle, same USB settings) with three differences only:
 *  - an explicit cyclic frequency sequence per variant instead of the 88.1-107.9 MHz ascending sweep;
 *  - raw IQ of both receivers recorded continuously from stream byte 0 to (stream - 2 s), so every affected dwell is kept;
 *  - operator declarations (physical dongle labels at the RX-A / RX-B USB positions, thermal condition) in the evidence.
 * It never changes Mode 1, BES or VPR, adds no tuner command, no PLL workaround, no retune change and no recovery.
 * Passive tuner-state telemetry (010W) is present in every Mode 1 session too; it is not specific to this protocol.
 */
object DiagW1Protocol : DualProtocol {
    override val ID = "DIAG-W1"
    override val SESSION_SCHEMA = M3Protocol.SESSION_SCHEMA

    data class Variant(val id: String, val sequenceHz: List<Int>, val streamMs: Long, val purpose: String) {
        fun toMap(): Map<String, Any?> = linkedMapOf("sequence_hz" to sequenceHz, "stream_ms" to streamMs, "purpose" to purpose)
    }

    private fun mhz(vararg f: Double) = f.map { Math.round(it * 1e6).toInt() }
    private val ASC = mhz(89.9, 90.1, 90.3, 90.5, 90.7, 90.9)

    val VARIANTS: Map<String, Variant> = linkedMapOf(
        "W1-A" to Variant("W1-A", ASC, 120_000, "ascending 89.9-90.9 MHz: 100 transitions 90.3 -> 90.5 per receiver (reproduction, rate)"),
        "W1-B" to Variant("W1-B", ASC.reversed(), 120_000, "descending 90.9-89.9 MHz: 90.7 -> 90.5 and 90.5 -> 90.3 (tuning direction)"),
        "W1-C" to Variant("W1-C", mhz(88.1, 90.5, 107.9, 90.5, 90.3, 90.5), 120_000,
            "90.5 MHz after 88.1, 107.9 and 90.3 MHz, 100 each (is the 90.3 MHz state needed?)"),
        "W1-D" to Variant("W1-D", mhz(90.3, 90.7, 90.3, 91.1, 90.3, 90.1), 120_000,
            "90.3 MHz followed by 90.7, 91.1 and 90.1 MHz, 100 each (is 90.5 MHz special?)"),
        "W1-T" to Variant("W1-T", ASC, 300_000, "W1-A for 300 s under a declared thermal condition (run COLD and WARM)"),
    )
    val THERMAL = listOf("COLD", "WARM", "UNSPECIFIED")
    /** raw IQ: from stream byte 0 to this long before the stream ends, so the window is always complete */
    const val RECORD_END_MARGIN_MS = 2_000L

    override val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1",
        "protocol" to ID,
        "status" to "DIAGNOSTIC (Phase 010W): the operator approves the exact variant before each run; not an acceptance or detection protocol",
        "session_schema" to SESSION_SCHEMA,
        "purpose" to "controlled reproduction of the RX-B transient deaf dwell after 90.3 -> 90.5 MHz; distinguishes H1a (inherited " +
            "fine-tune / divider state), H1b (unlock or band instability after the lock check) and H1c (locked, inadequate output) " +
            "with passive tuner-state telemetry and continuous raw IQ",
        "acquisition" to linkedMapOf(
            "sample_rate" to 1_024_000, "gain_tenth_db" to 37, "agc" to false, "usb_buf_num" to 32, "usb_buf_len" to 32_768,
            "dwell_ms" to 200, "settle_ms" to 10, "receivers" to "both, the same sequence at the same planned instants",
            "record" to "both receivers, raw u8 IQ, stream byte 0 to stream_ms - $RECORD_END_MARGIN_MS ms",
            "block_samples" to 10_240, "fft_size" to 1024, "deemphasis_us" to 75.0, "audio_source" to "RX-A",
            "unchanged_from" to M3Protocol.ID),
        "variants" to VARIANTS.mapValues { it.value.toMap() },
        "operator_declarations" to linkedMapOf(
            "rx_a_physical_label" to "label of the dongle at the RX-A USB position (required)",
            "rx_b_physical_label" to "label of the dongle at the RX-B USB position (required, different)",
            "thermal_condition" to THERMAL,
            "identity_rule" to "both dongles report serial 00000001: roles are bound to USB bus/address; the physical dongle is the " +
                "operator's declaration, never inferred and never swapped by the app"),
        "criteria" to M3Protocol.definition["criteria"],
        "analysis" to listOf("verify_android_dual_sweep_session.py (acquisition, M3-DS1 criteria)",
            "verify_android_receiver_health.py (DH-1 / DH-2, tuner_state decode; proposed, not a gate)"),
        "not_in_scope" to "no PLL workaround, no retune change, no automatic recovery, no gain or timing change",
        "limitations" to (M3Protocol.definition["limitations"] as List<*>) + listOf(
            "DH-1 needs plan neighbours 200 kHz apart: it applies to W1-A, W1-B and W1-T; W1-C and W1-D need per-frequency comparison",
            "the R2 'VCO band' reading and any LO implied by a divider change are hypotheses, not documented tuner behaviour"),
        "applies_to" to M3Protocol.definition["applies_to"],
    )

    override val canonical: String = Json.write(definition)
    override val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))

    fun config(variantId: String): DualConfig {
        val v = VARIANTS[variantId] ?: error("unknown DIAG-W1 variant $variantId")
        val rate = 1_024_000
        return DualConfig(
            base = M21Config(sweep = SweepPlan(startHz = v.sequenceHz.min(), stopHz = v.sequenceHz.max(), stepHz = 200_000, dwellMs = 200, settleMs = 10),
                rate = rate, streamMs = v.streamMs, recordStartBytes = 0,
                recordBytes = 2L * rate * (v.streamMs - RECORD_END_MARGIN_MS) / 1000),
            sequenceHz = v.sequenceHz)
    }

    /** the operator's declarations, validated; null = acceptable */
    fun declarationProblem(labelA: String, labelB: String, thermal: String): String? = when {
        labelA.isBlank() || labelB.isBlank() -> "both physical dongle labels are required"
        labelA.trim().equals(labelB.trim(), ignoreCase = true) -> "the two physical labels must differ"
        listOf(labelA, labelB).any { it.length > 40 || !Regex("[A-Za-z0-9 ._-]+").matches(it) } ->
            "labels: up to 40 letters, digits, space, '.', '_' or '-'"
        thermal !in THERMAL -> "thermal condition must be one of $THERMAL"
        else -> null
    }

    fun declarations(variantId: String, labelA: String, labelB: String, thermal: String, devices: Map<String, Any?>): Map<String, Any?> =
        linkedMapOf("protocol" to ID, "variant" to variantId, "sequence_hz" to VARIANTS.getValue(variantId).sequenceHz,
            "operator_receiver_mapping" to linkedMapOf(
                "RX-A" to linkedMapOf("physical_label" to labelA.trim(), "usb" to devices["RX-A"]),
                "RX-B" to linkedMapOf("physical_label" to labelB.trim(), "usb" to devices["RX-B"]),
                "confirmed_by" to "operator, in the start dialog"),
            "thermal_condition" to thermal)
}
