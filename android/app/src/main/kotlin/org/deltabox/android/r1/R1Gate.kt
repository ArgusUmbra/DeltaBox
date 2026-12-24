package org.deltabox.android.r1

import org.deltabox.android.m5.FlagStore

/**
 * R1d acceptance-gate policy (011A-R1d preparation): what a receiver_health_rules/1 result would mean for automatic
 * acceptance and for VPR candidates.  DISABLED: [R1Flags.GATE] defaults off, nothing in the acquisition, BES, VPR or
 * registry code calls this, and with the flag off [evaluate] returns NOT_ACTIVE and decides nothing.  It never changes
 * a historical baseline or a registry decision; it only reads an R1 result.
 *
 * Blocking faults: ACQUISITION_INVALID, RECEIVER_FAULT (and INSUFFICIENT_DATA for a candidate: nothing to decide on).
 * Degraded evidence: DEGRADED_EVIDENCE (usable, review).  Review warnings: the promotion summary's review flag and
 * telemetry that could not be evaluated (tuner NOT_EVALUABLE), reported only, never a class change.
 *
 * Deliberate difference from R1's own promotion summary (receiver_health_rules/1, unchanged): that summary blocks only
 * on confirmed deaf dwells (DH-1) and hard limits.  This gate also blocks on every confirmed RECEIVER_FAULT, including
 * DH-2 persistent collapse against a comparable baseline, PLL lock failures and corroborated dividers.
 *
 * Applicability: receiver_health_rules/1 was validated on the legacy 200 ms ascending sweep (BES and VPR) against a
 * comparable Quick Survey baseline.  DH-1 needs +-200 kHz neighbours in adjacent slots; DH-2 and the floor review
 * compare to the baseline's 200 ms statistics.  The gate therefore takes an explicit [Applicability] and never turns an
 * unsupported assumption into a rejection: another scan mode gives NOT_APPLICABLE, and a baseline that is not
 * comparable removes the baseline-referenced findings (DH-2 vs baseline, floor review) from the decision.
 */
class R1Flags(private val store: FlagStore) {
    companion object {
        const val FILE = "deltabox_r1_flags"
        const val GATE = "r1d_health_gate"
        /** observation-only shadow mode: records R1 health findings after acquisition without changing acceptance or VPR */
        const val SHADOW = "r1d_health_shadow"
    }
    fun gateEnabled(): Boolean = store.get(GATE) ?: false
    fun setGate(on: Boolean) = store.put(GATE, on)
    fun shadowEnabled(): Boolean = store.get(SHADOW) ?: false
    fun setShadow(on: Boolean) = store.put(SHADOW, on)
}

class R1SharedPrefsFlagStore(context: android.content.Context) : FlagStore {
    private val prefs = context.getSharedPreferences(R1Flags.FILE, android.content.Context.MODE_PRIVATE)
    override fun get(key: String): Boolean? = if (prefs.contains(key)) prefs.getBoolean(key, false) else null
    override fun put(key: String, value: Boolean) { prefs.edit().putBoolean(key, value).apply() }
}

/**
 * What an R1 result was computed on.  [scan]: LEGACY_BES, LEGACY_VPR or a scan_config/1 mode name; [baselineComparable]:
 * null when R1 ran without a baseline, otherwise whether the baseline is a Quick Survey baseline of the same setup and
 * acquisition fingerprint (on the phone, the existing m4 baseline-use decision).
 */
data class Applicability(val scan: String, val baselineComparable: Boolean?) {
    companion object {
        val VALIDATED_SCANS = setOf("LEGACY_BES", "LEGACY_VPR", "QUICK_SURVEY")
    }
}

object R1Gate {
    const val VERSION = "r1d_gate/2 (proposed, disabled)"
    val NEVER_CANDIDATE = setOf("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA")

    /** findings that depend on the baseline: DH-2 against the baseline and the noise-floor review */
    fun baselineReferenced(f: HealthRules.Flag): Boolean = ":dh2:" in f.group || f.group.startsWith("frontend:")

    data class Decision(
        val status: String,                         // NOT_ACTIVE, NOT_APPLICABLE, BLOCKED, REVIEW, ACCEPTABLE
        val reasons: List<String>,
        /** slots that may be positive VPR candidates (healthy or degraded with review); empty when NOT_ACTIVE */
        val candidateSlots: List<Long>,
        /** faulted observations that must never be positive VPR candidates */
        val excludedSlots: Map<Long, String>,
        val telemetryNotEvaluable: Int,
        val version: String = VERSION,
    )

    /** a slot may be a positive VPR candidate only if neither receiver's observation is faulted */
    fun mayBeCandidate(slot: HealthRules.SlotResult): Boolean = slot.slotClass !in NEVER_CANDIDATE

    fun evaluate(r: HealthRules.Result, enabled: Boolean, on: Applicability): Decision {
        require(r.dh2ReferenceIsBaseline == (on.baselineComparable != null)) { "applicability does not match the R1 result's baseline use" }
        val excluded = r.slots.filterValues { !mayBeCandidate(it) }.mapValues { it.value.slotClass }
        val notEval = r.slots.values.sumOf { s -> s.roles.values.count { it.tunerState == "NOT_EVALUABLE" } }
        if (!enabled) return Decision("NOT_ACTIVE", listOf("R1d gate disabled (flag ${R1Flags.GATE} off): no decision"), emptyList(),
            emptyMap(), notEval)
        if (on.scan !in Applicability.VALIDATED_SCANS) return Decision("NOT_APPLICABLE", listOf("${HealthRules.VERSION} is validated on " +
            "the legacy 200 ms sweep only; scan ${on.scan}: no acceptance decision (operator review)"), emptyList(), excluded, notEval)
        val ignoreBaseline = on.baselineComparable == false
        fun counts(f: HealthRules.Flag) = !(ignoreBaseline && baselineReferenced(f))
        // a fault counts when at least one of its flags does not rest on a non-comparable baseline
        val confirmedFaults = r.receiverFaultSlots.filter { (role, s) ->
            r.slots.getValue(s).roles.getValue(role).flags.any { it.cls == "RECEIVER_FAULT" && counts(it) } }
        val degraded = r.slots.values.count { s -> s.roles.values.any { rr -> rr.flags.any { it.cls == "DEGRADED_EVIDENCE" && counts(it) } } }
        val reasons = mutableListOf<String>()
        if (confirmedFaults.isNotEmpty()) reasons += "confirmed receiver fault(s): " +
            confirmedFaults.joinToString(", ") { "${it.first} slot ${it.second}" }
        if (r.hardLimitFailures.isNotEmpty()) reasons += "acquisition hard limit(s): " + r.hardLimitFailures.joinToString("; ")
        reasons += r.promotionReasons.filter { it !in reasons }
        if (ignoreBaseline) reasons += "baseline not comparable: " + r.slots.values.sumOf { s -> s.roles.values.sumOf { rr ->
            rr.flags.count(::baselineReferenced) } } + " baseline-referenced finding(s) not used for the decision (reassess without it)"
        val status = when {
            confirmedFaults.isNotEmpty() || r.hardLimitFailures.isNotEmpty() || r.promotionBlocked -> "BLOCKED"
            degraded > 0 || ignoreBaseline -> "REVIEW"          // checks missing: never ACCEPTABLE by default
            else -> "ACCEPTABLE"
        }
        if (status == "REVIEW" && degraded > 0) reasons += "$degraded slot(s) with degraded evidence: operator review"
        if (notEval > 0) reasons += "$notEval receiver dwell(s) without evaluable tuner telemetry (review warning only)"
        return Decision(status, reasons, r.slots.filterValues { mayBeCandidate(it) }.keys.toList(), excluded, notEval)
    }
}
