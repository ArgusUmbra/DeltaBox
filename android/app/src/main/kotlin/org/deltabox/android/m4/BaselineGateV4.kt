package org.deltabox.android.m4

import org.deltabox.android.m2.M2Status
import kotlin.math.max

/**
 * Level 4 overall baseline quality verdict under [BaselineGateV4] (`deltabox.baseline_gate/4`).
 * Both [ELIGIBLE] and [ELIGIBLE_WITH_WARNINGS] become `CANDIDATE` entries requiring explicit operator
 * review and activation (never automatic activation). [INELIGIBLE] is recorded `INVALID` and refused.
 */
enum class BaselineQualityVerdict {
    ELIGIBLE,
    ELIGIBLE_WITH_WARNINGS,
    INELIGIBLE,
}

/**
 * Level 2 deterministic paired-slot exclusions derived EXCLUSIVELY from acquisition integrity telemetry:
 *  - late USB callback second bins (> 30.0 ms) on either receiver;
 *  - missed/failed retunes or frequency readback mismatches on either receiver;
 *  - clock-bracket violations on either receiver;
 *  - unlocked PLL observations on either receiver.
 *
 * Exclusions NEVER inspect RF power, noise floor, channel occupancy, environmental instability (spread),
 * or voice-activity classifications. Original evidence files remain untouched.
 */
object BesAcquisitionExclusions {
    const val LATE_GAP_THRESHOLD_MS = 30.0
    val ROLES = listOf("RX-A", "RX-B")

    data class TimelineRowAcq(
        val slot: Long,
        val status: String,
        val plannedHz: Long,
        val readbackHz: Long?,
        val tRequestNs: Long?,
        val clockBracketOk: Boolean?,
        val pllStatus: String?,
    )

    data class Result(
        /** Paired slot ID -> sorted list of acquisition-only exclusion reasons. */
        val excludedSlots: Map<Long, List<String>>,
        /** Role -> sorted list of per-second bin indices with late callbacks (> 30 ms). */
        val lateSecondsByRole: Map<String, List<Int>>,
        /** Role -> total per-second bins observed in delivery_timing.per_second. */
        val totalSecondsByRole: Map<String, Int>,
        /** Role -> maximum consecutive missed/failed scored slots (slot >= 1). */
        val maxConsecutiveMissedOrFailed: Map<String, Int>,
        /** Whether per-second delivery timing was present for both receivers. */
        val perSecondTelemetryComplete: Boolean,
    ) {
        val excludedSlotCount: Int get() = excludedSlots.size
        fun toMap(plannedScoredSlots: Int? = null): Map<String, Any?> {
            val frac = if (plannedScoredSlots != null && plannedScoredSlots > 0)
                Stats.r3(excludedSlots.size.toDouble() / plannedScoredSlots) else null
            return linkedMapOf(
                "schema" to "deltabox.bes_acquisition_exclusions/1",
                "basis" to "acquisition_integrity_telemetry_only",
                "excluded_slot_count" to excludedSlots.size,
                "planned_scored_slots" to plannedScoredSlots,
                "excluded_slot_fraction" to frac,
                "late_seconds_by_role" to lateSecondsByRole,
                "late_second_exclusions_applied" to perSecondTelemetryComplete,
                "excluded_slots" to excludedSlots.toSortedMap().mapKeys { it.key.toString() },
                "note" to "Exclusions depend exclusively on acquisition integrity telemetry (USB callback timing, retune status, clock brackets, PLL lock), never RF power, noise floor, occupancy, environmental instability or VAD.",
            )
        }
    }

    /** Extract sorted late-second indices (> 30 ms) and total seconds count from one receiver's manifest section. */
    fun extractLateSeconds(receiverSection: Map<*, *>?): Pair<List<Int>, Int>? {
        val dt = receiverSection?.get("delivery_timing") as? Map<*, *> ?: return null
        val ps = dt["per_second"] as? Map<*, *> ?: return null
        val cols = (ps["columns"] as? List<*>)?.map { it.toString() } ?: return null
        val rows = ps["rows"] as? List<*> ?: return null
        if (rows.isEmpty()) return null
        val lateIdx = cols.indexOf("late")
        val maxGapIdx = cols.indexOf("max_gap_ms")
        if (lateIdx < 0 && maxGapIdx < 0) return null
        val lateSecs = ArrayList<Int>()
        for ((k, raw) in rows.withIndex()) {
            val row = raw as? List<*> ?: continue
            val lateCount = if (lateIdx in row.indices) (row[lateIdx] as? Number)?.toLong() ?: 0L else 0L
            val maxGap = if (maxGapIdx in row.indices) (row[maxGapIdx] as? Number)?.toDouble() ?: 0.0 else 0.0
            if (lateCount > 0L || maxGap > LATE_GAP_THRESHOLD_MS) lateSecs += k
        }
        return lateSecs to rows.size
    }

    /** Compute max consecutive missed/failed scored slots (slot >= 1) from timeline rows. */
    fun maxConsecutiveMissedOrFailed(rows: List<TimelineRowAcq>): Int {
        val scored = rows.filter { it.slot >= 1L && it.status != "CANCELLED" }.sortedBy { it.slot }
        var cur = 0
        var best = 0
        var prevSlot = -2L
        for (r in scored) {
            val bad = r.status == "MISSED_DEADLINE" || r.status == "RETUNE_FAILED" ||
                (r.status == "OK" && r.readbackHz != null && r.readbackHz != r.plannedHz)
            if (bad) {
                cur = if (r.slot == prevSlot + 1L) cur + 1 else 1
                if (cur > best) best = cur
                prevSlot = r.slot
            } else {
                cur = 0
                prevSlot = -2L
            }
        }
        return best
    }

    /** Compute deterministic Level 2 paired-slot exclusions from receiver sections and timelines. */
    fun compute(
        receivers: Map<String, Map<*, *>>,
        timelines: Map<String, List<TimelineRowAcq>>,
    ): Result {
        val reasons = linkedMapOf<Long, LinkedHashSet<String>>()
        val lateByRole = linkedMapOf<String, List<Int>>()
        val totalByRole = linkedMapOf<String, Int>()
        val maxCons = linkedMapOf<String, Int>()
        var allPerSec = true

        for (role in ROLES) {
            val rec = receivers[role]
            val stats = rec?.get("stats") as? Map<*, *>
            val firstNs = (stats?.get("first_callback_ns") as? Number)?.toLong()
            val lastNs = (stats?.get("last_callback_ns") as? Number)?.toLong()
            val extracted = extractLateSeconds(rec)
            if (extracted == null || firstNs == null) {
                allPerSec = false
                lateByRole[role] = emptyList()
                totalByRole[role] = 0
            } else {
                lateByRole[role] = extracted.first
                totalByRole[role] = extracted.second
            }

            val rows = timelines[role].orEmpty().filter { it.status != "CANCELLED" }.sortedBy { it.slot }
            maxCons[role] = maxConsecutiveMissedOrFailed(rows)

            // 1. Slot-level acquisition defects (retune failed, missed deadline, readback mismatch, clock bracket, PLL)
            for (r in rows) {
                if (r.slot <= 0L || r.status == "INITIAL") continue
                when {
                    r.status == "MISSED_DEADLINE" -> reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: missed_slot"
                    r.status == "RETUNE_FAILED" -> reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: retune_failed"
                    r.status == "OK" && r.readbackHz != null && r.readbackHz != r.plannedHz ->
                        reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: readback_mismatch"
                }
                if (r.clockBracketOk == false) {
                    reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: clock_bracket_violation"
                }
                if (r.pllStatus == "NOT_LOCKED") {
                    reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: pll_not_locked"
                }
            }

            // 2. Late-second bin overlaps: conservatively exclude EVERY slot overlapping [first + k*1s, first + (k+1)*1s)
            val lateSecs = lateByRole.getValue(role)
            if (lateSecs.isNotEmpty() && firstNs != null) {
                val executed = rows.filter { it.tRequestNs != null }.sortedBy { it.slot }
                for (k in lateSecs) {
                    val tLo = firstNs + k.toLong() * 1_000_000_000L
                    val tHi = firstNs + (k.toLong() + 1L) * 1_000_000_000L
                    for ((i, r) in executed.withIndex()) {
                        if (r.slot <= 0L) continue
                        val sLo = r.tRequestNs ?: continue
                        val sHi = if (i + 1 < executed.size) (executed[i + 1].tRequestNs ?: (lastNs ?: sLo))
                            else (lastNs ?: (sLo + 1L))
                        if (sLo < tHi && sHi > tLo) {
                            reasons.getOrPut(r.slot) { LinkedHashSet() } += "$role: late_callback_second_$k (> 30.0 ms)"
                        }
                    }
                }
            }
        }

        return Result(
            excludedSlots = reasons.toSortedMap().mapValues { it.value.toList().sorted() },
            lateSecondsByRole = lateByRole,
            totalSecondsByRole = totalByRole,
            maxConsecutiveMissedOrFailed = maxCons,
            perSecondTelemetryComplete = allPerSec,
        )
    }

    /** Convenience adapter from canonical JSON timeline row maps (used by Python/Kotlin parity & offline reassessment). */
    fun fromTimelineMaps(rows: List<Map<String, Any?>>): List<TimelineRowAcq> = rows.mapNotNull { r ->
        val slot = (r["slot"] as? Number)?.toLong() ?: return@mapNotNull null
        val st = (r["status"] as? Enum<*>)?.name ?: r["status"]?.toString() ?: return@mapNotNull null
        val planned = (r["planned_hz"] as? Number)?.toLong() ?: 0L
        val rb = (r["readback_hz"] as? Number)?.toLong()
        val tReq = (r["t_request_ns"] as? Number)?.toLong()
        val clk = r["clock_bracket_ok"] as? Boolean
        val pll = (r["pll"] as? Map<*, *>)?.get("status")?.toString()
        TimelineRowAcq(slot, st, planned, rb, tReq, clk, pll)
    }

    /** True iff every incomplete block sits strictly at the leading or trailing boundary (zero interior incomplete blocks). */
    fun incompleteBlocksTrailingOnly(blocks: List<BlockLite>, reportedIncomplete: Long): Boolean {
        if (reportedIncomplete == 0L) return true
        val sorted = blocks.sortedBy { it.from }
        val incompleteIndices = sorted.withIndex().filter { !it.value.complete }.map { it.index }
        if (incompleteIndices.size.toLong() != reportedIncomplete) return false
        val firstComplete = sorted.indexOfFirst { it.complete }
        val lastComplete = sorted.indexOfLast { it.complete }
        if (firstComplete < 0) return false
        return incompleteIndices.all { it < firstComplete || it > lastComplete }
    }
}

/**
 * Phase 2.2 four-level BES quality gate (`deltabox.baseline_gate/4`).
 *
 * Preserves [BaselineGate] (`deltabox.baseline_gate/3`) unchanged for historical compatibility, while separating:
 *  - Level 1 (Session Integrity): seal, provenance, clock, recording, zero actual sample loss, DSP input integrity,
 *    aggregate sync/timing distributions, and provisional bounded hard limits on localized timing/retune imperfections.
 *    Missing or inadequate telemetry NEVER silently qualifies for relaxed acceptance.
 *  - Level 2 (Measurement Validity): deterministic paired-slot exclusions strictly from acquisition telemetry.
 *  - Level 3 (Frequency Sufficiency): BES v2 thresholds retained (min 5 valid visits/RX, 3 shared, 3 blocks/slot),
 *    per-frequency coverage metadata distinguishing coverage from calibrated confidence.
 *  - Level 4 (Baseline Eligibility): [BaselineQualityVerdict.ELIGIBLE], [BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS],
 *    or [BaselineQualityVerdict.INELIGIBLE]; <= 5% INSUFFICIENT frequencies; <= 2% combined excluded scored slots;
 *    speaker AudioTrack playback decoupled from RF eligibility (reported as warning only).
 */
object BaselineGateV4 {
    const val VERSION = "deltabox.baseline_gate/4"
    val ROLES = listOf("RX-A", "RX-B")

    // Provisional Level 1 / Level 4 hard limits (Phase 2.2 BES Quality Gate Audit)
    const val LATE_GAP_MS = 30.0
    const val MAX_CALLBACK_GAP_MS = 80.0
    const val MAX_LATE_SECOND_FRACTION = 0.02
    const val MAX_COMBINED_MISSED_FAILED_FRACTION = 0.01
    const val MAX_CONSECUTIVE_MISSED_FAILED = 2
    const val MAX_TRAILING_INCOMPLETE_BLOCKS = 2L
    const val MAX_INSUFFICIENT_FREQ_FRACTION = 0.05
    const val MAX_EXCLUDED_SLOT_FRACTION = 0.02

    data class Assessment(
        val gate: String,
        val verdict: BaselineQualityVerdict,
        val level1Failures: List<String>,
        val level4Failures: List<String>,
        val reasons: List<String>,
        val warnings: List<String>,
        val excludedSlots: Map<Long, List<String>>,
        val excludedSlotCount: Int,
        val plannedScoredSlots: Int,
        val excludedSlotFraction: Double,
        val coverageSummary: Map<String, Any?>,
        val speakerPlaybackWarning: String?,
    ) {
        val eligible: Boolean get() = verdict != BaselineQualityVerdict.INELIGIBLE

        fun toMap(): Map<String, Any?> = linkedMapOf(
            "gate" to gate,
            "verdict" to verdict.name,
            "eligible" to eligible,
            "level1_failures" to level1Failures,
            "level4_failures" to level4Failures,
            "reasons" to reasons,
            "warnings" to warnings,
            "excluded_slot_count" to excludedSlotCount,
            "planned_scored_slots" to plannedScoredSlots,
            "excluded_slot_fraction" to Stats.r3(excludedSlotFraction),
            "excluded_slots" to excludedSlots.toSortedMap().mapKeys { it.key.toString() },
            "coverage_summary" to coverageSummary,
            "speaker_playback_warning" to speakerPlaybackWarning,
        )
    }

    private fun hasConsecutive(sortedInts: List<Int>): Boolean {
        for (i in 1 until sortedInts.size) {
            if (sortedInts[i] == sortedInts[i - 1] + 1) return true
        }
        return false
    }

    @Suppress("UNCHECKED_CAST")
    fun evaluate(
        inMemory: Map<String, Any?>,
        modelIn: Map<String, Any?>?,
        timelines: Map<String, List<Map<String, Any?>>>? = null,
    ): Assessment {
        val l1 = ArrayList<String>()
        val l4 = ArrayList<String>()
        val warnings = ArrayList<String>()

        if (modelIn == null) {
            return Assessment(
                gate = VERSION, verdict = BaselineQualityVerdict.INELIGIBLE,
                level1Failures = listOf("no baseline model was produced"), level4Failures = emptyList(),
                reasons = listOf("no baseline model was produced"), warnings = emptyList(),
                excludedSlots = emptyMap(), excludedSlotCount = 0, plannedScoredSlots = 0,
                excludedSlotFraction = 0.0, coverageSummary = emptyMap(), speakerPlaybackWarning = null,
            )
        }

        val manifest = DualAcceptance.canonical(inMemory)
        val model = DualAcceptance.canonical(modelIn)
        fun d(x: Any?) = (x as? Number)?.toDouble()
        fun l(x: Any?) = (x as? Number)?.toLong()
        fun map(x: Any?) = (x as? Map<*, *>).orEmpty()

        // ---------------- Level 1: Provenance, session state, protocol, fingerprint ----------------
        if (manifest["seal_sha256"] == null) l1 += "session not sealed"
        if (manifest["simulated"] != false) l1 += "simulated session (simulated=${manifest["simulated"]}): never a baseline"
        if (DualAcceptance.statusOf(manifest) != M2Status.COMPLETE || manifest["aborted"] == true) {
            l1 += "acquisition ${manifest["status"]}: ${manifest["incomplete_reasons"]}"
        }
        val losses = map(manifest["loss_accounting"])
        if ("audio_history_expiration" in losses || (l(map(manifest["host"])["app_version_code"]) ?: 0L) >= 35L) {
            val audio = map(losses["audio_history_expiration"])
            for (role in ROLES) {
                val counts = map(audio[role])
                if (listOf("segments", "samples", "duration_ns").any { d(counts[it]) != 0.0 }) {
                    l1 += "$role audio history expiration loss or invalid accounting: $counts"
                }
            }
        }
        val an = map(manifest["analysis"])
        if (an["purpose"] != Purpose.BASELINE.name) l1 += "not a BASELINE session"
        if (an.isNotEmpty() && an["fingerprint"].toString() != model["fingerprint"].toString()) {
            l1 += "model fingerprint differs from the session's"
        }
        if (!Bes.isSupportedBaseline(model)) {
            l1 += "unsupported baseline schema/rules ${model["schema"]} ${map(model["rules"])["version"]}"
        }
        if (map(manifest["clock"])["consistent"] != true) l1 += "clock domains inconsistent"

        val dwell = (map(model["fingerprint"])["dwell_ms"] as? Number)?.toInt()
        val proto = DualAcceptance.protocolOf(manifest)
        if (dwell == null || dwell <= 0) {
            l1 += "model fingerprint has no plan dwell"
        }
        if (proto == null) {
            l1 += "protocol definition ${map(manifest["protocol"])["definition_sha256"]} is not registered: no criteria can be applied"
        }

        val cfg = map(manifest["config"])
        val files = map(manifest["files"])
        val rxm = map(manifest["receivers"])
        val sweep = map(manifest["sweep"])
        val dual = map(manifest["dual"])
        val blockSamples = l(cfg["block_samples"]) ?: 0L
        val streamMs = l(cfg["stream_ms"])
        val besAcq = map(manifest["bes_acquisition"])
        val isContinuousMode = besAcq["duration_mode"] == BesDurationMode.CONTINUOUS.name
        val slotsIssued = l(dual["slots_issued"])
        val slotsAnalysed = l(dual["slots_analysed"])
        if (isContinuousMode) {
            val termKind = besAcq["termination_kind"]?.toString()
            if (termKind != null && termKind != BesTerminationKind.CONTINUOUS_OPERATOR_STOP.name) {
                l1 += "continuous BES termination_kind=$termKind is not intentional operator stop"
            }
            if (slotsIssued == null || slotsIssued <= 0L) {
                l1 += "continuous BES missing positive dual.slots_issued telemetry (cannot evaluate against 2 h cap)"
            } else if (slotsAnalysed == null || slotsAnalysed != slotsIssued) {
                l1 += "continuous BES dual.slots_analysed ($slotsAnalysed) != dual.slots_issued ($slotsIssued)"
            }
        }
        val plannedScoredSlots = when {
            isContinuousMode -> if (slotsIssued != null && slotsIssued > 0L) slotsIssued.toInt() else 0
            streamMs != null && dwell != null && dwell > 0 -> max(1, (streamMs / dwell).toInt() - 1)
            (slotsAnalysed ?: 0L) > 0L -> slotsAnalysed!!.toInt()
            else -> 0
        }

        var anyLateCallback = false
        var speakerWarning: String? = null

        if (proto != null && dwell != null && dwell > 0) {
            val crit = map(proto.definition["criteria"])
            val u = map(crit["unchanged"])
            val p = map(crit["proposed"])

            for (role in ROLES) {
                val r = map(rxm[role])
                val s = map(r["stats"])
                val rec = map(r["recording"])
                val sw = map(sweep[role])

                // Strict zero actual sample loss & stream integrity
                val ratio = d(map(r["derived"])["delivered_over_expected"])
                if (ratio == null || ratio < d(u["min_delivered_ratio"])!!) {
                    l1 += "acquisition criterion $role: delivered_over_expected_ge_0.999" + (ratio?.let { " ($it)" } ?: "")
                }
                val drops = l(s["drop_chunks"])
                if (drops != 0L) l1 += "acquisition criterion $role: no_ring_drops" + (drops?.let { " ($it)" } ?: "")
                val xferLost = l(s["xfer_lost"])
                val subFail = l(s["submit_failures"])
                if (xferLost != 0L || subFail != 0L) l1 += "acquisition criterion $role: no_usb_transfer_loss"
                if (!(rec["complete"] == true && rec["verified"] == true && rec["sha256"] != null &&
                        map(files[rec["file"]])["sha256"] == rec["sha256"])) {
                    l1 += "acquisition criterion $role: recording_complete_and_verified"
                }
                if (!(r["stopped"] == true && r["closed"] == true && s["state_name"] == "STOPPED")) {
                    l1 += "acquisition criterion $role: clean_stop"
                }
                if (l(sw["monitor_input_chunks_dropped"]) != 0L) {
                    l1 += "acquisition criterion $role: no_monitor_input_loss"
                }

                // Aggregate sweep & block health
                val spanS = d(map(r["derived"])["callback_span_s_phone_clock"]) ?: 0.0
                val allowed = max(1L, (spanS * 1000 / dwell).toLong() - 1)
                val accepted = l(s["bytes_accepted"]) ?: 0L
                val bAllowed = max(1L, if (blockSamples > 0) accepted / (2 * blockSamples) else 0L)
                val executed = l(sw["slots_executed"])
                if (executed == null || executed < d(u["min_slot_fraction"])!! * allowed) {
                    l1 += "acquisition criterion $role: slots_executed_ge_95pct"
                }
                val lateP99 = d(sw["request_lateness_ms_p99"])
                if (lateP99 == null || lateP99 > d(u["max_lateness_ms_p99"])!!) {
                    l1 += "acquisition criterion $role: request_lateness_p99_le_20ms" + (lateP99?.let { " ($it)" } ?: "")
                }
                val validBytes = l(sw["valid_attributed_bytes"]) ?: 0L
                if ((if (accepted > 0) validBytes.toDouble() / accepted else 0.0) < d(u["min_valid_fraction"])!!) {
                    l1 += "acquisition criterion $role: valid_attributed_fraction_ge_0.30"
                }
                if ((l(sw["blocks_complete"]) ?: 0L) < d(u["min_block_fraction"])!! * bAllowed) {
                    l1 += "acquisition criterion $role: complete_blocks_ge_98pct"
                }

                // Provisional Level 1: Trailing/boundary incomplete blocks (<= 2, demonstrably trailing/boundary)
                val incBlocks = l(sw["blocks_incomplete"])
                if (incBlocks == null) {
                    l1 += "acquisition criterion $role: missing blocks_incomplete telemetry"
                } else if (incBlocks > MAX_TRAILING_INCOMPLETE_BLOCKS) {
                    l1 += "acquisition criterion $role: blocks_incomplete ($incBlocks) exceeds limit $MAX_TRAILING_INCOMPLETE_BLOCKS"
                } else if (incBlocks > 0L) {
                    val trailingOnly = sw["blocks_incomplete_trailing_only"] as? Boolean
                    if (trailingOnly != true) {
                        l1 += "acquisition criterion $role: $incBlocks incomplete block(s) not demonstrably trailing/boundary"
                    } else {
                        warnings += "$role: $incBlocks trailing/boundary incomplete block(s) explicitly excluded"
                    }
                }

                // Provisional Level 1: Combined missed/failed slots (<= 1% and max consecutive <= 2), and at most 1 trailing cancelled slot
                val cancelled = l(sw["slots_cancelled"]) ?: 0L
                if (cancelled > 1L) {
                    l1 += "acquisition criterion $role: slots_cancelled ($cancelled) exceeds trailing-stop limit 1"
                }
                val missed = l(sw["slots_missed"])
                val failed = l(sw["slots_failed"])
                if (missed == null || failed == null) {
                    l1 += "acquisition criterion $role: missing slots_missed/slots_failed telemetry"
                } else {
                    val combined = missed + failed
                    if (combined > 0L) {
                        if (plannedScoredSlots <= 0) {
                            l1 += "acquisition criterion $role: cannot evaluate missed/failed fraction without planned_scored_slots"
                        } else if (combined.toDouble() / plannedScoredSlots > MAX_COMBINED_MISSED_FAILED_FRACTION) {
                            l1 += "acquisition criterion $role: combined missed/failed slots ($combined/$plannedScoredSlots) exceeds 1%"
                        }
                        val maxConsFromManifest = (sw["max_consecutive_missed_or_failed"] as? Number)?.toInt()
                        val maxConsFromTl = timelines?.get(role)?.let { BesAcquisitionExclusions.maxConsecutiveMissedOrFailed(BesAcquisitionExclusions.fromTimelineMaps(it)) }
                        val maxCons = maxConsFromTl ?: maxConsFromManifest ?: if (combined <= MAX_CONSECUTIVE_MISSED_FAILED) combined.toInt() else null
                        if (maxCons == null) {
                            l1 += "acquisition criterion $role: inadequate telemetry to verify max consecutive missed/failed slots <= $MAX_CONSECUTIVE_MISSED_FAILED (combined=$combined)"
                        } else if (maxCons > MAX_CONSECUTIVE_MISSED_FAILED) {
                            l1 += "acquisition criterion $role: max consecutive missed/failed slots ($maxCons) exceeds $MAX_CONSECUTIVE_MISSED_FAILED"
                        } else {
                            warnings += "$role: $combined localized missed/failed slot(s) (missed=$missed, failed=$failed, max_consecutive=$maxCons) excluded"
                        }
                    }
                }

                // Provisional Level 1: Per-second telemetry overflow (Phase 4F.3 Option B: fail closed if overflowed)
                val secOverflowMeta = map(map(r["delivery_timing"])["per_second_overflow"])
                if (secOverflowMeta["overflow"] == true) {
                    l1 += "acquisition criterion $role: per_second delivery telemetry overflowed capacity " +
                        "${secOverflowMeta["capacity"]} (max_second_index=${secOverflowMeta["max_second_index"]}, " +
                        "overflow_callbacks=${secOverflowMeta["callbacks"]}, overflow_late=${secOverflowMeta["late"]})"
                }

                // Provisional Level 1: Callback gap (<= 30 ms clean; 30..80 ms requires complete per-second telemetry, <= 2% late seconds, no consecutive late seconds)
                val gapNs = l(s["max_callback_gap_ns"])
                if (gapNs == null) {
                    l1 += "acquisition criterion $role: missing max_callback_gap_ns telemetry"
                } else {
                    val gapMs = gapNs.toDouble() / 1e6
                    if (gapMs > MAX_CALLBACK_GAP_MS) {
                        l1 += "acquisition criterion $role: max_callback_gap_le_80ms (${"%.3f".format(gapMs)} ms)"
                    } else if (gapMs > LATE_GAP_MS) {
                        anyLateCallback = true
                        val extracted = BesAcquisitionExclusions.extractLateSeconds(r)
                        val firstNs = l(s["first_callback_ns"])
                        val lateEvMeta = map(map(r["delivery_timing"])["late_callback_events"])
                        val overflow = lateEvMeta["overflow"] == true
                        if (extracted == null || firstNs == null) {
                            l1 += "acquisition criterion $role: max_callback_gap (${"%.3f".format(gapMs)} ms > 30 ms) lacks delivery_timing.per_second telemetry for localized exclusion"
                        } else {
                            val (lateSecs, totalSecs) = extracted
                            if (lateSecs.isEmpty()) {
                                l1 += "acquisition criterion $role: max_callback_gap (${"%.3f".format(gapMs)} ms > 30 ms) inconsistent with 0 late seconds in delivery_timing"
                            } else {
                                if (overflow) {
                                    l1 += "acquisition criterion $role: late_callback_events telemetry overflow (${lateEvMeta["total_observed"]} observed > capacity ${lateEvMeta["capacity"]})"
                                }
                                val frac = lateSecs.size.toDouble() / totalSecs
                                if (frac > MAX_LATE_SECOND_FRACTION) {
                                    l1 += "acquisition criterion $role: late-second fraction ${lateSecs.size}/$totalSecs (${"%.2f".format(frac * 100)}%) exceeds 2%"
                                }
                                if (hasConsecutive(lateSecs)) {
                                    l1 += "acquisition criterion $role: consecutive late seconds detected ($lateSecs)"
                                }
                                if (frac <= MAX_LATE_SECOND_FRACTION && !hasConsecutive(lateSecs) && !overflow) {
                                    warnings += "$role: localized callback gap ${"%.3f".format(gapMs)} ms in ${lateSecs.size}/$totalSecs s (sec $lateSecs); overlapping slots excluded"
                                }
                            }
                        }
                    }
                }
            }

            // Dual synchronisation (strict)
            val analysed = map(manifest["clock"])["consistent"] == true && manifest["aborted"] != true && (l(dual["slots_analysed"]) ?: 0L) > 0L
            val reqSkew = d(map(dual["request_skew_ms"])["abs_p99"])
            val ackSkew = d(map(dual["completion_skew_ms"])["abs_p99"])
            val sharedFrac = d(dual["shared_valid_fraction"])
            val ovP50 = d(dual["overlap_ms_p50"])
            if (!(analysed && reqSkew != null && reqSkew <= d(p["max_request_skew_ms_p99"])!!)) {
                l1 += "acquisition criterion synchronisation: request_skew_abs_p99_le_5ms" + (reqSkew?.let { " ($it)" } ?: "")
            }
            if (!(analysed && ackSkew != null && ackSkew <= d(p["max_completion_skew_ms_p99"])!!)) {
                l1 += "acquisition criterion synchronisation: completion_skew_abs_p99_le_15ms" + (ackSkew?.let { " ($it)" } ?: "")
            }
            if (!(analysed && sharedFrac != null && sharedFrac >= d(p["min_shared_slot_fraction"])!!)) {
                l1 += "acquisition criterion synchronisation: shared_valid_slots_ge_90pct" + (sharedFrac?.let { " ($it)" } ?: "")
            }
            if (!(analysed && ovP50 != null && ovP50 >= d(p["min_median_overlap_ms"])!!)) {
                l1 += "acquisition criterion synchronisation: median_overlap_ge_80ms" + (ovP50?.let { " ($it)" } ?: "")
            }

            // Audio DSP integrity (strict, per recorded receiver) vs. Speaker AudioTrack playback (decoupled -> warning only!)
            val au = map(manifest["audio"])
            if (l(au["input_chunks_dropped"]) != 0L) {
                l1 += "acquisition criterion audio: no_dsp_input_loss"
            }
            val dualAudio = map(manifest["dual_audio"])
            if (dualAudio.isNotEmpty()) {
                val rxB = map(map(dualAudio["receivers"])["RX-B"])
                if (l(rxB["input_chunks_dropped"]) != 0L) {
                    l1 += "acquisition criterion audio RX-B: no_dsp_input_loss"
                }
            }
            val produced = l(au["samples_produced"]) ?: 0L
            val written = l(au["samples_written"]) ?: 0L
            val minAudioFrac = d(u["min_audio_written_fraction"])!!
            if (produced <= 0L || written.toDouble() < minAudioFrac * produced.toDouble()) {
                val pctStr = if (produced > 0L) "%.1f%%".format(100.0 * written / produced) else "0.0%"
                speakerWarning = "speaker playback warning: AudioTrack wrote $written/$produced samples ($pctStr < ${(minAudioFrac * 100).toInt()}%); recorded audio, VAD and BES RF eligibility unaffected"
                warnings += speakerWarning!!
            }

            // DSP throughput preflight (strict)
            val dp = map(map(manifest["dsp"])["throughput_preflight"])
            val need = d(u["dsp_required_x_realtime"])!!
            if (!(dp["passed"] == true && d(dp["required_x_realtime"]) == need &&
                    minOf(d(dp["monitor_x_realtime"]) ?: 0.0, d(dp["fm_x_realtime"]) ?: 0.0) >= need)) {
                l1 += "acquisition criterion dsp: preflight_passed_both_monitors_and_fm"
            }
        }

        // ---------------- Level 2 & Level 4: Exclusions & Per-Frequency Coverage ----------------
        val exclMapFromModel = linkedMapOf<Long, List<String>>()
        val modelExcl = map(model["acquisition_exclusions"])
        (modelExcl["excluded_slots"] as? Map<*, *>)?.forEach { (k, v) ->
            val slot = k?.toString()?.toLongOrNull() ?: return@forEach
            val rs = (v as? List<*>)?.map { it.toString() } ?: emptyList()
            exclMapFromModel[slot] = rs
        }
        val computedExcl = timelines?.let { tl ->
            val rxMaps = ROLES.associateWith { map(rxm[it]) }
            val acqTl = ROLES.associateWith { BesAcquisitionExclusions.fromTimelineMaps(tl[it].orEmpty()) }
            BesAcquisitionExclusions.compute(rxMaps, acqTl)
        }
        val effectiveExcl: Map<Long, List<String>> = when {
            exclMapFromModel.isNotEmpty() -> exclMapFromModel
            computedExcl != null -> computedExcl.excludedSlots
            else -> emptyMap()
        }
        // Guard: if any receiver had a >30 ms callback gap, the model MUST actually have applied Level 2 late-second exclusions
        if (anyLateCallback) {
            val appliedFlag = modelExcl["late_second_exclusions_applied"] == true
            val hasLateReason = effectiveExcl.values.any { rs -> rs.any { "late_callback_second_" in it } }
            val coversComputed = computedExcl == null || exclMapFromModel.keys.containsAll(computedExcl.excludedSlots.keys)
            if (!appliedFlag || !coversComputed || (!hasLateReason && (computedExcl == null || computedExcl.excludedSlots.isNotEmpty()))) {
                l4 += "late-callback (> 30 ms) session model lacks verified Level 2 late-second slot exclusions"
            }
        }

        val exclCount = effectiveExcl.size
        val exclFrac = if (plannedScoredSlots > 0) exclCount.toDouble() / plannedScoredSlots else 0.0
        if (plannedScoredSlots > 0 && exclFrac > MAX_EXCLUDED_SLOT_FRACTION) {
            l4 += "excluded scored slots $exclCount/$plannedScoredSlots (${"%.2f".format(exclFrac * 100)}%) exceeds 2% cap"
        }

        val freqs = (model["frequencies"] as? List<*>) ?: emptyList<Any?>()
        val freqCount = freqs.size
        val insufficient = ((model["class_counts"] as? Map<*, *>)?.get("INSUFFICIENT") as? Number)?.toInt() ?: freqCount
        val insuffFrac = if (freqCount > 0) insufficient.toDouble() / freqCount else 1.0
        if (freqCount == 0 || insuffFrac > MAX_INSUFFICIENT_FREQ_FRACTION) {
            l4 += "coverage: $insufficient/$freqCount frequencies INSUFFICIENT (allowed ${(MAX_INSUFFICIENT_FREQ_FRACTION * 100).toInt()} %)"
        } else if (insufficient > 0) {
            warnings += "partial frequency coverage: $insufficient/$freqCount frequencies INSUFFICIENT (VPR refuses conclusions on INSUFFICIENT channels)"
        }

        val fullCov = freqs.count { ((it as? Map<*, *>)?.get("coverage") as? Map<*, *>)?.get("coverage_label") == "FULL" }
        val reducedCov = freqs.count { ((it as? Map<*, *>)?.get("coverage") as? Map<*, *>)?.get("coverage_label") == "REDUCED" }
        val coverageSummary = linkedMapOf<String, Any?>(
            "frequencies_total" to freqCount,
            "full" to if (fullCov + reducedCov + insufficient == freqCount) fullCov else (freqCount - insufficient),
            "reduced" to reducedCov,
            "insufficient" to insufficient,
            "insufficient_fraction" to Stats.r3(insuffFrac),
            "excluded_slots_total" to exclCount,
            "planned_scored_slots" to plannedScoredSlots,
            "excluded_slot_fraction" to Stats.r3(exclFrac),
        )

        val allReasons = l1 + l4
        val verdict = when {
            allReasons.isNotEmpty() -> BaselineQualityVerdict.INELIGIBLE
            warnings.isNotEmpty() || exclCount > 0 || insufficient > 0 -> BaselineQualityVerdict.ELIGIBLE_WITH_WARNINGS
            else -> BaselineQualityVerdict.ELIGIBLE
        }

        return Assessment(
            gate = VERSION,
            verdict = verdict,
            level1Failures = l1,
            level4Failures = l4,
            reasons = allReasons,
            warnings = warnings,
            excludedSlots = effectiveExcl,
            excludedSlotCount = exclCount,
            plannedScoredSlots = plannedScoredSlots,
            excludedSlotFraction = exclFrac,
            coverageSummary = coverageSummary,
            speakerPlaybackWarning = speakerWarning,
        )
    }
}
