package org.deltabox.android.m4

import kotlin.math.abs

/** What VPR needs of one dual slot (dual_slots.jsonl). */
data class DualSlotLite(val slot: Long, val hz: Int, val sharedValid: Boolean, val invalidReason: String?, val aPowerDbfs: Double?,
                        val bPowerDbfs: Double?, val powerDiffDb: Double?, val overlapStartNs: Long?, val overlapEndNs: Long?)

/** RX-A voice activity of one slot. */
data class VadSlot(val slot: Long, val features: VadFeatures?, val cls: VadClass, val leadingZerosStripped: Int)

/** VPR result of one slot: the measurements, the baseline comparison and the conservative outcome. */
data class VprResult(val slot: Long, val hz: Int, val outcome: String, val reasons: List<String>, val vad: VadClass,
                     val baselineClass: String?, val zA: Double?, val zB: Double?, val zDiff: Double?, val diffDb: Double?,
                     val diffBaselineMedianDb: Double?, val differential: Boolean, val commonMode: Boolean, val spreadFloored: List<String>,
                     val measurements: Map<String, Any?>) {
    fun toMap(): Map<String, Any?> = linkedMapOf("slot" to slot, "hz" to hz, "outcome" to outcome, "reasons" to reasons, "vad" to vad,
        "baseline_class" to baselineClass, "z_a" to Stats.r3(zA), "z_b" to Stats.r3(zB), "z_diff" to Stats.r3(zDiff),
        "diff_db" to Stats.r3(diffDb), "diff_baseline_median_db" to Stats.r3(diffBaselineMedianDb), "differential" to differential,
        "common_mode" to commonMode, "spread_floored" to spreadFloored, "measurements" to measurements)
}

/**
 * VPR -- Voice Passive Radar.  For every plan slot: RX-A's voice activity (VAD on its recorded audio), both receivers'
 * slot power against their own baseline distributions, and the shared-window A-B difference against the baseline's
 * A-B distribution (robust z).  Outcomes (per slot):
 *   POSITIVE      a differential RF change (|z_diff| >= 4 and >= 3 dB from the baseline A-B median), or VOICE_LIKE audio
 *                 on a channel the baseline classed QUIET -- a CANDIDATE for review, never an identification
 *   NEGATIVE      evaluated, nothing beyond the rules (voice-like audio on an occupied channel is expected broadcast
 *                 content; a common-mode change seen by both receivers is recorded but is not differential)
 *   INCONCLUSIVE  no compatible baseline, no shared valid observation, an insufficiently observed frequency, or
 *                 voice activity that could not be classified where it would decide the outcome
 * A stronger signal at one receiver does not locate a transmitter; voice-like audio is not communication.
 */
object Vpr {
    const val RULES_VERSION = "deltabox.vpr_rules/1"
    val RULES: Map<String, Any?> = linkedMapOf("version" to RULES_VERSION, "z_threshold" to 4.0, "min_abs_diff_change_db" to 3.0,
        "spread_floor_db" to 0.5, "z_definition" to "(value - baseline median) / max(1.4826 x MAD, spread_floor_db)",
        "status" to "PROVISIONAL engineering thresholds; not statistically calibrated")
    private const val K = 4.0
    private const val MIN_DIFF_DB = 3.0
    private const val FLOOR = 0.5

    private fun num(m: Map<*, *>?, k: String): Double? = (m?.get(k) as? Number)?.toDouble()

    fun analyze(dual: List<DualSlotLite>, measures: Map<String, List<SlotMeasure>>, vad: Map<Long, VadSlot>, baseline: Map<String, Any?>?,
                incompatibilities: List<String>): List<VprResult> {
        val byHz = (baseline?.get("frequencies") as? List<*>)?.associate { f -> ((f as Map<*, *>)["hz"] as Number).toInt() to f } ?: emptyMap()
        val msBySlot = measures.mapValues { (_, l) -> l.associateBy { it.slot } }
        return dual.map { d ->
            val v = vad[d.slot]?.cls ?: VadClass.NOT_ANALYSED
            val reasons = ArrayList<String>(); val floored = ArrayList<String>()
            val bl = byHz[d.hz] as? Map<*, *>
            val bClass = bl?.get("class") as? String
            val rxB = bl?.get("receivers") as? Map<*, *>
            fun z(role: String): Double? {
                val m = msBySlot[role]?.get(d.slot) ?: return null
                val dist = (rxB?.get(role) as? Map<*, *>)?.get("power_dbfs") as? Map<*, *> ?: return null
                val med = num(dist, "median") ?: return null; val sp = num(dist, "spread") ?: return null
                if (sp < FLOOR) floored += role
                return (m.powerDb - med) / maxOf(sp, FLOOR)
            }
            val abDist = bl?.get("ab_diff_db") as? Map<*, *>
            val zA = z("RX-A"); val zB = z("RX-B")
            val abMed = num(abDist, "median"); val abSp = num(abDist, "spread")
            val zD = if (d.sharedValid && d.powerDiffDb != null && abMed != null && abSp != null) {
                if (abSp < FLOOR) floored += "A-B"
                (d.powerDiffDb - abMed) / maxOf(abSp, FLOOR) } else null
            val differential = zD != null && abs(zD) >= K && abs(d.powerDiffDb!! - abMed!!) >= MIN_DIFF_DB
            val common = !differential && zA != null && zB != null && abs(zA) >= K && abs(zB) >= K && (zA > 0) == (zB > 0)
            val outcome = when {
                baseline == null -> { reasons += "no baseline"; "INCONCLUSIVE" }
                incompatibilities.isNotEmpty() -> { reasons += "baseline incompatible: ${incompatibilities.first()}"; "INCONCLUSIVE" }
                !d.sharedValid -> { reasons += "no shared valid observation: ${d.invalidReason}"; "INCONCLUSIVE" }
                bl == null || bClass == "INSUFFICIENT" -> { reasons += "frequency insufficiently observed in the baseline"; "INCONCLUSIVE" }
                zD == null -> { reasons += "A-B comparison unavailable"; "INCONCLUSIVE" }
                differential -> { reasons += "differential RF change: |z_diff| >= $K and >= $MIN_DIFF_DB dB from the baseline A-B median"; "POSITIVE" }
                bClass == "QUIET" && v == VadClass.VOICE_LIKE -> { reasons += "voice-like audio on a baseline-quiet channel"; "POSITIVE" }
                bClass == "QUIET" && v in setOf(VadClass.UNCERTAIN, VadClass.TOO_SHORT, VadClass.NOT_ANALYSED) -> {
                    reasons += "audio on a baseline-quiet channel could not be classified ($v)"; "INCONCLUSIVE" }
                else -> {
                    if (v == VadClass.VOICE_LIKE) reasons += "voice-like audio on a $bClass channel (expected broadcast content where occupied)"
                    if (common) reasons += "common-mode change seen by both receivers (not differential)"
                    "NEGATIVE"
                }
            }
            VprResult(d.slot, d.hz, outcome, reasons, v, bClass, zA, zB, zD, d.powerDiffDb, abMed, differential, common, floored,
                linkedMapOf("a_power_dbfs" to Stats.r3(d.aPowerDbfs), "b_power_dbfs" to Stats.r3(d.bPowerDbfs),
                    "a_slot_power_dbfs" to Stats.r3(msBySlot["RX-A"]?.get(d.slot)?.powerDb),
                    "b_slot_power_dbfs" to Stats.r3(msBySlot["RX-B"]?.get(d.slot)?.powerDb),
                    "a_center_over_floor_db" to Stats.r3(msBySlot["RX-A"]?.get(d.slot)?.centerOverFloorDb),
                    "b_center_over_floor_db" to Stats.r3(msBySlot["RX-B"]?.get(d.slot)?.centerOverFloorDb),
                    "overlap_start_ns" to d.overlapStartNs, "overlap_end_ns" to d.overlapEndNs))
        }
    }
}
