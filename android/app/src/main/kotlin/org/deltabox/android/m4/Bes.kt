package org.deltabox.android.m4

import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest
import kotlin.math.abs
import kotlin.math.log10
import kotlin.math.pow

/** Robust statistics with fixed definitions (mirrored in scripts/verify_android_m4_session.py). */
object Stats {
    fun median(v: List<Double>): Double? { if (v.isEmpty()) return null; val s = v.sorted(); val n = s.size
        return if (n % 2 == 1) s[n / 2] else (s[n / 2 - 1] + s[n / 2]) / 2 }
    fun mad(v: List<Double>): Double? = median(v)?.let { m -> median(v.map { abs(it - m) }) }
    /** the project's percentile rule: sorted[min(n-1, floor(p*(n-1)))] */
    fun pct(v: List<Double>, p: Double): Double? = if (v.isEmpty()) null else v.sorted()[minOf(v.size - 1, (p * (v.size - 1)).toInt())]
    fun meanDb(v: List<Double>): Double? = if (v.isEmpty()) null else 10 * log10(v.sumOf { 10.0.pow(it / 10) } / v.size)
    fun r3(x: Double?): Double? = x?.let { Math.round(it * 1000) / 1000.0 }
    /** robust spread: 1.4826 x MAD (a normal-consistent sigma) */
    fun spread(v: List<Double>): Double? = mad(v)?.let { 1.4826 * it }
}

/** One receiver's executed slot (from its timeline): its attributed valid bytes run to its next executed retune. */
data class RxRowLite(val slot: Long, val hz: Int, val tuned: Boolean, val executed: Boolean, val acceptedAtRequest: Long, val validFrom: Long)

/** One 10 ms block as written to blocks_X.jsonl (rounded values). */
data class BlockLite(val from: Long, val to: Long, val tEndNs: Long, val powerDbfs: Double, val floorDbfs: Double,
                     val centerDbfs: Double?, val centerOverFloorDb: Double?, val complete: Boolean,
                     val robustFloorDbfs: Double? = null, val centerOverRobustFloorDb: Double? = null)

/** A receiver's measurement of one slot: blocks inside its own attributed valid bytes. */
data class SlotMeasure(val slot: Long, val hz: Int, val blocks: Int, val powerDb: Double, val floorDb: Double,
                       val centerDb: Double?, val centerOverFloorDb: Double?,
                       val robustFloorDb: Double? = null, val centerOverRobustFloorDb: Double? = null) {
    fun toMap(): Map<String, Any?> = mapOf("slot" to slot, "hz" to hz, "blocks" to blocks, "power_dbfs" to Stats.r3(powerDb),
        "floor_dbfs" to Stats.r3(floorDb), "center_dbfs" to Stats.r3(centerDb), "center_over_floor_db" to Stats.r3(centerOverFloorDb)) +
        (if (robustFloorDb != null) mapOf("robust_floor_dbfs" to Stats.r3(robustFloorDb),
            "center_over_robust_floor_db" to Stats.r3(centerOverRobustFloorDb)) else emptyMap())
}

/**
 * BES -- Baseline Environment Scan.  A baseline is DERIVED from one synchronised dual-sweep session (purpose BASELINE,
 * both receivers sweeping the same plan): per frequency and per receiver, robust distributions of the slot
 * measurements over the repeated cycles, the A/B difference over shared-valid slots, and a conservative channel
 * class.  Deterministic from the session's own evidence files; the verifier rebuilds it independently.
 */
object Bes {
    const val SCHEMA = "deltabox.bes_baseline/1"
    const val RULES_VERSION = "deltabox.bes_rules/1"
    const val SCHEMA_V2 = "deltabox.bes_baseline/2"
    const val RULES_V2_VERSION = "deltabox.bes_rules/2"
    /** engineering thresholds (PROVISIONAL; chosen before any M4 hardware data; see docs/M4_BES_VPR.md) */
    val RULES: Map<String, Any?> = linkedMapOf("version" to RULES_VERSION, "min_blocks_per_slot" to 3, "min_slots_per_receiver" to 5,
        "min_shared_slots" to 3, "occupied_center_over_floor_median_db" to 10.0, "quiet_center_over_floor_p90_db" to 3.0,
        "quiet_max_power_spread_db" to 1.5, "unstable_power_spread_db" to 3.0, "max_age_hours" to 24.0,
        "floor_shift_flag_db" to 3.0,
        "class_order" to listOf("INSUFFICIENT", "OCCUPIED", "QUIET", "UNSTABLE", "UNCERTAIN"),
        "note" to "QUIET means no channel energy above the floor was seen in these scans; it is not a guarantee for the future")

    /**
     * BES v2 ruleset: keeps the v1 classification thresholds and precedence unchanged, but replaces the crowded-band-
     * biased median-bin floor with the per-block bias-corrected 15th-percentile in-band floor (|f| <= 0.40 * sample_rate,
     * DC +-1 bin excluded, divided by the chi2_{2*segs}/(2*segs) q=0.15 factor).  Historical bes_baseline/1 models stay
     * on bes_rules/1 and are never silently reinterpreted under v2.
     */
    val RULES_V2: Map<String, Any?> = linkedMapOf("version" to RULES_V2_VERSION, "min_blocks_per_slot" to 3, "min_slots_per_receiver" to 5,
        "min_shared_slots" to 3, "occupied_center_over_floor_median_db" to 10.0, "quiet_center_over_floor_p90_db" to 3.0,
        "quiet_max_power_spread_db" to 1.5, "unstable_power_spread_db" to 3.0, "max_age_hours" to 24.0,
        "floor_shift_flag_db" to 3.0,
        "floor_estimator" to "inband_p15_gamma_corrected", "floor_quantile" to 0.15, "floor_inband_fraction" to 0.40,
        "floor_bias_correction" to "chi2_2m_wilson_hilferty_exact_m1",
        "class_order" to listOf("INSUFFICIENT", "OCCUPIED", "QUIET", "UNSTABLE", "UNCERTAIN"),
        "note" to "QUIET means channel energy p90 < 3 dB above the robust in-band floor and spread <= 1.5 dB; very weak carriers (< 3 dB across +-100 kHz) or >85 % contiguous span crowding remain limitations")

    fun isSupportedBaseline(model: Map<*, *>): Boolean {
        val s = model["schema"]; val rv = (model["rules"] as? Map<*, *>)?.get("version")
        return (s == SCHEMA && rv == RULES_VERSION) || (s == SCHEMA_V2 && rv == RULES_V2_VERSION)
    }

    fun isV2(model: Map<*, *>?): Boolean = model?.get("schema") == SCHEMA_V2

    /** each tuned slot of one receiver, measured from its complete blocks inside its own attributed valid bytes (O(N log M)) */
    fun slotMeasures(rows: List<RxRowLite>, blocks: List<BlockLite>, minBlocks: Int = 3): List<SlotMeasure> {
        val exec = rows.filter { it.executed }.sortedBy { it.slot }
        val sortedBlocks = blocks.filter { it.complete }.sortedBy { it.from }
        val out = ArrayList<SlotMeasure>()
        for ((i, r) in exec.withIndex()) {
            if (!r.tuned || r.slot == 0L) continue
            val hi = if (i + 1 < exec.size) exec[i + 1].acceptedAtRequest else Long.MAX_VALUE
            var loIdx = 0
            var hiIdx = sortedBlocks.size
            while (loIdx < hiIdx) {
                val mid = (loIdx + hiIdx) ushr 1
                if (sortedBlocks[mid].from < r.validFrom) loIdx = mid + 1 else hiIdx = mid
            }
            val bl = ArrayList<BlockLite>()
            var j = loIdx
            while (j < sortedBlocks.size) {
                val b = sortedBlocks[j]
                if (b.from > hi) break
                if (b.to <= hi) bl += b
                j++
            }
            if (bl.size < minBlocks) continue
            val c = bl.mapNotNull { it.centerDbfs }
            val center = if (c.size == bl.size) Stats.meanDb(c) else null
            val floor = Stats.meanDb(bl.map { it.floorDbfs })!!
            val rf = bl.mapNotNull { it.robustFloorDbfs }
            val robustFloor = if (rf.size == bl.size) Stats.meanDb(rf) else null
            val robustCof = if (center != null && robustFloor != null) center - robustFloor else null
            out += SlotMeasure(r.slot, r.hz, bl.size, Stats.meanDb(bl.map { it.powerDbfs })!!, floor, center, center?.let { it - floor },
                robustFloor, robustCof)
        }
        return out
    }

    private fun dist(v: List<Double>): Map<String, Any?> = linkedMapOf("n" to v.size, "median" to Stats.r3(Stats.median(v)),
        "mad" to Stats.r3(Stats.mad(v)), "spread" to Stats.r3(Stats.spread(v)), "p10" to Stats.r3(Stats.pct(v, 0.1)),
        "p90" to Stats.r3(Stats.pct(v, 0.9)), "min" to Stats.r3(v.minOrNull()), "max" to Stats.r3(v.maxOrNull()))

    /**
     * [measures]: per receiver; [abDiffs]: frequency -> A-minus-B power over shared-valid slots (dual_slots.jsonl);
     * [frequencies]: the plan's channels; [fingerprint]: the configuration the baseline is valid for.
     */
    fun build(runId: String, created: String, frequencies: List<Int>, measures: Map<String, List<SlotMeasure>>,
              abDiffs: Map<Int, List<Double>>, fingerprint: Map<String, Any?>, sourceFiles: Map<String, Any?>): Map<String, Any?> {
        val perHz = ArrayList<Map<String, Any?>>()
        val counts = linkedMapOf("INSUFFICIENT" to 0, "OCCUPIED" to 0, "QUIET" to 0, "UNSTABLE" to 0, "UNCERTAIN" to 0)
        val floors = linkedMapOf<String, MutableList<Double>>()
        for (hz in frequencies) {
            val rx = linkedMapOf<String, Any?>()
            val reasons = ArrayList<String>()
            var cls: String? = null
            val stat = HashMap<String, Triple<Int, Double?, Double?>>()      // n, spread, cof median ; cof p90 below
            val cofP90 = HashMap<String, Double?>()
            for ((role, ms) in measures) {
                val m = ms.filter { it.hz == hz }
                val p = m.map { it.powerDb }; val c = m.mapNotNull { it.centerOverFloorDb }
                rx[role] = linkedMapOf("n_slots" to m.size, "power_dbfs" to dist(p), "floor_dbfs_median" to Stats.r3(Stats.median(m.map { it.floorDb })),
                    "center_over_floor_db" to dist(c))
                stat[role] = Triple(m.size, Stats.spread(p), Stats.median(c)); cofP90[role] = Stats.pct(c, 0.9)
                Stats.median(m.map { it.floorDb })?.let { floors.getOrPut(role) { ArrayList() } += it }
            }
            val ab = abDiffs[hz].orEmpty()
            if (stat.values.any { it.first < 5 } || ab.size < 3) { cls = "INSUFFICIENT"; reasons += "fewer than 5 slots on a receiver or 3 shared slots" }
            if (cls == null && stat.values.any { (it.third ?: Double.NEGATIVE_INFINITY) >= 10.0 }) { cls = "OCCUPIED"; reasons += "channel energy >= 10 dB over the floor (median)" }
            if (cls == null && cofP90.values.all { it != null && it < 3.0 } && stat.values.all { (it.second ?: 99.0) <= 1.5 }) {
                cls = "QUIET"; reasons += "channel energy p90 < 3 dB over the floor and power spread <= 1.5 dB on both receivers" }
            if (cls == null && stat.values.any { (it.second ?: 0.0) > 3.0 }) { cls = "UNSTABLE"; reasons += "power spread > 3 dB on a receiver" }
            if (cls == null) { cls = "UNCERTAIN"; reasons += "neither occupied, quiet nor unstable by the rules" }
            counts[cls!!] = counts.getValue(cls) + 1
            perHz += linkedMapOf("hz" to hz, "class" to cls, "reasons" to reasons, "receivers" to rx, "ab_diff_db" to dist(ab))
        }
        val model = linkedMapOf<String, Any?>("schema" to SCHEMA, "rules" to RULES, "baseline_id" to runId, "created" to created,
            "fingerprint" to fingerprint, "source_files" to sourceFiles, "class_counts" to counts,
            "floor_reference_dbfs" to floors.mapValues { Stats.r3(Stats.median(it.value)) },
            "frequencies" to perHz,
            "limits" to listOf("derived from one baseline session; channels may change after it",
                "per-slot powers are block means over each receiver's own attributed bytes (about one USB transfer of attribution uncertainty)",
                "A/B differences include antenna, gain, cable and oscillator effects"))
        return model
    }

    /**
     * BES v2 (schema deltabox.bes_baseline/2, rules deltabox.bes_rules/2): uses the per-block bias-corrected 15th-
     * percentile in-band floor ([SlotMeasure.robustFloorDb], [SlotMeasure.centerOverRobustFloorDb]) instead of the
     * median-bin floor, eliminating crowded-band floor inflation.  Never silently falls back to the v1 median floor:
     * channels lacking >= 5 robust-floor slots per receiver are classified INSUFFICIENT.
     *
     * Phase 2.2: accepts optional acquisition-only paired-slot exclusions ([excludedSlots]) and planned visit counts
     * ([plannedVisitsPerHz], [plannedScoredSlots]) to emit per-frequency Level 3 coverage metadata without altering
     * BES v2 classification thresholds.
     */
    fun buildV2(
        runId: String,
        created: String,
        frequencies: List<Int>,
        measures: Map<String, List<SlotMeasure>>,
        abDiffs: Map<Int, List<Double>>,
        fingerprint: Map<String, Any?>,
        sourceFiles: Map<String, Any?>,
        excludedSlots: Map<Long, List<String>> = emptyMap(),
        excludedHzBySlot: Map<Long, Int> = emptyMap(),
        plannedVisitsPerHz: Map<Int, Int>? = null,
        plannedScoredSlots: Int? = null,
        exclusionsMeta: Map<String, Any?>? = null,
    ): Map<String, Any?> {
        val exclIds = excludedSlots.keys
        val effMeasures = if (exclIds.isEmpty()) measures else measures.mapValues { (_, list) -> list.filter { it.slot !in exclIds } }
        val exclCountByHz = HashMap<Int, Int>()
        for (slot in exclIds) {
            val hz = excludedHzBySlot[slot]
                ?: measures.values.asSequence().flatten().firstOrNull { it.slot == slot }?.hz
            if (hz != null) exclCountByHz[hz] = (exclCountByHz[hz] ?: 0) + 1
        }
        val perHz = ArrayList<Map<String, Any?>>()
        val counts = linkedMapOf("INSUFFICIENT" to 0, "OCCUPIED" to 0, "QUIET" to 0, "UNSTABLE" to 0, "UNCERTAIN" to 0)
        val covCounts = linkedMapOf("FULL" to 0, "REDUCED" to 0, "INSUFFICIENT" to 0)
        val floors = linkedMapOf<String, MutableList<Double>>()
        val legacyFloors = linkedMapOf<String, MutableList<Double>>()
        for (hz in frequencies) {
            val rx = linkedMapOf<String, Any?>()
            val reasons = ArrayList<String>()
            var cls: String? = null
            val stat = HashMap<String, Triple<Int, Double?, Double?>>()      // robust-floor n, power spread, cof median
            val cofP90 = HashMap<String, Double?>()
            for ((role, ms) in effMeasures) {
                val m = ms.filter { it.hz == hz }
                val p = m.map { it.powerDb }
                val rf = m.mapNotNull { it.robustFloorDb }
                val c = m.mapNotNull { it.centerOverRobustFloorDb }
                val legacyFlMed = Stats.median(m.map { it.floorDb })
                val robustFlMed = Stats.median(rf)
                rx[role] = linkedMapOf("n_slots" to m.size, "power_dbfs" to dist(p),
                    "floor_dbfs_median" to Stats.r3(robustFlMed),
                    "legacy_median_floor_dbfs_median" to Stats.r3(legacyFlMed),
                    "center_over_floor_db" to dist(c))
                stat[role] = Triple(minOf(m.size, c.size), Stats.spread(p), Stats.median(c))
                cofP90[role] = Stats.pct(c, 0.9)
                robustFlMed?.let { floors.getOrPut(role) { ArrayList() } += it }
                legacyFlMed?.let { legacyFloors.getOrPut(role) { ArrayList() } += it }
            }
            val ab = abDiffs[hz].orEmpty()
            if (stat.values.any { it.first < 5 } || ab.size < 3) {
                cls = "INSUFFICIENT"; reasons += "fewer than 5 robust-floor slots on a receiver or 3 shared slots"
            }
            if (cls == null && stat.values.any { (it.third ?: Double.NEGATIVE_INFINITY) >= 10.0 }) {
                cls = "OCCUPIED"; reasons += "channel energy >= 10 dB over the robust floor (median)"
            }
            if (cls == null && cofP90.values.all { it != null && it < 3.0 } && stat.values.all { (it.second ?: 99.0) <= 1.5 }) {
                cls = "QUIET"; reasons += "channel energy p90 < 3 dB over the robust floor and power spread <= 1.5 dB on both receivers"
            }
            if (cls == null && stat.values.any { (it.second ?: 0.0) > 3.0 }) {
                cls = "UNSTABLE"; reasons += "power spread > 3 dB on a receiver"
            }
            if (cls == null) { cls = "UNCERTAIN"; reasons += "neither occupied, quiet nor unstable by the rules" }
            counts[cls!!] = counts.getValue(cls) + 1

            // Level 3 per-frequency coverage metadata (distinguished explicitly from statistically calibrated confidence)
            val nA = stat["RX-A"]?.first ?: 0
            val nB = stat["RX-B"]?.first ?: 0
            val nExcl = exclCountByHz[hz] ?: 0
            val planned = plannedVisitsPerHz?.get(hz) ?: maxOf(nA + nExcl, nB + nExcl, ab.size + nExcl, 1)
            val validMin = minOf(nA, nB, ab.size)
            val covFrac = (validMin.toDouble() / planned.toDouble()).coerceIn(0.0, 1.0)
            val covLabel = when {
                cls == "INSUFFICIENT" -> "INSUFFICIENT"
                covFrac >= 0.85 -> "FULL"
                else -> "REDUCED"
            }
            covCounts[covLabel] = covCounts.getValue(covLabel) + 1
            val coverage = linkedMapOf<String, Any?>(
                "planned_visits" to planned,
                "valid_visits_rx_a" to nA,
                "valid_visits_rx_b" to nB,
                "valid_shared_visits" to ab.size,
                "excluded_visits_acquisition" to nExcl,
                "valid_coverage_fraction" to Stats.r3(covFrac),
                "coverage_label" to covLabel,
                "note" to "coverage reflects valid visit completeness after acquisition-only exclusions, not statistically calibrated confidence",
            )
            perHz += linkedMapOf("hz" to hz, "class" to cls, "reasons" to reasons, "coverage" to coverage,
                "receivers" to rx, "ab_diff_db" to dist(ab))
        }
        val covSummary = linkedMapOf<String, Any?>(
            "frequencies_total" to frequencies.size,
            "full" to covCounts.getValue("FULL"),
            "reduced" to covCounts.getValue("REDUCED"),
            "insufficient" to covCounts.getValue("INSUFFICIENT"),
            "insufficient_fraction" to if (frequencies.isEmpty()) 1.0 else Stats.r3(covCounts.getValue("INSUFFICIENT").toDouble() / frequencies.size),
            "excluded_slots_total" to exclIds.size,
            "planned_scored_slots" to plannedScoredSlots,
            "excluded_slot_fraction" to plannedScoredSlots?.takeIf { it > 0 }?.let { Stats.r3(exclIds.size.toDouble() / it) },
        )
        val out = linkedMapOf<String, Any?>("schema" to SCHEMA_V2, "rules" to RULES_V2, "baseline_id" to runId, "created" to created,
            "fingerprint" to fingerprint, "source_files" to sourceFiles, "class_counts" to counts,
            "coverage_summary" to covSummary,
            "floor_reference_dbfs" to floors.mapValues { Stats.r3(Stats.median(it.value)) },
            "legacy_median_floor_reference_dbfs" to legacyFloors.mapValues { Stats.r3(Stats.median(it.value)) },
            "frequencies" to perHz,
            "limits" to listOf("derived from one baseline session; channels may change after it",
                "robust floor uses the bias-corrected 15th percentile of in-band FFT bins (|f| <= 0.40 * sample_rate, DC +-1 excluded); tolerates up to ~85 % capture crowding but still lifts slightly under wall-to-wall adjacent stations",
                "very weak or lightly modulated carriers with < 3 dB average energy across +-100 kHz may still classify as QUIET",
                "per-slot powers are block means over each receiver's own attributed bytes (about one USB transfer of attribution uncertainty)",
                "A/B differences include antenna, gain, cable and oscillator effects",
                "per-frequency coverage labels measure valid visit completeness, not statistically calibrated confidence"))
        if (exclusionsMeta != null) {
            out["acquisition_exclusions"] = exclusionsMeta
        } else if (exclIds.isNotEmpty()) {
            out["acquisition_exclusions"] = linkedMapOf(
                "schema" to "deltabox.bes_acquisition_exclusions/1",
                "basis" to "acquisition_integrity_telemetry_only",
                "excluded_slot_count" to exclIds.size,
                "planned_scored_slots" to plannedScoredSlots,
                "excluded_slots" to excludedSlots.toSortedMap().mapKeys { it.key.toString() },
            )
        }
        return out
    }

    fun canonical(model: Map<String, Any?>): String = Json.write(model)
    fun sha256(model: Map<String, Any?>): String = hex(MessageDigest.getInstance("SHA-256").digest(canonical(model).toByteArray()))

    /** configuration differences that invalidate comparison with a baseline; empty when compatible */
    fun incompatibilities(baseline: Map<String, Any?>, current: Map<String, Any?>): List<String> {
        val b = baseline["fingerprint"] as Map<*, *>
        return (current.keys + b.keys.map { it.toString() }).toSortedSet().filter { it != "app_version" && b[it].toString() != current[it].toString() }
            .map { "$it: baseline ${b[it]} != session ${current[it]}" }
    }
}
