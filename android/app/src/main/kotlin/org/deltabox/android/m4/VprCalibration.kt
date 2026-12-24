package org.deltabox.android.m4

import kotlin.math.abs
import kotlin.math.floor
import kotlin.math.max
import kotlin.math.sqrt

/**
 * The VPR calibration layer, deltabox.vpr_calibration/2 (Phase 010U; version 2: 4F.4A-M1).  Version 2 differs from
 * version 1 in one input only: baseline visits excluded for acquisition reasons no longer count as audio history.  Every
 * threshold is unchanged, and results recorded under version 1 are still verified under version 1.
 * The reference implementation, mirrored line by line, is scripts/m4_vpr_calibration.py; the verifier recomputes it.
 *
 * It is a separate, versioned layer applied AFTER the unchanged VPR slot evaluation ([Vpr], deltabox.vpr_rules/1).
 * - **Unchanged:** the M4-DS1 protocol, the BES model, vpr_results.jsonl and the detector events.
 * - **Added:** two files.
 *   - vpr_calibrated.jsonl: one explainable record per slot.
 *   - vpr_groups.jsonl: the adjacent-channel groups of one sweep pass.
 *
 * What it accounts for:
 * 1. **Per-frequency variation.**
 *    - Each baseline spread is raised to its 95 % upper confidence bound for the small sample.
 *    - The session's own frequency-wide variation is added in quadrature.
 *    - A change common to every frequency is removed.
 *    - K and the minimum change are those of vpr_rules/1.
 * 2. **Adjacent-channel correlation.**
 *    - Slot power is the whole 1.024 MHz capture.
 *    - An RF change whose channel centre did not change differentially lies elsewhere in that capture (SHARED_CAPTURE).
 *    - An RF change that matches a group wider than one capture footprint is BAND_WIDE.
 * 3. **Baseline speech history** (the baseline session's own VAD classes per frequency).
 * 4. **Persistence** across sweep visits. A single observation stays a candidate at LOW confidence.
 *
 * Every slot the uncalibrated test would flag stays a candidate: it is explained or kept, never dropped.  POSITIVE is
 * a candidate for review, never an identification.  PROVISIONAL engineering rules; the Delta Index stays DISABLED.
 */
object VprCalibration {
    const val VERSION = "deltabox.vpr_calibration/2"
    const val FILE = "vpr_calibrated.jsonl"
    const val GROUPS_FILE = "vpr_groups.jsonl"
    private const val K = 4.0
    private const val MIN_DIFF = 3.0
    private const val FLOOR = 0.5
    private const val NOTABLE_Z = 2.0
    private const val MIN_SESSION = 20
    private const val MIN_HISTORY = 5
    private val ANALYSED = setOf("VOICE_LIKE", "UNCERTAIN", "NOT_VOICE_LIKE", "SILENT")
    private val Q = listOf("A", "B", "AB", "cA", "cB")

    val RULES: Map<String, Any?> = linkedMapOf("version" to VERSION, "applies_after" to "${Vpr.RULES_VERSION} (unchanged)",
        "z_threshold" to K, "min_abs_change_db" to MIN_DIFF, "spread_floor_db" to FLOOR,
        "small_sample" to "baseline spread x sqrt(k / chi2_0.05(k)), k = max(1, 0.37 (n - 1)) (MAD efficiency), Wilson-Hilferty",
        "session_term" to "robust spread (1.4826 MAD) of the residuals over all usable slots of the session, added in quadrature; " +
            "the session median residual is removed (a change common to all frequencies)",
        "min_session_slots" to MIN_SESSION, "notable_z" to NOTABLE_Z,
        "footprint" to "channels whose capture (+/- sample_rate / 2) contains the channel: one narrow emission reaches at most these",
        "local_support" to "channel-centre differential (centre-over-floor A minus B, session-corrected) of >= min_abs_change_db with the " +
            "sign of the slot A-B change: a narrow emission at the channel raises its centre at least as much as its slot power",
        "band_wide_consistency" to "a slot is explained by its BAND_WIDE group only when its A-B change is within min_abs_change_db of the " +
            "median change of the group members OUTSIDE its own capture footprint (which its own emission cannot reach); " +
            "a slot standing out from the rest of its group is evaluated on its own",
        "speech_rf_support" to "RX-A channel-centre rise >= min_abs_change_db and z >= z_threshold",
        "speech_history_min_analysed" to MIN_HISTORY,
        "speech_history" to "speech-like audio is explained when the baseline audio at that frequency was VOICE_LIKE, or partly voiced " +
            "(UNCERTAIN), in at least one analysed visit; it stays a candidate only where the baseline audio was never voiced",
        "speech_history_exclusions" to "baseline visits listed in the model's acquisition_exclusions.excluded_slots (either receiver) are " +
            "removed before counting; no other visit is removed, whatever its audio",
        "status" to "PROVISIONAL engineering rules from one control session; not statistically calibrated")

    /** 95 % upper confidence factor of a MAD-based sigma from [n] observations (chi-square, Wilson-Hilferty) */
    fun upperFactor(n: Int?): Double? {
        if (n == null || n < 2) return null
        val k = max(1.0, 0.37 * (n - 1))
        val c = 2.0 / (9.0 * k)
        val t = 1.0 - c - 1.6448536269514722 * sqrt(c)
        val q = k * t * t * t
        return if (q > 0) sqrt(k / q) else null
    }

    /** baseline VAD classes per frequency, from the baseline session's vad_slots.jsonl (slot, class).
     *  When chunked long-dwell VAD emits multiple windows per slot, collapses to one visit per slot conservatively
     *  (VOICE_LIKE > UNCERTAIN > NOT_VOICE_LIKE > SILENT) so a single long dwell never inflates visit counts.
     *  [excluded]: the model's [excludedSlots]; required, so that no caller can overlook it. */
    fun vadHistory(rows: List<Pair<Long, String>>, channels: List<Int>, excluded: Set<Long>): Map<Int, Map<String, Int>> {
        val rank = mapOf("VOICE_LIKE" to 4, "UNCERTAIN" to 3, "NOT_VOICE_LIKE" to 2, "SILENT" to 1)
        val perSlot = LinkedHashMap<Long, String>()
        for ((slot, cls) in rows) {
            if (slot == 0L || cls !in ANALYSED || slot in excluded) continue
            val prev = perSlot[slot]
            if (prev == null || (rank[cls] ?: 0) > (rank[prev] ?: 0)) {
                perSlot[slot] = cls
            }
        }
        val h = LinkedHashMap<Int, MutableMap<String, Int>>()
        for ((slot, cls) in perSlot) {
            val e = h.getOrPut(channels[(slot % channels.size).toInt()]) {
                linkedMapOf("analysed" to 0, "VOICE_LIKE" to 0, "UNCERTAIN" to 0, "NOT_VOICE_LIKE" to 0, "SILENT" to 0) }
            e["analysed"] = e.getValue("analysed") + 1
            e[cls] = e.getValue(cls) + 1
        }
        return h
    }

    /**
     * the slots the baseline model excluded for acquisition reasons: empty when it records none (or predates exclusions),
     * null when the record is malformed.  Only this sealed record counts; nothing is derived from the audio.
     */
    fun excludedSlots(model: Map<*, *>?): Set<Long>? {
        if (model == null) return emptySet()
        if (!model.containsKey("acquisition_exclusions")) {
            val stated = ((model["coverage_summary"] as? Map<*, *>)?.get("excluded_slots_total") as? Number)?.toLong() ?: 0L
            return if (stated == 0L) emptySet() else null
        }
        val ex = model["acquisition_exclusions"] as? Map<*, *> ?: return null
        val slots = ex["excluded_slots"] as? Map<*, *> ?: return null
        if (ex["schema"] != "deltabox.bes_acquisition_exclusions/1") return null
        if ((ex["excluded_slot_count"] as? Number)?.toLong() != slots.size.toLong()) return null
        val out = LinkedHashSet<Long>()
        for ((k, reasons) in slots) {
            val slot = (k as? String)?.takeIf { it.isNotEmpty() && it.all { c -> c in '0'..'9' } }?.toLongOrNull() ?: return null
            if ((reasons as? List<*>).isNullOrEmpty()) return null
            out += slot
        }
        return if (out.size == slots.size) out else null
    }

    /** what version 2 removed: slots the model excludes, and how many of them were analysed audio visits */
    fun exclusionSummary(rows: List<Pair<Long, String>>, excluded: Set<Long>): Map<String, Any?> =
        linkedMapOf("model_excluded_slots" to excluded.size,
            "analysed_visits_removed" to rows.filter { (s, c) -> s != 0L && s in excluded && c in ANALYSED }.map { it.first }.distinct().size)

    /**
     * [BaselineHistoryLoader] on bytes in memory: vad_slots.jsonl as (slot, class), one class per slot,
     * accepted only when their SHA-256 equals the model's source_files entry for that file; otherwise null rows and the reason (history unavailable)
     */
    fun historyFrom(bytes: ByteArray?, model: Map<String, Any?>): Pair<List<Pair<Long, String>>?, String> =
        BaselineHistoryLoader.load(model) { bytes?.inputStream() }.let { it.rows to it.note }

    fun footprint(channels: List<Int>, rate: Int): Int {
        val step = channels.zipWithNext().filter { it.second > it.first }.minOf { it.second - it.first }
        return 2 * floor((rate / 2.0 - 1) / step).toInt() + 1
    }

    class Result(val slots: List<Map<String, Any?>>, val groups: List<Map<String, Any?>>, val summary: Map<String, Any?>)

    private class Row(val d: DualSlotLite, val f: Map<*, *>?, val a: SlotMeasure?, val b: SlotMeasure?, val why: String?,
                      val raw: Map<String, Double>) {
        val res = LinkedHashMap<String, Double>(); val sig = LinkedHashMap<String, Double>(); val z = LinkedHashMap<String, Double>()
        var rf = false; var rfC = false; var rawRf = false; var speech = false
    }

    private fun num(m: Map<*, *>?, k: String): Double? = (m?.get(k) as? Number)?.toDouble()
    private fun r3(x: Double?) = Stats.r3(x)

    private fun base(f: Map<*, *>): Map<String, Map<*, *>?> {
        val rx = f["receivers"] as Map<*, *>
        val ra = rx["RX-A"] as Map<*, *>; val rb = rx["RX-B"] as Map<*, *>
        return mapOf("A" to ra["power_dbfs"] as Map<*, *>?, "B" to rb["power_dbfs"] as Map<*, *>?, "AB" to f["ab_diff_db"] as Map<*, *>?,
            "cA" to ra["center_over_floor_db"] as Map<*, *>?, "cB" to rb["center_over_floor_db"] as Map<*, *>?)
    }

    /**
     * [dual]: the session's dual slots; [measures]: per receiver; [vad]: RX-A voice activity per slot; [history]: the
     * baseline's audio history per frequency (null: unavailable); [v1]: the recorded vpr_rules/1 results (for the record).
     */
    fun calibrate(dual: List<DualSlotLite>, measures: Map<String, List<SlotMeasure>>, vad: Map<Long, VadClass>, baseline: Map<String, Any?>?,
                  incompat: List<String>, channels: List<Int>, rate: Int, history: Map<Int, Map<String, Int>>?, v1: List<VprResult>): Result {
        val byHz = (baseline?.get("frequencies") as? List<*>)?.associate { f -> ((f as Map<*, *>)["hz"] as Number).toInt() to f } ?: emptyMap()
        val nch = channels.size; val idx = channels.withIndex().associate { it.value to it.index }
        val fp = footprint(channels, rate)
        val ms = measures.mapValues { (_, l) -> l.associateBy { it.slot } }
        val v1Out = v1.associate { it.slot to it.outcome }

        val rows = ArrayList<Row>()
        for (d in dual.sortedBy { it.slot }) {
            if (d.slot == 0L) continue
            val f = byHz[d.hz] as? Map<*, *>
            val a = ms["RX-A"]?.get(d.slot); val b = ms["RX-B"]?.get(d.slot)
            val why = when {
                baseline == null -> "no baseline"
                incompat.isNotEmpty() -> "baseline incompatible: ${incompat.first()}"
                !d.sharedValid -> "no shared valid observation: ${d.invalidReason}"
                f == null || f["class"] == "INSUFFICIENT" -> "frequency insufficiently observed in the baseline"
                d.powerDiffDb == null || a == null || b == null || num(f["ab_diff_db"] as Map<*, *>?, "median") == null -> "A-B comparison unavailable"
                else -> null
            }
            val raw = LinkedHashMap<String, Double>()
            if (why == null) {
                val bs = base(f!!)
                val now = mapOf("A" to a!!.powerDb, "B" to b!!.powerDb, "AB" to d.powerDiffDb, "cA" to a.centerOverFloorDb, "cB" to b.centerOverFloorDb)
                for (q in Q) { val x = now[q]; val m = num(bs[q], "median"); if (x != null && m != null) raw[q] = x - m }
            }
            rows += Row(d, f, a, b, why, raw)
        }
        val usable = rows.filter { it.why == null }
        val sess = Q.associateWith { q ->
            val v = usable.mapNotNull { it.raw[q] }
            if (v.size < MIN_SESSION) 0.0 to 0.0 else Stats.median(v)!! to Stats.spread(v)!!
        }
        for (r in usable) {
            val bs = base(r.f!!)
            for ((q, x) in r.raw) {
                val (off, sS) = sess.getValue(q)
                val sf = num(bs[q], "spread"); val u = upperFactor((bs[q]?.get("n") as? Number)?.toInt())
                val sF = if (sf != null && u != null) sf * u else 0.0
                val sg = max(FLOOR, sqrt(sF * sF + sS * sS))
                r.res[q] = x - off; r.sig[q] = sg; r.z[q] = (x - off) / sg
            }
        }

        // adjacent-channel groups, per sweep pass
        fun notable(r: Row) = r.why == null && listOf("A", "B", "AB").any { abs(r.z[it] ?: 0.0) >= NOTABLE_Z }
        val groups = ArrayList<Pair<Long, MutableList<Row>>>()
        var cur: Pair<Long, MutableList<Row>>? = null; var lastCi = -2; var lastSlot = -2L
        for (r in rows) {
            val s = r.d.slot; val p = s / nch; val ci = idx.getValue(r.d.hz)
            if (notable(r)) {
                if (cur != null && cur.first == p && lastCi == ci - 1 && lastSlot == s - 1) cur.second += r
                else { cur = p to arrayListOf(r); groups += cur }
                lastCi = ci; lastSlot = s
            } else cur = null
        }
        val gid = HashMap<Long, Pair<String, String>>(); val gmed = HashMap<Long, Double?>()
        val outGroups = ArrayList<MutableMap<String, Any?>>()
        for ((p, m) in groups) {
            val hz0 = m.first().d.hz; val hz1 = m.last().d.hz
            val kind = if (m.size <= fp) "LOCAL" else "BAND_WIDE"
            val name = "g$p:$hz0"
            for (r in m) {
                gid[r.d.slot] = name to kind
                gmed[r.d.slot] = Stats.median(m.filter { abs(it.d.hz - r.d.hz) >= rate / 2.0 }.map { it.res.getValue("AB") })
            }
            val peak = m.maxByOrNull { abs(it.res["AB"] ?: 0.0) }!!
            outGroups += linkedMapOf("group_id" to name, "pass" to p, "hz_from" to hz0, "hz_to" to hz1, "channels" to m.size,
                "footprint_channels" to fp, "type" to kind, "slots" to m.map { it.d.slot }, "peak_slot" to peak.d.slot,
                "peak_change_db" to listOf("A", "B", "AB").associateWith { r3(peak.res[it]) },
                "median_ab_change_db" to r3(Stats.median(m.map { it.res.getValue("AB") })),
                "mean_change_db" to listOf("A", "B", "AB").associateWith { q -> r3(m.sumOf { it.res[q] ?: 0.0 } / m.size) })
        }
        for (g in outGroups) {
            val lo = g["hz_from"] as Int; val hi = g["hz_to"] as Int
            g["seen_in_passes"] = outGroups.filter { (it["hz_from"] as Int) <= hi && (it["hz_to"] as Int) >= lo }.map { it["pass"] as Long }.toSortedSet().toList()
        }

        // per-slot classification
        val candKind = LinkedHashMap<Int, MutableList<Pair<Long, String>>>()
        for (r in usable) {
            val rfC = abs(r.z.getValue("AB")) >= K && abs(r.res.getValue("AB")) >= MIN_DIFF
            val ab = r.f!!["ab_diff_db"] as Map<*, *>; val x = r.raw.getValue("AB"); val sp = num(ab, "spread")
            r.rawRf = sp != null && abs(x / max(sp, FLOOR)) >= K && abs(x) >= MIN_DIFF
            r.rfC = rfC; r.rf = rfC || r.rawRf
            r.speech = r.f["class"] == "QUIET" && (vad[r.d.slot] ?: VadClass.NOT_ANALYSED) == VadClass.VOICE_LIKE
            if (r.rf || r.speech) candKind.getOrPut(r.d.hz) { ArrayList() } += r.d.slot to (if (r.rf) "RF" else "SPEECH")
        }
        val visits = usable.groupingBy { it.d.hz }.eachCount()

        val out = ArrayList<Map<String, Any?>>()
        for (r in rows) {
            val d = r.d; val s = d.slot; val hz = d.hz
            val v = (vad[s] ?: VadClass.NOT_ANALYSED).name
            val rec = linkedMapOf<String, Any?>("slot" to s, "hz" to hz, "pass" to s / nch, "v1_outcome" to v1Out[s], "vad" to v,
                "baseline_class" to r.f?.get("class"))
            val explained = ArrayList<String>(); val limited = ArrayList<String>(); val reasons = ArrayList<String>()
            val tests = linkedMapOf<String, Any?>()
            var conf: String? = null
            val outcome: String; val cls: String
            if (r.why != null) {
                outcome = "INCONCLUSIVE"; cls = "DATA_LIMITED"; limited += r.why; reasons += r.why
            } else {
                val z = r.z; val res = r.res; val sig = r.sig
                var loc: Map<String, Any?>? = null; var locSupport = false
                if ("cA" in res && "cB" in res) {
                    val ld = res.getValue("cA") - res.getValue("cB"); val ls = sqrt(sig.getValue("cA").let { it * it } + sig.getValue("cB").let { it * it })
                    locSupport = abs(ld) >= MIN_DIFF && (ld > 0) == (res.getValue("AB") > 0)
                    loc = linkedMapOf("change_db" to r3(ld), "z" to r3(ld / ls), "support" to locSupport)
                }
                val same = (res.getValue("A") > 0) == (res.getValue("B") > 0)
                val cmDom = same && abs(res.getValue("A") + res.getValue("B")) / 2.0 > abs(res.getValue("AB"))
                val common = !r.rf && abs(z.getValue("A")) >= K && abs(z.getValue("B")) >= K && same
                val g = gid[s]
                val dev = if (g != null && gmed[s] != null) res.getValue("AB") - gmed[s]!! else null
                val bandWide = g != null && g.second == "BAND_WIDE" && dev != null && abs(dev) < MIN_DIFF
                tests.putAll(linkedMapOf("shared_capture" to null, "band_wide" to bandWide, "deviation_from_group_db" to r3(dev),
                    "common_mode_dominant" to cmDom, "local_support" to loc?.get("support"), "speech_in_baseline_history" to null,
                    "speech_rf_support" to null))
                val hist = history?.get(hz)
                if (r.rf) {
                    tests["calibrated_threshold"] = r.rfC; tests["uncalibrated_threshold"] = r.rawRf
                    if (!r.rfC) explained += "WITHIN_SESSION_VARIATION: |z| %.2f < %s against the calibrated spread (%.2f dB: small-sample bound and this session's frequency-wide variation)"
                        .format(java.util.Locale.ROOT, abs(z.getValue("AB")), K, sig.getValue("AB"))
                    val shared = loc == null || !locSupport
                    tests["shared_capture"] = shared
                    if (shared) explained += "SHARED_CAPTURE: the channel centre did not change differentially; the slot-power change lies elsewhere in the 1.024 MHz capture (neighbouring stations)"
                    if (bandWide) explained += "BAND_WIDE: part of ${g!!.first}, wider than one capture footprint ($fp channels), and within 3 dB of its " +
                        "A-B change outside its own footprint: propagation, station levels, gain or antenna surroundings"
                    if (cmDom) explained += "COMMON_MODE_DOMINANT: both receivers moved the same way by more than they diverged"
                    if (explained.isNotEmpty()) { outcome = "INCONCLUSIVE"; cls = "RF_CHANGE_ORDINARY_EXPLANATION_FITS" }
                    else { outcome = "POSITIVE"; cls = "RF_DIFFERENTIAL_LOCAL"
                        reasons += "channel-local differential RF change, not explained by shared capture, band-wide or common-mode change" }
                } else if (r.speech) {
                    val sup = "cA" in res && res.getValue("cA") >= MIN_DIFF && z.getValue("cA") >= K
                    tests["speech_rf_support"] = sup
                    val inHist = if (hist != null && hist.getValue("analysed") >= MIN_HISTORY) hist.getValue("VOICE_LIKE") + hist.getValue("UNCERTAIN") >= 1 else null
                    tests["speech_in_baseline_history"] = inHist
                    when {
                        sup -> { outcome = "POSITIVE"; cls = "SPEECH_WITH_RF_SUPPORT"
                            reasons += "voice-like audio on a baseline-quiet channel whose RX-A channel centre gained energy" }
                        inHist == null -> { outcome = "INCONCLUSIVE"; cls = "SPEECH_HISTORY_UNAVAILABLE"
                            limited += "no baseline audio history for this frequency (or fewer than $MIN_HISTORY analysed visits)" }
                        inHist -> { outcome = "INCONCLUSIVE"; cls = "SPEECH_LIKE_CONTENT_IN_BASELINE"
                            explained += "SPEECH_IN_BASELINE: the baseline audio at this frequency was VOICE_LIKE ${hist!!["VOICE_LIKE"]} and partly voiced " +
                                "(UNCERTAIN) ${hist["UNCERTAIN"]} of ${hist["analysed"]} visits (weak broadcast or demodulated noise); no RF support" }
                        else -> { outcome = "POSITIVE"; cls = "SPEECH_ON_QUIET_CHANNEL"
                            reasons += "voice-like audio on a baseline-quiet channel whose baseline audio was never voiced (0 of ${hist!!["analysed"]})" }
                    }
                } else if (r.f!!["class"] == "QUIET" && v in setOf("UNCERTAIN", "TOO_SHORT", "NOT_ANALYSED")) {
                    outcome = "INCONCLUSIVE"; cls = "AUDIO_UNCLASSIFIED"; limited += "audio on a baseline-quiet channel could not be classified ($v)"
                } else {
                    outcome = "NEGATIVE"; cls = if (common) "COMMON_MODE_CHANGE" else "NO_CANDIDATE"
                    if (v == "VOICE_LIKE") reasons += "voice-like audio on a ${r.f["class"]} channel (expected broadcast content where occupied)"
                }
                val mine = if (r.rf) "RF" else if (r.speech) "SPEECH" else null
                if (mine != null) {
                    val sameKind = candKind[hz].orEmpty().filter { it.second == mine }
                    rec["persistence"] = linkedMapOf("visits" to (visits[hz] ?: 0), "candidate_visits" to sameKind.size, "candidate_slots" to sameKind.map { it.first })
                    if (outcome == "POSITIVE") {
                        conf = if (sameKind.size >= 2) "HIGH" else "LOW"
                        if (conf == "LOW") reasons += "single observation in this session: kept at LOW confidence (a sweep revisits a frequency only every ~20 s)"
                    }
                }
                val bs = base(r.f!!)
                rec["measurements"] = linkedMapOf("a_power_dbfs" to r3(r.a!!.powerDb), "b_power_dbfs" to r3(r.b!!.powerDb), "ab_diff_db" to r3(d.powerDiffDb),
                    "a_center_over_floor_db" to r3(r.a.centerOverFloorDb), "b_center_over_floor_db" to r3(r.b.centerOverFloorDb),
                    "overlap_start_ns" to d.overlapStartNs, "overlap_end_ns" to d.overlapEndNs)
                rec["baseline"] = Q.associateWith { q -> linkedMapOf("median" to bs[q]?.get("median"), "spread" to bs[q]?.get("spread"), "n" to bs[q]?.get("n")) }
                rec["change_db"] = res.mapValues { r3(it.value) }
                rec["thresholds"] = linkedMapOf("sigma_db" to sig.mapValues { r3(it.value) }, "z" to z.mapValues { r3(it.value) },
                    "z_threshold" to K, "min_abs_change_db" to MIN_DIFF)
                rec["local"] = loc
                rec["audio_history"] = hist
                rec["group"] = g?.first
            }
            rec.putAll(linkedMapOf("outcome" to outcome, "classification" to cls, "confidence" to conf, "explained_by" to explained,
                "data_limited" to limited, "tests" to tests, "reasons" to reasons))
            out += rec
        }
        val summary = linkedMapOf<String, Any?>("version" to VERSION, "slots" to out.size,
            "outcomes" to listOf("POSITIVE", "NEGATIVE", "INCONCLUSIVE").associateWith { o -> out.count { it["outcome"] == o } },
            "classifications" to out.groupingBy { it["classification"] as String }.eachCount().toSortedMap(),
            "explained_candidates" to out.count { (it["explained_by"] as List<*>).isNotEmpty() },
            "positive_slots" to out.filter { it["outcome"] == "POSITIVE" }.map { it["slot"] },
            "groups" to outGroups.size, "groups_by_type" to listOf("LOCAL", "BAND_WIDE").associateWith { t -> outGroups.count { it["type"] == t } },
            "candidate_events" to out.filter { it["persistence"] != null }.map { (it["group"] as String?) ?: "s${it["slot"]}" }.toSet().size,
            "session_terms_db" to Q.associateWith { q -> linkedMapOf("offset" to r3(sess.getValue(q).first), "spread" to r3(sess.getValue(q).second)) },
            "footprint_channels" to fp, "audio_history" to if (history != null) "available" else "unavailable")
        return Result(out, outGroups, summary)
    }
}
