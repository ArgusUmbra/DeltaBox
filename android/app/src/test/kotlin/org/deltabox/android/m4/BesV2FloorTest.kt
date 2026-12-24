package org.deltabox.android.m4

import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.PowerMonitor
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.sin
import kotlin.math.sqrt
import kotlin.random.Random

/**
 * Tests for BES v2 (deltabox.bes_baseline/2, deltabox.bes_rules/2) and the per-block bias-corrected 15th-percentile
 * in-band noise-floor estimator in PowerMonitor.  Verifies:
 *  - pure noise channels remain unbiased near 0 dB (no false non-QUIET);
 *  - crowded captures with strong adjacent stations no longer inflate the floor or misclassify a moderate station as QUIET;
 *  - strong stations classify OCCUPIED and quiet channels with strong adjacent leakage stay QUIET;
 *  - historical bes_baseline/1 models stay unchanged and are never silently reinterpreted under v2.
 */
class BesV2FloorTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 1_024_000
    private val win = 10_240
    private val fft = 1024

    private fun gauss(r: Random): Double {
        var u = 0.0
        while (u == 0.0) u = r.nextDouble()
        return sqrt(-2.0 * ln(u)) * cos(2.0 * PI * r.nextDouble())
    }

    /** Generate u8 IQ: white noise plus optional FM carriers (offsetHz -> amplitude). */
    private fun synthIq(nSamples: Int, noiseSigma: Double, carriers: List<Pair<Double, Double>>, seed: Int): ByteArray {
        val r = Random(seed)
        val out = ByteArray(2 * nSamples)
        val ph = DoubleArray(carriers.size)
        for (i in 0 until nSamples) {
            var re = noiseSigma * gauss(r)
            var im = noiseSigma * gauss(r)
            val t = i.toDouble() / rate
            for ((k, c) in carriers.withIndex()) {
                val (offHz, amp) = c
                val f = offHz + 75_000.0 * sin(2.0 * PI * 1_000.0 * t + k * 0.7)
                ph[k] += 2.0 * PI * f / rate
                re += amp * cos(ph[k])
                im += amp * sin(ph[k])
            }
            out[2 * i] = (127.5 + 127.5 * re).toInt().coerceIn(0, 255).toByte()
            out[2 * i + 1] = (127.5 + 127.5 * im).toInt().coerceIn(0, 255).toByte()
        }
        return out
    }

    private fun runMonitor(iq: ByteArray): List<Observation> {
        val m = PowerMonitor(rate, win, fft)
        val obs = ArrayList<Observation>()
        m.feed(iq, 0, iq.size, 0L, { it }) { obs += it }
        return obs
    }

    @Test fun `PowerMonitor robust floor is unbiased on white noise and immune to crowded adjacent stations`() {
        val n = win * 8                                                         // 8 complete 10 ms blocks
        // 1. Quiet pure noise channel
        val quietObs = runMonitor(synthIq(n, 0.02, emptyList(), seed = 10))
        val qV1 = quietObs.map { it.centerOverFloorDb }.average()
        val qV2 = quietObs.map { it.centerOverRobustFloorDb }.average()
        assertTrue("v1 quiet COF=$qV1", abs(qV1) < 0.8)
        assertTrue("v2 quiet COF=$qV2 should be unbiased near 0 dB", abs(qV2) < 0.8)

        // 2. Crowded capture: 4 strong adjacent FM stations at +-200, +-400 kHz + moderate +5.5 dB center station
        val crowded = listOf(-400_000.0 to 0.18, -200_000.0 to 0.18, 200_000.0 to 0.18, 400_000.0 to 0.18, 0.0 to 0.022)
        val crowdedObs = runMonitor(synthIq(n, 0.02, crowded, seed = 20))
        val cV1 = crowdedObs.map { it.centerOverFloorDb }.average()
        val cV2 = crowdedObs.map { it.centerOverRobustFloorDb }.average()
        assertTrue("v1 median floor should be severely inflated (negative COF), got $cV1", cV1 < -2.0)
        assertTrue("v2 robust floor should recover positive center height (>= 3 dB), got $cV2", cV2 >= 3.0)

        // 3. Quiet channel with strong adjacent stations (leakage check: center must stay < 3 dB)
        val adjOnly = listOf(-200_000.0 to 0.18, 200_000.0 to 0.18)
        val adjObs = runMonitor(synthIq(n, 0.02, adjOnly, seed = 30))
        val aV2 = adjObs.map { it.centerOverRobustFloorDb }.average()
        assertTrue("quiet channel between 2 strong neighbours stays < 3 dB, got $aV2", aV2 < 1.5)

        // 4. Strong station on center: >= 10 dB in both v1 and v2
        val strongObs = runMonitor(synthIq(n, 0.02, listOf(0.0 to 0.15), seed = 40))
        assertTrue(strongObs.map { it.centerOverFloorDb }.average() >= 10.0)
        assertTrue(strongObs.map { it.centerOverRobustFloorDb }.average() >= 10.0)
    }

    @Test fun `BES v2 rescues crowded-band stations from false QUIET while v1 stays unchanged`() {
        val fp = mapOf("sweep_sha256" to "x", "setup_label" to "bench", "gain_tenth_db_rx_a" to 37, "dwell_ms" to 200)
        val channels = listOf(88_100_000, 92_300_000, 95_700_000, 101_300_000)
        // Per channel: (power, v1Floor, robustFloor, center)
        val profiles = mapOf(
            88_100_000 to listOf(-25.0, -74.0, -75.0, -50.0),    // strong station (+24/+25 dB) -> OCCUPIED
            92_300_000 to listOf(-28.0, -64.6, -75.5, -71.9),    // crowded weak/moderate station (v1=-7.3 QUIET; v2=+3.6 UNCERTAIN)
            95_700_000 to listOf(-46.0, -74.5, -75.5, -75.4),   // true quiet channel (v1=-0.9 QUIET; v2=+0.1 QUIET)
            101_300_000 to listOf(-30.0, -70.2, -75.5, -71.0),   // crowded broadcast station (v1=-0.8 QUIET; v2=+4.5 UNCERTAIN)
        )
        fun mk(seed: Int): List<SlotMeasure> {
            val r = Random(seed); var slot = 1L; val out = ArrayList<SlotMeasure>()
            repeat(9) {
                for (hz in channels) {
                    val (pw, fl1, fl2, ctr) = profiles.getValue(hz)
                    val j = 0.2 * gauss(r)
                    out += SlotMeasure(slot++, hz, 9, pw + j, fl1, ctr, ctr - fl1, fl2, ctr - fl2)
                }
            }
            return out
        }
        val a = mk(1); val b = mk(2)
        val ab = a.zip(b).groupBy({ it.first.hz }, { it.first.powerDb - it.second.powerDb })
        val v1 = Bes.build("BES_V1", "2026-11-12T05:00:00Z", channels, mapOf("RX-A" to a, "RX-B" to b), ab, fp, emptyMap())
        val v2 = Bes.buildV2("BES_V2", "2026-11-12T05:00:00Z", channels, mapOf("RX-A" to a, "RX-B" to b), ab, fp, emptyMap())

        @Suppress("UNCHECKED_CAST")
        fun clsOf(m: Map<String, Any?>, hz: Int) = (m["frequencies"] as List<Map<String, Any?>>).first { it["hz"] == hz }["class"]
        assertEquals(Bes.SCHEMA, v1["schema"])
        assertEquals(Bes.SCHEMA_V2, v2["schema"])
        // v1 reproduces the historical bug on crowded channels
        assertEquals("QUIET", clsOf(v1, 92_300_000))
        assertEquals("QUIET", clsOf(v1, 101_300_000))
        // v2 fixes both crowded stations while preserving OCCUPIED and true QUIET
        assertEquals("OCCUPIED", clsOf(v2, 88_100_000))
        assertEquals("UNCERTAIN", clsOf(v2, 92_300_000))
        assertEquals("QUIET", clsOf(v2, 95_700_000))
        assertEquals("UNCERTAIN", clsOf(v2, 101_300_000))

        // v2 never silently falls back to v1 median floor when robustFloorDb is absent
        val noRobustA = a.map { it.copy(robustFloorDb = null, centerOverRobustFloorDb = null) }
        val v2Missing = Bes.buildV2("BES_MISS", "2026-11-12T05:00:00Z", channels, mapOf("RX-A" to noRobustA, "RX-B" to b), ab, fp, emptyMap())
        assertTrue(channels.all { clsOf(v2Missing, it) == "INSUFFICIENT" })
    }

    @Test fun `BaselineRegistry accepts both v1 historical and v2 baselines without reinterpreting v1`() {
        val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
        val fp = M4Analyzer.fingerprint(cfg, mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)), "bench", "0.4.8")
        val now = java.time.Instant.parse("2026-11-12T06:00:00Z").toEpochMilli()
        val r = BaselineRegistry(tmp.root) { now }
        val mV2: Map<String, Any?> = linkedMapOf("schema" to Bes.SCHEMA_V2, "rules" to Bes.RULES_V2, "baseline_id" to "B_V2",
            "created" to "2026-11-12T05:00:00Z", "fingerprint" to fp,
            "class_counts" to linkedMapOf("INSUFFICIENT" to 0, "OCCUPIED" to 37, "QUIET" to 32, "UNSTABLE" to 0, "UNCERTAIN" to 31),
            "frequencies" to (0 until 100).map { mapOf("hz" to 88_100_000 + it * 200_000) })
        val sha = Bes.sha256(mV2)
        val man = GateFixtures.manifest("B_V2", fp)
        assertEquals("CANDIDATE", r.consider(man, mV2, sha)["status"])
        assertEquals(emptyList<String>(), r.activateCandidate("B_V2", sha, "operator", cfg = cfg, setupLabel = "bench").second)
        val use = r.forInvestigation(cfg, "bench")
        assertTrue(use.toString(), use is BaselineUse.Usable && Bes.isV2(use.model))
        assertFalse(Bes.isV2(mapOf("schema" to Bes.SCHEMA)))
    }
}
