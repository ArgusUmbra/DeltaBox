package org.deltabox.android.m3

import kotlin.math.log10
import kotlin.math.pow

/** One receiver's outcome for one plan slot (from its own timeline row). */
data class RxSlot(val slot: Long, val status: String, val tRequestNs: Long?, val tAckNs: Long?, val acceptedAtRequest: Long?,
                  val validFromAccepted: Long?, val readbackOk: Boolean) {
    /** a retune was attempted (it ends the previous frequency's samples) */
    val executed: Boolean get() = status == "OK" || status == "RETUNE_FAILED" || status == "INITIAL"
    val tuned: Boolean get() = (status == "OK" || status == "INITIAL") && readbackOk
}

/** One 10 ms measurement block of one receiver (an observation window of its native monitor). */
data class Block(val from: Long, val to: Long, val tEndNs: Long, val powerDbfs: Double, val floorDbfs: Double, val complete: Boolean)

data class OverlapParams(val exclusionNs: Long, val guardNs: Long, val blockNs: Long, val minOverlapNs: Long, val minBlocks: Int) {
    fun toMap(): Map<String, Any?> = mapOf("valid_start" to "t_ack + exclusion (in-flight transfers + settling, unchanged from M2)",
        "valid_end" to "the same receiver's next retune request (or its stream end)", "exclusion_ms" to exclusionNs / 1e6,
        "block_time_guard_ms" to guardNs / 1e6, "block_ms" to blockNs / 1e6, "min_overlap_ms" to minOverlapNs / 1e6,
        "min_blocks_per_receiver" to minBlocks,
        "block_rule" to "a complete block counts for a receiver when its bytes lie inside that receiver's attributed valid bytes " +
            "for the slot and [t_end - block - guard, t_end] lies inside the shared overlap")
}

/** The synchronised observation of one plan slot by both receivers, and its A/B comparison. */
data class DualSlot(
    val slot: Long, val plannedHz: Int, val aStatus: String, val bStatus: String,
    val requestSkewMs: Double?, val completionSkewMs: Double?,
    val aValidStartNs: Long?, val aValidEndNs: Long?, val bValidStartNs: Long?, val bValidEndNs: Long?,
    val overlapStartNs: Long?, val overlapEndNs: Long?, val overlapMs: Double,
    val aBlocks: Int, val bBlocks: Int, val sharedValid: Boolean, val invalidReason: String?,
    val aPowerDbfs: Double?, val bPowerDbfs: Double?, val powerDiffDb: Double?, val aFloorDbfs: Double?, val bFloorDbfs: Double?,
) {
    fun toMap(): Map<String, Any?> = linkedMapOf("slot" to slot, "planned_hz" to plannedHz, "a_status" to aStatus, "b_status" to bStatus,
        "request_skew_ms" to requestSkewMs, "completion_skew_ms" to completionSkewMs,
        "a_valid_start_ns" to aValidStartNs, "a_valid_end_ns" to aValidEndNs, "b_valid_start_ns" to bValidStartNs, "b_valid_end_ns" to bValidEndNs,
        "overlap_start_ns" to overlapStartNs, "overlap_end_ns" to overlapEndNs, "overlap_ms" to overlapMs,
        "a_blocks" to aBlocks, "b_blocks" to bBlocks, "shared_valid" to sharedValid, "invalid_reason" to invalidReason,
        "a_power_dbfs" to aPowerDbfs, "b_power_dbfs" to bPowerDbfs, "power_diff_db" to powerDiffDb,
        "a_floor_dbfs" to aFloorDbfs, "b_floor_dbfs" to bFloorDbfs)
}

/**
 * Deterministic per-slot overlap and A/B comparison for the synchronised dual sweep, from each receiver's own
 * timeline (timestamps on the one session clock) and its 10 ms blocks.  The Windows verifier implements the same
 * rule independently.  Nothing is interpolated: a slot without a tuned receiver, without enough shared time, or
 * without enough qualifying blocks on BOTH receivers is not a synchronised observation.
 */
object DualOverlap {
    private fun r3(x: Double) = Math.round(x * 1000) / 1000.0

    /** [a]/[b]: each receiver's rows by slot (missing slot = not executed); [endA]/[endB]: accepted bytes at stream end;
     *  [stopA]/[stopB]: each stream's stop time.  [maxSlot]: optional upper slot bound (inclusive) for early/continuous stops. */
    fun compute(plan: DualPlan, a: Map<Long, RxSlot>, b: Map<Long, RxSlot>, blocksA: List<Block>, blocksB: List<Block>,
                endA: Long, endB: Long, stopA: Long, stopB: Long, p: OverlapParams, maxSlot: Long = (plan.slots - 1).toLong()): List<DualSlot> {
        val execA = a.values.filter { it.executed }.sortedBy { it.slot }
        val execB = b.values.filter { it.executed }.sortedBy { it.slot }
        val nextMapA = HashMap<Long, RxSlot>(execA.size).apply {
            for (i in 0 until execA.size - 1) put(execA[i].slot, execA[i + 1])
        }
        val nextMapB = HashMap<Long, RxSlot>(execB.size).apply {
            for (i in 0 until execB.size - 1) put(execB[i].slot, execB[i + 1])
        }
        val completeA = blocksA.filter { it.complete }.sortedBy { it.from }
        val completeB = blocksB.filter { it.complete }.sortedBy { it.from }
        val hiSlot = minOf((plan.slots - 1).toLong(), maxSlot)
        if (hiSlot < 1L) return emptyList()
        return (1L..hiSlot).map { k ->
            val ra = a[k]; val rb = b[k]
            val wa = window(ra, nextMapA[k], endA, stopA, p); val wb = window(rb, nextMapB[k], endB, stopB, p)
            val reqSkew = if (ra?.executed == true && rb?.executed == true) (rb.tRequestNs!! - ra.tRequestNs!!) / 1e6 else null
            val ackSkew = if (ra?.executed == true && rb?.executed == true) (rb.tAckNs!! - ra.tAckNs!!) / 1e6 else null
            val os = if (wa != null && wb != null) maxOf(wa.tStart, wb.tStart) else null
            val oe = if (wa != null && wb != null) minOf(wa.tEnd, wb.tEnd) else null
            val ovNs = if (os != null && oe != null) maxOf(0L, oe - os) else 0L
            val qa = if (wa != null && os != null && oe != null) qualifying(completeA, wa, os, oe, p) else emptyList()
            val qb = if (wb != null && os != null && oe != null) qualifying(completeB, wb, os, oe, p) else emptyList()
            val reason = when {
                ra == null || ra.status == "MISSED_DEADLINE" -> "RX-A did not retune for this slot"
                rb == null || rb.status == "MISSED_DEADLINE" -> "RX-B did not retune for this slot"
                !ra.tuned -> "RX-A retune failed or read-back differs"
                !rb.tuned -> "RX-B retune failed or read-back differs"
                ovNs < p.minOverlapNs -> "shared valid time %.1f ms below %.1f ms".format(ovNs / 1e6, p.minOverlapNs / 1e6)
                qa.size < p.minBlocks || qb.size < p.minBlocks -> "qualifying blocks A ${qa.size} B ${qb.size} below ${p.minBlocks}"
                else -> null
            }
            val shared = reason == null
            fun meanDb(bl: List<Block>, f: (Block) -> Double) = if (bl.isEmpty()) null else r3(10 * log10(bl.sumOf { 10.0.pow(f(it) / 10) } / bl.size))
            val pa = if (shared) meanDb(qa) { it.powerDbfs } else null; val pb = if (shared) meanDb(qb) { it.powerDbfs } else null
            DualSlot(k, plan.frequencyOfSlot(k), ra?.status ?: "NOT_ISSUED", rb?.status ?: "NOT_ISSUED",
                reqSkew, ackSkew, wa?.tStart, wa?.tEnd, wb?.tStart, wb?.tEnd, os, oe, ovNs / 1e6, qa.size, qb.size, shared, reason,
                pa, pb, if (pa != null && pb != null) r3(pa - pb) else null,
                if (shared) meanDb(qa) { it.floorDbfs } else null, if (shared) meanDb(qb) { it.floorDbfs } else null)
        }
    }

    private data class Win(val tStart: Long, val tEnd: Long, val byteFrom: Long, val byteTo: Long)

    /** a tuned receiver's valid interval for its slot: time and attributed bytes */
    private fun window(r: RxSlot?, next: RxSlot?, end: Long, stop: Long, p: OverlapParams): Win? {
        if (r == null || !r.tuned || r.tAckNs == null || r.validFromAccepted == null) return null
        val tEnd = next?.tRequestNs ?: stop
        val byteTo = minOf(next?.acceptedAtRequest ?: end, end)
        return Win(r.tAckNs + p.exclusionNs, tEnd, r.validFromAccepted, byteTo)
    }

    /** Binary-search slice of sorted complete blocks inside [w.byteFrom, w.byteTo] and overlap [os, oe] — O(log N + K). */
    private fun qualifying(sortedCompleteBlocks: List<Block>, w: Win, os: Long, oe: Long, p: OverlapParams): List<Block> {
        if (sortedCompleteBlocks.isEmpty() || w.byteFrom > w.byteTo) return emptyList()
        var lo = 0
        var hi = sortedCompleteBlocks.size
        while (lo < hi) {
            val mid = (lo + hi) ushr 1
            if (sortedCompleteBlocks[mid].from < w.byteFrom) lo = mid + 1 else hi = mid
        }
        val out = ArrayList<Block>()
        var i = lo
        while (i < sortedCompleteBlocks.size) {
            val b = sortedCompleteBlocks[i]
            if (b.from > w.byteTo) break
            if (b.to <= w.byteTo && b.tEndNs - p.blockNs - p.guardNs >= os && b.tEndNs <= oe) {
                out += b
            }
            i++
        }
        return out
    }
}
