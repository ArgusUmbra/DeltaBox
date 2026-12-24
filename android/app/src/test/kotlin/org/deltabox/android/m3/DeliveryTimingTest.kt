package org.deltabox.android.m3

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Receiver
import org.deltabox.android.m21.TestJson
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.deltabox.android.stream.DeliveryTiming
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * 010Q: the per-second delivery timing a driver measures (native: dbx_stream.c, tested on the host) and the phone's
 * environment reach the sealed manifest; both receivers still sweep the one plan; the criteria figure is unchanged.
 */
class DeliveryTimingTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000

    /** as the native layout: per second (callbacks, max, min, late, max fill); largest (t, gap, delivered before, fill) */
    private val timing = DeliveryTiming(
        seconds = listOf(longArrayOf(62, 16_000_000, 15_900_000, 0, 0), longArrayOf(63, 32_217_977, 1_000_000, 1, 98_304)),
        largest = listOf(longArrayOf(53_441_000_000_000, 32_217_977, 4_915_200, 98_304), longArrayOf(53_440_000_000_000, 16_100_000, 32_768, 0)),
        lateGapMs = 30, bufLen = 32_768, rate = 1_024_000)

    @Test fun `the timing summary locates a late callback with its time, depth and the nominal cadence`() {
        val m = timing.toMap()
        assertEquals(16.0, m["nominal_interval_ms"]); assertEquals(30L, m["late_threshold_ms"])
        assertEquals(1L, m["late_total"]); assertEquals(listOf(1), m["late_seconds"])
        assertEquals(32.218, m["per_second_max_gap_ms_max"])
        val rows = (m["per_second"] as Map<*, *>)["rows"] as List<*>
        assertEquals(listOf(63L, 32.218, 1.0, 1L, 98_304L), rows[1])
        val top = (m["largest"] as List<*>)[0] as Map<*, *>
        assertEquals(53_441_000_000_000L, top["t_ns"]); assertEquals(32.218, top["gap_ms"]); assertEquals(98_304L, top["ring_fill_bytes"])
    }

    @Test fun `timing and environment are sealed into the manifest while both receivers keep sweeping`() {
        class Timed(val f: FakeRxD) : M21Receiver by f { override fun deliveryTiming(rate: Int?) = timing }
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate)
        val c = DualConfig(base = M21Config(sweep = SweepPlan(startHz = 88_100_000, stopHz = 88_500_000, dwellMs = 200), rate = rate,
            streamMs = 3_000, recordStartBytes = 12_800, recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640, maxStartLatenessMs = 150)
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession("TIMING")
        val m = DualSweepSession(c, Timed(a), Timed(b), dir, mapOf("run_id" to "TIMING", "simulated" to true), Preflight.run(dir, 4096),
            CountingSink(2_000), DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0), DspEngines.KOTLIN,
            environment = { mapOf("thermal_status_at_start" to 0, "samples" to emptyList<Any>()) }).run()
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        val disk = TestJson.parse(File(tmp.root, "TIMING/manifest.json").readText()) as Map<*, *>
        for (role in listOf("RX-A", "RX-B")) {
            val rx = (disk["receivers"] as Map<*, *>)[role] as Map<*, *>
            assertEquals(1L, (rx["delivery_timing"] as Map<*, *>)["late_total"])
            assertTrue((rx["stats"] as Map<*, *>).containsKey("max_callback_gap_ns"))      // the criterion's figure is unchanged
        }
        assertEquals(0L, (disk["environment"] as Map<*, *>)["thermal_status_at_start"])
        assertTrue(File(tmp.root, "TIMING/seal.json").readText().contains("\"manifest.json\""))
        // both receivers followed the same plan, retuning throughout
        val ta = File(tmp.root, "TIMING/timeline_A.jsonl").readLines().map { TestJson.parse(it) as Map<*, *> }
        val tb = File(tmp.root, "TIMING/timeline_B.jsonl").readLines().map { TestJson.parse(it) as Map<*, *> }
        assertEquals(ta.map { it["slot"] to it["planned_hz"] }, tb.map { it["slot"] to it["planned_hz"] })
        assertTrue(a.retunes.size >= ta.size - 3 && b.retunes.size >= tb.size - 3 && ta.size >= 13)
        assertEquals(setOf(88_100_000L, 88_300_000L, 88_500_000L), ta.filter { it["status"] == "OK" }.map { it["readback_hz"] }.toSet())
    }
}
