package org.deltabox.android.m3

import org.deltabox.android.record.BesDiagnostics
import org.deltabox.android.record.BesDiagnostics.Stage

import org.deltabox.android.m2.SlotStatus
import org.deltabox.android.m21.PllObservation
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.m21.TunerStateObservation
import org.deltabox.android.m4.BesAcquisitionExclusions
import org.deltabox.android.m4.DualSlotLite
import org.deltabox.android.m4.RxRowLite
import org.deltabox.android.m4.SlotMeasure
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import java.io.InputStreamReader
import java.nio.charset.StandardCharsets
import java.util.Locale
import kotlin.math.log10
import kotlin.math.pow

/**
 * Thrown when sequential disk-backed streaming finalization encounters a missing, unreadable,
 * malformed, truncated, out-of-order, or count-mismatched evidence record. Always fails closed.
 */
class StreamingEvidenceException(message: String, cause: Throwable? = null) : RuntimeException(message, cause)

/**
 * O(1) streaming replacement for retaining every BlockLite solely to verify whether incomplete
 * blocks sit strictly at the leading/trailing boundary (zero interior incomplete blocks).
 * Mathematically identical to [BesAcquisitionExclusions.incompleteBlocksTrailingOnly].
 */
class BlockBoundaryTracker {
    private var completeCount = 0L
    private var incompleteCount = 0L
    private var seenComplete = false
    private var seenIncompleteAfterComplete = false
    private var interiorIncomplete = false
    private var lastFrom = Long.MIN_VALUE
    private var outOfOrder = false

    fun onBlock(fromAccepted: Long, complete: Boolean) {
        if (fromAccepted < lastFrom) outOfOrder = true
        lastFrom = fromAccepted
        if (complete) {
            completeCount++
            if (seenIncompleteAfterComplete) interiorIncomplete = true
            seenComplete = true
        } else {
            incompleteCount++
            if (seenComplete) seenIncompleteAfterComplete = true
        }
    }

    val totalBlocks: Long get() = completeCount + incompleteCount

    fun incompleteTrailingOnly(reportedIncomplete: Long): Boolean {
        if (reportedIncomplete == 0L) return true
        if (outOfOrder) return false
        if (incompleteCount != reportedIncomplete) return false
        if (!seenComplete) return false
        return !interiorIncomplete
    }
}

/**
 * Compact primitive timeline summary (~104 B/slot vs ~1,280 B/slot for full [TimelineEvent] graphs).
 * Retains every exact field needed for sweep statistics, [DualOverlap], [Bes.slotMeasures],
 * [BesAcquisitionExclusions], [Vpr], and post-acquisition shadow health evaluation without holding boxed CtrlSummary/TunerState lists.
 */
data class CompactTimelineRow(
    val slot: Long,
    val status: String,
    val plannedHz: Int,
    val hasRec: Boolean,
    val readbackHz: Long,              // -1L when absent
    val tNomNs: Long,
    val tRequestNs: Long,              // Long.MIN_VALUE when absent
    val tAckNs: Long,                  // Long.MIN_VALUE when absent
    val acceptedAtRequest: Long,       // -1L when absent
    val validFromAccepted: Long,       // Long.MAX_VALUE when absent
    val ctrlCount: Long,
    val ctrlErrors: Long,
    val ctrlSumNs: Long,
    val ctrlMaxNs: Long,
    val clockBracketOk: Byte,          // -1=null, 0=false, 1=true
    val pllStatusCode: Byte,           // 0=UNOBSERVED, 1=LOCKED, 2=LOCKED_AFTER_RETRY, 3=NOT_LOCKED
    val tunerStateCode: Byte,          // 0=NOT_EVALUABLE, 1=OK, 2=UNEXPECTED_DIVIDER
    val tunerDivNum: Byte,             // -1 when absent
    val tunerFineTune: Byte,           // -1 when absent
    val tunerDetailOverride: String?,  // non-null only on UNEXPECTED_DIVIDER or custom NOT_EVALUABLE
) {
    val isInitial: Boolean get() = status == "INITIAL"
    val isCancelled: Boolean get() = status == "CANCELLED"
    val isExecuted: Boolean get() = status == "OK" || status == "RETUNE_FAILED" || status == "INITIAL"
    val isScoredExecuted: Boolean get() = hasRec && !isInitial
    val readbackOk: Boolean get() = hasRec && readbackHz == plannedHz.toLong()
    val isTuned: Boolean get() = (status == "OK" || status == "INITIAL") && readbackOk
    val attributedHz: Int? get() = if (hasRec && status != SlotStatus.RETUNE_FAILED.name && readbackOk) plannedHz else null

    val tRequestNsOrNull: Long? get() = if (tRequestNs == Long.MIN_VALUE) null else tRequestNs
    val tAckNsOrNull: Long? get() = if (tAckNs == Long.MIN_VALUE) null else tAckNs
    val acceptedAtRequestOrNull: Long? get() = if (acceptedAtRequest < 0L) null else acceptedAtRequest
    val validFromAcceptedOrNull: Long? get() = if (validFromAccepted == Long.MAX_VALUE) null else validFromAccepted
    val readbackHzOrNull: Long? get() = if (readbackHz < 0L) null else readbackHz
    val clockBracketOkOrNull: Boolean? get() = when (clockBracketOk.toInt()) { 0 -> false; 1 -> true; else -> null }

    val pllStatusName: String
        get() = when (pllStatusCode.toInt()) {
            1 -> "LOCKED"
            2 -> "LOCKED_AFTER_RETRY"
            3 -> "NOT_LOCKED"
            else -> PllObservation.UNOBSERVED_STATUS
        }

    val tunerStateName: String
        get() = when (tunerStateCode.toInt()) {
            1 -> "OK"
            2 -> "UNEXPECTED_DIVIDER"
            else -> "NOT_EVALUABLE"
        }

    fun tunerDetail(): String = tunerDetailOverride ?: when (tunerStateCode.toInt()) {
        1 -> {
            val divStr = if (tunerDivNum < 0) "None" else tunerDivNum.toInt().toString()
            val ftStr = if (tunerFineTune < 0) "None" else tunerFineTune.toInt().toString()
            "div_num $divStr nominal (fine tune $ftStr)"
        }
        else -> "tuner register read unreliable (read error or R0 != 0x69)"
    }

    fun toRxSlot(): RxSlot = RxSlot(
        slot = slot,
        status = status,
        tRequestNs = tRequestNsOrNull,
        tAckNs = tAckNsOrNull,
        acceptedAtRequest = acceptedAtRequestOrNull,
        validFromAccepted = validFromAcceptedOrNull,
        readbackOk = readbackOk,
    )

    fun toRxRowLite(hz: Int): RxRowLite = RxRowLite(
        slot = slot,
        hz = hz,
        tuned = isTuned,
        executed = isExecuted,
        acceptedAtRequest = if (acceptedAtRequest >= 0L) acceptedAtRequest else -1L,
        validFrom = validFromAccepted,
    )

    fun toTimelineRowAcq(hz: Int): BesAcquisitionExclusions.TimelineRowAcq =
        BesAcquisitionExclusions.TimelineRowAcq(
            slot = slot,
            status = status,
            plannedHz = hz.toLong(),
            readbackHz = readbackHzOrNull,
            tRequestNs = tRequestNsOrNull,
            clockBracketOk = clockBracketOkOrNull,
            pllStatus = if (hasRec) pllStatusName else null,
        )

    companion object {
        private const val R82XX_CHECK_VAL = 0x69
        private const val VCO_POWER_REF = 2

        private fun pllCode(status: String?): Byte = when (status) {
            "LOCKED" -> 1
            "LOCKED_AFTER_RETRY" -> 2
            "NOT_LOCKED" -> 3
            else -> 0
        }

        fun from(ev: TimelineEvent): CompactTimelineRow {
            val rec = ev.rec
            val tm = ev.timing
            val ctrl = tm?.ctrl
            val ts = ctrl?.tuner
            var tState: Byte = 0
            var tDiv: Byte = -1
            var tFt: Byte = -1
            var tDetail: String? = null
            if (ts == null) {
                tState = 0
                tDetail = "no tuner telemetry recorded"
            } else {
                val raw = ts.statusRaw
                val r0Ok = raw != null && raw.isNotEmpty() && raw[0] == R82XX_CHECK_VAL
                if (ts.statusReadErrors != 0L || raw == null || raw.isEmpty() || !r0Ok) {
                    tState = 0
                    tDetail = null // default "tuner register read unreliable..."
                } else {
                    val ft = ts.vcoFineTune
                    val div = ts.divNum
                    tDiv = (div ?: -1).toByte()
                    tFt = (ft ?: -1).toByte()
                    val adj = if (ft == null || ft == VCO_POWER_REF) 0 else if (ft > VCO_POWER_REF) -1 else 1
                    if (adj != 0) {
                        tState = 2
                        val nominal = (div ?: 0) - adj
                        val divStr = div?.toString() ?: "None"
                        val ftStr = ft?.toString() ?: "None"
                        tDetail = "div_num $divStr = nominal $nominal ${if (adj > 0) "+$adj" else "$adj"} " +
                            "(VCO fine tune $ftStr, R4 raw ${String.format(Locale.ROOT, "0x%02x", raw[4])})"
                    } else {
                        tState = 1
                        tDetail = null
                    }
                }
            }
            return CompactTimelineRow(
                slot = ev.slot,
                status = ev.status,
                plannedHz = ev.hz,
                hasRec = rec != null,
                readbackHz = rec?.readbackHz ?: -1L,
                tNomNs = ev.tNom,
                tRequestNs = rec?.tRequestNs ?: Long.MIN_VALUE,
                tAckNs = rec?.tAckNs ?: Long.MIN_VALUE,
                acceptedAtRequest = rec?.acceptedAtRequest ?: -1L,
                validFromAccepted = rec?.validFromAccepted ?: Long.MAX_VALUE,
                ctrlCount = ctrl?.count ?: 0L,
                ctrlErrors = ctrl?.errors ?: 0L,
                ctrlSumNs = ctrl?.sumNs ?: 0L,
                ctrlMaxNs = ctrl?.maxNs ?: 0L,
                clockBracketOk = when (tm?.clockOk) { true -> 1; false -> 0; null -> -1 },
                pllStatusCode = pllCode(ctrl?.pll?.status),
                tunerStateCode = tState,
                tunerDivNum = tDiv,
                tunerFineTune = tFt,
                tunerDetailOverride = tDetail,
            )
        }

        /** Reconstructs a [CompactTimelineRow] from a canonical timeline JSONL row map (for offline replay/parity tests). */
        @Suppress("UNCHECKED_CAST")
        fun fromTimelineMap(m: Map<String, Any?>): CompactTimelineRow {
            val slot = (m["slot"] as? Number)?.toLong() ?: throw StreamingEvidenceException("timeline row missing slot")
            val status = m["status"]?.toString() ?: throw StreamingEvidenceException("timeline slot $slot missing status")
            val plannedHz = (m["planned_hz"] as? Number)?.toInt() ?: throw StreamingEvidenceException("timeline slot $slot missing planned_hz")
            val hasRec = m["t_request_ns"] != null && m["accepted_at_request"] != null
            val rb = (m["readback_hz"] as? Number)?.toLong() ?: -1L
            val tNom = (m["t_nominal_ns"] as? Number)?.toLong() ?: 0L
            val tReq = (m["t_request_ns"] as? Number)?.toLong() ?: Long.MIN_VALUE
            val tAck = (m["t_ack_ns"] as? Number)?.toLong() ?: Long.MIN_VALUE
            val accReq = (m["accepted_at_request"] as? Number)?.toLong() ?: -1L
            val validFrom = (m["valid_from_accepted"] as? Number)?.toLong() ?: Long.MAX_VALUE
            val ctrlCount = (m["ctrl_transfers"] as? Number)?.toLong() ?: 0L
            val ctrlErrors = (m["ctrl_errors"] as? Number)?.toLong() ?: 0L
            val ctrlSumNs = ((m["ctrl_sum_ms"] as? Number)?.toDouble()?.let { Math.round(it * 1e6) }) ?: 0L
            val ctrlMaxNs = ((m["ctrl_max_ms"] as? Number)?.toDouble()?.let { Math.round(it * 1e6) }) ?: 0L
            val clk = when (m["clock_bracket_ok"] as? Boolean) { true -> 1.toByte(); false -> 0.toByte(); null -> (-1).toByte() }
            val pll = (m["pll"] as? Map<*, *>)?.get("status")?.toString()
            val tsMap = m["tuner_state"] as? Map<*, *>
            val (tStateStr, tDetStr) = decodeTunerMap(tsMap)
            val tStateCode: Byte = when (tStateStr) {
                "OK" -> 1
                "UNEXPECTED_DIVIDER" -> 2
                else -> 0
            }
            val doc = (tsMap?.get("decoded") as? Map<*, *>)?.get("documented") as? Map<*, *>
            val divNum = (doc?.get("div_num") as? Number)?.toInt()?.toByte() ?: (-1).toByte()
            val ft = (doc?.get("vco_fine_tune") as? Number)?.toInt()?.toByte() ?: (-1).toByte()
            return CompactTimelineRow(
                slot = slot, status = status, plannedHz = plannedHz, hasRec = hasRec, readbackHz = rb,
                tNomNs = tNom, tRequestNs = tReq, tAckNs = tAck, acceptedAtRequest = accReq, validFromAccepted = validFrom,
                ctrlCount = ctrlCount, ctrlErrors = ctrlErrors, ctrlSumNs = ctrlSumNs, ctrlMaxNs = ctrlMaxNs,
                clockBracketOk = clk, pllStatusCode = pllCode(pll), tunerStateCode = tStateCode,
                tunerDivNum = divNum, tunerFineTune = ft,
                tunerDetailOverride = if (tStateCode.toInt() == 1) null else tDetStr,
            )
        }

        private fun pyScalar(v: Any?): String = when (v) {
            null -> "None"; true -> "True"; false -> "False"
            is Long, is Int -> v.toString()
            is Double -> if (v == Math.floor(v) && Math.abs(v) < 1e16) "%.1f".format(Locale.ROOT, v) else v.toString()
            else -> v.toString()
        }

        private fun decodeTunerMap(ts: Map<*, *>?): Pair<String, String> {
            if (ts == null || ts.isEmpty()) return "NOT_EVALUABLE" to "no tuner telemetry recorded"
            val doc = ((ts["decoded"] as? Map<*, *>)?.get("documented") as? Map<*, *>) ?: emptyMap<Any?, Any?>()
            val raw = ts["status_read_raw"] as? List<*>
            val readErrs = (ts["status_read_errors"] as? Number)?.toLong() ?: 0L
            val r0 = (raw?.firstOrNull() as? Number)?.toLong()
            if (readErrs != 0L || raw == null || raw.isEmpty() || doc["status_r0_is_r82xx_check_value"] == false || r0 != R82XX_CHECK_VAL.toLong()) {
                return "NOT_EVALUABLE" to "tuner register read unreliable (read error or R0 != 0x69)"
            }
            val adj = (doc["div_num_adjustment_by_librtlsdr"] as? Number)?.toLong() ?: run {
                val ft = (doc["vco_fine_tune"] as? Number)?.toLong()
                if (ft == null || ft == VCO_POWER_REF.toLong()) 0L else if (ft > VCO_POWER_REF) -1L else 1L
            }
            if (adj != 0L) {
                val div = doc["div_num"]
                val nominal = ((div as? Number)?.toLong() ?: 0L) - adj
                val r4 = (raw[4] as Number).toLong()
                return "UNEXPECTED_DIVIDER" to "div_num ${pyScalar(div)} = nominal $nominal ${if (adj > 0) "+$adj" else "$adj"} " +
                    "(VCO fine tune ${pyScalar(doc["vco_fine_tune"])}, R4 raw ${String.format(Locale.ROOT, "0x%02x", r4)})"
            }
            return "OK" to "div_num ${pyScalar(doc["div_num"])} nominal (fine tune ${pyScalar(doc["vco_fine_tune"])})"
        }

        /**
         * Exact O(N) computation of valid attributed bytes from compact timeline rows, identical to
         * `Attribution.segments(allSlots, endAcc).filter { it.valid }.sumOf { it.to - it.from }`
         * without allocating any `Segment` list or retaining unbounded `SlotRecord`s in `SweepState`.
         */
        fun validAttributedBytes(rows: List<CompactTimelineRow>, endAcc: Long): Long {
            val exec = rows.filter { it.isExecuted && it.hasRec }
            if (exec.isEmpty() || endAcc <= 0L) return 0L
            var pos = 0L
            var validSum = 0L
            for (i in exec.indices) {
                val s = exec[i]
                val nextReq = if (i + 1 < exec.size) exec[i + 1].acceptedAtRequest else endAcc
                val slotEnd = minOf(nextReq, endAcc)
                val start = maxOf(pos, minOf(s.acceptedAtRequest, slotEnd))
                val validFrom = maxOf(start, minOf(s.validFromAccepted, slotEnd))
                if (slotEnd > validFrom && s.attributedHz != null) {
                    validSum += (slotEnd - validFrom)
                }
                pos = maxOf(pos, slotEnd)
            }
            return validSum
        }
    }
}

/**
 * Bounded O(1)-memory incremental accumulator producing the exact map of [PllObservation.summary].
 */
class PllSummaryAccumulator(private val maxSlots: Int = 100) {
    private var retunes = 0
    private var unobserved = 0
    private var lockedFirst = 0
    private var lockedAfterRetry = 0
    private var notLocked = 0
    private var lockReadErrors = 0L
    private var retryCount = 0
    private val retrySlots = ArrayList<Map<String, Any?>>()
    private var notLockedCount = 0
    private val notLockedSlots = ArrayList<Map<String, Any?>>()
    private val retriesByHz = sortedMapOf<Int, Int>()

    fun record(slot: Long, hz: Int, p: PllObservation) {
        retunes++
        lockReadErrors += p.readErrors
        when (p.status) {
            PllObservation.UNOBSERVED_STATUS -> unobserved++
            "LOCKED" -> lockedFirst++
            "LOCKED_AFTER_RETRY" -> lockedAfterRetry++
            "NOT_LOCKED" -> {
                notLocked++
                notLockedCount++
                if (notLockedSlots.size < maxSlots) notLockedSlots += mapOf("slot" to slot, "hz" to hz)
            }
        }
        if (p.retried) {
            retryCount++
            if (retrySlots.size < maxSlots) retrySlots += mapOf("slot" to slot, "hz" to hz)
            retriesByHz[hz] = (retriesByHz[hz] ?: 0) + 1
        }
    }

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "method" to PllObservation.METHOD,
        "retunes" to retunes,
        "observed" to (retunes - unobserved),
        "unobserved" to unobserved,
        "locked_first_check" to lockedFirst,
        "locked_after_retry" to lockedAfterRetry,
        "not_locked" to notLocked,
        "lock_read_errors" to lockReadErrors,
        "retry_slots" to mapOf("count" to retryCount, "slots" to retrySlots.toList(), "truncated" to (retryCount > maxSlots)),
        "not_locked_slots" to mapOf("count" to notLockedCount, "slots" to notLockedSlots.toList(), "truncated" to (notLockedCount > maxSlots)),
        "retries_by_frequency_hz" to retriesByHz.toSortedMap(),
        "limits" to PllObservation.LIMITS,
    )
}

/**
 * Bounded O(1)-memory incremental accumulator producing the exact map of [TunerStateObservation.summary].
 */
class TunerStateSummaryAccumulator(private val maxSlots: Int = 100) {
    private var retunes = 0
    private var observed = 0
    private var statusReadErrors = 0L
    private var pllWriteErrors = 0L
    private var pllWritesSkipped = 0
    private val vcoFineTuneCounts = sortedMapOf<Int, Int>()
    private val divNumCounts = sortedMapOf<Int, Int>()
    private var adjustedCount = 0
    private val adjustedSlots = ArrayList<Map<String, Any?>>()
    private val bandByHz = sortedMapOf<Int, java.util.TreeMap<Int, Int>>()

    fun record(slot: Long, hz: Int, t: TunerStateObservation) {
        retunes++
        statusReadErrors += t.statusReadErrors
        pllWriteErrors += t.pllWriteErrors
        if (!t.observed) return
        observed++
        if (t.pllWriteRaw == null) pllWritesSkipped++
        val ft = t.vcoFineTune
        if (ft != null) {
            vcoFineTuneCounts[ft] = (vcoFineTuneCounts[ft] ?: 0) + 1
            if (ft != TunerStateObservation.VCO_POWER_REF) {
                adjustedCount++
                if (adjustedSlots.size < maxSlots) {
                    adjustedSlots += mapOf("slot" to slot, "hz" to hz, "vco_fine_tune" to ft)
                }
            }
        }
        val dn = t.divNum
        if (dn != null) divNumCounts[dn] = (divNumCounts[dn] ?: 0) + 1
        val sr = t.statusRaw
        if (sr != null && sr.size > 2) {
            val low6 = TunerStateObservation.bitrev(sr[2]) and 0x3F
            val m = bandByHz.getOrPut(hz) { java.util.TreeMap() }
            m[low6] = (m[low6] ?: 0) + 1
        }
    }

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "schema" to TunerStateObservation.SCHEMA,
        "retunes" to retunes,
        "observed" to observed,
        "status_read_errors" to statusReadErrors,
        "pll_write_errors" to pllWriteErrors,
        "pll_writes_skipped_by_librtlsdr" to pllWritesSkipped,
        "vco_fine_tune_counts" to vcoFineTuneCounts.toSortedMap(),
        "div_num_counts" to divNumCounts.toSortedMap(),
        "div_num_adjusted_retunes" to mapOf(
            "count" to adjustedCount,
            "slots" to adjustedSlots.toList(),
            "truncated" to (adjustedCount > maxSlots),
        ),
        "hypothesis_r2_low6_before_programming_by_hz" to bandByHz.mapValues { it.value.toSortedMap() }.toSortedMap(),
        "note" to "raw bytes per retune are in the timeline rows (tuner_state); 'documented' follows librtlsdr's code, " +
            "'hypothesis' fields are inferences only",
    )
}

/** Lightweight per-slot dual summary retained in memory while full DualSlot JSONL is streamed to disk. */
data class DualSlotSummary(
    val slot: Long,
    val plannedHz: Int,
    val requestSkewMs: Double?,
    val completionSkewMs: Double?,
    val overlapStartNs: Long?,
    val overlapEndNs: Long?,
    val overlapMs: Double,
    val aBlocks: Int,
    val bBlocks: Int,
    val sharedValid: Boolean,
    val invalidReason: String?,
    val aPowerDbfs: Double?,
    val bPowerDbfs: Double?,
    val powerDiffDb: Double?,
    val aFloorDbfs: Double?,
    val bFloorDbfs: Double?,
) {
    fun toDualSlotLite(): DualSlotLite = DualSlotLite(
        slot = slot,
        hz = plannedHz,
        sharedValid = sharedValid,
        invalidReason = invalidReason,
        aPowerDbfs = aPowerDbfs,
        bPowerDbfs = bPowerDbfs,
        powerDiffDb = powerDiffDb,
        overlapStartNs = overlapStartNs,
        overlapEndNs = overlapEndNs,
    )
}

/**
 * Reusable zero-allocation block buffer populated by [StreamingBlockParser] for each line of `blocks_X.jsonl`.
 */
class MutableBlockRecord {
    var fromAccepted: Long = 0L
    var toAccepted: Long = 0L
    var tEndNs: Long = 0L
    var powerDbfs: Double = Double.NaN
    var floorDbfs: Double = Double.NaN
    var peakOverFloorDb: Double = Double.NaN
    var clippedFraction: Double = Double.NaN
    var complete: Boolean = false
    var hasCenter: Boolean = false
    var centerDbfs: Double = Double.NaN
    var hasRobustFloor: Boolean = false
    var robustFloorDbfs: Double = Double.NaN

    // Bitmask of required fields parsed on current line
    var reqMask: Int = 0

    fun reset() {
        fromAccepted = 0L; toAccepted = 0L; tEndNs = 0L
        powerDbfs = Double.NaN; floorDbfs = Double.NaN
        peakOverFloorDb = Double.NaN; clippedFraction = Double.NaN
        complete = false
        hasCenter = false; centerDbfs = Double.NaN
        hasRobustFloor = false; robustFloorDbfs = Double.NaN
        reqMask = 0
    }
}

/** Pure-m3 per-slot RF dwell summary (median power and peak-over-floor over complete blocks), zero r1 coupling. */
data class DwellSummary(val hz: Long, val p: Double, val pof: Double, val n: Int)

/**
 * Single-pass, bounded-memory streaming finalizer over persisted `blocks_A.jsonl` and `blocks_B.jsonl`.
 *
 * Computes with bit-exact IEEE-754 accumulation parity:
 *  1. [DualOverlap] per-slot overlap and A/B comparisons (streamed directly to `dual_slots.jsonl`);
 *  2. [Bes.slotMeasures] per-receiver slot measures;
 *  3. [DwellSummary] and per-slot `maxClippedFraction` for optional post-acquisition shadow analysis.
 *
 * Peak memory is O(slots) — zero block lists are retained in RAM — and every malformed, truncated,
 * missing, or out-of-order block record fails closed via [StreamingEvidenceException].
 */
object StreamingBlockAnalyzer {
    private const val DWELL_MIN_BLOCKS = 3
    private fun r3(x: Double) = Math.round(x * 1000) / 1000.0
    private fun meanDb(linSum: Double, count: Int): Double = 10.0 * log10(linSum / count)
    private fun medianPrim(buf: DoubleArray, len: Int): Double {
        val copy = buf.copyOf(len)
        java.util.Arrays.sort(copy)
        return if (len % 2 == 1) copy[len / 2] else (copy[len / 2 - 1] + copy[len / 2]) / 2.0
    }

    data class RoleStreamResult(
        val blocksRead: Long,
        val completeBlocksRead: Long,
        val measures: List<SlotMeasure>,
        val dwells: LinkedHashMap<Long, DwellSummary>,
        val maxClipBySlot: HashMap<Long, Double>,
        val dualCounts: IntArray,
        val dualPowerLin: DoubleArray,
        val dualFloorLin: DoubleArray,
    )

    data class Result(
        val dualSummaries: List<DualSlotSummary>,
        val measures: Map<String, List<SlotMeasure>>,
        val dwells: Map<String, Map<Long, DwellSummary>>,
        val maxClipBySlot: Map<String, Map<Long, Double>>,
        val blocksReadByRole: Map<String, Long>,
    )

    private class GrowDoubleBuf(initial: Int = 64) {
        var a = DoubleArray(initial)
        var size = 0
        fun add(v: Double) {
            if (size == a.size) a = a.copyOf(a.size * 2)
            a[size++] = v
        }
        fun clear() { size = 0 }
    }

    /**
     * Streams `blocks_A.jsonl` and `blocks_B.jsonl` once from [dir], writes every [DualSlot] row directly
     * into [dualSink] (if non-null), and returns compact summaries + exact BES measures + R1 dwell/clip inputs.
     */
    fun analyze(
        dir: SessionDir,
        plan: DualPlan,
        rowsByRole: Map<String, List<CompactTimelineRow>>,
        endBytesByRole: Map<String, Long>,
        stopNsByRole: Map<String, Long>,
        overlapParams: OverlapParams,
        maxSlot: Long,
        computeDual: Boolean,
        computeBesMeasures: Boolean,
        computeR1Dwells: Boolean,
        expectedTotalBlocksByRole: Map<String, Long>? = null,
        dualSink: RecordingSink? = null,
        minBesBlocks: Int = 3,
    ): Result {
        val hiSlot = if (computeDual) minOf((plan.slots - 1).toLong(), maxSlot).coerceAtLeast(0L) else 0L
        val numDual = hiSlot.toInt() // slots 1..hiSlot -> index (slot - 1)

        // Precompute DualOverlap per-slot windows from timelines alone (O(slots), zero blocks)
        val nonCancA = rowsByRole["RX-A"].orEmpty().filter { !it.isCancelled }
        val nonCancB = rowsByRole["RX-B"].orEmpty().filter { !it.isCancelled }
        val mapA = HashMap<Long, CompactTimelineRow>(nonCancA.size).apply { nonCancA.forEach { put(it.slot, it) } }
        val mapB = HashMap<Long, CompactTimelineRow>(nonCancB.size).apply { nonCancB.forEach { put(it.slot, it) } }
        val execA = nonCancA.filter { it.isExecuted }.sortedBy { it.slot }
        val execB = nonCancB.filter { it.isExecuted }.sortedBy { it.slot }
        val nextAccA = HashMap<Long, Long>(execA.size).apply { for (i in 0 until execA.size - 1) put(execA[i].slot, execA[i + 1].acceptedAtRequest) }
        val nextReqNsA = HashMap<Long, Long>(execA.size).apply { for (i in 0 until execA.size - 1) put(execA[i].slot, execA[i + 1].tRequestNs) }
        val nextAccB = HashMap<Long, Long>(execB.size).apply { for (i in 0 until execB.size - 1) put(execB[i].slot, execB[i + 1].acceptedAtRequest) }
        val nextReqNsB = HashMap<Long, Long>(execB.size).apply { for (i in 0 until execB.size - 1) put(execB[i].slot, execB[i + 1].tRequestNs) }

        val endA = endBytesByRole.getValue("RX-A")
        val endB = endBytesByRole.getValue("RX-B")
        val stopA = stopNsByRole.getValue("RX-A")
        val stopB = stopNsByRole.getValue("RX-B")

        // Precomputed overlap bounds [os, oe] and per-RX byte bounds for DualOverlap slot k in 1..numDual
        val ovStart = LongArray(numDual) { Long.MIN_VALUE }
        val ovEnd = LongArray(numDual) { Long.MIN_VALUE }
        val aWinStartNs = LongArray(numDual) { Long.MIN_VALUE }
        val aWinEndNs = LongArray(numDual) { Long.MIN_VALUE }
        val bWinStartNs = LongArray(numDual) { Long.MIN_VALUE }
        val bWinEndNs = LongArray(numDual) { Long.MIN_VALUE }
        val aByteFrom = LongArray(numDual) { Long.MAX_VALUE }
        val aByteTo = LongArray(numDual) { -1L }
        val bByteFrom = LongArray(numDual) { Long.MAX_VALUE }
        val bByteTo = LongArray(numDual) { -1L }

        for (idx in 0 until numDual) {
            val k = (idx + 1).toLong()
            val ra = mapA[k]
            val rb = mapB[k]
            val aValid = ra != null && ra.isTuned && ra.tAckNs != Long.MIN_VALUE && ra.validFromAccepted != Long.MAX_VALUE
            val bValid = rb != null && rb.isTuned && rb.tAckNs != Long.MIN_VALUE && rb.validFromAccepted != Long.MAX_VALUE
            if (aValid) {
                aWinStartNs[idx] = ra!!.tAckNs + overlapParams.exclusionNs
                aWinEndNs[idx] = nextReqNsA[k]?.takeIf { it != Long.MIN_VALUE } ?: stopA
                aByteFrom[idx] = ra.validFromAccepted
                aByteTo[idx] = minOf(nextAccA[k]?.takeIf { it >= 0L } ?: endA, endA)
            }
            if (bValid) {
                bWinStartNs[idx] = rb!!.tAckNs + overlapParams.exclusionNs
                bWinEndNs[idx] = nextReqNsB[k]?.takeIf { it != Long.MIN_VALUE } ?: stopB
                bByteFrom[idx] = rb.validFromAccepted
                bByteTo[idx] = minOf(nextAccB[k]?.takeIf { it >= 0L } ?: endB, endB)
            }
            if (aValid && bValid) {
                ovStart[idx] = maxOf(aWinStartNs[idx], bWinStartNs[idx])
                ovEnd[idx] = minOf(aWinEndNs[idx], bWinEndNs[idx])
            }
        }

        val resA = streamRole(
            dir = dir,
            fileName = DualSweepSession.obsFile("RX-A"),
            plan = plan,
            allRows = rowsByRole["RX-A"].orEmpty(),
            execRows = execA,
            expectedTotalBlocks = expectedTotalBlocksByRole?.get("RX-A"),
            overlapParams = overlapParams,
            dualWinByteFrom = aByteFrom,
            dualWinByteTo = aByteTo,
            dualOvStart = ovStart,
            dualOvEnd = ovEnd,
            numDual = numDual,
            computeBesMeasures = computeBesMeasures,
            computeR1Dwells = computeR1Dwells,
            minBesBlocks = minBesBlocks,
        )
        val resB = streamRole(
            dir = dir,
            fileName = DualSweepSession.obsFile("RX-B"),
            plan = plan,
            allRows = rowsByRole["RX-B"].orEmpty(),
            execRows = execB,
            expectedTotalBlocks = expectedTotalBlocksByRole?.get("RX-B"),
            overlapParams = overlapParams,
            dualWinByteFrom = bByteFrom,
            dualWinByteTo = bByteTo,
            dualOvStart = ovStart,
            dualOvEnd = ovEnd,
            numDual = numDual,
            computeBesMeasures = computeBesMeasures,
            computeR1Dwells = computeR1Dwells,
            minBesBlocks = minBesBlocks,
        )

        val profiler = BesDiagnostics.current.get()
        val startDual = profiler?.clock?.invoke() ?: 0L
        val dualSummaries = ArrayList<DualSlotSummary>(numDual)
        for (idx in 0 until numDual) {
            val k = (idx + 1).toLong()
            val ra = mapA[k]
            val rb = mapB[k]
            val bothExec = ra?.isExecuted == true && rb?.isExecuted == true
            val reqSkew = if (bothExec && ra!!.tRequestNs != Long.MIN_VALUE && rb!!.tRequestNs != Long.MIN_VALUE)
                (rb.tRequestNs - ra.tRequestNs) / 1e6 else null
            val ackSkew = if (bothExec && ra!!.tAckNs != Long.MIN_VALUE && rb!!.tAckNs != Long.MIN_VALUE)
                (rb.tAckNs - ra.tAckNs) / 1e6 else null
            val aStart = aWinStartNs[idx].takeIf { it != Long.MIN_VALUE }
            val aEnd = aWinEndNs[idx].takeIf { it != Long.MIN_VALUE }
            val bStart = bWinStartNs[idx].takeIf { it != Long.MIN_VALUE }
            val bEnd = bWinEndNs[idx].takeIf { it != Long.MIN_VALUE }
            val os = ovStart[idx].takeIf { it != Long.MIN_VALUE }
            val oe = ovEnd[idx].takeIf { it != Long.MIN_VALUE }
            val ovNs = if (os != null && oe != null) maxOf(0L, oe - os) else 0L
            val qaCnt = resA.dualCounts[idx]
            val qbCnt = resB.dualCounts[idx]
            val reason = when {
                ra == null || ra.status == "MISSED_DEADLINE" -> "RX-A did not retune for this slot"
                rb == null || rb.status == "MISSED_DEADLINE" -> "RX-B did not retune for this slot"
                !ra.isTuned -> "RX-A retune failed or read-back differs"
                !rb.isTuned -> "RX-B retune failed or read-back differs"
                ovNs < overlapParams.minOverlapNs -> "shared valid time %.1f ms below %.1f ms".format(ovNs / 1e6, overlapParams.minOverlapNs / 1e6)
                qaCnt < overlapParams.minBlocks || qbCnt < overlapParams.minBlocks ->
                    "qualifying blocks A $qaCnt B $qbCnt below ${overlapParams.minBlocks}"
                else -> null
            }
            val shared = reason == null
            val pa = if (shared && qaCnt > 0) r3(meanDb(resA.dualPowerLin[idx], qaCnt)) else null
            val pb = if (shared && qbCnt > 0) r3(meanDb(resB.dualPowerLin[idx], qbCnt)) else null
            val diff = if (pa != null && pb != null) r3(pa - pb) else null
            val fa = if (shared && qaCnt > 0) r3(meanDb(resA.dualFloorLin[idx], qaCnt)) else null
            val fb = if (shared && qbCnt > 0) r3(meanDb(resB.dualFloorLin[idx], qbCnt)) else null
            val hz = plan.frequencyOfSlot(k)
            val ovMs = ovNs / 1e6
            if (dualSink != null) {
                val ds = DualSlot(
                    slot = k, plannedHz = hz, aStatus = ra?.status ?: "NOT_ISSUED", bStatus = rb?.status ?: "NOT_ISSUED",
                    requestSkewMs = reqSkew, completionSkewMs = ackSkew,
                    aValidStartNs = aStart, aValidEndNs = aEnd, bValidStartNs = bStart, bValidEndNs = bEnd,
                    overlapStartNs = os, overlapEndNs = oe, overlapMs = ovMs,
                    aBlocks = qaCnt, bBlocks = qbCnt, sharedValid = shared, invalidReason = reason,
                    aPowerDbfs = pa, bPowerDbfs = pb, powerDiffDb = diff, aFloorDbfs = fa, bFloorDbfs = fb,
                )
                BesDiagnostics.timed(Stage.DUAL_SERIALIZE) { SessionFiles.writeLine(dualSink, ds.toMap()) }
            }
            dualSummaries += DualSlotSummary(
                slot = k, plannedHz = hz, requestSkewMs = reqSkew, completionSkewMs = ackSkew,
                overlapStartNs = os, overlapEndNs = oe, overlapMs = ovMs,
                aBlocks = qaCnt, bBlocks = qbCnt, sharedValid = shared, invalidReason = reason,
                aPowerDbfs = pa, bPowerDbfs = pb, powerDiffDb = diff, aFloorDbfs = fa, bFloorDbfs = fb,
            )
        }

        profiler?.add(Stage.DUAL_BUILD, startDual)
        return Result(
            dualSummaries = dualSummaries,
            measures = mapOf("RX-A" to resA.measures, "RX-B" to resB.measures),
            dwells = mapOf("RX-A" to resA.dwells, "RX-B" to resB.dwells),
            maxClipBySlot = mapOf("RX-A" to resA.maxClipBySlot, "RX-B" to resB.maxClipBySlot),
            blocksReadByRole = mapOf("RX-A" to resA.blocksRead, "RX-B" to resB.blocksRead),
        )
    }

    private fun streamRole(
        dir: SessionDir,
        fileName: String,
        plan: DualPlan,
        allRows: List<CompactTimelineRow>,
        execRows: List<CompactTimelineRow>,
        expectedTotalBlocks: Long?,
        overlapParams: OverlapParams,
        dualWinByteFrom: LongArray,
        dualWinByteTo: LongArray,
        dualOvStart: LongArray,
        dualOvEnd: LongArray,
        numDual: Int,
        computeBesMeasures: Boolean,
        computeR1Dwells: Boolean,
        minBesBlocks: Int,
    ): RoleStreamResult {
        if (!dir.exists(fileName)) {
            throw StreamingEvidenceException("required block file missing: $fileName")
        }

        val dualCounts = IntArray(numDual)
        val dualPowerLin = DoubleArray(numDual)
        val dualFloorLin = DoubleArray(numDual)

        // Build ordered DualOverlap active indices (slots with valid byte windows)
        val dualActiveIdx = IntArray(numDual)
        var dualActiveLen = 0
        for (i in 0 until numDual) {
            if (dualWinByteFrom[i] <= dualWinByteTo[i] && dualOvStart[i] != Long.MIN_VALUE && dualOvEnd[i] != Long.MIN_VALUE) {
                dualActiveIdx[dualActiveLen++] = i
            }
        }
        var dCursor = 0

        // Cursor for Bes.slotMeasures (tuned executed slots with slot > 0)
        val besM = if (computeBesMeasures) execRows.size else 0
        var bCursor = 0
        val measures = ArrayList<SlotMeasure>()
        var besCount = 0
        var besPowLin = 0.0; var besFlLin = 0.0
        var besCenCnt = 0; var besCenLin = 0.0
        var besRflCnt = 0; var besRflLin = 0.0

        fun besHi(i: Int): Long = if (i + 1 < execRows.size) execRows[i + 1].acceptedAtRequest else Long.MAX_VALUE
        fun flushBesSlot(i: Int) {
            if (besCount >= minBesBlocks) {
                val r = execRows[i]
                val center = if (besCenCnt == besCount) meanDb(besCenLin, besCenCnt) else null
                val floor = meanDb(besFlLin, besCount)
                val rfloor = if (besRflCnt == besCount) meanDb(besRflLin, besRflCnt) else null
                val rcof = if (center != null && rfloor != null) center - rfloor else null
                val hz = plan.frequencyOfSlot(r.slot)
                measures += SlotMeasure(
                    slot = r.slot, hz = hz, blocks = besCount,
                    powerDb = meanDb(besPowLin, besCount), floorDb = floor,
                    centerDb = center, centerOverFloorDb = center?.let { it - floor },
                    robustFloorDb = rfloor, centerOverRobustFloorDb = rcof,
                )
            }
            besCount = 0; besPowLin = 0.0; besFlLin = 0.0
            besCenCnt = 0; besCenLin = 0.0; besRflCnt = 0; besRflLin = 0.0
        }
        // Skip non-tuned or slot 0 at start
        while (bCursor < besM && (!execRows[bCursor].isTuned || execRows[bCursor].slot == 0L)) bCursor++

        // Cursor for per-slot dwell summaries (all timeline rows with validFromAccepted)
        val dwellRows = if (computeR1Dwells) allRows.filter { it.validFromAccepted != Long.MAX_VALUE } else emptyList()
        var wCursor = 0
        val dwells = LinkedHashMap<Long, DwellSummary>()
        val wPowBuf = GrowDoubleBuf(64)
        val wPofBuf = GrowDoubleBuf(64)
        fun dwellHi(i: Int): Long = if (i + 1 < dwellRows.size && dwellRows[i + 1].acceptedAtRequest >= 0L)
            dwellRows[i + 1].acceptedAtRequest else Long.MAX_VALUE
        fun flushDwellSlot(i: Int) {
            if (wPowBuf.size >= DWELL_MIN_BLOCKS) {
                val r = dwellRows[i]
                dwells[r.slot] = DwellSummary(
                    hz = r.plannedHz.toLong(),
                    p = medianPrim(wPowBuf.a, wPowBuf.size),
                    pof = medianPrim(wPofBuf.a, wPofBuf.size),
                    n = wPowBuf.size,
                )
            }
            wPowBuf.clear(); wPofBuf.clear()
        }

        // Cursor for per-slot max clipping (sorted timeline rows)
        val sortedAll = if (computeR1Dwells) allRows.sortedBy { it.slot } else emptyList()
        val clipSlots = ArrayList<Long>()
        val clipLo = ArrayList<Long>()
        val clipHi = ArrayList<Long>()
        if (computeR1Dwells) {
            for (i in sortedAll.indices) {
                val r = sortedAll[i]
                if (r.isInitial) continue
                val lo = r.validFromAcceptedOrNull ?: continue
                val hi = if (i + 1 < sortedAll.size) sortedAll[i + 1].acceptedAtRequestOrNull else null
                if (hi != null && hi > lo) {
                    clipSlots += r.slot; clipLo += lo; clipHi += hi
                }
            }
        }
        var cCursor = 0
        val maxClipBySlot = HashMap<Long, Double>()

        val rec = MutableBlockRecord()
        var blocksRead = 0L
        var completeRead = 0L
        val profiler = BesDiagnostics.current.get()
        var prevFrom = Long.MIN_VALUE

        try {
            dir.openRead(fileName).use { rawIn ->
                InputStreamReader(profiler?.reading(rawIn) ?: rawIn, StandardCharsets.UTF_8.newDecoder()).use { source ->
                    val reader = BlockLines(source, fileName)
                    var lineNo = 0L
                    while (true) {
                        val line = BesDiagnostics.timed(Stage.LINE_DECODE) { reader.next(lineNo + 1) } ?: break
                        lineNo++
                        BesDiagnostics.timed(Stage.JSON_PARSE) { StreamingBlockParser.parseLine(line, lineNo, fileName, rec) }
                        val aggregateStart = profiler?.clock?.invoke() ?: 0L
                        if (rec.fromAccepted < prevFrom) {
                            throw StreamingEvidenceException("$fileName:$lineNo: non-monotonic from_accepted ${rec.fromAccepted} < $prevFrom")
                        }
                        prevFrom = rec.fromAccepted
                        blocksRead++

                        // 1. Clipping cursor (applies to ALL blocks, complete or incomplete, with b.to > lo && b.from < hi)
                        if (computeR1Dwells && clipSlots.isNotEmpty()) {
                            while (cCursor < clipSlots.size && clipHi[cCursor] <= rec.fromAccepted) cCursor++
                            var j = cCursor
                            while (j < clipSlots.size && clipLo[j] < rec.toAccepted) {
                                if (rec.toAccepted > clipLo[j] && rec.fromAccepted < clipHi[j] && rec.clippedFraction > 0.0) {
                                    val s = clipSlots[j]
                                    val prev = maxClipBySlot[s] ?: 0.0
                                    if (rec.clippedFraction > prev) maxClipBySlot[s] = rec.clippedFraction
                                }
                                j++
                            }
                        }

                        if (!rec.complete) continue
                        completeRead++

                        // 2. DualOverlap cursor (strictly disjoint sorted byte windows)
                        if (dualActiveLen > 0) {
                            while (dCursor < dualActiveLen && dualWinByteTo[dualActiveIdx[dCursor]] <= rec.fromAccepted) {
                                dCursor++
                            }
                            var j = dCursor
                            while (j < dualActiveLen) {
                                val di = dualActiveIdx[j]
                                if (dualWinByteFrom[di] > rec.fromAccepted) break
                                if (rec.fromAccepted >= dualWinByteFrom[di] && rec.toAccepted <= dualWinByteTo[di] &&
                                    rec.tEndNs - overlapParams.blockNs - overlapParams.guardNs >= dualOvStart[di] &&
                                    rec.tEndNs <= dualOvEnd[di]
                                ) {
                                    dualCounts[di]++
                                    dualPowerLin[di] += 10.0.pow(rec.powerDbfs / 10.0)
                                    dualFloorLin[di] += 10.0.pow(rec.floorDbfs / 10.0)
                                }
                                j++
                            }
                        }

                        // 3. Bes.slotMeasures cursor (strictly disjoint sorted valid windows)
                        if (computeBesMeasures) {
                            while (bCursor < besM && besHi(bCursor) <= rec.fromAccepted) {
                                flushBesSlot(bCursor)
                                bCursor++
                                while (bCursor < besM && (!execRows[bCursor].isTuned || execRows[bCursor].slot == 0L)) bCursor++
                            }
                            if (bCursor < besM) {
                                val r = execRows[bCursor]
                                val hi = besHi(bCursor)
                                if (rec.fromAccepted >= r.validFromAccepted && rec.toAccepted <= hi) {
                                    besCount++
                                    besPowLin += 10.0.pow(rec.powerDbfs / 10.0)
                                    besFlLin += 10.0.pow(rec.floorDbfs / 10.0)
                                    if (rec.hasCenter) { besCenCnt++; besCenLin += 10.0.pow(rec.centerDbfs / 10.0) }
                                    if (rec.hasRobustFloor) { besRflCnt++; besRflLin += 10.0.pow(rec.robustFloorDbfs / 10.0) }
                                }
                            }
                        }

                        // 4. Per-slot dwell summary cursor (strictly disjoint sorted valid windows)
                        if (computeR1Dwells) {
                            while (wCursor < dwellRows.size && dwellHi(wCursor) <= rec.fromAccepted) {
                                flushDwellSlot(wCursor)
                                wCursor++
                            }
                            if (wCursor < dwellRows.size) {
                                val r = dwellRows[wCursor]
                                val hi = dwellHi(wCursor)
                                if (rec.fromAccepted >= r.validFromAccepted && rec.toAccepted <= hi) {
                                    wPowBuf.add(rec.powerDbfs)
                                    wPofBuf.add(rec.peakOverFloorDb)
                                }
                            }
                        }
                        profiler?.add(Stage.AGGREGATE, aggregateStart)
                    }
                }
            }
        } catch (e: StreamingEvidenceException) {
            throw e
        } catch (e: Throwable) {
            throw StreamingEvidenceException("failed reading $fileName: ${e.message ?: e}", e)
        }

        if (computeBesMeasures && bCursor < besM) flushBesSlot(bCursor)
        if (computeR1Dwells && wCursor < dwellRows.size) flushDwellSlot(wCursor)

        if (expectedTotalBlocks != null && blocksRead != expectedTotalBlocks) {
            throw StreamingEvidenceException("$fileName truncated or count mismatch: read $blocksRead blocks, expected $expectedTotalBlocks")
        }

        return RoleStreamResult(
            blocksRead = blocksRead,
            completeBlocksRead = completeRead,
            measures = measures,
            dwells = dwells,
            maxClipBySlot = maxClipBySlot,
            dualCounts = dualCounts,
            dualPowerLin = dualPowerLin,
            dualFloorLin = dualFloorLin,
        )
    }
}
