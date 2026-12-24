package org.deltabox.android.m3

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.KotlinFmEngine
import org.deltabox.android.m21.KotlinMonitorEngine
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.MonitorEngine
import org.deltabox.android.m21.TestJson
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest

/**
 * 010N: the scheduler is independent of evidence recording; the stall guard; sealing after a failure; loss accounting.
 * The same JVM timing as the other M3 logic tests: 400 ms dwell, 150 ms lateness limit; the stall limit is the
 * production value (10 consecutive slots).
 */
class DualSweepStallTest {
    @get:Rule val tmp = TemporaryFolder()
    private val rate = 64_000
    private val pass = DspPreflight("test: 2 monitors + FM", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)

    private fun cfg(ms: Long, queue: Int = 1024) = DualConfig(
        base = M21Config(sweep = SweepPlan(dwellMs = 400), rate = rate, streamMs = ms, recordStartBytes = 12_800,
                         recordBytes = 25_600, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
        blockSamples = 640, maxStartLatenessMs = 150, eventQueueCapacity = queue)

    private fun run(a: FakeRxD, b: FakeRxD, c: DualConfig, name: String = "S", engines: DspEngines = DspEngines.KOTLIN,
                    hook: (TimelineEvent) -> Unit = {}): Pair<Map<String, Any?>, File> {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession(name)
        val pf = Preflight.run(dir, 4096)
        val s = DualSweepSession(c, a, b, dir, mapOf("run_id" to name, "simulated" to true), pf, CountingSink(2_000), pass, engines,
            beforeTimelineWrite = hook)
        return s.run() to File(tmp.root, name)
    }

    private fun lines(d: File, f: String) = File(d, f).readLines().map { TestJson.parse(it) as Map<*, *> }
    @Suppress("UNCHECKED_CAST") private fun Map<String, Any?>.sub(k: String) = this[k] as Map<String, Any?>
    private fun Map<*, *>.slot() = (this["slot"] as Number).toLong()

    /** the seal is present and every file it covers re-hashes to it; returns the covered names */
    private fun sealOk(d: File): Set<String> {
        val seal = TestJson.parse(File(d, "seal.json").readText()) as Map<*, *>
        val covers = seal["covers"] as Map<*, *>
        for ((n, v) in covers) assertEquals("$n", (v as Map<*, *>)["sha256"], hex(MessageDigest.getInstance("SHA-256").digest(File(d, n.toString()).readBytes())))
        return covers.keys.map { it.toString() }.toSet()
    }

    /** a timeline follows the one plan: INITIAL, then strictly increasing slots, each on its planned instant */
    private fun followsPlan(rows: List<Map<*, *>>, epoch: Long, dwellMs: Int) {
        assertEquals("INITIAL", rows[0]["status"])
        val slots = rows.map { it.slot() }
        assertEquals(slots.sorted().distinct(), slots)
        assertTrue(rows.drop(1).all { (it["t_nominal_ns"] as Number).toLong() == epoch + it.slot() * dwellMs * 1_000_000L })
    }

    @Test fun `slow evidence logging never delays the schedule - a storage stall is absorbed by the bounded queue`() {
        // slots 1-3 take 700 ms each to write on both receivers: 4.2 s of blocked storage inside a 6 s session
        val writers = java.util.Collections.synchronizedSet(HashSet<String>())
        val (m, d) = run(FakeRxD(1, rate), FakeRxD(2, rate), cfg(6_000), hook = {
            writers += Thread.currentThread().name; if (it.slot in 1L..3L) Thread.sleep(700) })
        assertEquals("only the writer thread serialises or writes timeline evidence", setOf("dbx-m3-timeline-writer"), writers)
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        val issued = (m.sub("dual")["slots_issued"] as Number).toLong()
        val epoch = (m.sub("clock")["plan_epoch_ns"] as Number).toLong()
        for (f in listOf("A", "B")) {
            val rows = lines(d, "timeline_$f.jsonl")
            followsPlan(rows, epoch, 400)
            assertEquals(issued, rows.drop(1).count { it["status"] == "OK" }.toLong())        // every slot executed, none missed
            val late = rows.drop(1).map { (it["lateness_ms"] as Number).toDouble() }
            assertTrue("lateness $late", late.max() < 60.0)
        }
        val ev = m.sub("event_log")
        assertEquals(0L, ev["lost"]); assertTrue("high water ${ev["queue_high_water"]}", (ev["queue_high_water"] as Int) >= 4)
        assertTrue((ev["write_ms_max"] as Double) >= 690.0)
        assertEquals(false, m.sub("stall_guard")["triggered"])
        assertTrue(sealOk(d).containsAll(listOf("timeline_A.jsonl", "timeline_B.jsonl", "manifest.json")))
    }

    @Test fun `a full event queue stops acquisition, the loss is declared, the session is INCOMPLETE and still sealed`() {
        val (m, d) = run(FakeRxD(1, rate), FakeRxD(2, rate), cfg(8_000, queue = 4), hook = { Thread.sleep(1_000) })
        assertEquals(M2Status.INCOMPLETE, m["status"])
        val reasons = m["incomplete_reasons"].toString()
        assertTrue(reasons, reasons.contains("event_log_overflow") && reasons.contains("evidence_recording_loss"))
        val ev = m.sub("event_log")
        val lost = ev["lost"] as Long
        assertTrue(lost > 0)
        assertEquals(lost, m.sub("loss_accounting").sub("evidence_recording")["timeline_events_lost"])
        val written = lines(d, "timeline_A.jsonl").size + lines(d, "timeline_B.jsonl").size
        assertEquals(ev["written"], written.toLong())                          // what was written is exactly what is counted
        assertTrue(sealOk(d).containsAll(listOf("timeline_A.jsonl", "timeline_B.jsonl", "manifest.json")))
        assertTrue((m.sub("dual")["slots_issued"] as Number).toLong() < 15)    // stopped early, not run to the end
    }

    @Test fun `a transient retune stall misses a few slots, then both receivers recover - no stall stop, plan never shifted`() {
        val b = FakeRxD(2, rate).apply { slowCalls = mapOf(2 to 1_000L) }     // RX-B slot 2: a 1 s control-path stall
        val (m, d) = run(FakeRxD(1, rate), b, cfg(6_000))
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(false, m.sub("stall_guard")["triggered"])
        val epoch = (m.sub("clock")["plan_epoch_ns"] as Number).toLong()
        val rowsB = lines(d, "timeline_B.jsonl"); followsPlan(rowsB, epoch, 400); followsPlan(lines(d, "timeline_A.jsonl"), epoch, 400)
        val missed = rowsB.filter { it["status"] == "MISSED_DEADLINE" }
        assertTrue("missed ${missed.size}", missed.size in 1..4)
        val lastMissed = missed.maxOf { it.slot() }
        assertTrue(rowsB.filter { it.slot() > lastMissed }.let { after -> after.size >= 5 && after.all { it["status"] == "OK" } })
        assertTrue((m.sub("event_log")["reordered_events"] as Long) >= 1)    // a superseded slot reported before slot 2 finished
        assertEquals(0, m.sub("sweep").sub("RX-A")["slots_missed"])
    }

    private fun stalled(a: FakeRxD, b: FakeRxD): Triple<Map<String, Any?>, File, String> {
        val t0 = System.nanoTime()
        val (m, d) = run(a, b, cfg(14_000))
        assertTrue("stopped at ${(System.nanoTime() - t0) / 1e9} s", (System.nanoTime() - t0) / 1e9 < 13.0)
        assertEquals(M2Status.INCOMPLETE, m["status"])
        val g = m.sub("stall_guard")
        assertEquals(true, g["triggered"]); assertEquals(10, g["limit_slots"])
        assertTrue(sealOk(d).containsAll(listOf("timeline_A.jsonl", "timeline_B.jsonl", "blocks_A.jsonl", "rx_A.iq.u8", "rx_B.iq.u8", "manifest.json")))
        return Triple(m, d, g["stop_reason"].toString())
    }

    @Test fun `one receiver frozen in a retune stops the session as sweep_stalled after 10 consecutive misses, not before`() {
        val b = FakeRxD(2, rate).apply { slowCalls = mapOf(2 to 7_000L) }
        val (m, d, why) = stalled(FakeRxD(1, rate), b)
        assertTrue(why, why.startsWith("sweep_stalled: RX-B missed 10 or more consecutive"))
        val rowsB = lines(d, "timeline_B.jsonl"); val rowsA = lines(d, "timeline_A.jsonl")
        val missedB = rowsB.filter { it["status"] == "MISSED_DEADLINE" }
        assertTrue("RX-B missed ${missedB.size}", missedB.size >= 10)
        assertTrue(missedB.all { it["reason"].toString().startsWith("superseded") })    // the worker was blocked, not late
        assertTrue("RX-A kept sweeping", rowsA.count { it["status"] == "OK" } >= 10)
        assertTrue(m["incomplete_reasons"].toString().contains("stopped early: sweep_stalled"))
        val epoch = (m.sub("clock")["plan_epoch_ns"] as Number).toLong()
        followsPlan(rowsA, epoch, 400); followsPlan(rowsB, epoch, 400)
    }

    @Test fun `both receivers frozen stop the session as sweep_stalled naming both`() {
        val (_, d, why) = stalled(FakeRxD(1, rate).apply { slowCalls = mapOf(2 to 7_000L) }, FakeRxD(2, rate).apply { slowCalls = mapOf(2 to 7_000L) })
        assertTrue(why, why.startsWith("sweep_stalled: both receivers"))
        for (f in listOf("A", "B")) assertTrue(lines(d, "timeline_$f.jsonl").count { it["status"] == "MISSED_DEADLINE" } >= 10)
    }

    /** a monitor that cannot keep up: processing loss, kept apart from acquisition and evidence-recording loss */
    private class SlowMonitor(val inner: MonitorEngine) : MonitorEngine by inner {
        override fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (org.deltabox.android.m2.Observation) -> Unit) {
            Thread.sleep(60); inner.feed(iq, off, len, pos, timeOf, emit)
        }
    }

    @Test fun `monitoring loss is processing loss - raw IQ and the evidence record are unaffected and accounted apart`() {
        val a = FakeRxD(1, rate); val b = FakeRxD(2, rate)
        val slow = DspEngines({ r, w, f -> SlowMonitor(KotlinMonitorEngine(r, w, f)) }, ::KotlinFmEngine)
        // slow monitors AND slow timeline writes (150 ms per event) at once: raw IQ must not notice either
        val (m, d) = run(a, b, cfg(5_000), engines = slow, hook = { Thread.sleep(150) })
        val loss = m.sub("loss_accounting")
        val proc = loss.sub("processing").sub("monitor_input_chunks_dropped")
        for (role in listOf("RX-A", "RX-B")) {
            assertTrue("$role processing loss ${proc[role]}", (proc[role] as Long) > 0)
            assertEquals(proc[role], m.sub("sweep").sub(role)["monitor_input_chunks_dropped"])
            assertEquals(0L, (loss.sub("acquisition").sub(role)["driver_drop_chunks"] as Number).toLong())
        }
        assertEquals(0L, loss.sub("evidence_recording")["timeline_events_lost"])
        assertTrue(m["degradations"].toString().contains("monitor input dropped"))
        for ((f, rx) in listOf("A" to a, "B" to b)) {                           // raw IQ: complete and byte-exact
            val bytes = File(d, "rx_$f.iq.u8").readBytes()
            assertEquals(25_600, bytes.size); assertTrue(bytes.withIndex().all { (i, v) -> v == rx.byteAt(12_800L + i) })
        }
        assertFalse(m["incomplete_reasons"].toString().contains("evidence_recording"))
        sealOk(d)
    }
}
