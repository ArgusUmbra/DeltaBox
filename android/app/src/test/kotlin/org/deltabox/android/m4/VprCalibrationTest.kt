package org.deltabox.android.m4

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.log10
import kotlin.math.pow
import kotlin.math.sqrt
import kotlin.random.Random

/**
 * 010U: the VPR calibration layer (deltabox.vpr_calibration/2; 4F.4A-M1 added the exclusion cases).
 * - **Synthetic controls:** a 100-channel FM plan at 200 kHz steps and a 1.024 MHz capture, with a baseline built by
 *   [Bes.build] from 9 noisy cycles and investigations of 3 cycles.
 *   - Noise-only sessions are negative controls.
 *   - Narrow emissions, single visits, band-wide, common-mode and speech cases show that genuine changes stay detectable
 *     and ordinary ones are explained.
 * - **Hardware parity:** the Kotlin layer on the first VPR control (010T) equals the Python reference
 *   (scripts/m4_vpr_calibration.py, the offline replay output).
 */
class VprCalibrationTest {
    private val channels = (0 until 100).map { 88_100_000 + it * 200_000 }
    private val rate = 1_024_000
    private val quiet = setOf(10, 20, 30, 45, 56, 62, 80)                       // channel indices that are QUIET (no station)
    private fun g(r: Random): Double { var u = 0.0; while (u == 0.0) u = r.nextDouble(); return sqrt(-2 * ln(u)) * cos(2 * PI * r.nextDouble()) }
    private fun level(i: Int) = if (i in quiet) -40.0 else -26.0 - (i % 7)
    private fun cof(i: Int) = if (i in quiet) 0.5 else 12.0 + (i % 5)

    private class Session(val a: MutableMap<Long, SlotMeasure>, val b: MutableMap<Long, SlotMeasure>, val vad: MutableMap<Long, VadClass>)

    /** [cycles] sweeps of every channel; slot = cycle * 100 + channel index (slot 0 is the initial tune and not measured) */
    private fun session(cycles: Int, seed: Int, sigma: Double = 0.25): Session {
        val r = Random(seed); val a = LinkedHashMap<Long, SlotMeasure>(); val b = LinkedHashMap<Long, SlotMeasure>(); val vad = LinkedHashMap<Long, VadClass>()
        for (c in 0 until cycles) for ((i, hz) in channels.withIndex()) {
            val s = (c * 100 + i).toLong(); if (s == 0L) continue
            val pa = level(i) + sigma * g(r); val pb = level(i) + 2.0 + sigma * g(r)
            val ca = cof(i) + sigma * g(r); val cb = cof(i) + 0.5 + sigma * g(r)
            a[s] = SlotMeasure(s, hz, 10, pa, -75.0, -75.0 + ca, ca); b[s] = SlotMeasure(s, hz, 10, pb, -75.0, -75.0 + cb, cb)
            vad[s] = if (i in quiet) VadClass.NOT_VOICE_LIKE else VadClass.UNCERTAIN
        }
        return Session(a, b, vad)
    }

    private fun dual(s: Session) = s.a.keys.map { k -> val a = s.a.getValue(k); val b = s.b.getValue(k)
        DualSlotLite(k, a.hz, true, null, a.powerDb, b.powerDb, a.powerDb - b.powerDb, k * 1000, k * 1000 + 120) }

    private val baseline: Map<String, Any?> by lazy {
        val s = session(9, 1)
        val ab = dual(s).groupBy({ it.hz }, { it.powerDiffDb!! })
        Bes.build("B", "2026-11-11T00:00:00Z", channels, mapOf("RX-A" to s.a.values.toList(), "RX-B" to s.b.values.toList()), ab,
            mapOf("setup_label" to "bench"), mapOf(M4AudioRecorder.VAD_FILE to "0".repeat(64)))
    }

    private fun quietHistory(voiced: Int = 0) = channels.associateWith { linkedMapOf("analysed" to 9, "VOICE_LIKE" to 0, "UNCERTAIN" to 0,
        "NOT_VOICE_LIKE" to 9, "SILENT" to 0) as Map<String, Int> }.toMutableMap().also { h ->
        if (voiced > 0) h[channels[10]] = linkedMapOf("analysed" to 9, "VOICE_LIKE" to voiced, "UNCERTAIN" to 2, "NOT_VOICE_LIKE" to 9 - voiced - 2, "SILENT" to 0) }

    private fun run(s: Session, history: Map<Int, Map<String, Int>>? = quietHistory()): Pair<List<VprResult>, VprCalibration.Result> {
        val d = dual(s); val ms = mapOf("RX-A" to s.a.values.toList(), "RX-B" to s.b.values.toList())
        val v1 = Vpr.analyze(d, ms, s.vad.mapValues { VadSlot(it.key, null, it.value, 0) }, baseline, emptyList())
        return v1 to VprCalibration.calibrate(d, ms, s.vad, baseline, emptyList(), channels, rate, history, v1)
    }

    /** a narrow emission at channel [i0] seen by RX-A, raising that slot's power by [x] dB; every capture containing it gains
     *  the same absolute power, and its own channel centre rises by at least as much (only [passes], null = all) */
    private fun emit(s: Session, i0: Int, x: Double, passes: Set<Int>? = null) {
        val hz0 = channels[i0]
        for ((k, m) in s.a.toMap()) {
            val p = (k / 100).toInt(); if (passes != null && p !in passes) continue
            if (abs(m.hz - hz0) >= rate / 2) continue
            val p0 = s.a[(p * 100 + i0).toLong()]?.powerDb ?: level(i0)
            val lin = 10.0.pow(p0 / 10) * (10.0.pow(x / 10) - 1)
            val np = 10 * log10(10.0.pow(m.powerDb / 10) + lin); val add = np - m.powerDb
            val c = if (m.hz == hz0) m.centerOverFloorDb!! + add else m.centerOverFloorDb
            s.a[k] = m.copy(powerDb = np, centerOverFloorDb = c)
        }
    }

    private fun shift(s: Session, idx: IntRange, role: String, x: Double) {
        val t = if (role == "RX-A") s.a else s.b
        for ((k, m) in t.toMap()) if (channels.indexOf(m.hz) in idx) t[k] = m.copy(powerDb = m.powerDb + x)
    }

    private fun at(r: VprCalibration.Result, i: Int) = r.slots.filter { it["hz"] == channels[i] }
    private fun positives(r: VprCalibration.Result) = r.slots.filter { it["outcome"] == "POSITIVE" }

    @Test fun `upper confidence factor of a small-sample MAD spread`() {
        assertEquals(3.06, VprCalibration.upperFactor(9)!!, 0.01)
        assertTrue(VprCalibration.upperFactor(30)!! < VprCalibration.upperFactor(9)!!)
        assertTrue(VprCalibration.upperFactor(400)!! < 1.2)
        assertNull(VprCalibration.upperFactor(1))
        assertEquals(5, VprCalibration.footprint(channels, rate))
    }

    @Test fun `noise-only sessions are negative controls and nothing flagged by vpr_rules 1 is dropped silently`() {
        var v1pos = 0
        for (seed in 100 until 120) {
            val (v1, cal) = run(session(3, seed))
            assertEquals("seed $seed: ${positives(cal).map { it["slot"] }}", 0, positives(cal).size)
            val bySlot = cal.slots.associateBy { it["slot"] }
            for (x in v1.filter { it.outcome == "POSITIVE" }) {
                v1pos++
                val c = bySlot.getValue(x.slot)
                assertTrue("slot ${x.slot} kept and explained", c["outcome"] != "NEGATIVE" && (c["explained_by"] as List<*>).isNotEmpty() || c["outcome"] == "POSITIVE")
            }
        }
        println("noise-only: vpr_rules/1 positives $v1pos over 20 sessions; calibrated 0")
    }

    @Test fun `a persistent narrow differential emission is POSITIVE HIGH at its channel and its neighbours are shared capture`() {
        val s = session(3, 7); emit(s, 30, 8.0)
        val (_, cal) = run(s)
        val own = at(cal, 30)
        assertEquals(3, own.size)
        own.forEach { assertEquals("POSITIVE", it["outcome"]); assertEquals("RF_DIFFERENTIAL_LOCAL", it["classification"]); assertEquals("HIGH", it["confidence"]) }
        for (i in listOf(28, 29, 31, 32)) at(cal, i).forEach { assertTrue("neighbour $i ${it["classification"]}", it["outcome"] != "POSITIVE") }
        val shared = (28..32).filter { it != 30 }.flatMap { at(cal, it) }.filter { it["classification"] == "RF_CHANGE_ORDINARY_EXPLANATION_FITS" }
        assertTrue(shared.all { (it["explained_by"] as List<*>).any { e -> e.toString().startsWith("SHARED_CAPTURE") } })
        val grp = cal.groups.first { (it["slots"] as List<*>).contains(130L) }
        assertEquals("LOCAL", grp["type"])
    }

    @Test fun `a single-visit emission is kept at LOW confidence`() {
        val s = session(3, 8); emit(s, 45, 10.0, passes = setOf(1))
        val (_, cal) = run(s)
        val own = at(cal, 45)
        assertEquals(listOf("NEGATIVE", "POSITIVE", "NEGATIVE"), own.map { it["outcome"] })
        assertEquals("LOW", own[1]["confidence"])
        assertTrue((own[1]["reasons"] as List<*>).any { it.toString().startsWith("single observation") })
    }

    @Test fun `a band-wide RX-B change is explained, not detected`() {
        val s = session(3, 9); shift(s, 40..60, "RX-B", -5.0)
        val (v1, cal) = run(s)
        assertTrue(v1.count { it.outcome == "POSITIVE" } > 10)
        assertEquals(0, positives(cal).size)
        val rf = cal.slots.filter { it["classification"] == "RF_CHANGE_ORDINARY_EXPLANATION_FITS" }
        assertTrue(rf.isNotEmpty() && rf.all { (it["tests"] as Map<*, *>)["band_wide"] == true || (it["tests"] as Map<*, *>)["shared_capture"] == true })
        assertTrue(cal.groups.any { it["type"] == "BAND_WIDE" })
    }

    @Test fun `an emission standing out of a band-wide drift stays detectable`() {
        val s = session(3, 10); shift(s, 40..55, "RX-B", 3.0); emit(s, 56, 10.0)
        val (_, cal) = run(s)
        assertTrue(at(cal, 56).all { it["outcome"] == "POSITIVE" })
    }

    @Test fun `a common-mode change is not a candidate`() {
        val s = session(3, 11); shift(s, 70..74, "RX-A", 6.0); shift(s, 70..74, "RX-B", 6.0)
        val (_, cal) = run(s)
        assertEquals(0, positives(cal).size)
        assertTrue(cal.slots.any { it["classification"] == "COMMON_MODE_CHANGE" })
    }

    @Test fun `speech-like audio is weighed against the baseline audio history`() {
        fun speech(history: Map<Int, Map<String, Int>>?, centreRise: Double = 0.0): List<Map<String, Any?>> {
            val s = session(3, 12)
            for (p in 0 until 3) { val k = (p * 100 + 10).toLong(); s.vad[k] = VadClass.VOICE_LIKE
                if (centreRise > 0) s.a[k] = s.a.getValue(k).let { it.copy(centerOverFloorDb = it.centerOverFloorDb!! + centreRise) } }
            return at(run(s, history).second, 10)
        }
        speech(quietHistory()).forEach { assertEquals("SPEECH_ON_QUIET_CHANNEL", it["classification"]); assertEquals("HIGH", it["confidence"]) }
        speech(quietHistory(voiced = 2)).forEach { assertEquals("INCONCLUSIVE", it["outcome"]); assertEquals("SPEECH_LIKE_CONTENT_IN_BASELINE", it["classification"]) }
        speech(null).forEach { assertEquals("SPEECH_HISTORY_UNAVAILABLE", it["classification"]); assertEquals("INCONCLUSIVE", it["outcome"]) }
        speech(quietHistory(voiced = 2), centreRise = 8.0).forEach { assertEquals("SPEECH_WITH_RF_SUPPORT", it["classification"]) }
    }

    @Test fun `baseline audio history is accepted only when it is the model's source file`() {
        val rows = "{\"slot\": 1, \"class\": \"VOICE_LIKE\"}\n{\"slot\": 2, \"class\": \"UNCERTAIN\"}\n".toByteArray()
        val sha = org.deltabox.android.record.hex(java.security.MessageDigest.getInstance("SHA-256").digest(rows))
        val model = mapOf("baseline_id" to "B", "source_files" to mapOf(M4AudioRecorder.VAD_FILE to sha))
        val (ok, note) = VprCalibration.historyFrom(rows, model)
        assertEquals(listOf(1L to "VOICE_LIKE", 2L to "UNCERTAIN"), ok); assertTrue(note.contains("authenticated"))
        assertNull(VprCalibration.historyFrom(rows + "x".toByteArray(), model).first)
        assertTrue(VprCalibration.historyFrom(rows + "x".toByteArray(), model).second.startsWith("refused"))
        assertNull(VprCalibration.historyFrom(null, model).first)
        assertNull(VprCalibration.historyFrom(rows, mapOf("baseline_id" to "B")).first)
        val h = VprCalibration.vadHistory(ok!!, channels, emptySet())
        assertEquals(1, h.getValue(channels[1])["VOICE_LIKE"]); assertEquals(1, h.getValue(channels[2])["UNCERTAIN"])
    }

    @Test fun `4F4A-M1 - an excluded baseline visit can neither explain away a speech candidate nor complete the minimum history`() {
        fun classes(rows: List<Pair<Long, String>>, excluded: Set<Long>): Set<Any?> {
            val s = session(3, 12)
            for (p in 0 until 3) s.vad[(p * 100 + 10).toLong()] = VadClass.VOICE_LIKE
            val h = quietHistory().also { it.remove(channels[10]) } + VprCalibration.vadHistory(rows, channels, excluded)
            val r = run(s, h).second
            // nothing outside the affected channel, and no RF outcome, may depend on the audio history
            assertEquals(emptyList<Any?>(), positives(r).filter { it["hz"] != channels[10] })
            return at(r, 10).map { it["classification"] }.toSet()
        }
        val nine = (0 until 9).map { (it * 100 + 10).toLong() to if (it == 4) "VOICE_LIKE" else "SILENT" }
        assertEquals(setOf("SPEECH_LIKE_CONTENT_IN_BASELINE"), classes(nine, emptySet()))          // version 1 behaviour
        assertEquals(setOf("SPEECH_ON_QUIET_CHANNEL"), classes(nine, setOf(410L)))                 // its only voiced visit was excluded
        assertEquals(setOf("SPEECH_LIKE_CONTENT_IN_BASELINE"), classes(nine, setOf(510L)))         // the valid voiced visit is kept
        val five = nine.take(5).map { it.first to "SILENT" }
        assertEquals(setOf("SPEECH_ON_QUIET_CHANNEL"), classes(five, emptySet()))
        assertEquals(setOf("SPEECH_HISTORY_UNAVAILABLE"), classes(five, setOf(10L)))               // 4 of the required 5 remain
    }

    // ------------------------------------------------------------------ hardware: the first VPR control (010T)
    private val inv = File(GateFixtures.PROCESSED, "phase8_task010t_vpr_first/20261111_000001_android_m4_inv")
    private val bes = File(GateFixtures.PROCESSED, "phase8_task010r_m42_bes_hw/transfer/20261110_000008_android_m4_bes")
    private val reference = File(GateFixtures.PROCESSED, "phase8_task010u_vpr_calibration/offline/target_vpr_calibrated.jsonl")

    private fun lines(f: File) = f.readLines().filter { it.isNotBlank() }.map { org.deltabox.android.record.JsonRead.parse(it) as Map<*, *> }
    private fun n(m: Map<*, *>, k: String) = (m[k] as Number?)

    @Test fun `hardware 010T - the Kotlin layer equals the Python reference and explains all 11 vpr_rules 1 positives`() {
        assumeTrue("010T/010R evidence and the offline replay are local only", inv.isDirectory && bes.isDirectory && reference.isFile)
        val plan = GateFixtures.json(File(inv, "dual_sweep_plan.json"))
        @Suppress("UNCHECKED_CAST") val ch = ((plan["sweep"] as Map<*, *>)["channels_hz"] as List<Number>).map { it.toInt() }
        fun rows(role: String) = lines(File(inv, "timeline_${role.last()}.jsonl")).filter { it["status"] != "CANCELLED" }.map { r ->
            val st = r["status"]; val slot = n(r, "slot")!!.toLong()
            RxRowLite(slot, ch[(slot % ch.size).toInt()], st in setOf("OK", "INITIAL") && r["readback_hz"] == r["planned_hz"],
                st in setOf("OK", "RETUNE_FAILED", "INITIAL"), n(r, "accepted_at_request")?.toLong() ?: -1L,
                n(r, "valid_from_accepted")?.toLong() ?: (1L shl 62)) }
        fun blocks(role: String) = lines(File(inv, "blocks_${role.last()}.jsonl")).map { b ->
            BlockLite(n(b, "from_accepted")!!.toLong(), n(b, "to_accepted")!!.toLong(), n(b, "t_end_ns")!!.toLong(), n(b, "power_dbfs")!!.toDouble(),
                n(b, "noise_floor_dbfs_per_bin")!!.toDouble(), n(b, "center_dbfs_per_bin")?.toDouble(), n(b, "center_over_floor_db")?.toDouble(),
                b["complete"] == true) }
        val measures = listOf("RX-A", "RX-B").associateWith { Bes.slotMeasures(rows(it), blocks(it)) }
        val dual = lines(File(inv, "dual_slots.jsonl")).map { d -> DualSlotLite(n(d, "slot")!!.toLong(), n(d, "planned_hz")!!.toInt(), d["shared_valid"] == true,
            d["invalid_reason"] as String?, n(d, "a_power_dbfs")?.toDouble(), n(d, "b_power_dbfs")?.toDouble(), n(d, "power_diff_db")?.toDouble(),
            n(d, "overlap_start_ns")?.toLong(), n(d, "overlap_end_ns")?.toLong()) }
        val vad = lines(File(inv, "vad_slots.jsonl")).associate { n(it, "slot")!!.toLong() to VadClass.valueOf(it["class"] as String) }
        val model = GateFixtures.json(File(bes, "bes_baseline.json"))
        val (hrows, note) = VprCalibration.historyFrom(File(bes, M4AudioRecorder.VAD_FILE).readBytes(), model)
        assertNotNull(note, hrows)
        val v1 = Vpr.analyze(dual, measures, vad.mapValues { VadSlot(it.key, null, it.value, 0) }, model, emptyList())
        assertEquals(11, v1.count { it.outcome == "POSITIVE" })
        val cal = VprCalibration.calibrate(dual, measures, vad, model, emptyList(), ch, 1_024_000, VprCalibration.vadHistory(hrows!!, ch, VprCalibration.excludedSlots(model)!!), v1)
        val ref = lines(reference)
        assertEquals(ref.size, cal.slots.size)
        for ((k, p) in cal.slots.zip(ref)) {
            for (key in listOf("slot", "outcome", "classification", "confidence", "group"))
                assertEquals("slot ${k["slot"]} $key", p[key]?.toString(), k[key]?.toString())
            assertEquals("slot ${k["slot"]} explanations", (p["explained_by"] as List<*>).map { it.toString().substringBefore(':') },
                (k["explained_by"] as List<*>).map { it.toString().substringBefore(':') })
            val zk = ((k["thresholds"] as Map<*, *>?)?.get("z") as Map<*, *>?)?.get("AB") as Double?
            val zp = (((p["thresholds"] as Map<*, *>?)?.get("z") as Map<*, *>?)?.get("AB") as Number?)?.toDouble()
            if (zp != null) assertEquals("slot ${k["slot"]} z", zp, zk!!, 5e-3)
        }
        assertEquals(0, positives(cal).size)
        val v1pos = v1.filter { it.outcome == "POSITIVE" }.map { it.slot }.toSet()
        assertTrue(cal.slots.filter { it["slot"] in v1pos }.all { it["outcome"] == "INCONCLUSIVE" && (it["explained_by"] as List<*>).isNotEmpty() })
    }
}
