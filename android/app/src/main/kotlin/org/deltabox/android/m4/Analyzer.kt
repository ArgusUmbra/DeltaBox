package org.deltabox.android.m4

import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualPlan
import org.deltabox.android.m3.DualSlot
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.record.Json
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.hex
import java.security.MessageDigest
import java.time.Instant

/**
 * The M4 analysis layer of one synchronised dual-sweep session, run AFTER both streams and all consumers have stopped,
 * from the session's own evidence (timelines, blocks, dual slots, RX-A audio and its VAD).  BASELINE sessions derive
 * the BES model; INVESTIGATION sessions run VPR against a baseline and write detector events and DCE candidates.
 */
object M4Analyzer {
    const val VERSION = "deltabox.m4_analysis/1"

    /** the configuration a baseline is valid for (any difference invalidates comparison, except the app version) */
    fun fingerprint(cfg: DualConfig, readback: Map<String, Any?>, setupLabel: String, appVersion: String?): Map<String, Any?> {
        fun tuner(role: String) = (readback[role] as? Map<*, *>)?.get("tuner_type")
        val fp = linkedMapOf<String, Any?>("sweep_sha256" to cfg.base.sweep.sha256, "dwell_ms" to cfg.base.sweep.dwellMs, "settle_ms" to cfg.base.sweep.settleMs,
            "sample_rate" to cfg.base.rate, "gain_tenth_db_rx_a" to cfg.base.gainTenthDbA, "gain_tenth_db_rx_b" to cfg.base.gainTenthDbB,
            "agc" to false, "usb_buf_len" to cfg.base.bufLen, "block_samples" to cfg.blockSamples, "fft_size" to cfg.base.fftSize,
            "exclusion_bytes" to cfg.exclusionBytes, "tuner_type_rx_a" to tuner("RX-A"), "tuner_type_rx_b" to tuner("RX-B"),
            "setup_label" to setupLabel, "app_version" to appVersion)
        // Explicit frequency sequences (non-ascending ordering or exclusions) must never match a legacy ascending baseline.
        cfg.sequenceHz?.let { seq ->
            fp["sequence_sha256"] = hex(MessageDigest.getInstance("SHA-256").digest(Json.write(seq).toByteArray()))
            fp["sequence_count"] = seq.size
        }
        return fp
    }

    /** returns the manifest's "analysis" section; writes the analysis files into [dir] */
    fun run(a: M4Analysis, runId: String, finished: Instant, cfg: DualConfig, plan: DualPlan, rows: Map<String, List<RxRowLite>>,
            blocks: Map<String, List<BlockLite>>, dual: List<DualSlot>, recorder: M4AudioRecorder?, fingerprint: Map<String, Any?>,
            files: Map<String, Any?>, dir: SessionDir,
            acquisitionExclusions: BesAcquisitionExclusions.Result? = null,
            actualScoredSlotsOverride: Int? = null,
            seal: (RecordingSink, String) -> Unit): Map<String, Any?> {
        val measures = rows.mapValues { (role, r) -> Bes.slotMeasures(r, blocks.getValue(role)) }
        val dualLite = dual.map { DualSlotLite(it.slot, it.plannedHz, it.sharedValid, it.invalidReason, it.aPowerDbfs, it.bPowerDbfs, it.powerDiffDb,
            it.overlapStartNs, it.overlapEndNs) }
        return runPrecomputed(a, runId, finished, cfg, plan, rows, measures, dualLite, recorder, fingerprint, files, dir,
            acquisitionExclusions, actualScoredSlotsOverride, seal)
    }

    /** Phase 4F.3 (0.12.4-p4f3): streaming-compatible M4 entry point consuming precomputed SlotMeasures and DualSlotLites. */
    fun runPrecomputed(a: M4Analysis, runId: String, finished: Instant, cfg: DualConfig, plan: DualPlan, rows: Map<String, List<RxRowLite>>,
                       measures: Map<String, List<SlotMeasure>>, dualLite: List<DualSlotLite>, recorder: M4AudioRecorder?,
                       fingerprint: Map<String, Any?>, files: Map<String, Any?>, dir: SessionDir,
                       acquisitionExclusions: BesAcquisitionExclusions.Result? = null,
                       actualScoredSlotsOverride: Int? = null,
                       seal: (RecordingSink, String) -> Unit): Map<String, Any?> {
        val sha = { n: String -> (files[n] as? Map<*, *>)?.get("sha256") as String? }
        val out = linkedMapOf<String, Any?>("version" to VERSION, "purpose" to a.purpose.name, "setup_label" to a.setupLabel,
            "fingerprint" to fingerprint, "slot_measures" to measures.mapValues { it.value.size },
            "vad" to recorder?.let {
                linkedMapOf<String, Any?>(
                    "rules" to Vad.RULES_VERSION,
                    "slots" to it.slotCount(),
                    "dropped_slots" to it.droppedSlots.get(),
                    "truncated_slots" to it.truncatedSlots.get(),
                    "classes" to (if (it.chunkLongSlots) it.windowClasses.entries.filter { kv -> kv.value.get() > 0L }.associate { kv -> kv.key.name to kv.value.get() }.toSortedMap()
                                  else it.slotClassCounts()),
                    "audio_samples" to it.totalSamples,
                ).apply {
                    if (it.chunkLongSlots) {
                        put("chunk_long_slots", true)
                        put("max_samples_per_window", it.maxVadSamples)
                        put("windows_analyzed", it.windowsAnalyzed.get())
                    }
                }
            })
        if (a.purpose == Purpose.BASELINE) {
            val exclMap = acquisitionExclusions?.excludedSlots.orEmpty()
            val exclIds = exclMap.keys
            val ab = dualLite.filter { it.sharedValid && it.powerDiffDb != null && it.slot !in exclIds }
                .groupBy({ it.hz }, { it.powerDiffDb!! })
            val src = linkedMapOf<String, Any?>()
            for (n in files.keys.sorted()) src[n] = sha(n)
            val plannedScored = actualScoredSlotsOverride ?: maxOf(0, plan.slots - 1)
            val plannedPerHz = (1..plannedScored).groupingBy { plan.frequencyOfSlot(it.toLong()) }.eachCount()
            val exclHzBySlot = exclIds.associateWith { plan.frequencyOfSlot(it) }
            val model = if (a.besRulesVersion == Bes.RULES_V2_VERSION)
                Bes.buildV2(
                    runId = runId, created = finished.toString(), frequencies = plan.sweep.channels,
                    measures = measures, abDiffs = ab, fingerprint = fingerprint, sourceFiles = src,
                    excludedSlots = exclMap, excludedHzBySlot = exclHzBySlot,
                    plannedVisitsPerHz = plannedPerHz, plannedScoredSlots = plannedScored,
                    exclusionsMeta = acquisitionExclusions?.toMap(plannedScored),
                )
            else Bes.build(runId, finished.toString(), plan.sweep.channels, measures, ab, fingerprint, src)
            SessionFiles.writeJson(dir, M4AudioRecorder.BASELINE_FILE, model)
            val bsha = Bes.sha256(model)
            a.produced = model to bsha                                   // a candidate only; promotion is gated after sealing
            out["baseline"] = linkedMapOf<String, Any?>("file" to M4AudioRecorder.BASELINE_FILE, "sha256" to bsha, "schema" to model["schema"],
                "rules_version" to (model["rules"] as? Map<*, *>)?.get("version"), "class_counts" to model["class_counts"]) +
                (model["coverage_summary"]?.let { mapOf("coverage_summary" to it) } ?: emptyMap()) +
                (if (exclIds.isNotEmpty()) mapOf("excluded_slot_count" to exclIds.size) else emptyMap())
            return out
        }
        // INVESTIGATION: compatibility, age and a measured floor screen, then VPR (match baseline's floor estimator version)
        val baseline = a.baseline
        val useV2Floor = Bes.isV2(baseline)
        val effMeasures = if (!useV2Floor) measures else measures.mapValues { (_, list) ->
            list.map { m -> m.copy(floorDb = m.robustFloorDb ?: Double.NaN, centerOverFloorDb = m.centerOverRobustFloorDb) }
        }
        val incompat = ArrayList<String>(); val warnings = ArrayList<String>()
        if (baseline != null) {
            incompat += Bes.incompatibilities(baseline, fingerprint)
            val ref = baseline["floor_reference_dbfs"] as? Map<*, *>
            for ((role, ms) in effMeasures) {
                val perHz = ms.groupBy { it.hz }.mapNotNull { Stats.median(it.value.map { m -> m.floorDb }.filter { it.isFinite() }) }
                val now = Stats.median(perHz); val then = (ref?.get(role) as? Number)?.toDouble()
                if (useV2Floor && ms.isNotEmpty() && now == null)
                    incompat += "$role session blocks lack robust_floor_dbfs required by ${Bes.SCHEMA_V2}"
                else if (now != null && then != null && kotlin.math.abs(now - then) > 3.0)
                    incompat += "$role noise floor moved %.1f dB from the baseline (antenna, gain or environment change?)".format(now - then)
            }
            val ageH = runCatching { (a.nowMs() - Instant.parse(baseline["created"] as String).toEpochMilli()) / 3.6e6 }.getOrNull()
            if (ageH == null || ageH > 24.0) warnings += "baseline age ${ageH?.let { "%.1f h".format(it) } ?: "unknown"} exceeds 24 h"
            out["baseline_age_hours"] = ageH
        }
        val results = Vpr.analyze(dualLite, effMeasures, recorder?.results ?: emptyMap(), baseline, incompat)
        val vprSink = RecordingSink(dir, M4AudioRecorder.VPR_FILE)
        results.forEach { SessionFiles.writeLine(vprSink, it.toMap()) }
        seal(vprSink, M4AudioRecorder.VPR_FILE)
        val events = results.map { r -> event(runId, r, cfg, rows, recorder, sha) }
        val evSink = RecordingSink(dir, M4AudioRecorder.EVENTS_FILE)
        events.forEach { SessionFiles.writeLine(evSink, it.toMap()) }
        seal(evSink, M4AudioRecorder.EVENTS_FILE)
        val cands = DeltaCorrelationEngine.combine(events)
        val cSink = RecordingSink(dir, M4AudioRecorder.CANDIDATES_FILE)
        cands.forEach { SessionFiles.writeLine(cSink, it.toMap()) }
        seal(cSink, M4AudioRecorder.CANDIDATES_FILE)
        // 010U: the calibration layer, after the unchanged vpr_rules/1 evaluation; its own files, never vpr_results.jsonl
        val histRows = a.baselineVadRows; val histExcl = VprCalibration.excludedSlots(baseline)
        val history = if (histRows == null || histExcl == null) null else VprCalibration.vadHistory(histRows, plan.sweep.channels, histExcl)
        val cal = VprCalibration.calibrate(dualLite, effMeasures, (recorder?.results ?: emptyMap()).mapValues { it.value.cls }, baseline, incompat,
            plan.sweep.channels, cfg.base.rate, history, results)
        a.lastCalibratedSlots = cal.slots
        val calSink = RecordingSink(dir, VprCalibration.FILE)
        cal.slots.forEach { SessionFiles.writeLine(calSink, it) }
        seal(calSink, VprCalibration.FILE)
        val gSink = RecordingSink(dir, VprCalibration.GROUPS_FILE)
        cal.groups.forEach { SessionFiles.writeLine(gSink, it) }
        seal(gSink, VprCalibration.GROUPS_FILE)
        out.putAll(mapOf("baseline_ref" to (baseline?.let { mapOf("baseline_id" to it["baseline_id"], "sha256" to a.baselineSha256) }),
            "incompatibilities" to incompat, "warnings" to warnings,
            "vpr" to mapOf("rules" to Vpr.RULES_VERSION, "slots" to results.size,
                "outcomes" to results.groupingBy { it.outcome }.eachCount().toSortedMap(),
                "differential" to results.count { it.differential }, "common_mode" to results.count { it.commonMode },
                "positive_slots" to results.filter { it.outcome == "POSITIVE" }.map { it.slot }),
            "vpr_calibration" to cal.summary + mapOf("rules" to VprCalibration.RULES, "audio_history_source" to a.historyNote,
                "audio_history_exclusions" to if (history == null) null else VprCalibration.exclusionSummary(histRows!!, histExcl!!)),
            "dce" to mapOf("version" to DeltaCorrelationEngine.VERSION, "candidates" to cands.size, "delta_index" to "DISABLED"),
            "detectors" to DetectorRegistry.DETECTORS))
        return out
    }

    private fun event(runId: String, r: VprResult, cfg: DualConfig, rows: Map<String, List<RxRowLite>>, rec: M4AudioRecorder?,
                      sha: (String) -> String?): DetectorEvent {
        val ev = ArrayList<EvidenceRef>()
        ev += EvidenceRef("dual_slots.jsonl", sha("dual_slots.jsonl"), mapOf("slot" to r.slot))
        for (role in listOf("RX-A", "RX-B")) {
            val exec = rows.getValue(role).filter { it.executed }.sortedBy { it.slot }
            val i = exec.indexOfFirst { it.slot == r.slot }
            if (i < 0 || !exec[i].tuned) continue
            val from = exec[i].validFrom; val to = if (i + 1 < exec.size) exec[i + 1].acceptedAtRequest else Long.MAX_VALUE
            val x = role.removePrefix("RX-")
            ev += EvidenceRef("blocks_$x.jsonl", sha("blocks_$x.jsonl"), mapOf("from_accepted" to from, "to_accepted" to if (to == Long.MAX_VALUE) null else to))
            val r0 = cfg.base.recordStartBytes; val r1 = r0 + cfg.base.recordBytes
            val lo = maxOf(from, r0); val hi = minOf(to, r1)
            ev += if (hi > lo) EvidenceRef("rx_$x.iq.u8", sha("rx_$x.iq.u8"), mapOf("file_offset" to lo - r0, "bytes" to hi - lo,
                "accepted_from" to lo, "accepted_to" to hi))
                  else EvidenceRef("rx_$x.iq.u8", sha("rx_$x.iq.u8"), mapOf("note" to "outside the recorded raw-IQ window; measured blocks only"))
        }
        rec?.sampleRanges?.get(r.slot)?.let { ev += EvidenceRef(M4AudioRecorder.AUDIO_FILE, sha(M4AudioRecorder.AUDIO_FILE),
            mapOf("sample_from" to it[0], "sample_to" to it[1])) }
        return DetectorEvent("vpr:$runId:${r.slot}", "VPR", Vpr.RULES_VERSION, "vpr_slot", r.outcome, r.hz, r.slot,
            r.measurements["overlap_start_ns"] as Long?, r.measurements["overlap_end_ns"] as Long?, r.toMap() - "measurements" + r.measurements,
            mapOf("block_time_ms" to cfg.base.bufLen * 1000.0 / (2 * cfg.base.rate), "attribution" to "by byte position, about one USB transfer",
                "clocks" to "independent receiver sample clocks; the shared window is estimated on the phone clock",
                "spread_floored" to r.spreadFloored, "scores" to "robust z against one baseline; not calibrated probabilities"),
            ev, listOf("rf:RX-A:slot:${r.slot}", "rf:RX-B:slot:${r.slot}", "audio:RX-A:slot:${r.slot}"), r.reasons)
    }
}
