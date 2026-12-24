package org.deltabox.android.m3

import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * M3 synchronised dual sweep: ONE immutable plan that both receivers follow.  Slot k has frequency
 * channels[k mod N], planned start epoch + k * dwell and planned end epoch + (k + 1) * dwell, where epoch is the
 * session-clock time at which the coordinator starts (recorded as plan_epoch_ns).  Slot 0 is the initial tune made
 * during configuration; slots 1 .. slots-1 are retunes.  The whole table is written before acquisition and hashed.
 *
 * 010W: [sequenceHz] (diagnostic protocols only, e.g. DIAG-W1) replaces the ascending channel order by an explicit
 * cyclic sequence: slot k tunes sequenceHz[k mod N]; [sweep] then supplies only the dwell and settle times.  When it is
 * null (every M3/M4 session) the plan, its canonical JSON and its hash are exactly as before.
 */
data class DualPlan(
    val sweep: SweepPlan = SweepPlan(dwellMs = 200),
    val streamMs: Long = 60_000,
    val sequenceHz: List<Int>? = null,
    /** Phase 4F.3 (M4-BES2 only): omit materialized slot_table when true (uses deterministic cyclic formula). */
    val compact: Boolean = false,
) {
    init {
        require(streamMs >= 2L * sweep.dwellMs)
        sequenceHz?.let { s -> require(s.size >= 2 && s.all { it in sweep.startHz..sweep.stopHz }) { "invalid frequency sequence" } }
    }
    val slots: Int = (streamMs / sweep.dwellMs).toInt()
    /** every distinct frequency the plan tunes (for the tuner-range check) */
    val channels: List<Int> get() = sequenceHz?.distinct()?.sorted() ?: sweep.channels
    fun frequencyOfSlot(k: Long): Int = sequenceHz?.let { it[(k % it.size).toInt()] } ?: sweep.frequencyOfSlot(k)
    fun cycleOfSlot(k: Long): Long = sequenceHz?.let { k / it.size } ?: sweep.cycleOfSlot(k)
    fun startOffsetNs(k: Long): Long = k * sweep.dwellMs * 1_000_000L
    fun endOffsetNs(k: Long): Long = (k + 1) * sweep.dwellMs * 1_000_000L

    fun toMap(): Map<String, Any?> {
        if (compact) {
            return linkedMapOf<String, Any?>(
                "schema" to "deltabox.android.dual_sweep_plan/2",
                "receivers" to listOf("RX-A", "RX-B"),
                "rule" to "both receivers tune slot k to channels_hz[k mod N] at plan_epoch_ns + k * dwell_ms; slot 0 is the initial tune",
                "slot_table_mode" to "cyclic_formula",
                "sweep" to sweep.toMap(),
                "sweep_sha256" to sweep.sha256,
                "dwell_ms" to sweep.dwellMs,
                "slots" to slots,
            ).also { m ->
                sequenceHz?.let { s ->
                    m["sequence_hz"] = s
                    m["sequence_rule"] = "explicit cyclic sequence: slot k tunes sequence_hz[k mod N]; sweep supplies dwell_ms and settle_ms only"
                }
            }
        }
        return linkedMapOf("schema" to "deltabox.android.dual_sweep_plan/1", "receivers" to listOf("RX-A", "RX-B"),
            "rule" to "both receivers tune slot k to frequency_hz at plan_epoch_ns + start_ms; slot 0 is the initial tune",
            "sweep" to sweep.toMap(), "sweep_sha256" to sweep.sha256, "dwell_ms" to sweep.dwellMs, "slots" to slots,
            "slot_table_columns" to listOf("slot", "frequency_hz", "start_ms", "end_ms"),
            "slot_table" to (0 until slots).map { k -> listOf(k, frequencyOfSlot(k.toLong()), k * sweep.dwellMs, (k + 1) * sweep.dwellMs) })
            .also { m ->
                sequenceHz?.let { s ->                      // appended only for an explicit sequence: M3/M4 plans keep their hash
                    m["sequence_hz"] = s
                    m["sequence_rule"] = "explicit cyclic sequence: slot k tunes sequence_hz[k mod N]; sweep supplies dwell_ms and settle_ms only"
                }
            }
    }

    /** SHA-256 of the canonical JSON of [toMap]: carried by every timeline row of both receivers */
    val sha256: String by lazy { hex(MessageDigest.getInstance("SHA-256").digest(Json.write(toMap()).toByteArray())) }      // immutable: once
}
