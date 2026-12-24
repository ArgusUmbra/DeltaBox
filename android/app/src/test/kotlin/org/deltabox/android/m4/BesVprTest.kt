package org.deltabox.android.m4

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.sqrt
import kotlin.random.Random

/**
 * BES classes and VPR outcomes on synthetic slot measurements (the evidence-level inputs of the rules).  Channel
 * "profiles" give each receiver's slot power, floor and centre-channel height per cycle.
 */
class BesVprTest {
    private val fp = mapOf("sweep_sha256" to "x", "setup_label" to "bench", "gain_tenth_db_rx_a" to 37)
    private fun g(r: Random): Double { var u = 0.0; while (u == 0.0) u = r.nextDouble(); return sqrt(-2 * ln(u)) * cos(2 * PI * r.nextDouble()) }

    /** [cycles] slots per frequency; power = level + sigma * N(0,1); centre height cof */
    private fun measures(hzLevels: Map<Int, Triple<Double, Double, Double>>, cycles: Int, seed: Int, offsetDb: Double = 0.0): List<SlotMeasure> {
        val r = Random(seed); var slot = 1L; val out = ArrayList<SlotMeasure>()
        repeat(cycles) { for ((hz, p) in hzLevels) {
            val (level, sigma, cof) = p
            val pw = level + offsetDb + sigma * g(r); val floor = -60.0 + offsetDb
            out += SlotMeasure(slot++, hz, 9, pw, floor, floor + cof, cof)
        } }
        return out
    }

    private fun abFrom(a: List<SlotMeasure>, b: List<SlotMeasure>) = a.zip(b).groupBy({ it.first.hz }, { it.first.powerDb - it.second.powerDb })

    private val bands = mapOf(
        88_100_000 to Triple(-20.0, 0.4, 25.0),       // strong station
        88_300_000 to Triple(-45.0, 0.3, 0.5),        // quiet channel
        88_500_000 to Triple(-30.0, 4.0, 6.0),        // fading, variable
        88_700_000 to Triple(-42.0, 0.8, 5.0))        // weak / ambiguous

    private fun baseline(cycles: Int = 9, bOffset: Double = 0.0): Map<String, Any?> {
        val a = measures(bands, cycles, 1); val b = measures(bands, cycles, 2, bOffset)
        return Bes.build("BES1", "2026-11-09T10:00:00Z", bands.keys.toList(), mapOf("RX-A" to a, "RX-B" to b), abFrom(a, b), fp, emptyMap())
    }

    @Suppress("UNCHECKED_CAST") private fun cls(m: Map<String, Any?>, hz: Int) =
        (m["frequencies"] as List<Map<String, Any?>>).first { it["hz"] == hz }["class"]

    @Test fun `BES classes - occupied, quiet, unstable, uncertain, insufficient - and a known receiver offset`() {
        val m = baseline(bOffset = -6.0)                                        // RX-B 6 dB less (antenna, cable or gain)
        assertEquals("OCCUPIED", cls(m, 88_100_000)); assertEquals("QUIET", cls(m, 88_300_000))
        assertEquals("UNSTABLE", cls(m, 88_500_000)); assertEquals("UNCERTAIN", cls(m, 88_700_000))
        @Suppress("UNCHECKED_CAST") val f = (m["frequencies"] as List<Map<String, Any?>>).first { it["hz"] == 88_100_000 }
        assertEquals(6.0, ((f["ab_diff_db"] as Map<*, *>)["median"] as Double), 0.6)  // the normal A-B difference is learned
        val few = baseline(cycles = 4)
        assertTrue(bands.keys.all { cls(few, it) == "INSUFFICIENT" })
        assertEquals(Bes.sha256(m), Bes.sha256(baseline(bOffset = -6.0)))      // deterministic
    }

    @Test fun `configuration changes invalidate comparison - the app version does not`() {
        val m = baseline()
        assertTrue(Bes.incompatibilities(m, fp + ("app_version" to "other")).isEmpty())
        assertEquals(1, Bes.incompatibilities(m, fp + ("gain_tenth_db_rx_a" to 49)).size)
        assertTrue(Bes.incompatibilities(m, fp + ("setup_label" to "moved antenna")).first().startsWith("setup_label"))
    }

    private fun dual(slot: Long, hz: Int, a: Double, b: Double, shared: Boolean = true) =
        DualSlotLite(slot, hz, shared, if (shared) null else "RX-B did not retune", a, b, a - b, 0, 1)

    private fun inv(levels: Map<Int, Pair<Double, Double>>, vad: Map<Int, VadClass> = emptyMap(), base: Map<String, Any?>? = baseline(),
                    incompat: List<String> = emptyList(), shared: Boolean = true): List<VprResult> {
        var s = 100L; val a = ArrayList<SlotMeasure>(); val b = ArrayList<SlotMeasure>(); val d = ArrayList<DualSlotLite>(); val v = HashMap<Long, VadSlot>()
        for ((hz, p) in levels) {
            val slot = s++
            a += SlotMeasure(slot, hz, 9, p.first, -60.0, null, null); b += SlotMeasure(slot, hz, 9, p.second, -60.0, null, null)
            d += dual(slot, hz, p.first, p.second, shared)
            v[slot] = VadSlot(slot, null, vad[hz] ?: VadClass.NOT_VOICE_LIKE, 0)
        }
        return Vpr.analyze(d, mapOf("RX-A" to a, "RX-B" to b), v, base, incompat)
    }

    @Test fun `VPR - unchanged, common-mode, differential, voice on quiet and occupied channels`() {
        val q = 88_300_000; val st = 88_100_000
        val same = inv(mapOf(st to (-20.0 to -20.0), q to (-45.0 to -45.0)))
        assertTrue(same.all { it.outcome == "NEGATIVE" && !it.differential })
        val common = inv(mapOf(q to (-37.0 to -37.0))).single()                  // +8 dB on both: environmental
        assertEquals("NEGATIVE", common.outcome); assertTrue(common.commonMode && !common.differential)
        val diff = inv(mapOf(q to (-37.0 to -45.0))).single()                    // +8 dB at RX-A only
        assertEquals("POSITIVE", diff.outcome); assertTrue(diff.differential)
        val voiceQuiet = inv(mapOf(q to (-45.0 to -45.0)), mapOf(q to VadClass.VOICE_LIKE)).single()
        assertEquals("POSITIVE", voiceQuiet.outcome)
        val voiceStation = inv(mapOf(st to (-20.0 to -20.0)), mapOf(st to VadClass.VOICE_LIKE)).single()
        assertEquals("NEGATIVE", voiceStation.outcome); assertTrue(voiceStation.reasons.single().contains("expected broadcast"))
        val unclear = inv(mapOf(q to (-45.0 to -45.0)), mapOf(q to VadClass.UNCERTAIN)).single()
        assertEquals("INCONCLUSIVE", unclear.outcome)
    }

    @Test fun `a learned receiver offset is normal - insufficient evidence is inconclusive, never anomalous`() {
        val b = baseline(bOffset = -6.0)
        assertEquals("NEGATIVE", inv(mapOf(88_300_000 to (-45.0 to -51.0)), base = b).single().outcome)
        for (r in listOf(inv(mapOf(88_300_000 to (-37.0 to -45.0)), base = null), inv(mapOf(88_300_000 to (-37.0 to -45.0)), incompat = listOf("setup_label")),
                         inv(mapOf(88_300_000 to (-37.0 to -45.0)), shared = false), inv(mapOf(88_300_000 to (-37.0 to -45.0)), base = baseline(cycles = 4))))
            assertEquals("INCONCLUSIVE", r.single().outcome)
    }

    /** natural variation and injected A-only changes: false-positive and detection rates of the differential rule */
    @Test fun `differential rule - false positives under natural variation and detection of injected changes`() {
        val r = Random(42); val sigma = 1.0; val nTrials = 400
        val levels = (0 until 20).associate { 90_000_000 + it * 200_000 to Triple(-40.0 + it, sigma, 0.5) }
        var falsePos = 0; var trials = 0
        val det = sortedMapOf(2.0 to 0, 4.0 to 0, 6.0 to 0, 8.0 to 0, 12.0 to 0)
        repeat(nTrials / 20) { t ->
            val a = measures(levels, 9, 1000 + t); val b = measures(levels, 9, 2000 + t)
            val base = Bes.build("B$t", "2026-11-09T10:00:00Z", levels.keys.toList(), mapOf("RX-A" to a, "RX-B" to b), abFrom(a, b), fp, emptyMap())
            for ((hz, p) in levels) {
                val pa = p.first + sigma * g(r); val pb = p.first + sigma * g(r)
                if (inv(mapOf(hz to (pa to pb)), base = base).single().differential) falsePos++
                trials++
                for (k in det.keys.toList()) if (inv(mapOf(hz to (pa + k to pb)), base = base).single().differential) det[k] = det.getValue(k) + 1
            }
        }
        println("VPR differential rule (sigma 1 dB per receiver, 9-cycle baselines): false positives $falsePos/$trials; " +
            "detections by injected A-only change ${det.mapValues { "${it.value}/$trials" }}")
        // characterisation (reported above), not a validation: with 9-cycle baselines the robust spread estimate is noisy
        // and the 3 dB minimum change then decides; the bound is a regression guard, not a confidence statement
        assertTrue("false positives $falsePos", falsePos <= trials * 3 / 100)
        assertTrue(det.getValue(12.0) >= trials * 95 / 100)
        assertFalse(det.getValue(2.0) > trials / 10)
    }

    @Test fun `DCE counts each correlated evidence group once - the Delta Index stays disabled`() {
        fun e(id: String, det: String, groups: List<String>) = DetectorEvent(id, det, "1", "t", "POSITIVE", 88_300_000, 7, 0, 1, emptyMap(),
            emptyMap(), emptyList(), groups, emptyList())
        val c = DeltaCorrelationEngine.combine(listOf(e("a", "VPR", listOf("rf:RX-A:slot:7", "audio:RX-A:slot:7")),
            e("b", "SCID", listOf("rf:RX-A:slot:7")))).single()
        assertEquals(2, c.independentGroups)
        assertEquals(listOf<String>(), c.contributions[1]["counted_groups"])
        assertEquals("DISABLED", c.index.status); assertEquals(null, c.index.score)
        assertTrue(DetectorRegistry.DETECTORS.count { it["status"] == "IMPLEMENTED_M4" } == 2)
    }
}

class M4ProtocolPinTest {
    /** registered in verify_android_dual_sweep_session.py (acquisition) and verify_android_m4_session.py (analysis) */
    @Test fun `the M4-DS1 definition is the registered one and keeps the M3-DS1 acquisition criteria`() {
        assertEquals("b386b888fef88f0afe16835fb9931d9ebc8dda606a58d62e67d8d0df708bae8f", M4Protocol.sha256)
        assertEquals(org.deltabox.android.m3.M3Protocol.definition["criteria"], M4Protocol.definition["criteria"])
        assertEquals(org.deltabox.android.m3.M3Protocol.definition["overlap_rule"], M4Protocol.definition["overlap_rule"])
    }
}
