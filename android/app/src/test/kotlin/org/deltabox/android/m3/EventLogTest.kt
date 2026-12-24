package org.deltabox.android.m3

import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.TestJson
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Json
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch

/** 010N: the cached plan hash, the bounded event queue and the timeline writer */
class EventLogTest {
    @get:Rule val tmp = TemporaryFolder()

    private fun legacySha(m: Map<String, Any?>) = hex(MessageDigest.getInstance("SHA-256").digest(Json.write(m).toByteArray()))

    @Test fun `the cached plan hashes equal the per-call computation and the values sealed in the M3 and M4 hardware sessions`() {
        val m3 = DualPlan(SweepPlan(dwellMs = 200), 60_000); val m4 = DualPlan(SweepPlan(dwellMs = 200), 180_000)
        assertEquals(legacySha(m3.toMap()), m3.sha256); assertEquals(legacySha(m4.toMap()), m4.sha256)
        // 20261109_000007_android_m3 (M3 PASS) and 20261110_000003_android_m4_bes (FAIL), manifest config
        assertEquals("c655f5bb3783d707a37e89af45fa241c21247ffe35cc201452813892e1982b6a", m3.sha256)
        assertEquals("f891f9fd0e6041d467624bcf2ef5132e82002d00e79d9590563c0c8084709560", m4.sha256)
        assertEquals("47a86d46644a3d58fb1c12b9c38274bf08ceb2aecb9fe99da3d41084dc2220bb", SweepPlan(dwellMs = 200).sha256)
        assertTrue(m4.sha256 === m4.sha256)                                    // computed once, the same object
        val c = DualConfig(base = M21Config(streamMs = 180_000))
        assertTrue(c.plan === c.plan); assertEquals(m4.sha256, c.plan.sha256)
        assertEquals(M3Protocol.sha256, M3Protocol.sha256)
    }

    @Test fun `a full queue refuses without blocking, and frees a slot per poll`() {
        val q = BoundedEventQueue<Int>(8)
        for (i in 0 until 8) assertTrue(q.offer(i))
        assertFalse(q.offer(8)); assertEquals(8, q.highWater); assertEquals(8, q.depth)
        assertEquals(0, q.poll()); assertTrue(q.offer(8))
        for (i in 1..8) assertEquals(i, q.poll())
        assertNull(q.poll())
    }

    @Test fun `concurrent producers - every event delivered once, each producer's order kept`() {
        val q = BoundedEventQueue<Pair<Int, Int>>(64); val n = 20_000
        val start = CountDownLatch(1)
        val producers = (0 until 3).map { p -> Thread { start.await(); for (i in 0 until n) while (!q.offer(p to i)) Thread.yield() } }
        producers.forEach { it.start() }; start.countDown()
        val last = IntArray(3) { -1 }; var got = 0
        while (got < 3 * n) {
            val (p, i) = q.poll() ?: continue
            assertEquals("producer $p out of order", last[p] + 1, i); last[p] = i; got++
        }
        producers.forEach { it.join() }
        assertNull(q.poll()); assertTrue(last.all { it == n - 1 })
    }

    private fun writer(cap: Int, losses: MutableList<String>, hook: (TimelineEvent) -> Unit = {}): Pair<TimelineWriter, Map<String, RecordingSink>> {
        val dir = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test").createSession("W")
        val sinks = listOf("RX-A", "RX-B").associateWith { RecordingSink(dir, DualSweepSession.timelineFile(it)) }
        return TimelineWriter(sinks, "p".repeat(64), "CLOCK_BOOTTIME", { it / 100 }, cap, { synchronized(losses) { losses += it } }, hook)
            .also { it.start() } to sinks
    }

    private fun miss(role: String, slot: Long) = TimelineEvent(role, slot, "MISSED_DEADLINE", 88_100_000, slot * 200, null, null, "test", slot)

    @Test fun `each receiver's timeline is written in slot order even when a superseded slot is reported first`() {
        val losses = ArrayList<String>()
        val (w, sinks) = writer(16, losses)
        for (s in listOf(0L, 2L, 3L, 1L, 4L)) assertTrue(w.submit(miss("RX-B", s)))      // slot 1 still running when 2, 3 superseded
        for (s in 0L..4L) assertTrue(w.submit(miss("RX-A", s)))
        assertTrue(w.close(2_000))
        sinks.values.forEach { it.close() }
        for (f in listOf("A", "B")) {
            val rows = File(tmp.root, "W/timeline_$f.jsonl").readLines().map { TestJson.parse(it) as Map<*, *> }
            assertEquals(listOf(0L, 1L, 2L, 3L, 4L), rows.map { (it["slot"] as Number).toLong() })
            assertTrue(rows.all { it["plan_sha256"] == "p".repeat(64) && it["receiver"] == "RX-$f" && it["t_decision_ns"] != null })
        }
        assertEquals(listOf(0L, 1L, 2L, 3L, 4L), w.rows("RX-B").map { it.slot })
        assertTrue(losses.isEmpty()); assertEquals(2L, w.toMap()["reordered_events"])
    }

    @Test fun `queue overflow is counted and reported, never silent, and shutdown is bounded`() {
        val losses = ArrayList<String>(); val gate = CountDownLatch(1)
        val (w, _) = writer(4, losses) { gate.await() }                        // storage blocked
        var accepted = 0
        for (s in 0L until 10L) if (w.submit(miss("RX-A", s))) accepted++
        assertTrue(accepted in 4..5)                                            // the queue, plus the one being written
        assertEquals(10L - accepted, w.lostEvents)
        assertTrue(losses.first(), losses.first().startsWith("event_log_overflow: RX-A slot "))
        val t0 = System.nanoTime()
        Thread { Thread.sleep(700); gate.countDown() }.start()
        assertTrue(w.close(300, 2_000))                                         // deadline passes: the rest is abandoned and counted
        assertTrue((System.nanoTime() - t0) / 1e6 < 2_600)
        val m = w.toMap()
        assertEquals(10L, (m["written"] as Long) + (m["lost"] as Long))
        assertTrue((m["abandoned_at_shutdown"] as Long) > 0)
    }

    /**
     * Timing of one timeline event on the scheduling path, before 010N (the plan hash rebuilt per row, then the row
     * serialised and written by the scheduler thread) and after (an event object and one lock-free offer).  Run with
     * DELTABOX_TEST_XINT=1 to execute interpreted, as the device build did (dalvik.vm.usejit=false).
     */
    @Test fun `scheduling path cost per timeline event - before and after`() {
        val plan = DualPlan(SweepPlan(dwellMs = 200), 180_000)
        val row = { k: Long -> linkedMapOf<String, Any?>("slot" to k, "cycle" to plan.sweep.cycleOfSlot(k), "planned_hz" to plan.frequencyOfSlot(k),
            "status" to "MISSED_DEADLINE", "reason" to "would start 358.7 ms after its planned instant (limit 50 ms)", "t_nominal_ns" to k * 200,
            "t_decision_ns" to k * 201, "receiver" to "RX-A", "clock_domain" to "CLOCK_BOOTTIME") }
        val n = if (System.getProperty("dbx.xint") != null) 10 else 200
        fun timeMs(reps: Int, f: (Long) -> Unit): List<Double> = (0 until reps).map { i -> val t = System.nanoTime(); f(i.toLong()); (System.nanoTime() - t) / 1e6 }.sorted()
        val before = timeMs(n) { k -> Json.write(row(k) + ("plan_sha256" to legacySha(plan.toMap())), indent = 0) }
        val q = BoundedEventQueue<TimelineEvent>(1024)
        val after = timeMs(n) { k -> TimelineEvent("RX-A", k, "MISSED_DEADLINE", plan.frequencyOfSlot(k), k * 200, null, null, "late", k).also { if (!q.offer(it)) { q.poll(); q.offer(it) } } }
        val writerSide = timeMs(n) { k -> Json.write(row(k) + ("plan_sha256" to plan.sha256), indent = 0) }
        fun p(l: List<Double>, x: Double) = l[minOf(l.size - 1, (x * (l.size - 1)).toInt())]
        println("TIMING mode=${if (n == 10) "interpreted (-Xint)" else "JIT"} slots=${plan.slots} " +
            "before_per_row_ms p50=%.3f p99=%.3f | after_scheduler_per_event_ms p50=%.4f p99=%.4f | writer_side_per_row_ms p50=%.3f".format(
                p(before, .5), p(before, .99), p(after, .5), p(after, .99), p(writerSide, .5)))
        assertTrue("after ${p(after, .5)} vs before ${p(before, .5)}", p(after, .5) * 10 < p(before, .5))
    }
}
