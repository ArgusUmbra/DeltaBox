package org.deltabox.android.m5

/**
 * Accounting of an [ExecutionRecord]: actual against intended, per receiver and channel (011A-M1.6, simulated).
 * Nothing here edits the record; every figure is derived from the actual rows and keeps the slot it came from.
 */
data class ReceiverChannel(val role: String, val hz: Int, val plannedVisits: Int, val okVisits: Int, val usableMs: Long,
                           val plannedUsableMsExpected: Double, val separatedVisits: Int, val revisitGapsMs: List<Long>,
                           val outcomes: Map<SlotOutcome, Int>)

data class ExecutionReport(
    val status: String, val executionComplete: Boolean,
    val plannedSlots: Int, val plannedEndMs: Long, val actualEndMs: Long, val durationOverrunMs: Long,
    val dwellDeviations: List<String>,          // executed dwells whose window differs from the plan (other than a stop cut)
    val retuneExclusionMs: Map<String, Long>,   // per receiver: request -> valid-from, summed
    val continuityProblems: List<String>,       // per receiver: non-monotonic requests, overlapping windows
    val requestedChannels: Int, val coveredChannels: Map<String, Int>, val uncoveredChannels: Map<String, List<Int>>,
    val missingMeasurements: List<String>, val receiverFailures: Map<String, Int?>, val interruption: String?,
    val perChannel: Map<String, Map<Int, ReceiverChannel>>,
    /** late callbacks, ring warnings and stalls per receiver, with their slots */
    val timingViolations: List<String>,
    /** channel measurement validity per receiver and channel (scan_acceptance/1) */
    val channelValidity: Map<String, Map<Int, ChannelValidity>>,
    /** baseline eligibility under the scan mode's policy: COMPLETE is necessary, never sufficient */
    val eligibility: Eligibility,
) {
    /** what each receiver actually observed, for baseline/VPR comparability */
    fun observations(role: String): Map<Int, Compatibility.ChannelObs> =
        perChannel.getValue(role).mapValues { (hz, c) -> Compatibility.ChannelObs(hz, c.okVisits, c.separatedVisits) }
}

object Execution {
    fun report(rec: ExecutionRecord, requested: List<Int>? = null): ExecutionReport {
        val req = requested ?: rec.intended.map { it.hz }.distinct().sorted()
        val roles = rec.actual.map { it.role }.distinct().sorted()
        val plannedEnd = rec.intended.lastOrNull()?.let { it.startMs + it.dwellMs } ?: 0L
        val usableOutcomes = setOf(SlotOutcome.OK, SlotOutcome.MISSING_MEASUREMENTS)
        val dev = mutableListOf<String>(); val cont = mutableListOf<String>(); val missing = mutableListOf<String>()
        val excl = HashMap<String, Long>(); val fail = HashMap<String, Int?>()
        val per = HashMap<String, Map<Int, ReceiverChannel>>()
        for (role in roles) {
            val rows = rec.actual.filter { it.role == role }.sortedBy { it.k }
            excl[role] = rows.sumOf { r -> if (r.requestMs != null && r.validFromMs != null) r.validFromMs - r.requestMs else 0L }
            fail[role] = rows.firstOrNull { it.outcome == SlotOutcome.RECEIVER_FAILED }?.k
            val ran = rows.filter { it.endMs != null }
            ran.zipWithNext().forEach { (a, b) ->
                if (b.requestMs!! < a.requestMs!!) cont += "$role slot ${b.k}: request before slot ${a.k}'s request"
                if (b.validFromMs!! < a.endMs!!) cont += "$role slot ${b.k}: data window starts before slot ${a.k} ended"
            }
            ran.filter { it.outcome != SlotOutcome.CUT && it.endMs!! - it.requestMs!! != it.dwellMs.toLong() }
                .forEach { dev += "$role slot ${it.k}: dwell ${it.endMs!! - it.requestMs!!} ms against ${it.dwellMs} ms planned " +
                    "(request ${it.requestMs!! - it.plannedStartMs} ms late)" }
            rows.filter { it.outcome == SlotOutcome.MISSING_MEASUREMENTS || it.outcome == SlotOutcome.INSUFFICIENT_DATA }
                .forEach { missing += "$role slot ${it.k} (${it.hz} Hz): ${it.blocksDelivered} of ${it.blocksExpected} blocks" }
            per[role] = req.associateWith { hz ->
                val all = rows.filter { it.hz == hz }
                val ok = all.filter { it.outcome in usableOutcomes }.sortedBy { it.validFromMs }
                var n = 0; var end: Long? = null
                for (r in ok) { if (end == null || r.requestMs!! - end >= Envelope.SEPARATION_GAP_MS) n++; end = r.endMs }
                ReceiverChannel(role, hz, all.size, ok.size, ok.sumOf { it.usableMs },
                    all.sumOf { maxOf(0.0, it.dwellMs - Measured.EXCLUDED_AFTER_REQUEST_MS_P50) }, n,
                    ok.zipWithNext { a, b -> b.requestMs!! - a.requestMs!! }, all.groupingBy { it.outcome }.eachCount())
            }
        }
        val timing = rec.actual.filter { it.timingFlags.isNotEmpty() }.flatMap { r -> r.timingFlags.map { "${r.role} slot ${r.k}: $it" } }
        val covered = roles.associateWith { r -> per.getValue(r).values.count { it.okVisits > 0 } }
        val uncovered = roles.associateWith { r -> per.getValue(r).values.filter { it.okVisits == 0 }.map { it.hz } }
        val interruption = rec.stopRequestedAtMs?.let { stop ->
            val cut = rec.actual.firstOrNull { it.outcome == SlotOutcome.CUT }
            "stopped at $stop ms" + (cut?.let { ", slot ${it.k} cut after ${(it.endMs ?: 0) - (it.requestMs ?: 0)} ms" } ?: "")
        }
        val acc = Acceptance.evaluate(rec, req)
        return ExecutionReport(rec.status, rec.executionComplete, rec.intended.size, plannedEnd, rec.endedAtMs,
            maxOf(0L, rec.endedAtMs - (rec.stopRequestedAtMs ?: plannedEnd)), dev, excl, cont, req.size, covered, uncovered,
            missing, fail, interruption, per, timing, acc.channels, acc.eligibility)
    }
}
