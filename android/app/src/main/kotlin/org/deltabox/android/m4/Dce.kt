package org.deltabox.android.m4

/**
 * Detector events and the Delta Correlation Engine (DCE) foundation.
 *
 * Every detector emits [DetectorEvent]s -- POSITIVE, NEGATIVE and INCONCLUSIVE alike -- with its measurements,
 * uncertainty and evidence links.  The DCE groups events of the same frequency and slot into [DeltaCandidate]s.
 * Evidence is never double-counted: events that rest on the same underlying measurement carry the same
 * correlation group, and the DCE counts one contribution per group.  The Delta Index (DI) is a data model only:
 * scoring is DISABLED until it is validated against controlled normal and injected-signal datasets.
 */
data class EvidenceRef(val file: String, val sha256: String?, val range: Map<String, Any?>) {
    fun toMap(): Map<String, Any?> = mapOf("file" to file, "sha256" to sha256, "range" to range)
}

data class DetectorEvent(
    val eventId: String, val detector: String, val detectorVersion: String, val eventType: String, val outcome: String,
    val frequencyHz: Int, val slot: Long, val tStartNs: Long?, val tEndNs: Long?, val measurements: Map<String, Any?>,
    val uncertainty: Map<String, Any?>, val evidence: List<EvidenceRef>, val correlationGroups: List<String>, val reasons: List<String>,
) {
    init { require(outcome in OUTCOMES) { "outcome $outcome" } }
    fun toMap(): Map<String, Any?> = linkedMapOf("schema" to SCHEMA, "event_id" to eventId,
        "detector" to mapOf("id" to detector, "version" to detectorVersion), "event_type" to eventType, "outcome" to outcome,
        "frequency_hz" to frequencyHz, "slot" to slot, "t_start_ns" to tStartNs, "t_end_ns" to tEndNs, "clock_domain" to "CLOCK_BOOTTIME",
        "measurements" to measurements, "uncertainty" to uncertainty, "evidence" to evidence.map { it.toMap() },
        "correlation_groups" to correlationGroups, "reasons" to reasons)

    companion object {
        const val SCHEMA = "deltabox.detector_event/1"
        val OUTCOMES = setOf("POSITIVE", "NEGATIVE", "INCONCLUSIVE")
    }
}

/** The eight DeltaBox detectors; only BES and VPR exist in M4. */
object DetectorRegistry {
    val DETECTORS: List<Map<String, Any?>> = listOf(
        mapOf("id" to "BES", "name" to "Baseline Environment Scan", "status" to "IMPLEMENTED_M4", "role" to "reference model, emits no events"),
        mapOf("id" to "VPR", "name" to "Voice Passive Radar", "status" to "IMPLEMENTED_M4", "role" to "per-slot events"),
        mapOf("id" to "ToAD", "name" to "Time-of-Arrival Disparity", "status" to "NOT_IMPLEMENTED"),
        mapOf("id" to "PSM", "name" to "Phase Shift Monitoring", "status" to "NOT_IMPLEMENTED"),
        mapOf("id" to "CFCD", "name" to "Cross-Frequency Continuity Detection", "status" to "NOT_IMPLEMENTED"),
        mapOf("id" to "SCID", "name" to "Silent Channel Intrusion Detection", "status" to "NOT_IMPLEMENTED"),
        mapOf("id" to "SIAD", "name" to "Sweep-Inconsistent Audio Detection", "status" to "NOT_IMPLEMENTED"),
        mapOf("id" to "RFG", "name" to "Repeatable Frequency Ghosting", "status" to "NOT_IMPLEMENTED"))
}

/** The Delta Index of one candidate: a data model; no score until validated. */
data class DeltaIndex(val status: String = "DISABLED", val score: Double? = null,
                      val note: String = "not scored: no calibration against controlled normal and injected-signal datasets yet") {
    fun toMap(): Map<String, Any?> = mapOf("status" to status, "score" to score, "note" to note)
}

data class DeltaCandidate(val key: String, val frequencyHz: Int, val slot: Long, val outcomes: Map<String, Int>,
                          val contributions: List<Map<String, Any?>>, val independentGroups: Int, val index: DeltaIndex) {
    fun toMap(): Map<String, Any?> = linkedMapOf("schema" to "deltabox.delta_candidate/1", "key" to key, "frequency_hz" to frequencyHz,
        "slot" to slot, "outcomes" to outcomes, "contributions" to contributions, "independent_evidence_groups" to independentGroups,
        "delta_index" to index.toMap())
}

/** DCE foundation: group detector events by (frequency, slot); one contribution per correlation group. */
object DeltaCorrelationEngine {
    const val VERSION = "deltabox.dce/0.1-foundation"

    fun combine(events: List<DetectorEvent>): List<DeltaCandidate> =
        events.groupBy { it.frequencyHz to it.slot }.toSortedMap(compareBy({ it.second }, { it.first })).map { (k, ev) ->
            val seen = HashSet<String>(); val contrib = ArrayList<Map<String, Any?>>()
            for (e in ev.sortedBy { it.eventId }) {
                val fresh = e.correlationGroups.filter { seen.add(it) }
                contrib += mapOf("event_id" to e.eventId, "detector" to e.detector, "outcome" to e.outcome,
                    "counted_groups" to fresh, "already_counted_groups" to e.correlationGroups - fresh.toSet())
            }
            DeltaCandidate("dce:${k.second}:${k.first}", k.first, k.second, ev.groupingBy { it.outcome }.eachCount().toSortedMap(),
                contrib, seen.size, DeltaIndex())
        }
}
