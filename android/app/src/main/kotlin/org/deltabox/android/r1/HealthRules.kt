package org.deltabox.android.r1

import java.util.Locale

/**
 * receiver_health_rules/1 (R1a) and its DH-1 / DH-2 inputs (verify_android_receiver_health/1), ported from
 * scripts/receiver_health_rules.py and scripts/verify_android_receiver_health.py WITHOUT changing their meaning
 * (011A-R1d preparation; offline, not wired into acquisition).  Thresholds, precedence, flag classes, correlation
 * groups and reason texts are the Python ones; parity is tested on shared fixtures and on sealed sessions.
 *
 * One input is not computed here: the session-level hard acquisition limits, which Python takes from the dual-sweep
 * verifier (verify_android_dual_sweep_session.py).  [R1Input.hardLimitFailures] carries that list; on the phone it
 * would come from the existing acceptance gate (m4/Acceptance.kt), whose own parity is a separate dependency.
 */
object HealthRules {
    const val VERSION = "receiver_health_rules/1"
    val PRECEDENCE = listOf("ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA", "DEGRADED_EVIDENCE", "HEALTHY_WITH_RF_CHANGE", "HEALTHY")
    const val LATE_GAP_MS = 30.0
    const val LATENESS_WARN_MS = 20.0
    const val RING_WARN_FRACTION = 0.5
    const val FLOOR_REVIEW_DB = 3.0
    const val MIN_BLOCKS = 3
    // verify_android_receiver_health/1
    const val DH1_NOTCH_DB = -15.0
    const val DH1_OTHER_GT_DB = -5.0
    const val DH1_FLATNESS_MAX_DB = 6.0
    const val DH1_MIN_BLOCKS = 3
    const val DH1_NEIGHBOUR_STEP_HZ = 200_000L
    const val DH2_ASYMMETRY_MAX_DB = -10.0
    const val DH2_MIN_CONSECUTIVE = 5
    const val R82XX_CHECK_VAL = 0x69L

    data class Flag(val cls: String, val reason: String, val group: String)
    data class RoleResult(val flags: List<Flag>, val tunerState: String, val tunerDetail: String, val cls: String)
    data class SlotResult(val roles: Map<String, RoleResult>, val slotClass: String, val rfChange: String?)
    data class Dh2Run(val rx: String, val firstSlot: Long, val lastSlot: Long)
    data class Result(val slots: Map<Long, SlotResult>, val classCounts: Map<String, Int>, val receiverFaultSlots: List<Pair<String, Long>>,
                      val promotionBlocked: Boolean, val promotionReasons: List<String>, val reviewRequired: Boolean,
                      val hardLimitFailures: List<String>, val dh2ReferenceIsBaseline: Boolean)

    // ---------------------------------------------------------------------------------------------- json helpers
    @Suppress("UNCHECKED_CAST") private fun Any?.map(): Map<String, Any?>? = this as? Map<String, Any?>
    private fun Any?.list(): List<Any?>? = this as? List<Any?>
    private fun Any?.long(): Long? = (this as? Number)?.toLong()
    private fun Any?.dbl(): Double? = (this as? Number)?.toDouble()
    private fun truthy(v: Any?): Boolean = when (v) {
        null -> false; is Boolean -> v; is Number -> v.toDouble() != 0.0; is String -> v.isNotEmpty()
        is Collection<*> -> v.isNotEmpty(); is Map<*, *> -> v.isNotEmpty(); else -> true
    }
    /** Python str() of a JSON scalar */
    fun py(v: Any?): String = when (v) {
        null -> "None"; true -> "True"; false -> "False"
        is Long, is Int -> v.toString()
        is Double -> if (v == Math.floor(v) && Math.abs(v) < 1e16) "%.1f".format(Locale.ROOT, v) else v.toString()
        else -> v.toString()
    }
    private fun f(fmt: String, vararg a: Any?) = String.format(Locale.ROOT, fmt, *a)

    private fun median(xs: List<Double>): Double {
        val s = xs.sorted(); val n = s.size
        return if (n % 2 == 1) s[n / 2] else (s[n / 2 - 1] + s[n / 2]) / 2.0
    }

    // ---------------------------------------------------------------------------- verify_android_receiver_health/1
    data class Dwell(val hz: Long, val p: Double, val pof: Double, val n: Int)

    /** dwell_measures(): median block power and peak-over-floor over the complete blocks inside the slot's valid bytes */
    fun dwellMeasures(timeline: List<Map<String, Any?>>, blocks: List<Map<String, Any?>>): Map<Long, Dwell> {
        val rows = timeline.filter { "valid_from_accepted" in it }
        val bl = blocks.filter { truthy(it["complete"]) }
        val out = LinkedHashMap<Long, Dwell>()
        var j = 0
        for ((i, e) in rows.withIndex()) {
            val lo = e["valid_from_accepted"].long()!!
            val hi = if (i + 1 < rows.size) rows[i + 1]["accepted_at_request"].long()!!.toDouble() else Double.POSITIVE_INFINITY
            while (j < bl.size && bl[j]["from_accepted"].long()!! < lo) j++
            val sel = mutableListOf<Map<String, Any?>>(); var k = j
            while (k < bl.size && bl[k]["from_accepted"].long()!! < hi) {
                if (bl[k]["to_accepted"].long()!! <= hi) sel += bl[k]
                k++
            }
            if (sel.size >= DH1_MIN_BLOCKS)
                out[e["slot"].long()!!] = Dwell(e["planned_hz"].long()!!, median(sel.map { it["power_dbfs"].dbl()!! }),
                    median(sel.map { it["peak_over_floor_db"].dbl()!! }), sel.size)
        }
        return out
    }

    /** DH-1 flags as (rx, slot) -> kind, in Python's insertion order; DH-2 runs */
    fun dh(timeline: Map<String, List<Map<String, Any?>>>, blocks: Map<String, List<Map<String, Any?>>>,
           baselineRef: Map<String, Map<Long, Double>>?): Pair<LinkedHashMap<Pair<String, Long>, String>, List<Dh2Run>> {
        val S = mapOf("A" to dwellMeasures(timeline.getValue("RX-A"), blocks.getValue("RX-A")),
                      "B" to dwellMeasures(timeline.getValue("RX-B"), blocks.getValue("RX-B")))
        val deaf = LinkedHashMap<Pair<String, Long>, String>()
        for ((x, y) in listOf("A" to "B", "B" to "A")) {
            val sx = S.getValue(x); val sy = S.getValue(y)
            for (s in sx.keys.sorted()) {
                val v = sx.getValue(s)
                if (!listOf(s - 1, s, s + 1).all { it in sx && it in sy }) continue
                if (Math.abs(sx.getValue(s - 1).hz - v.hz) != DH1_NEIGHBOUR_STEP_HZ || Math.abs(sx.getValue(s + 1).hz - v.hz) != DH1_NEIGHBOUR_STEP_HZ) continue
                val notch = v.p - minOf(sx.getValue(s - 1).p, sx.getValue(s + 1).p)
                val onset = v.p - sx.getValue(s - 1).p
                val notchY = sy.getValue(s).p - minOf(sy.getValue(s - 1).p, sy.getValue(s + 1).p)
                val onsetY = sy.getValue(s).p - sy.getValue(s - 1).p
                val f3 = v.pof <= DH1_FLATNESS_MAX_DB
                val kind = when {
                    notch <= DH1_NOTCH_DB && notchY > DH1_OTHER_GT_DB && f3 -> "DEAF_DWELL"
                    onset <= DH1_NOTCH_DB && onsetY > DH1_OTHER_GT_DB && f3 -> "DEAF_ONSET"
                    else -> null
                } ?: continue
                deaf[("RX-$x") to s] = kind
            }
        }
        val ref = baselineRef ?: S.mapValues { (_, m) -> m.values.groupBy({ it.hz }, { it.p }).mapValues { median(it.value) } }
            .let { mapOf("A" to it.getValue("A"), "B" to it.getValue("B")) }
        val runs = mutableListOf<Dh2Run>()
        for ((x, y) in listOf("A" to "B", "B" to "A")) {
            val sx = S.getValue(x); val sy = S.getValue(y); val rx = ref[x] ?: emptyMap(); val ry = ref[y] ?: emptyMap()
            var cur = mutableListOf<Long>()
            fun close() { if (cur.size >= DH2_MIN_CONSECUTIVE) runs += Dh2Run("RX-$x", cur.first(), cur.last()) }
            for (s in (sx.keys intersect sy.keys).sorted()) {
                val hz = sx.getValue(s).hz
                val asym = if (hz in rx && hz in ry) (sx.getValue(s).p - rx.getValue(hz)) - (sy.getValue(s).p - ry.getValue(hz)) else null
                if (asym != null && asym <= DH2_ASYMMETRY_MAX_DB) {
                    if (cur.isNotEmpty() && s != cur.last() + 1) { close(); cur = mutableListOf() }
                    cur += s
                } else { close(); cur = mutableListOf() }
            }
            close()
        }
        return deaf to runs
    }

    /** load_baseline(): per receiver ("A"/"B") per frequency the baseline power median */
    fun baselinePowerRef(model: Map<String, Any?>): Map<String, Map<Long, Double>> {
        val ref = mapOf("A" to LinkedHashMap<Long, Double>(), "B" to LinkedHashMap<Long, Double>())
        for (fq in model["frequencies"].list()!!) {
            val m = fq.map()!!
            for (rx in listOf("A", "B")) {
                val med = ((m["receivers"].map()?.get("RX-$rx")).map()?.get("power_dbfs")).map()?.get("median").dbl()
                if (med != null) ref.getValue(rx)[m["hz"].long()!!] = med
            }
        }
        return ref
    }

    // -------------------------------------------------------------------------------------------- tuner state
    fun tuner(row: Map<String, Any?>): Pair<String, String> {
        val ts = row["tuner_state"].map()
        if (!truthy(ts)) return "NOT_EVALUABLE" to "no tuner telemetry recorded"
        val doc = (ts!!["decoded"].map()?.get("documented")).map() ?: emptyMap()
        val raw = ts["status_read_raw"].list()
        if (truthy(ts["status_read_errors"]) || !truthy(raw) || doc["status_r0_is_r82xx_check_value"] == false ||
            (raw != null && raw.isNotEmpty() && raw[0].long() != R82XX_CHECK_VAL))
            return "NOT_EVALUABLE" to "tuner register read unreliable (read error or R0 != 0x69)"
        val adj = doc["div_num_adjustment_by_librtlsdr"].long() ?: run {
            val ft = doc["vco_fine_tune"].long()
            if (ft == null || ft == 2L) 0L else if (ft > 2) -1L else 1L
        }
        if (adj != 0L) {
            val div = doc["div_num"]; val nominal = (div.long() ?: 0L) - adj
            return "UNEXPECTED_DIVIDER" to "div_num ${py(div)} = nominal $nominal ${if (adj > 0) "+$adj" else "$adj"} " +
                "(VCO fine tune ${py(doc["vco_fine_tune"])}, R4 raw ${f("0x%02x", raw!![4].long())})"
        }
        return "OK" to "div_num ${py(doc["div_num"])} nominal (fine tune ${py(doc["vco_fine_tune"])})"
    }

    // ------------------------------------------------------------------------------------------- the rule engine
    data class R1Input(
        val manifest: Map<String, Any?>,
        val timeline: Map<String, List<Map<String, Any?>>>,   // "RX-A"/"RX-B" -> timeline rows
        val blocks: Map<String, List<Map<String, Any?>>>,
        val dualSlots: List<Map<String, Any?>>?,
        val vprCalibrated: List<Map<String, Any?>>?,
        val baselineModel: Map<String, Any?>?,
        val hardLimitFailures: List<String>,
    )

    /** the dual-sweep verifier's output -> hard limits, exactly as receiver_health_rules.assess() derives them */
    fun hardLimits(acquisition: Map<String, Any?>): List<String> {
        val hard = mutableListOf<String>()
        for ((grp, crit) in acquisition["criteria"].map() ?: emptyMap()) for ((k, v) in crit.map() ?: emptyMap()) if (v != true) hard += "$grp: $k"
        if (acquisition["verdict"] != "PASS") hard += "dual-sweep verifier verdict ${py(acquisition["verdict"])}"
        return hard
    }

    fun assess(inp: R1Input): Result {
        val bl = inp.baselineModel
        val (deaf, runs) = dh(inp.timeline, inp.blocks, bl?.let { baselinePowerRef(it) })
        val dh2 = HashMap<Pair<String, Long>, Dh2Run>()
        for (r in runs) for (s in r.firstSlot..r.lastSlot) dh2[r.rx to s] = r
        val floors = HashMap<Long, Map<String, Double?>>()
        bl?.get("frequencies").list()?.forEach { fq ->
            val m = fq.map()!!
            floors[m["hz"].long()!!] = listOf("RX-A", "RX-B").associateWith { r ->
                val rm = (m["receivers"].map()?.get(r)).map()
                (rm?.get("legacy_median_floor_dbfs_median") ?: rm?.get("floor_dbfs_median")).dbl()
            }
        }
        val dual = (inp.dualSlots ?: emptyList()).associateBy { it["slot"].long()!! }
        val cal = (inp.vprCalibrated ?: emptyList()).associateBy { it["slot"].long()!! }
        val out = sortedMapOf<Long, MutableMap<String, RoleResult>>()
        for (role in listOf("RX-A", "RX-B")) {
            val tl = inp.timeline.getValue(role).filter { "slot" in it }.associateBy { it["slot"].long()!! }
            val rec = inp.manifest["receivers"].map()?.get(role).map() ?: emptyMap()
            val stats = rec["stats"].map() ?: emptyMap()
            val ps = rec["delivery_timing"].map()?.get("per_second").map()
            val perSec = ps?.get("rows").list() ?: emptyList()
            val cols = ps?.get("columns").list()?.map { it.toString() } ?: emptyList()
            val ring = stats["ring_capacity"].long()
            val first = stats["first_callback_ns"].long()
            val blocks = inp.blocks.getValue(role)
            val sorted = tl.keys.sorted()
            var bi = 0
            for ((i, s) in sorted.withIndex()) {
                val row = tl.getValue(s)
                val status = (row["status"] as? Enum<*>)?.name ?: row["status"]
                if (status == "INITIAL") continue
                val flags = mutableListOf<Flag>()
                val nxt = if (i + 1 < sorted.size) tl[sorted[i + 1]] else null
                if (status != "OK") flags += Flag("ACQUISITION_INVALID", "slot status ${py(status)}", "acq:$role:slot$s")
                val tReq = row["t_request_ns"].long()
                if (perSec.isNotEmpty() && first != null && tReq != null) {
                    val k0 = Math.floorDiv(tReq - first, 1_000_000_000L)
                    val end = nxt?.get("t_request_ns").long()
                    val k1 = Math.floorDiv((if (end != null) end - 1 else tReq) - first, 1_000_000_000L)
                    for (k in maxOf(0L, k0)..minOf(perSec.size - 1L, k1)) {
                        val sec = cols.zip(perSec[k.toInt()].list()!!).toMap()
                        if ((sec["late"].dbl() ?: 0.0) > 0) flags += Flag("ACQUISITION_INVALID", "late callback (> ${py(LATE_GAP_MS)} ms) in second $k", "acq:$role:sec$k")
                        val fill = sec["max_ring_fill_bytes"]
                        if (ring != null && ring != 0L && (fill.dbl() ?: 0.0) > RING_WARN_FRACTION * ring)
                            flags += Flag("DEGRADED_EVIDENCE", "ring fill ${py(fill)} B > 50% in second $k", "timing:$role:sec$k")
                    }
                }
                if (truthy(row["ctrl_errors"])) flags += Flag("DEGRADED_EVIDENCE", "${py(row["ctrl_errors"])} control-transfer error(s) in the retune", "timing:$role:slot$s")
                if (row["clock_bracket_ok"] == false) flags += Flag("DEGRADED_EVIDENCE", "clock bracket violation", "timing:$role:slot$s")
                val late = row["lateness_ms"].dbl() ?: 0.0
                if (late > LATENESS_WARN_MS) flags += Flag("DEGRADED_EVIDENCE", "request lateness ${f("%.1f", late)} ms > ${py(LATENESS_WARN_MS)} ms", "timing:$role:slot$s")
                val pll = row["pll"].map() ?: emptyMap()
                val (tstate, tdet) = tuner(row)
                val notLocked = pll["status"] == "NOT_LOCKED"
                val deafKind = deaf[role to s]
                if (deafKind != null) flags += Flag("RECEIVER_FAULT", "DH-1 $deafKind (confirmed deaf dwell; observation invalid)", "equipment:$role:slot$s")
                if (notLocked) flags += Flag("RECEIVER_FAULT", "PLL not locked at librtlsdr's checks (tuning unverified)", "equipment:$role:slot$s")
                if (tstate == "UNEXPECTED_DIVIDER") {
                    if (deafKind != null || notLocked) flags += Flag("RECEIVER_FAULT",
                        "unexpected divider corroborated by ${if (deafKind != null) "deaf dwell" else "failed lock"}: $tdet", "equipment:$role:slot$s")
                    else flags += Flag("DEGRADED_EVIDENCE", "unexpected divider (review): $tdet", "equipment:$role:slot$s")
                }
                dh2[role to s]?.let { run ->
                    flags += if (bl != null) Flag("RECEIVER_FAULT", "DH-2 persistent asymmetry vs baseline (run ${run.firstSlot}-${run.lastSlot})",
                        "equipment:$role:dh2:${run.firstSlot}")
                    else Flag("DEGRADED_EVIDENCE", "DH-2 run on a session-median reference (receiver attribution uncertain)", "equipment:dh2:${run.firstSlot}")
                }
                val d = dual[s]
                if (d == null || !truthy(d["shared_valid"])) flags += Flag("INSUFFICIENT_DATA", "no shared-valid dual slot", "data:slot$s")
                else if ((if (role == "RX-A") d["a_blocks"].long() else (d["b_blocks"].long() ?: 0L))!! < MIN_BLOCKS)
                    flags += Flag("INSUFFICIENT_DATA", "< $MIN_BLOCKS complete blocks", "data:$role:slot$s")
                val lo = row["valid_from_accepted"].long(); val hi = nxt?.get("accepted_at_request").long()
                if (lo != null && hi != null) {
                    while (bi < blocks.size && blocks[bi]["to_accepted"].long()!! <= lo) bi++
                    var j = bi; var clip = 0.0
                    while (j < blocks.size && blocks[j]["from_accepted"].long()!! < hi) { clip = maxOf(clip, blocks[j]["clipped_fraction"].dbl() ?: 0.0); j++ }
                    if (clip > 0) flags += Flag("DEGRADED_EVIDENCE", "clipping: max block clipped fraction ${f("%.4f", clip)}", "clipping:$role:slot$s")
                }
                if (floors.isNotEmpty() && d != null) {
                    val fl = floors[row["planned_hz"].long()] ?: emptyMap()
                    val fa = d["a_floor_dbfs"].dbl(); val fb = d["b_floor_dbfs"].dbl()
                    if (fa != null && fb != null && fl["RX-A"] != null && fl["RX-B"] != null) {
                        val da = fa - fl.getValue("RX-A")!!; val db = fb - fl.getValue("RX-B")!!
                        val (mine, other) = if (role == "RX-A") da to db else db to da
                        if (Math.abs(mine) > FLOOR_REVIEW_DB && Math.abs(other) <= FLOOR_REVIEW_DB)
                            flags += Flag("DEGRADED_EVIDENCE", "noise floor ${f("%+.1f", mine)} dB from this receiver's baseline floor, other receiver " +
                                "${f("%+.1f", other)} dB (review)", "frontend:$role:slot$s")
                    }
                }
                out.getOrPut(s) { LinkedHashMap() }[role] = RoleResult(flags, tstate, tdet,
                    PRECEDENCE.firstOrNull { c -> flags.any { it.cls == c } } ?: "HEALTHY")
            }
        }
        val hard = inp.hardLimitFailures
        val counts = PRECEDENCE.associateWith { 0 }.toMutableMap()
        val slots = sortedMapOf<Long, SlotResult>()
        for ((s, per) in out) {
            val c = cal[s]
            var change: String? = null
            if (c != null) {
                val z = c["thresholds"].map()?.get("z").map() ?: emptyMap(); val ch = c["change_db"].map() ?: emptyMap()
                fun big(k: String) = Math.abs(z[k].dbl() ?: 0.0) >= 4 && Math.abs(ch[k].dbl() ?: 0.0) >= 3
                if (big("AB")) change = "DIFFERENTIAL"
                else if (big("A") && big("B") && (ch["A"].dbl() ?: 0.0) * (ch["B"].dbl() ?: 0.0) > 0) change = "COMMON_MODE"
            }
            val worst = per.values.minOfOrNull { PRECEDENCE.indexOf(it.cls) } ?: PRECEDENCE.indexOf("INSUFFICIENT_DATA")
            var cls = PRECEDENCE[worst]
            if (hard.isNotEmpty() && cls in setOf("HEALTHY", "DEGRADED_EVIDENCE", "INSUFFICIENT_DATA", "RECEIVER_FAULT"))
                cls = if (0 < worst) "ACQUISITION_INVALID" else cls
            if (cls == "HEALTHY" && change != null) cls = "HEALTHY_WITH_RF_CHANGE"
            slots[s] = SlotResult(per, cls, if (c != null) change else "NOT_EVALUATED (no calibrated VPR layer)")
            counts[cls] = counts.getValue(cls) + 1
        }
        val faults = out.flatMap { (s, per) -> listOf("RX-A", "RX-B").filter { r -> per[r]?.flags?.any { it.cls == "RECEIVER_FAULT" } == true }.map { it to s } }
            .sortedWith(compareBy({ it.second }, { it.first }))
        val reasons = mutableListOf<String>()
        if (deaf.isNotEmpty()) reasons += "confirmed deaf dwell(s): " + deaf.keys.sortedBy { it.second }.joinToString(", ") { "${it.first} slot ${it.second}" }
        if (hard.isNotEmpty()) reasons += "acquisition hard limit(s): " + hard.joinToString("; ")
        return Result(slots, counts, faults, deaf.isNotEmpty() || hard.isNotEmpty(), reasons, counts.getValue("DEGRADED_EVIDENCE") > 0, hard, bl != null)
    }

    /**
     * Phase 4F.3 (0.12.4-p4f3): Typed streaming overload of [assess] consuming compact timeline rows,
     * pre-streamed [Dwell] maps, pre-streamed per-slot max clipping fractions, and [DualSlotSummary] records.
     * Eliminates materializing hundreds of thousands of `LinkedHashMap`s during finalization while remaining
     * mathematically identical to [assess] and `scripts/receiver_health_rules.py`.
     */
    fun dhFromDwells(
        dwellsByRole: Map<String, Map<Long, Dwell>>,
        baselineRef: Map<String, Map<Long, Double>>?,
    ): Pair<LinkedHashMap<Pair<String, Long>, String>, List<Dh2Run>> {
        val S = mapOf("A" to dwellsByRole.getValue("RX-A"), "B" to dwellsByRole.getValue("RX-B"))
        val deaf = LinkedHashMap<Pair<String, Long>, String>()
        for ((x, y) in listOf("A" to "B", "B" to "A")) {
            val sx = S.getValue(x); val sy = S.getValue(y)
            for (s in sx.keys.sorted()) {
                val v = sx.getValue(s)
                if (!listOf(s - 1, s, s + 1).all { it in sx && it in sy }) continue
                if (Math.abs(sx.getValue(s - 1).hz - v.hz) != DH1_NEIGHBOUR_STEP_HZ || Math.abs(sx.getValue(s + 1).hz - v.hz) != DH1_NEIGHBOUR_STEP_HZ) continue
                val notch = v.p - minOf(sx.getValue(s - 1).p, sx.getValue(s + 1).p)
                val onset = v.p - sx.getValue(s - 1).p
                val notchY = sy.getValue(s).p - minOf(sy.getValue(s - 1).p, sy.getValue(s + 1).p)
                val onsetY = sy.getValue(s).p - sy.getValue(s - 1).p
                val f3 = v.pof <= DH1_FLATNESS_MAX_DB
                val kind = when {
                    notch <= DH1_NOTCH_DB && notchY > DH1_OTHER_GT_DB && f3 -> "DEAF_DWELL"
                    onset <= DH1_NOTCH_DB && onsetY > DH1_OTHER_GT_DB && f3 -> "DEAF_ONSET"
                    else -> null
                } ?: continue
                deaf[("RX-$x") to s] = kind
            }
        }
        val ref = baselineRef ?: S.mapValues { (_, m) -> m.values.groupBy({ it.hz }, { it.p }).mapValues { median(it.value) } }
            .let { mapOf("A" to it.getValue("A"), "B" to it.getValue("B")) }
        val runs = mutableListOf<Dh2Run>()
        for ((x, y) in listOf("A" to "B", "B" to "A")) {
            val sx = S.getValue(x); val sy = S.getValue(y); val rx = ref[x] ?: emptyMap(); val ry = ref[y] ?: emptyMap()
            var cur = mutableListOf<Long>()
            fun close() { if (cur.size >= DH2_MIN_CONSECUTIVE) runs += Dh2Run("RX-$x", cur.first(), cur.last()) }
            for (s in (sx.keys intersect sy.keys).sorted()) {
                val hz = sx.getValue(s).hz
                val asym = if (hz in rx && hz in ry) (sx.getValue(s).p - rx.getValue(hz)) - (sy.getValue(s).p - ry.getValue(hz)) else null
                if (asym != null && asym <= DH2_ASYMMETRY_MAX_DB) {
                    if (cur.isNotEmpty() && s != cur.last() + 1) { close(); cur = mutableListOf() }
                    cur += s
                } else { close(); cur = mutableListOf() }
            }
            close()
        }
        return deaf to runs
    }

    data class StreamingR1Input(
        val manifest: Map<String, Any?>,
        val timeline: Map<String, List<org.deltabox.android.m3.CompactTimelineRow>>,
        val dwells: Map<String, Map<Long, Dwell>>,
        val maxClipBySlot: Map<String, Map<Long, Double>>,
        val dualSlots: List<org.deltabox.android.m3.DualSlotSummary>,
        val vprCalibrated: List<Map<String, Any?>>?,
        val baselineModel: Map<String, Any?>?,
        val hardLimitFailures: List<String>,
    )

    fun assessStreaming(inp: StreamingR1Input): Result {
        val bl = inp.baselineModel
        val (deaf, runs) = dhFromDwells(inp.dwells, bl?.let { baselinePowerRef(it) })
        val dh2 = HashMap<Pair<String, Long>, Dh2Run>()
        for (r in runs) for (s in r.firstSlot..r.lastSlot) dh2[r.rx to s] = r
        val floors = HashMap<Long, Map<String, Double?>>()
        bl?.get("frequencies").list()?.forEach { fq ->
            val m = fq.map()!!
            floors[m["hz"].long()!!] = listOf("RX-A", "RX-B").associateWith { r ->
                val rm = (m["receivers"].map()?.get(r)).map()
                (rm?.get("legacy_median_floor_dbfs_median") ?: rm?.get("floor_dbfs_median")).dbl()
            }
        }
        val dual = inp.dualSlots.associateBy { it.slot }
        val cal = (inp.vprCalibrated ?: emptyList()).associateBy { it["slot"].long()!! }
        val out = sortedMapOf<Long, MutableMap<String, RoleResult>>()
        for (role in listOf("RX-A", "RX-B")) {
            val tlList = inp.timeline.getValue(role).sortedBy { it.slot }
            val rec = inp.manifest["receivers"].map()?.get(role).map() ?: emptyMap()
            val stats = rec["stats"].map() ?: emptyMap()
            val ps = rec["delivery_timing"].map()?.get("per_second").map()
            val perSec = ps?.get("rows").list() ?: emptyList()
            val cols = ps?.get("columns").list()?.map { it.toString() } ?: emptyList()
            val lateIdx = cols.indexOf("late")
            val fillIdx = cols.indexOf("max_ring_fill_bytes")
            val ring = stats["ring_capacity"].long()
            val first = stats["first_callback_ns"].long()
            val clipMap = inp.maxClipBySlot[role].orEmpty()
            for (i in tlList.indices) {
                val row = tlList[i]
                val s = row.slot
                if (row.isInitial) continue
                val flags = mutableListOf<Flag>()
                val nxt = if (i + 1 < tlList.size) tlList[i + 1] else null
                if (row.status != "OK") flags += Flag("ACQUISITION_INVALID", "slot status ${py(row.status)}", "acq:$role:slot$s")
                val tReq = row.tRequestNsOrNull
                if (perSec.isNotEmpty() && first != null && tReq != null) {
                    val k0 = Math.floorDiv(tReq - first, 1_000_000_000L)
                    val end = nxt?.tRequestNsOrNull
                    val k1 = Math.floorDiv((if (end != null) end - 1 else tReq) - first, 1_000_000_000L)
                    for (k in maxOf(0L, k0)..minOf(perSec.size - 1L, k1)) {
                        val secRow = perSec[k.toInt()].list() ?: continue
                        val lateVal = if (lateIdx in secRow.indices) secRow[lateIdx].dbl() ?: 0.0 else 0.0
                        if (lateVal > 0) flags += Flag("ACQUISITION_INVALID", "late callback (> ${py(LATE_GAP_MS)} ms) in second $k", "acq:$role:sec$k")
                        val fill = if (fillIdx in secRow.indices) secRow[fillIdx] else null
                        if (ring != null && ring != 0L && (fill.dbl() ?: 0.0) > RING_WARN_FRACTION * ring)
                            flags += Flag("DEGRADED_EVIDENCE", "ring fill ${py(fill)} B > 50% in second $k", "timing:$role:sec$k")
                    }
                }
                if (row.ctrlErrors != 0L) flags += Flag("DEGRADED_EVIDENCE", "${py(row.ctrlErrors)} control-transfer error(s) in the retune", "timing:$role:slot$s")
                if (row.clockBracketOk.toInt() == 0) flags += Flag("DEGRADED_EVIDENCE", "clock bracket violation", "timing:$role:slot$s")
                val late = if (row.hasRec && tReq != null) (tReq - row.tNomNs) / 1e6 else 0.0
                if (late > LATENESS_WARN_MS) flags += Flag("DEGRADED_EVIDENCE", "request lateness ${f("%.1f", late)} ms > ${py(LATENESS_WARN_MS)} ms", "timing:$role:slot$s")
                val tstate = row.tunerStateName
                val tdet = row.tunerDetail()
                val notLocked = row.hasRec && row.pllStatusName == "NOT_LOCKED"
                val deafKind = deaf[role to s]
                if (deafKind != null) flags += Flag("RECEIVER_FAULT", "DH-1 $deafKind (confirmed deaf dwell; observation invalid)", "equipment:$role:slot$s")
                if (notLocked) flags += Flag("RECEIVER_FAULT", "PLL not locked at librtlsdr's checks (tuning unverified)", "equipment:$role:slot$s")
                if (tstate == "UNEXPECTED_DIVIDER") {
                    if (deafKind != null || notLocked) flags += Flag("RECEIVER_FAULT",
                        "unexpected divider corroborated by ${if (deafKind != null) "deaf dwell" else "failed lock"}: $tdet", "equipment:$role:slot$s")
                    else flags += Flag("DEGRADED_EVIDENCE", "unexpected divider (review): $tdet", "equipment:$role:slot$s")
                }
                dh2[role to s]?.let { run ->
                    flags += if (bl != null) Flag("RECEIVER_FAULT", "DH-2 persistent asymmetry vs baseline (run ${run.firstSlot}-${run.lastSlot})",
                        "equipment:$role:dh2:${run.firstSlot}")
                    else Flag("DEGRADED_EVIDENCE", "DH-2 run on a session-median reference (receiver attribution uncertain)", "equipment:dh2:${run.firstSlot}")
                }
                val d = dual[s]
                if (d == null || !d.sharedValid) flags += Flag("INSUFFICIENT_DATA", "no shared-valid dual slot", "data:slot$s")
                else if ((if (role == "RX-A") d.aBlocks else d.bBlocks) < MIN_BLOCKS)
                    flags += Flag("INSUFFICIENT_DATA", "< $MIN_BLOCKS complete blocks", "data:$role:slot$s")
                val clip = clipMap[s] ?: 0.0
                if (clip > 0.0) flags += Flag("DEGRADED_EVIDENCE", "clipping: max block clipped fraction ${f("%.4f", clip)}", "clipping:$role:slot$s")
                if (floors.isNotEmpty() && d != null) {
                    val fl = floors[row.plannedHz.toLong()] ?: emptyMap()
                    val fa = d.aFloorDbfs; val fb = d.bFloorDbfs
                    if (fa != null && fb != null && fl["RX-A"] != null && fl["RX-B"] != null) {
                        val da = fa - fl.getValue("RX-A")!!; val db = fb - fl.getValue("RX-B")!!
                        val (mine, other) = if (role == "RX-A") da to db else db to da
                        if (Math.abs(mine) > FLOOR_REVIEW_DB && Math.abs(other) <= FLOOR_REVIEW_DB)
                            flags += Flag("DEGRADED_EVIDENCE", "noise floor ${f("%+.1f", mine)} dB from this receiver's baseline floor, other receiver " +
                                "${f("%+.1f", other)} dB (review)", "frontend:$role:slot$s")
                    }
                }
                out.getOrPut(s) { LinkedHashMap() }[role] = RoleResult(flags, tstate, tdet,
                    PRECEDENCE.firstOrNull { c -> flags.any { it.cls == c } } ?: "HEALTHY")
            }
        }
        val hard = inp.hardLimitFailures
        val counts = PRECEDENCE.associateWith { 0 }.toMutableMap()
        val slots = sortedMapOf<Long, SlotResult>()
        for ((s, per) in out) {
            val c = cal[s]
            var change: String? = null
            if (c != null) {
                val z = c["thresholds"].map()?.get("z").map() ?: emptyMap(); val ch = c["change_db"].map() ?: emptyMap()
                fun big(k: String) = Math.abs(z[k].dbl() ?: 0.0) >= 4 && Math.abs(ch[k].dbl() ?: 0.0) >= 3
                if (big("AB")) change = "DIFFERENTIAL"
                else if (big("A") && big("B") && (ch["A"].dbl() ?: 0.0) * (ch["B"].dbl() ?: 0.0) > 0) change = "COMMON_MODE"
            }
            val worst = per.values.minOfOrNull { PRECEDENCE.indexOf(it.cls) } ?: PRECEDENCE.indexOf("INSUFFICIENT_DATA")
            var cls = PRECEDENCE[worst]
            if (hard.isNotEmpty() && cls in setOf("HEALTHY", "DEGRADED_EVIDENCE", "INSUFFICIENT_DATA", "RECEIVER_FAULT"))
                cls = if (0 < worst) "ACQUISITION_INVALID" else cls
            if (cls == "HEALTHY" && change != null) cls = "HEALTHY_WITH_RF_CHANGE"
            slots[s] = SlotResult(per, cls, if (c != null) change else "NOT_EVALUATED (no calibrated VPR layer)")
            counts[cls] = counts.getValue(cls) + 1
        }
        val faults = out.flatMap { (s, per) -> listOf("RX-A", "RX-B").filter { r -> per[r]?.flags?.any { it.cls == "RECEIVER_FAULT" } == true }.map { it to s } }
            .sortedWith(compareBy({ it.second }, { it.first }))
        val reasons = mutableListOf<String>()
        if (deaf.isNotEmpty()) reasons += "confirmed deaf dwell(s): " + deaf.keys.sortedBy { it.second }.joinToString(", ") { "${it.first} slot ${it.second}" }
        if (hard.isNotEmpty()) reasons += "acquisition hard limit(s): " + hard.joinToString("; ")
        return Result(slots, counts, faults, deaf.isNotEmpty() || hard.isNotEmpty(), reasons, counts.getValue("DEGRADED_EVIDENCE") > 0, hard, bl != null)
    }
}
