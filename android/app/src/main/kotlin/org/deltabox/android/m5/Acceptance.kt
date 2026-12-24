package org.deltabox.android.m5

/**
 * scan_acceptance/1 (011A-M1.7, SIMULATED, not connected to acquisition): versioned, scan-mode-aware acceptance of an
 * [ExecutionRecord].  Four questions are answered separately and never inferred from one another:
 *
 *  1. channel measurement validity: per receiver and channel, from the measurements actually available ([ChannelValidity]);
 *  2. session completeness: whether every planned slot ran ([ExecutionRecord.status]) and the record is consistent;
 *  3. baseline eligibility: under a named [Policy] ([Eligibility]); a channel can be eligible while the session is not;
 *  4. compatibility with one analysis: per channel, for that analysis's requirement ([compatibility]).
 *
 * Only thresholds that already exist are used: bes_rules/1 (3 blocks per slot, 5 slots per receiver, the 200 ms dwell
 * it was validated on) and the acquisition hard limits (late callbacks, out-of-order timestamps, receiver failure).
 * Where no validated criterion exists, for long continuous dwells, the answer is NOT_DETERMINED with the measurements,
 * their completeness and an uncertainty estimate reported; no threshold is invented to make a configuration eligible.
 */
enum class Validity { VALID, DEGRADED, INSUFFICIENT, NOT_OBSERVED }
enum class Decision { ELIGIBLE, PROVISIONAL, PER_CHANNEL, NOT_ELIGIBLE, NOT_DETERMINED }

/**
 * Uncertainty of a channel's mean from its own series (ESTIMATE): n_eff = n / (1 + 2 sum rho(k)), the sum truncated at
 * the first non-positive lag (design phase9_task011a_m1_6, section 1).  The series is the per-visit statistic of a sweep
 * or the per-block power of a continuous dwell.  When rho does not fall to zero within half the record, the record is
 * shorter than its correlation time and n_eff is UNKNOWN (null): a lower bound on uncertainty, never a narrow interval.
 */
data class Uncertainty(val n: Int, val nEff: Double?, val meanDb: Double?, val sdDb: Double?, val seDb: Double?, val basis: Basis, val note: String) {
    companion object {
        fun none(n: Int, why: String) = Uncertainty(n, null, null, null, null, Basis.NOT_MEASURED, why)

        fun of(x: List<Double>): Uncertainty {
            val n = x.size
            if (n < 3) return Uncertainty(n, null, x.takeIf { n > 0 }?.average(), null, null, Basis.ESTIMATE, "UNKNOWN: fewer than 3 values")
            val m = x.average()
            val d = x.map { it - m }
            val ss = d.sumOf { it * it }
            val sd = Math.sqrt(ss / (n - 1))
            if (ss == 0.0) return Uncertainty(n, null, m, 0.0, null, Basis.ESTIMATE, "UNKNOWN: no variation in the series")
            var sum = 0.0; var k = 1; var truncated = false
            while (k <= n / 2) {
                val r = (0 until n - k).sumOf { d[it] * d[it + k] } / ss
                if (r <= 0) { truncated = true; break }
                sum += r; k++
            }
            if (!truncated) return Uncertainty(n, null, m, sd, null, Basis.ESTIMATE,
                "UNKNOWN: autocorrelation still positive at lag ${n / 2}; the record is shorter than its correlation time")
            val nEff = (n / (1 + 2 * sum)).coerceIn(1.0, n.toDouble())
            return Uncertainty(n, nEff, m, sd, sd / Math.sqrt(nEff), Basis.ESTIMATE, "n_eff from the series autocorrelation (lags 1..${k - 1})")
        }
    }
}

data class ChannelValidity(
    val role: String, val hz: Int, val validity: Validity,
    val dwells: Int, val usableDwells: Int, val excludedDwells: Int,
    val usableMs: Long, val longestUsableMs: Long, val blocksDelivered: Int, val blocksExpected: Int,
    /** delivered / expected blocks over the usable dwells; null when nothing was usable */
    val completeness: Double?,
    val separatedVisits: Int,
    /** usable visits made with the 200 ms dwell bes_rules/1 was validated on, and how many of them are separated */
    val validatedDwellVisits: Int, val validatedDwellSeparated: Int,
    val medianPowerDbfs: Double?, val medianFloorDbfs: Double?,
    val uncertainty: Uncertainty,
    val reasons: List<String>,
)

data class ChannelEligibility(val hz: Int, val decision: Decision, val reasons: List<String>)

data class Eligibility(val decision: Decision, val policy: String, val reasons: List<String>, val channels: Map<Int, ChannelEligibility>) {
    /** whole-session baseline eligibility under a validated policy; PROVISIONAL or PER_CHANNEL is not this */
    val eligible: Boolean get() = decision == Decision.ELIGIBLE
}

/** a baseline acceptance policy: versioned, and VALIDATED only when its criteria were validated on recorded sessions */
data class Policy(val id: String, val validated: Boolean, val description: String)

/** what one analysis needs from a baseline channel */
enum class AnalysisRequirement(val id: String) {
    /** the existing VPR (M4 inverse sweep, 200 ms dwells): bes_rules/1 statistics per channel */
    VPR_SWEEP("vpr_sweep (bes_rules/1 per-channel statistics)"),
    /** a long-dwell comparison: no validated comparison rule exists yet (bes_model/2 outstanding) */
    LONG_DWELL("long_dwell (no validated rule; bes_model/2 outstanding)"),
}

/** measured per-receiver, per-channel series supplied with the record (none in simulation unless a test gives them) */
data class ChannelSeries(val powerDbfs: List<Double>, val floorDbfs: List<Double> = emptyList())

object Acceptance {
    const val VERSION = "scan_acceptance/1 (SIMULATED)"

    val QUICK_SURVEY = Policy("bes_accept_quick/1", true,
        "the locked legacy preset: every channel, both receivers, >= ${Envelope.MIN_VISITS_BASELINE} separated usable visits " +
            "(bes_rules/1), COMPLETE, no hard-limit timing; validated on the recorded D1+D3 BES")
    val SWEEP_PER_CHANNEL = Policy("bes_accept_sweep_channel/1", false,
        "Manual and Hybrid: the bes_rules/1 floor applied per channel to its ${Envelope.VALIDATED_DWELL_MS} ms dwells only; " +
            "provisional until a validation session; other dwells are NOT_DETERMINED")
    val DEEP = Policy("bes_accept_deep/0", false,
        "long continuous dwells: measurements, completeness, health and uncertainty are reported; no validated eligibility " +
            "criterion exists, so channels are NOT_DETERMINED (never eligible by default)")

    fun policyFor(mode: ScanMode): Policy = when (mode) {
        ScanMode.QUICK_SURVEY -> QUICK_SURVEY
        ScanMode.MANUAL, ScanMode.HYBRID -> SWEEP_PER_CHANNEL
        ScanMode.DEEP -> DEEP
    }

    private val usable = setOf(SlotOutcome.OK, SlotOutcome.MISSING_MEASUREMENTS, SlotOutcome.CUT)
    private fun lateCallback(r: ExecutedSlot) = r.timingFlags.any { it.startsWith("late callback") }

    /** separated visits (the provisional 1 s rule) among usable rows, in time order */
    fun separated(rows: List<ExecutedSlot>): Int {
        var n = 0; var end: Long? = null
        for (r in rows.sortedBy { it.validFromMs }) { if (end == null || r.requestMs!! - end >= Envelope.SEPARATION_GAP_MS) n++; end = r.endMs }
        return n
    }

    private fun median(x: List<Double>): Double? = if (x.isEmpty()) null else x.sorted().let { s ->
        if (s.size % 2 == 1) s[s.size / 2] else (s[s.size / 2 - 1] + s[s.size / 2]) / 2 }

    fun channelValidity(rec: ExecutionRecord, role: String, hz: Int, series: ChannelSeries?): ChannelValidity {
        val all = rec.actual.filter { it.role == role && it.hz == hz }
        val ran = all.filter { it.endMs != null || it.outcome == SlotOutcome.INVALID_TIMING }
        val why = mutableListOf<String>()
        // a dwell is usable when it delivered enough blocks with clean timing; late callbacks and bad timestamps exclude it
        val excluded = ran.filter { it.outcome == SlotOutcome.INVALID_TIMING || (it.outcome in usable && lateCallback(it)) }
        val ok = ran.filter { it.outcome in usable && !lateCallback(it) && it.blocksDelivered >= ScanExecutor.MIN_BLOCKS }
        excluded.forEach { why += "slot ${it.k}: excluded (${if (it.outcome == SlotOutcome.INVALID_TIMING) "out-of-order timestamps" else "late callback"})" }
        val degraded = ok.filter { it.outcome != SlotOutcome.OK || it.timingFlags.isNotEmpty() }
        degraded.forEach { why += "slot ${it.k}: ${if (it.outcome != SlotOutcome.OK) it.outcome.name.lowercase() else ""}" +
            "${if (it.outcome != SlotOutcome.OK && it.timingFlags.isNotEmpty()) ", " else ""}${it.timingFlags.joinToString()}" }
        val thin = ran.filter { it.outcome in usable && !lateCallback(it) && it.blocksDelivered < ScanExecutor.MIN_BLOCKS } +
            ran.filter { it.outcome == SlotOutcome.INSUFFICIENT_DATA || it.outcome == SlotOutcome.NO_USABLE_DATA }
        thin.forEach { why += "slot ${it.k}: ${it.blocksDelivered} of ${it.blocksExpected} blocks (< ${ScanExecutor.MIN_BLOCKS})" }
        val notRun = all.size - ran.size
        if (notRun > 0) why += "$notRun planned dwell(s) not measured (${all.filter { it.endMs == null && it.outcome != SlotOutcome.INVALID_TIMING }
            .map { it.outcome.name.lowercase() }.distinct().joinToString()})"
        val validity = when {
            ok.isEmpty() && ran.isEmpty() -> Validity.NOT_OBSERVED
            ok.isEmpty() -> Validity.INSUFFICIENT
            degraded.isNotEmpty() || excluded.isNotEmpty() -> Validity.DEGRADED
            else -> Validity.VALID
        }
        val delivered = ok.sumOf { it.blocksDelivered }; val expected = ok.sumOf { it.blocksExpected }
        val v200 = ok.filter { it.dwellMs == Envelope.VALIDATED_DWELL_MS && it.outcome != SlotOutcome.CUT }
        val unc = if (series == null) Uncertainty.none(delivered, "no measured series (simulation): uncertainty not estimated")
        else Uncertainty.of(series.powerDbfs)
        return ChannelValidity(role, hz, validity, all.size, ok.size, excluded.size, ok.sumOf { it.usableMs }, ok.maxOfOrNull { it.usableMs } ?: 0L,
            delivered, expected, if (expected > 0) delivered.toDouble() / expected else null, separated(ok), v200.size, separated(v200),
            series?.let { median(it.powerDbfs) }, series?.let { median(it.floorDbfs) }, unc, why)
    }

    /** session-level conditions that stop eligibility in every mode (the existing acquisition hard limits) */
    fun sessionBlockers(rec: ExecutionRecord): List<String> {
        val why = mutableListOf<String>()
        val roles = rec.actual.map { it.role }.distinct()
        if (roles.size < 2) why += "fewer than two receivers"
        if (rec.actual.any(::lateCallback)) why += "late callback(s): acquisition hard limit"
        if (rec.actual.any { it.outcome == SlotOutcome.INVALID_TIMING }) why += "out-of-order timestamps"
        if (rec.actual.any { it.outcome == SlotOutcome.RECEIVER_FAILED } || rec.actual.any { r -> r.timingFlags.any { it.startsWith("stall watchdog") } })
            why += "receiver failure"
        ScanExecutor.sealProblems(rec).firstOrNull()?.let { why += "record inconsistent: $it" }
        return why
    }

    data class Result(val version: String, val status: String, val executionComplete: Boolean,
                      val channels: Map<String, Map<Int, ChannelValidity>>, val eligibility: Eligibility)

    /**
     * Evaluate [rec] under the policy of its scan mode.  [series] (role -> hz -> series) carries measured values when
     * they exist; the simulation has none, so signal, noise and uncertainty are then NOT_MEASURED.
     */
    fun evaluate(rec: ExecutionRecord, requested: List<Int>? = null, series: Map<String, Map<Int, ChannelSeries>> = emptyMap()): Result {
        val mode = ScanMode.valueOf(rec.config["mode"] as String)
        val policy = policyFor(mode)
        val req = requested ?: rec.intended.map { it.hz }.distinct().sorted()
        val roles = rec.actual.map { it.role }.distinct().sorted()
        val cv = roles.associateWith { r -> req.associateWith { hz -> channelValidity(rec, r, hz, series[r]?.get(hz)) } }
        val blockers = sessionBlockers(rec)
        val minV = Envelope.MIN_VISITS_BASELINE
        val per = req.associateWith { hz ->
            val c = roles.map { cv.getValue(it).getValue(hz) }
            val why = mutableListOf<String>()
            c.filter { it.validity == Validity.NOT_OBSERVED || it.validity == Validity.INSUFFICIENT }
                .forEach { why += "${it.role}: ${it.validity.name.lowercase().replace('_', ' ')}" }
            val decision = when (policy) {
                QUICK_SURVEY -> {
                    c.filter { it.separatedVisits < minV }.forEach { why += "${it.role}: ${it.separatedVisits} separated usable visits (< $minV)" }
                    if (why.isEmpty()) Decision.ELIGIBLE else Decision.NOT_ELIGIBLE
                }
                SWEEP_PER_CHANNEL -> {
                    val meets = c.size == 2 && c.all { it.validatedDwellSeparated >= minV }
                    val long = c.any { it.longestUsableMs > Envelope.VALIDATED_DWELL_MS }
                    if (!meets) c.filter { it.validatedDwellSeparated < minV }.forEach {
                        why += "${it.role}: ${it.validatedDwellSeparated} separated ${Envelope.VALIDATED_DWELL_MS} ms visits (< $minV)" }
                    when {
                        meets -> Decision.PROVISIONAL
                        long && c.all { it.validity == Validity.VALID || it.validity == Validity.DEGRADED } ->
                            Decision.NOT_DETERMINED.also { why += "long dwells: no validated criterion (${DEEP.id})" }
                        else -> Decision.NOT_ELIGIBLE
                    }
                }
                else -> if (c.size == 2 && c.all { it.validity == Validity.VALID || it.validity == Validity.DEGRADED })
                    Decision.NOT_DETERMINED.also { why += "no validated long-dwell criterion: measurements reported, not judged" }
                else Decision.NOT_ELIGIBLE
            }
            ChannelEligibility(hz, if (blockers.isNotEmpty()) Decision.NOT_ELIGIBLE else decision, why)
        }
        val why = mutableListOf<String>()
        if (rec.status != "COMPLETE") why += "session ${rec.status}"
        why += blockers
        val ds = per.values.map { it.decision }
        val session = when {
            why.isNotEmpty() -> Decision.NOT_ELIGIBLE
            policy == QUICK_SURVEY -> if (ds.all { it == Decision.ELIGIBLE }) Decision.ELIGIBLE else Decision.NOT_ELIGIBLE
            ds.isNotEmpty() && ds.all { it == Decision.PROVISIONAL } -> Decision.PROVISIONAL
            Decision.PROVISIONAL in ds -> Decision.PER_CHANNEL
            Decision.NOT_DETERMINED in ds -> Decision.NOT_DETERMINED
            else -> Decision.NOT_ELIGIBLE
        }
        if (session != Decision.ELIGIBLE && why.isEmpty()) {
            val counts = ds.groupingBy { it }.eachCount()
            why += "channels: " + Decision.values().filter { it in counts }.joinToString { "${counts.getValue(it)} ${it.name}" } + " (${policy.id})"
            if (policy == QUICK_SURVEY) per.values.filter { it.decision != Decision.ELIGIBLE }.flatMap { it.reasons }.distinct().take(5).forEach { why += it }
        }
        return Result(VERSION, rec.status, rec.executionComplete, cv, Eligibility(session, policy.id, why, per))
    }

    data class ChannelCompat(val status: String, val reason: String)

    /**
     * Whether a baseline (its acceptance result) can serve one analysis, per channel of the analysis.  A baseline may
     * serve one analysis and not another: a channel eligible under the sweep policies serves [AnalysisRequirement.VPR_SWEEP]
     * and nothing serves [AnalysisRequirement.LONG_DWELL] until a validated long-dwell model exists.
     */
    fun compatibility(baseline: Result, analysisChannels: List<Int>, analysis: AnalysisRequirement): Map<Int, ChannelCompat> =
        analysisChannels.associateWith { hz ->
            val e = baseline.eligibility.channels[hz]
            when {
                e == null -> ChannelCompat("NOT COMPARABLE", "the baseline never planned this channel")
                analysis == AnalysisRequirement.LONG_DWELL -> ChannelCompat("NOT DETERMINED", "no validated long-dwell comparison (${analysis.id})")
                baseline.eligibility.decision == Decision.NOT_ELIGIBLE -> ChannelCompat("NOT COMPARABLE", "baseline session not eligible: " +
                    baseline.eligibility.reasons.firstOrNull())
                e.decision == Decision.ELIGIBLE -> ChannelCompat("COMPARABLE", baseline.eligibility.policy)
                e.decision == Decision.PROVISIONAL -> ChannelCompat("COMPARABLE (PROVISIONAL)", "${baseline.eligibility.policy}: needs a validation session")
                else -> ChannelCompat("NOT COMPARABLE", "baseline channel ${e.decision}: ${e.reasons.joinToString("; ")}")
            }
        }
}
