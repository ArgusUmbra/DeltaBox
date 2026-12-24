package org.deltabox.android.m5

/**
 * scan_execution/1 (011A-M1.6): the variable-dwell execution and scheduling layer, SIMULATED ONLY.  It runs a
 * [ScanConfig]'s schedule against a deterministic [SimClock] and [MockReceiver]s and records the intended plan
 * separately from what actually happened.  It is never given a real receiver: the only receiver type it accepts is the
 * mock interface below, and the live protocol it would one day drive ([LiveProtocol], M5-PLAN/1) is disabled.
 *
 * Timing rules (the legacy dual-sweep rules, unchanged in meaning): slot k is planned at an absolute instant
 * epoch + start; a request more than [MAX_START_LATENESS_MS] after its planned instant is not executed
 * (MISSED_DEADLINE); usable data starts when the receiver reports its retune exclusion over (valid-from) and ends at
 * the slot's planned end; a slow retune therefore shortens or empties the slot and can delay the next request.
 */
interface SimClock {
    fun nowMs(): Long
    fun advanceTo(tMs: Long)
}

class ManualClock(private var t: Long = 0) : SimClock {
    override fun nowMs() = t
    override fun advanceTo(tMs: Long) { if (tMs > t) t = tMs }
}

data class RetuneResult(val ok: Boolean, val ackMs: Long?, val validFromMs: Long?, val failure: String? = null)

/** a simulated receiver: only this interface can be executed (no USB, no driver, no native code) */
interface MockReceiver {
    val role: String
    fun retune(k: Int, hz: Int, requestMs: Long): RetuneResult
    /** 10 ms measurement blocks delivered for slot k over [fromMs, toMs) */
    fun blocks(k: Int, fromMs: Long, toMs: Long): Int
    fun health(k: Int, fromMs: Long, toMs: Long): SlotHealth = SlotHealth(0.0, 0.0, 0L, false)
}

/** fault injection for [SimReceiver]: all by slot index or absolute time, deterministic */
data class Faults(
    val retuneFailAt: Set<Int> = emptySet(),
    val deadFromMs: Long? = null,
    val ackDelayMs: Map<Int, Long> = emptyMap(),
    val missingBlocks: Map<Int, Int> = emptyMap(),
    /** retune exclusion (request -> data valid) per slot, overriding the default settling */
    val excludedMs: Map<Int, Long> = emptyMap(),
    /** worst USB callback gap inside the slot (ms); > 30 ms is a late callback (the existing hard limit) */
    val callbackGapMs: Map<Int, Double> = emptyMap(),
    /** worst ring fill inside the slot as a fraction of capacity; > 0.5 warns, >= 1.0 overflows (whole chunks dropped) */
    val ringFill: Map<Int, Double> = emptyMap(),
    /** stalls (absolute start ms, duration ms): no data; a stall longer than the stall watchdog fails the receiver */
    val stalls: List<Pair<Long, Long>> = emptyList(),
    /** slots whose acknowledgement is timestamped before the request (a clock or callback-ordering defect) */
    val ackBeforeRequest: Set<Int> = emptySet(),
)

/** what the receiver reports about the data path of one slot (beyond the block count) */
data class SlotHealth(val maxCallbackGapMs: Double, val ringFill: Double, val stalledMs: Long, val stallWatchdog: Boolean)

/** defaults are the measured medians: acknowledgement 30 ms after the request, data valid 74 ms after it */
class SimReceiver(override val role: String, private val ackMs: Long = 30, private val excludedMs: Long = 74,
                  private val faults: Faults = Faults()) : MockReceiver {
    override fun retune(k: Int, hz: Int, requestMs: Long): RetuneResult {
        if (faults.deadFromMs != null && requestMs >= faults.deadFromMs) return RetuneResult(false, null, null, "receiver gone")
        if (k in faults.retuneFailAt) return RetuneResult(false, null, null, "retune failed")
        if (k in faults.ackBeforeRequest) return RetuneResult(true, requestMs - 5, requestMs + (faults.excludedMs[k] ?: excludedMs))
        val ack = requestMs + (faults.ackDelayMs[k] ?: ackMs)
        return RetuneResult(true, ack, maxOf(ack, requestMs + (faults.excludedMs[k] ?: excludedMs)))
    }

    private fun stalled(fromMs: Long, toMs: Long) =
        faults.stalls.sumOf { (s, d) -> maxOf(0L, minOf(toMs, s + d) - maxOf(fromMs, s)) }

    override fun blocks(k: Int, fromMs: Long, toMs: Long): Int {
        val cutAt = faults.deadFromMs?.let { minOf(toMs, maxOf(fromMs, it)) } ?: toMs
        val lostToStall = (stalled(fromMs, cutAt) + ScanExecutor.BLOCK_MS - 1) / ScanExecutor.BLOCK_MS
        val fill = faults.ringFill[k] ?: 0.0
        val all = ((cutAt - fromMs) / ScanExecutor.BLOCK_MS).toInt()
        val lostToRing = if (fill >= 1.0) Math.ceil(all * (fill - 1.0) / fill).toInt() else 0
        return maxOf(0, all - lostToStall.toInt() - lostToRing - (faults.missingBlocks[k] ?: 0))
    }

    override fun health(k: Int, fromMs: Long, toMs: Long): SlotHealth {
        val st = stalled(fromMs, toMs)
        return SlotHealth(faults.callbackGapMs[k] ?: 18.0, faults.ringFill[k] ?: 0.0, st,
            faults.stalls.any { (s, d) -> d > ScanExecutor.STALL_WATCHDOG_MS && s < toMs && s + d > fromMs })
    }
}

/** the future live protocol: versioned separately and DISABLED in this build */
object LiveProtocol {
    const val ID = "M5-PLAN/1"
    const val ENABLED = false
    fun requireEnabled(): Nothing = throw IllegalStateException("$ID live acquisition is disabled in this build (operator review required)")
}

enum class SlotOutcome { OK, MISSING_MEASUREMENTS, INSUFFICIENT_DATA, NO_USABLE_DATA, CUT, RETUNE_FAILED, RECEIVER_FAILED,
    MISSED_DEADLINE, NOT_EXECUTED, INVALID_TIMING }

data class ExecutedSlot(val k: Int, val role: String, val hz: Int, val dwellMs: Int, val plannedStartMs: Long, val plannedEndMs: Long,
                        val requestMs: Long?, val ackMs: Long?, val validFromMs: Long?, val endMs: Long?, val usableMs: Long,
                        val blocksExpected: Int, val blocksDelivered: Int, val outcome: SlotOutcome, val note: String = "",
                        /** data-path observations: worst callback gap, ring fill, stalled ms; "late callback" etc. */
                        val maxCallbackGapMs: Double = 0.0, val ringFill: Double = 0.0, val stalledMs: Long = 0L,
                        val timingFlags: List<String> = emptyList())

data class ExecutionRecord(
    val version: String, val protocol: String, val configSha256: String, val config: Map<String, Any?>,
    /** the intended plan, exactly as scheduled, never edited by execution */
    val intended: List<PlannedSlot>,
    /** what happened, per slot and receiver */
    val actual: List<ExecutedSlot>,
    val epochMs: Long, val stopRequestedAtMs: Long?, val endedAtMs: Long,
    val status: String,                     // COMPLETE, PARTIAL or FAILED
    val reasons: List<String>,
    /** every planned slot ran on every receiver.  NOT baseline eligibility: see [ExecutionReport.eligibility] */
    val executionComplete: Boolean,
    val promotion: String = "operator only; never automatic",
)

object ScanExecutor {
    const val VERSION = "scan_execution/1"
    const val MAX_START_LATENESS_MS = 50L      // DualConfig.maxStartLatenessMs (legacy)
    const val BLOCK_MS = 10L                   // DualConfig.blockSamples 10 240 at 1.024 MS/s
    const val MIN_BLOCKS = 3                   // bes_rules/1 min_blocks_per_slot
    const val LATE_GAP_MS = 30.0               // existing hard limit: a callback gap > 30 ms is a late callback
    const val RING_WARN_FRACTION = 0.5         // receiver_health_rules/1 ring warning
    const val STALL_WATCHDOG_MS = 1_000L       // a stall longer than this fails the receiver (stall watchdog)

    /**
     * Execute [config] in simulation.  [lateMs] adds scheduling lateness per slot (host load), [stopAtMs] (relative to
     * the epoch) is an operator stop or a safety stop; the dwell running at that instant is CUT and the rest is
     * NOT_EXECUTED.  The result is COMPLETE only when every planned slot ran on every receiver.
     */
    fun run(config: ScanConfig, receivers: List<MockReceiver>, clock: SimClock, stopAtMs: Long? = null,
            stopReason: String = "operator stop", lateMs: (Int) -> Long = { 0L }): ExecutionRecord {
        require(receivers.size == 2 && receivers.map { it.role }.toSet() == setOf("RX-A", "RX-B")) { "two mock receivers, RX-A and RX-B" }
        val intended = requireNotNull(Scheduler.schedule(config)) { "plan too large to execute in simulation" }
        require(config.problems().isEmpty()) { "invalid configuration: ${config.problems()}" }
        val epoch = clock.nowMs()
        val stopAbs = stopAtMs?.let { epoch + it }
        val rows = mutableListOf<ExecutedSlot>()
        val dead = mutableSetOf<String>()
        var stopped = false
        for (s in intended) {
            val pStart = epoch + s.startMs; val pEnd = pStart + s.dwellMs
            if (stopped || (stopAbs != null && stopAbs <= pStart)) {
                stopped = true
                receivers.forEach { rows += ExecutedSlot(s.k, it.role, s.hz, s.dwellMs, pStart, pEnd, null, null, null, null, 0, 0, 0,
                    SlotOutcome.NOT_EXECUTED, stopReason) }
                continue
            }
            val request = maxOf(pStart + lateMs(s.k), clock.nowMs())
            if (request - pStart > MAX_START_LATENESS_MS) {
                receivers.forEach { rows += ExecutedSlot(s.k, it.role, s.hz, s.dwellMs, pStart, pEnd, request, null, null, null, 0, 0, 0,
                    SlotOutcome.MISSED_DEADLINE, "request ${request - pStart} ms late") }
                clock.advanceTo(request)
                continue
            }
            val end = if (stopAbs != null && stopAbs < pEnd) stopAbs else pEnd
            var latest = request
            for (r in receivers) {
                if (r.role in dead) {
                    rows += ExecutedSlot(s.k, r.role, s.hz, s.dwellMs, pStart, pEnd, request, null, null, null, 0, 0, 0,
                        SlotOutcome.RECEIVER_FAILED, "receiver failed earlier")
                    continue
                }
                val t = r.retune(s.k, s.hz, request)
                if (!t.ok) {
                    val failed = t.failure == "receiver gone"
                    if (failed) dead += r.role
                    rows += ExecutedSlot(s.k, r.role, s.hz, s.dwellMs, pStart, pEnd, request, null, null, null, 0, 0, 0,
                        if (failed) SlotOutcome.RECEIVER_FAILED else SlotOutcome.RETUNE_FAILED, t.failure ?: "")
                    continue
                }
                if (t.ackMs!! < request || t.validFromMs!! < t.ackMs) {
                    rows += ExecutedSlot(s.k, r.role, s.hz, s.dwellMs, pStart, pEnd, request, t.ackMs, t.validFromMs, null, 0, 0, 0,
                        SlotOutcome.INVALID_TIMING, "acknowledgement ${t.ackMs - request} ms relative to the request: timestamps out of order")
                    continue
                }
                latest = maxOf(latest, t.ackMs)
                val valid = t.validFromMs!!
                val usable = maxOf(0L, end - valid)
                val expected = (usable / BLOCK_MS).toInt()
                val got = if (usable > 0) r.blocks(s.k, valid, end) else 0
                val h = if (usable > 0) r.health(s.k, valid, end) else SlotHealth(0.0, 0.0, 0L, false)
                val tf = mutableListOf<String>()
                if (h.maxCallbackGapMs > LATE_GAP_MS) tf += "late callback: gap ${h.maxCallbackGapMs} ms > $LATE_GAP_MS ms"
                if (h.ringFill > RING_WARN_FRACTION) tf += if (h.ringFill >= 1.0) "ring overflow (fill ${h.ringFill})" else "ring fill ${h.ringFill} > $RING_WARN_FRACTION"
                if (h.stalledMs > 0) tf += "stall ${h.stalledMs} ms"
                if (h.stallWatchdog) { tf += "stall watchdog: receiver failed"; dead += r.role }
                val outcome = when {
                    end < pEnd -> SlotOutcome.CUT
                    usable == 0L -> SlotOutcome.NO_USABLE_DATA
                    got < MIN_BLOCKS -> SlotOutcome.INSUFFICIENT_DATA
                    got < expected -> SlotOutcome.MISSING_MEASUREMENTS
                    else -> SlotOutcome.OK
                }
                rows += ExecutedSlot(s.k, r.role, s.hz, s.dwellMs, pStart, pEnd, request, t.ackMs, valid, end, usable, expected, got, outcome,
                    if (outcome == SlotOutcome.NO_USABLE_DATA) "retune exclusion ran past the planned end" else "",
                    h.maxCallbackGapMs, h.ringFill, h.stalledMs, tf)
            }
            if (end < pEnd) stopped = true
            clock.advanceTo(maxOf(end, latest))
        }
        val reasons = mutableListOf<String>()
        val notRun = rows.count { it.outcome == SlotOutcome.NOT_EXECUTED || it.outcome == SlotOutcome.CUT }
        if (notRun > 0) reasons += "stopped early ($stopReason): ${rows.count { it.outcome == SlotOutcome.CUT } / 2} dwell(s) cut, " +
            "${rows.count { it.outcome == SlotOutcome.NOT_EXECUTED } / 2} not executed"
        if (dead.isNotEmpty()) reasons += "receiver failure: ${dead.sorted().joinToString()}"
        val status = when {
            dead.isNotEmpty() && rows.none { it.outcome == SlotOutcome.OK } -> "FAILED"
            notRun > 0 || dead.isNotEmpty() -> "PARTIAL"
            else -> "COMPLETE"
        }
        return ExecutionRecord("$VERSION (SIMULATED)", "simulation only; live ${LiveProtocol.ID} disabled", config.sha256, config.toMap(),
            intended, rows, epoch, stopAbs?.let { it - epoch }, clock.nowMs() - epoch, status, reasons, status == "COMPLETE")
    }

    /**
     * What a sealed simulated session must satisfy before it can be sealed with its status (partial-session sealing
     * requirements).  An empty list means the record is consistent; anything else must stop the seal.
     */
    fun sealProblems(rec: ExecutionRecord): List<String> {
        val p = mutableListOf<String>()
        val roles = rec.actual.map { it.role }.toSet()
        for (s in rec.intended) for (r in roles)
            if (rec.actual.count { it.k == s.k && it.role == r } != 1) p += "slot ${s.k} $r: not exactly one execution row"
        val stopped = rec.actual.any { it.outcome == SlotOutcome.NOT_EXECUTED || it.outcome == SlotOutcome.CUT }
        val failed = rec.actual.any { it.outcome == SlotOutcome.RECEIVER_FAILED }
        if (rec.status == "COMPLETE" && (stopped || failed)) p += "COMPLETE with unexecuted, cut or failed slots"
        if (rec.status != "COMPLETE" && rec.reasons.isEmpty()) p += "${rec.status} without a recorded reason"
        if (stopped && rec.stopRequestedAtMs == null && !failed) p += "slots not executed without a recorded stop"
        for (r in roles) {
            val rows = rec.actual.filter { it.role == r }.sortedBy { it.k }
            if (rows.count { it.outcome == SlotOutcome.CUT } > 1) p += "$r: more than one cut dwell"
            val firstNot = rows.indexOfFirst { it.outcome == SlotOutcome.NOT_EXECUTED }
            if (firstNot >= 0 && rows.drop(firstNot).any { it.outcome != SlotOutcome.NOT_EXECUTED }) p += "$r: executed slots after the stop"
        }
        if (rec.status != "COMPLETE" && rec.executionComplete) p += "a ${rec.status} session marked complete"
        return p
    }
}
