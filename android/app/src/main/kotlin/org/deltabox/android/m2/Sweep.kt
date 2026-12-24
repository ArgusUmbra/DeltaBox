package org.deltabox.android.m2

import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * M2 RX-A FM sweep schedule: deterministic, fixed before capture, and hashed into the session evidence.
 * Defaults are engineering test values: 88.1-107.9 MHz in 200 kHz steps (100 channels), 100 ms dwell, ascending,
 * repeated cyclically for the session.
 */
data class SweepPlan(
    val startHz: Int = 88_100_000,
    val stopHz: Int = 107_900_000,
    val stepHz: Int = 200_000,
    val dwellMs: Int = 100,
    /** tuner settling margin added after the retune acknowledgment (R820T PLL lock and filter) */
    val settleMs: Int = 10,
) {
    init {
        require(stepHz > 0 && stopHz >= startHz && dwellMs >= 20 && settleMs >= 0) { "invalid sweep plan" }
        require((stopHz - startHz) % stepHz == 0) { "the range must be a whole number of steps" }
    }

    val channels: List<Int> = (0..(stopHz - startHz) / stepHz).map { startHz + it * stepHz }

    fun frequencyOfSlot(slot: Long): Int = channels[(slot % channels.size).toInt()]
    fun cycleOfSlot(slot: Long): Long = slot / channels.size

    fun toMap(): Map<String, Any?> = mapOf("schema" to "deltabox.android.sweep_plan/1", "start_hz" to startHz, "stop_hz" to stopHz,
        "step_hz" to stepHz, "dwell_ms" to dwellMs, "settle_ms" to settleMs, "order" to "ascending, cyclic",
        "channel_count" to channels.size, "channels_hz" to channels)

    /**
     * SHA-256 of the canonical JSON of [toMap]: identifies the schedule in every timeline row.  The plan is immutable,
     * so it is computed once (010N: recomputing it per row cost about 435 ms on the interpreted device build).
     */
    val sha256: String by lazy { hex(MessageDigest.getInstance("SHA-256").digest(Json.write(toMap()).toByteArray())) }
}

enum class SlotStatus { OK, RETUNE_FAILED, INITIAL }

/**
 * One slot of the actual sweep.  Positions are in RX-A's ACCEPTED byte stream (what was recorded and demodulated).
 * Samples from [acceptedAtRequest] up to [validFromAccepted] are invalid: the retune happened inside that span, the
 * transfers in flight still carry the previous frequency, and the tuner settles.  After a failed retune the frequency
 * of the following samples is UNKNOWN (null), never assumed.
 */
data class SlotRecord(
    val slot: Long, val cycle: Long, val plannedHz: Int, val requestedHz: Int, val rc: Int, val readbackHz: Long,
    val tNominalNs: Long, val tRequestNs: Long, val tAckNs: Long,
    val acceptedAtRequest: Long, val acceptedAtAck: Long, val deliveredAtRequest: Long, val deliveredAtAck: Long,
    val validFromAccepted: Long, val status: SlotStatus,
) {
    /** the frequency the samples after this slot's settling interval belong to; null when unknown */
    val attributedHz: Int? get() = if (status != SlotStatus.RETUNE_FAILED && readbackHz == plannedHz.toLong()) plannedHz else null

    fun toMap(planSha: String): Map<String, Any?> = mapOf("slot" to slot, "cycle" to cycle, "planned_hz" to plannedHz,
        "requested_hz" to requestedHz, "rc" to rc, "readback_hz" to readbackHz, "status" to status.name,
        "attributed_hz" to attributedHz, "t_nominal_ns" to tNominalNs, "t_request_ns" to tRequestNs, "t_ack_ns" to tAckNs,
        "retune_ms" to (tAckNs - tRequestNs) / 1e6, "lateness_ms" to (tRequestNs - tNominalNs) / 1e6,
        "accepted_at_request" to acceptedAtRequest, "accepted_at_ack" to acceptedAtAck,
        "delivered_at_request" to deliveredAtRequest, "delivered_at_ack" to deliveredAtAck,
        "valid_from_accepted" to validFromAccepted, "plan_sha256" to planSha)
}

/** A contiguous span of RX-A's accepted stream: [from, to), its frequency (null: unknown) and validity. */
data class Segment(val from: Long, val to: Long, val hz: Int?, val valid: Boolean, val slot: Long, val historyExpired: Boolean = false)

object Attribution {
    /** invalid bytes after an acknowledgment: two USB transfers in flight plus the tuner settling margin */
    fun exclusionBytes(bufLen: Int, rate: Int, settleMs: Int): Long = 2L * bufLen + 2L * rate * settleMs / 1000

    /**
     * Split [0, end) of the accepted stream into segments from the slot records (in slot order).  Slot k covers
     * [acceptedAtRequest_k, acceptedAtRequest_k+1); its part before validFromAccepted_k is invalid; a failed slot is
     * entirely invalid and of unknown frequency.  Bytes before the first record are invalid.
     */
    fun segments(slots: List<SlotRecord>, end: Long): List<Segment> {
        val out = ArrayList<Segment>()
        var pos = 0L
        if (slots.isEmpty()) return listOf(Segment(0, end, null, false, -1))
        for ((i, s) in slots.withIndex()) {
            val slotEnd = minOf(if (i + 1 < slots.size) slots[i + 1].acceptedAtRequest else end, end)
            val start = maxOf(pos, minOf(s.acceptedAtRequest, slotEnd))
            if (start > pos) out += Segment(pos, start, null, false, s.slot - 1)              // gap before this slot
            val validFrom = maxOf(start, minOf(s.validFromAccepted, slotEnd))
            val hz = s.attributedHz
            if (validFrom > start) out += Segment(start, validFrom, null, false, s.slot)        // retune and settling
            if (slotEnd > validFrom) out += Segment(validFrom, slotEnd, hz, hz != null, s.slot)
            pos = maxOf(pos, slotEnd)
        }
        if (end > pos) out += Segment(pos, end, null, false, slots.last().slot)
        return out.filter { it.to > it.from }
    }
}
