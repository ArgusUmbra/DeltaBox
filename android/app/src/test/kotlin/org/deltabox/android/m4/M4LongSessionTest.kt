package org.deltabox.android.m4

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.TestJson
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.FakeRxD
import org.deltabox.android.m3.TimelineEvent
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * 010O: the 180 s BES on the production plan (100 channels, 200 ms dwell, 900 slots), as the device runs it, on the
 * software receivers.  The JVM lateness limit is 150 ms as in the other logic tests; the stall limit and the event
 * queue are the production values unless stated.
 */
class M4LongSessionTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000
    private val pass = DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)

    private fun cfg(queue: Int = 1024) = DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS, rate = rate,
        recordStartBytes = 12_800, recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
        blockSamples = 640, maxStartLatenessMs = 150, eventQueueCapacity = queue)

    private fun run(name: String, c: DualConfig, an: M4Analysis, a: FakeRxD = FakeRxD(1, rate), b: FakeRxD = FakeRxD(2, rate),
                    hook: (TimelineEvent) -> Unit): Pair<Map<String, Any?>, File> {
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession(name)
        val s = DualSweepSession(c, a, b, dir, mapOf("run_id" to name, "simulated" to true,
            "host" to mapOf("app_version" to "test")), Preflight.run(dir, 4096), CountingSink(2_000), pass, DspEngines.KOTLIN,
            protocol = M4Protocol, analysis = an, beforeTimelineWrite = hook)
        return s.run() to File(tmp.root, name)
    }

    private fun lines(d: File, f: String) = File(d, f).readLines().map { TestJson.parse(it) as Map<*, *> }
    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>

    @Test fun `a 180 s BES on the production plan sweeps every slot with slow evidence writes - 900 slots, ordered, sealed`() {
        val an = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN)
        // 80 ms per timeline event: 160 ms of writing per 200 ms slot, far above the device's measured writer cost
        val (m, d) = run("LONG_BES", cfg(), an) { Thread.sleep(80) }
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(899L, (m.sub("dual")["slots_issued"] as Number).toLong())
        val epoch = (m.sub("clock")["plan_epoch_ns"] as Number).toLong()
        for (f in listOf("A", "B")) {
            val rows = lines(d, "timeline_$f.jsonl")
            assertEquals((0L..899L).toList(), rows.map { (it["slot"] as Number).toLong() })            // every slot, in order
            assertTrue(rows.drop(1).all { (it["t_nominal_ns"] as Number).toLong() == epoch + (it["slot"] as Number).toLong() * 200_000_000L })
            val missed = rows.count { it["status"] == "MISSED_DEADLINE" }
            assertTrue("RX-$f missed $missed of 899", missed <= 9)                                       // JVM timer noise only
        }
        val ev = m.sub("event_log")
        assertEquals(0L, ev["lost"]); assertEquals(1800L, ev["written"])
        assertEquals(false, m.sub("stall_guard")["triggered"])
        // the baseline: each of the 100 frequencies seen in 9 cycles on both receivers
        val (model, sha) = an.produced!!
        assertEquals(100, (model["frequencies"] as List<*>).size)
        val counts = model["class_counts"] as Map<*, *>
        println("LONG_BES classes $counts shared ${m.sub("dual")["shared_valid_fraction"]} writer ${ev["write_ms_mean"]} ms mean, " +
            "queue high water ${ev["queue_high_water"]}; gate: ${BaselineGate.evaluate(m, model)}")
        assertTrue("INSUFFICIENT ${counts["INSUFFICIENT"]}", (counts["INSUFFICIENT"] as Int) <= 5)
        assertEquals(sha, Bes.sha256(model))
        assertTrue(File(d, "seal.json").readText().contains("\"timeline_A.jsonl\""))
    }

    @Test fun `regression 010N - the per-row cost that froze both receivers at slot 1 now fails explicitly and early`() {
        // the cost measured on the device (about 435 ms per timeline row) lands on the writer, not the scheduler: the sweep
        // keeps retuning; the writer cannot keep up (2 events per 200 ms slot), so the bounded queue overflows and the
        // session stops INCOMPLETE with the loss declared -- never 180 s on one frequency
        val an = M4Analysis(Purpose.BASELINE, "bench", vad = VadEngines.KOTLIN)
        val t0 = System.nanoTime()
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate)
        val (m, d) = run("REGRESSION_010N", cfg(queue = 128), an, a, b) { Thread.sleep(435) }
        val wall = (System.nanoTime() - t0) / 1e9
        assertEquals(M2Status.INCOMPLETE, m["status"])
        assertTrue(m["incomplete_reasons"].toString(), m["incomplete_reasons"].toString().contains("event_log_overflow"))
        assertTrue("wall $wall s", wall < 60.0)
        val issued = (m.sub("dual")["slots_issued"] as Number).toLong()
        // the receivers' own retune calls (010N: 1 of 414); the manifest counts only what was recorded, which is less
        for ((role, rx) in listOf("RX-A" to a, "RX-B" to b)) {
            val retuned = rx.retunes.size.toLong()
            assertTrue("$role retuned $retuned of $issued", retuned >= issued - 3 && retuned > 30)
            assertTrue((m.sub("sweep").sub(role)["slots_executed"] as Number).toLong() < retuned)
        }
        assertTrue((m.sub("event_log")["lost"] as Long) > 0)
        assertTrue(BaselineGate.evaluate(m, an.produced?.first).any { it.startsWith("acquisition INCOMPLETE") })
        assertTrue(File(d, "seal.json").isFile)
    }
}
