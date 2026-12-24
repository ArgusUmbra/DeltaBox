package org.deltabox.android.m3

import org.deltabox.android.m2.SlotRecord
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.m21.SlotTiming
import org.deltabox.android.record.RecordingSink
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicLongArray
import java.util.concurrent.atomic.AtomicReferenceArray
import java.util.concurrent.locks.LockSupport

/**
 * Bounded, lock-free, multi-producer / single-consumer FIFO (Vyukov's array queue).  [offer] never blocks and never
 * allocates: it returns false when the queue is full.  The order of successful offers is the order [poll] returns
 * them, so each producer's events stay in its own order.  No producer ever waits for the consumer or another producer.
 */
class BoundedEventQueue<T : Any>(val capacity: Int) {
    init { require(capacity >= 2 && capacity and (capacity - 1) == 0) { "capacity must be a power of two" } }
    private val mask = capacity - 1L
    private val seq = AtomicLongArray(capacity).also { for (i in 0 until capacity) it.set(i, i.toLong()) }
    private val items = AtomicReferenceArray<T?>(capacity)
    private val enq = AtomicLong()
    private val deq = AtomicLong()
    private val high = AtomicInteger()

    val highWater: Int get() = high.get()
    val depth: Int get() = (enq.get() - deq.get()).toInt().coerceIn(0, capacity)

    fun offer(x: T): Boolean {
        var pos = enq.get()
        while (true) {
            val i = (pos and mask).toInt()
            val dif = seq.get(i) - pos
            when {
                dif == 0L -> if (enq.compareAndSet(pos, pos + 1)) {
                    items.set(i, x); seq.set(i, pos + 1)
                    val d = (pos + 1 - deq.get()).toInt()
                    while (true) { val h = high.get(); if (d <= h || high.compareAndSet(h, d)) break }
                    return true
                } else pos = enq.get()
                dif < 0L -> return false                                     // full
                else -> pos = enq.get()
            }
        }
    }

    /** single consumer only */
    fun poll(): T? {
        val pos = deq.get()
        val i = (pos and mask).toInt()
        if (seq.get(i) != pos + 1) return null
        val x = items.get(i); items.set(i, null)
        seq.set(i, pos + capacity); deq.set(pos + 1)
        return x
    }
}

/** one receiver's timeline event (INITIAL, executed, MISSED_DEADLINE or CANCELLED); built cheaply by its producer */
class TimelineEvent(val role: String, val slot: Long, val status: String, val hz: Int, val tNom: Long, val rec: SlotRecord?,
                    val timing: SlotTiming?, val reason: String? = null, val tDecisionNs: Long? = null)

/**
 * The dedicated timeline writer (010N).  The coordinator and the retune workers only [submit] small events into one
 * bounded lock-free queue; this thread alone serialises them to JSON and writes both receivers' timelines, so slow
 * storage or slow serialisation can delay the evidence but never the schedule.
 *
 * Each receiver's timeline is written in slot order: every issued slot ends exactly once per receiver (executed,
 * missed, superseded or cancelled), so an event that arrives ahead of an unfinished earlier slot (a slot superseded
 * while the previous retune is still running) waits in a bounded reorder buffer.  An event that cannot be queued is
 * never dropped silently: it is counted and [onLoss] stops acquisition, so the session is INCOMPLETE.
 */
class TimelineWriter(
    private val sinks: Map<String, RecordingSink>,
    private val planSha: String,
    private val clockDomain: String,
    private val cycleOfSlot: (Long) -> Long,
    capacity: Int,
    private val onLoss: (String) -> Unit,
    /** test hook: runs before each event is written (slow storage, slow serialisation) */
    private val beforeWrite: (TimelineEvent) -> Unit = {},
    /** Phase 4F.3 (0.12.4-p4f3): when false, retains only CompactTimelineRow + bounded PLL/tuner accumulators. */
    private val retainFullEvents: Boolean = true,
) : Thread("dbx-m3-timeline-writer") {
    private val queue = BoundedEventQueue<TimelineEvent>(capacity)
    internal val depth get() = queue.depth
    internal val peakDepth get() = queue.highWater
    @Volatile private var closing = false
    @Volatile private var abandon = false
    @Volatile var finished = false; private set
    @Volatile var error: Throwable? = null; private set
    private val submitted = AtomicLong()
    private val lost = AtomicLong()
    private var written = 0L
    private val next = HashMap<String, Long>()                                  // per receiver: the next slot to write
    private val stash = HashMap<String, java.util.TreeMap<Long, TimelineEvent>>()
    private var stashHigh = 0; private var reordered = 0L; private var gapsAtClose = 0L; @Volatile private var abandoned = 0L
    private val rows = sinks.keys.associateWith { ArrayList<TimelineEvent>() }
    private val compact = sinks.keys.associateWith { ArrayList<CompactTimelineRow>() }
    private val pllAcc = sinks.keys.associateWith { PllSummaryAccumulator() }
    private val tunerAcc = sinks.keys.associateWith { TunerStateSummaryAccumulator() }
    private val lostKeys = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()     // rare path only
    private val writeHistMs = IntArray(1001); private var writeMaxNs = 0L; private var writeSumNs = 0L

    val lostEvents: Long get() = lost.get()

    /** producer side: O(1), lock-free, no I/O, no hashing, no JSON */
    fun submit(ev: TimelineEvent): Boolean {
        if (finished || closing && !isAlive) return loss(ev, "after the timeline writer finished")
        submitted.incrementAndGet()
        if (!queue.offer(ev)) { submitted.decrementAndGet(); return loss(ev, "event queue full (capacity ${queue.capacity})") }
        return true
    }

    private fun loss(ev: TimelineEvent, why: String): Boolean {
        lostKeys += "${ev.role}:${ev.slot}"                                      // the writer will not wait for it
        val n = lost.incrementAndGet()
        onLoss("event_log_overflow: ${ev.role} slot ${ev.slot} ${ev.status} not recorded: $why ($n lost)")
        return false
    }

    override fun run() {
        try {
            while (true) {
                val ev = queue.poll()
                if (ev == null) { if (closing) break; LockSupport.parkNanos(1_000_000L); continue }
                if (abandon) { lost.incrementAndGet(); abandoned++; continue }            // shutdown deadline passed: counted, not written
                accept(ev)
            }
            for ((role, m) in stash) for (ev in m.values) {                       // ordered; a gap stays a gap
                if (abandon) { lost.incrementAndGet(); abandoned++ } else { gapsAtClose++; write(ev); next[role] = ev.slot + 1 }
            }
            stash.clear()
        } catch (t: Throwable) {
            error = t
            onLoss("evidence_recording_failed: timeline writer: $t")
            while (queue.poll() != null) lost.incrementAndGet()
        } finally { finished = true }
    }

    /** the next slot of [role] to write, past any slot whose event was lost (counted; never waited for) */
    private fun want(role: String): Long {
        var w = next[role] ?: 0L
        while ("$role:$w" in lostKeys) w++
        next[role] = w; return w
    }

    private fun accept(ev: TimelineEvent) {
        val want = want(ev.role)
        if (ev.slot != want) {
            val m = stash.getOrPut(ev.role) { java.util.TreeMap() }
            m[ev.slot] = ev; reordered++
            stashHigh = maxOf(stashHigh, m.size)
            if (m.size > queue.capacity) throw IllegalStateException("${ev.role}: reorder buffer exceeded ${queue.capacity} waiting for slot $want")
            return
        }
        write(ev); next[ev.role] = ev.slot + 1
        val m = stash[ev.role] ?: return
        while (true) { val e = m.remove(want(ev.role)) ?: break; write(e); next[ev.role] = e.slot + 1 }
    }

    private fun write(ev: TimelineEvent) {
        val t0 = System.nanoTime()
        beforeWrite(ev)
        SessionFiles.writeLine(sinks.getValue(ev.role), line(ev))
        compact.getValue(ev.role) += CompactTimelineRow.from(ev)
        if (ev.rec != null && ev.status != "INITIAL" && ev.timing != null) {
            pllAcc.getValue(ev.role).record(ev.slot, ev.rec.plannedHz, ev.timing.ctrl.pll)
            tunerAcc.getValue(ev.role).record(ev.slot, ev.rec.plannedHz, ev.timing.ctrl.tuner)
        }
        if (retainFullEvents) rows.getValue(ev.role) += ev
        written++
        val dt = System.nanoTime() - t0
        writeSumNs += dt; writeMaxNs = maxOf(writeMaxNs, dt); writeHistMs[minOf(1000L, dt / 1_000_000L).toInt()]++
    }

    /** exactly the row formats written by M3 before 010N */
    private fun line(ev: TimelineEvent): Map<String, Any?> {
        val rec = ev.rec; val tm = ev.timing
        return when {
            ev.status == "INITIAL" && rec != null && tm != null -> rec.toMap(planSha) + mapOf("receiver" to ev.role, "t_call_ns" to tm.tCallNs,
                "t_return_ns" to tm.tReturnNs, "clock_domain" to clockDomain, "note" to "initial tune during configuration; not a scored retune")
            rec != null && tm != null -> rec.toMap(planSha) + tm.toMap(rec) + mapOf("receiver" to ev.role, "clock_domain" to clockDomain)
            else -> linkedMapOf("slot" to ev.slot, "cycle" to cycleOfSlot(ev.slot), "planned_hz" to ev.hz, "requested_hz" to null,
                "status" to ev.status, "reason" to ev.reason, "attributed_hz" to null, "t_nominal_ns" to ev.tNom,
                "t_decision_ns" to ev.tDecisionNs, "receiver" to ev.role, "clock_domain" to clockDomain, "plan_sha256" to planSha)
        }
    }

    /**
     * drains what was queued (bounded by the queue capacity), writes it in order, and stops.  Past [timeoutMs] the rest
     * of the queue is abandoned (counted as lost, so the session is INCOMPLETE) and the writer gets [graceMs] to finish
     * its current write; false only if it is still blocked in storage after that.
     */
    fun close(timeoutMs: Long, graceMs: Long = 2_000L): Boolean {
        closing = true; LockSupport.unpark(this)
        join(timeoutMs)
        if (isAlive) { abandon = true; join(graceMs) }
        if (isAlive) return false
        if (abandoned > 0) onLoss("event_log_overflow: $abandoned queued timeline event(s) abandoned at the shutdown deadline")
        // an event offered while the writer was exiting is still in the queue: it was not recorded, so it is a loss
        while (true) { val ev = queue.poll() ?: break; submitted.decrementAndGet(); loss(ev, "queued after the timeline writer finished") }
        return true
    }

    /** the events written for [role], in file order; valid after [close] (populated only when retainFullEvents=true) */
    fun rows(role: String): List<TimelineEvent> = rows.getValue(role).toList()

    /** compact primitive timeline summaries for [role], in file order; always populated, valid after [close] */
    fun compactRows(role: String): List<CompactTimelineRow> = compact.getValue(role).toList()

    /** bounded incremental PLL summary for [role], identical to PllObservation.summary(...); valid after [close] */
    fun pllSummary(role: String): Map<String, Any?> = pllAcc.getValue(role).toMap()

    /** bounded incremental tuner-state summary for [role], identical to TunerStateObservation.summary(...); valid after [close] */
    fun tunerStateSummary(role: String): Map<String, Any?> = tunerAcc.getValue(role).toMap()

    /** serialised timeline row maps for [role], matching timeline_X.jsonl; valid after [close] */
    fun rowMaps(role: String): List<Map<String, Any?>> = rows.getValue(role).map(::line)

    fun toMap(): Map<String, Any?> {
        fun p(q: Double): Int? {
            if (written == 0L) return null
            var acc = 0L; val target = Math.ceil(q * written).toLong()
            for (i in writeHistMs.indices) { acc += writeHistMs[i]; if (acc >= target) return i }
            return 1000
        }
        return linkedMapOf("design" to "coordinator and retune workers enqueue events into one bounded lock-free queue; a dedicated " +
            "writer serialises and writes both timelines in slot order", "capacity" to queue.capacity, "submitted" to submitted.get(),
            "written" to written, "lost" to lost.get(), "queue_high_water" to queue.highWater, "reordered_events" to reordered,
            "reorder_buffer_high_water" to stashHigh, "written_out_of_slot_order_at_close" to gapsAtClose,
            "write_ms_mean" to (if (written == 0L) null else writeSumNs / 1e6 / written), "write_ms_p99_le" to p(0.99),
            "write_ms_max" to writeMaxNs / 1e6, "abandoned_at_shutdown" to abandoned, "error" to error?.toString(), "finished" to finished)
    }
}
