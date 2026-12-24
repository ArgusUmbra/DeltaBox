package org.deltabox.android.r1

import org.deltabox.android.m4.DualAcceptance

/**
 * Post-acquisition, observation-only R1 receiver-health shadow runner.
 *
 * Disabled by default ([R1Flags.SHADOW] defaults off).  Even when enabled:
 *  - runs strictly AFTER both streams, consumers and M4 analysis have completed (zero impact on acquisition timing);
 *  - writes an additive sealed record ([FILE]) and compact summary;
 *  - NEVER alters acquisition status, BaselineGate/BaselineRegistry decisions, or VPR classifications.
 *
 * Phone-side hard acquisition limits come from [DualAcceptance.evaluate] on the canonicalized session manifest; the
 * offline Python dual-sweep verifier remains authoritative for raw-evidence recomputation.
 */
object R1Shadow {
    const val FILE = "r1_health_shadow.json"
    const val SCHEMA = "deltabox.r1_health_shadow/1"

    fun evaluate(
        manifest: Map<String, Any?>,
        timeline: Map<String, List<Map<String, Any?>>>,
        blocks: Map<String, List<Map<String, Any?>>>,
        dualSlots: List<Map<String, Any?>>?,
        vprCalibrated: List<Map<String, Any?>>?,
        baselineModel: Map<String, Any?>?,
        dwellMs: Int,
        scanMode: String,
        baselineComparable: Boolean?,
        enabled: Boolean,
    ): Map<String, Any?>? {
        if (!enabled) return null
        val canonicalManifest = DualAcceptance.canonical(manifest)
        val hard = DualAcceptance.evaluate(canonicalManifest, dwellMs).problems
        val res = HealthRules.assess(
            HealthRules.R1Input(
                manifest = canonicalManifest,
                timeline = timeline,
                blocks = blocks,
                dualSlots = dualSlots,
                vprCalibrated = vprCalibrated,
                baselineModel = baselineModel,
                hardLimitFailures = hard,
            )
        )
        return buildRecord(res, scanMode, baselineComparable)
    }

    /** Phase 4F.3 (0.12.4-p4f3): Bounded-memory typed streaming R1 shadow evaluation (zero block/timeline map explosion). */
    fun evaluateStreaming(
        manifest: Map<String, Any?>,
        timeline: Map<String, List<org.deltabox.android.m3.CompactTimelineRow>>,
        dwells: Map<String, Map<Long, org.deltabox.android.m3.DwellSummary>>,
        maxClipBySlot: Map<String, Map<Long, Double>>,
        dualSlots: List<org.deltabox.android.m3.DualSlotSummary>,
        vprCalibrated: List<Map<String, Any?>>?,
        baselineModel: Map<String, Any?>?,
        dwellMs: Int,
        scanMode: String,
        baselineComparable: Boolean?,
        enabled: Boolean,
    ): Map<String, Any?>? {
        if (!enabled) return null
        val canonicalManifest = DualAcceptance.canonical(manifest)
        val hard = DualAcceptance.evaluate(canonicalManifest, dwellMs).problems
        val mappedDwells = dwells.mapValues { (_, m) ->
            m.mapValues { (_, d) -> HealthRules.Dwell(d.hz, d.p, d.pof, d.n) }
        }
        val res = HealthRules.assessStreaming(
            HealthRules.StreamingR1Input(
                manifest = canonicalManifest,
                timeline = timeline,
                dwells = mappedDwells,
                maxClipBySlot = maxClipBySlot,
                dualSlots = dualSlots,
                vprCalibrated = vprCalibrated,
                baselineModel = baselineModel,
                hardLimitFailures = hard,
            )
        )
        return buildRecord(res, scanMode, baselineComparable)
    }

    private fun buildRecord(
        res: HealthRules.Result,
        scanMode: String,
        baselineComparable: Boolean?,
    ): Map<String, Any?> {
        val app = Applicability(scanMode, baselineComparable)
        val dec = R1Gate.evaluate(res, enabled = true, on = app)
        return linkedMapOf(
            "schema" to SCHEMA,
            "mode" to "SHADOW_ONLY",
            "enforcement" to "DISABLED",
            "affects_acquisition" to false,
            "affects_baseline_acceptance" to false,
            "affects_vpr" to false,
            "rules_version" to HealthRules.VERSION,
            "gate_version" to R1Gate.VERSION,
            "hard_limits_source" to "device_manifest_dual_acceptance (offline Python dual-sweep verifier remains authoritative)",
            "applicability" to linkedMapOf("scan" to scanMode, "baseline_comparable" to baselineComparable),
            "would_decide" to dec.status,
            "reasons" to dec.reasons,
            "slot_class_counts" to res.classCounts,
            "receiver_fault_slots" to res.receiverFaultSlots.map { linkedMapOf("rx" to it.first, "slot" to it.second) },
            "excluded_slot_count" to dec.excludedSlots.size,
            "telemetry_not_evaluable" to dec.telemetryNotEvaluable,
            "hard_limit_failures" to res.hardLimitFailures,
            "review_required" to res.reviewRequired,
            "promotion_blocked_by_rules" to res.promotionBlocked,
        )
    }

    fun summary(record: Map<String, Any?>): Map<String, Any?> = linkedMapOf(
        "file" to FILE,
        "schema" to record["schema"],
        "mode" to record["mode"],
        "enforcement" to record["enforcement"],
        "would_decide" to record["would_decide"],
        "slot_class_counts" to record["slot_class_counts"],
        "receiver_fault_count" to (record["receiver_fault_slots"] as? List<*>)?.size,
        "review_required" to record["review_required"],
        "reasons" to record["reasons"],
    )
}
