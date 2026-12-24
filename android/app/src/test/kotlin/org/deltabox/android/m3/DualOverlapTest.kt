package org.deltabox.android.m3

import org.deltabox.android.m2.SweepPlan
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The per-slot overlap and comparison rule on hand-built timelines at the production geometry (1.024 MS/s, 32 KiB
 * transfers = 16 ms, exclusion 2 transfers + 10 ms = 42 ms, 10 ms blocks, guard 16 ms, 200 ms dwell).
 */
class DualOverlapTest {
    private val ms = 1_000_000L
    private val rate = 1_024_000
    private val p = OverlapParams(exclusionNs = 42 * ms, guardNs = 16 * ms, blockNs = 10 * ms, minOverlapNs = 50 * ms, minBlocks = 3)
    private val plan = DualPlan(SweepPlan(dwellMs = 200), 1_000)                  // 5 slots: 0 initial, 1..4
    private val bps = 2L * rate / 1000                                           // bytes per ms

    /** a receiver that requests slot k at k*200 + reqDelay ms and acks retuneMs later; bytes follow time exactly */
    private fun rows(reqDelay: Long, retuneMs: Long, status: (Long) -> String = { "OK" }): Map<Long, RxSlot> =
        (0L..4L).associateWith { k ->
            val tReq = (k * 200 + reqDelay) * ms; val tAck = tReq + retuneMs * ms
            RxSlot(k, if (k == 0L) "INITIAL" else status(k), tReq, tAck, tReq / ms * bps, (tAck / ms + 42) * bps, true)
        }

    /** 10 ms blocks over [0, 1000) ms whose time stamp is the end of the block (an anchor error of [skewMs] added) */
    private fun blocks(powerDb: Double, skewMs: Long = 0) = (0 until 100).map { i ->
        Block(i * 10 * bps, (i + 1) * 10 * bps, ((i + 1) * 10 + skewMs) * ms, powerDb, powerDb - 40, true)
    }

    private fun compute(a: Map<Long, RxSlot>, b: Map<Long, RxSlot>, ba: List<Block> = blocks(-20.0), bb: List<Block> = blocks(-26.0)) =
        DualOverlap.compute(plan, a, b, ba, bb, 1000 * bps, 1000 * bps, 1000 * ms, 1000 * ms, p)

    @Test fun `typical hardware timing - 30 ms retunes, small skew - leaves about 100 ms and 8 or more blocks per receiver`() {
        val s = compute(rows(1, 30), rows(2, 33))
        for (d in s.filter { it.slot < 4 }) {
            assertTrue(d.sharedValid)
            assertEquals(1.0, d.requestSkewMs!!, 1e-9); assertEquals(4.0, d.completionSkewMs!!, 1e-9)
            // shared = [max(ack) + 42, min(next request)] = [k*200+77, k*200+201]: 124 ms
            assertEquals(124.0, d.overlapMs, 1e-9)
            assertTrue("blocks ${d.aBlocks}/${d.bBlocks}", d.aBlocks >= 8 && d.bBlocks >= 8)
            assertEquals(6.0, d.powerDiffDb!!, 1e-9)
        }
    }

    @Test fun `the 3-block minimum and the 16 ms guard only bite when the shared time is short`() {
        // the worst measured single-receiver retune (40 ms, M2) on one receiver and the best (28 ms) on the other
        val worst = compute(rows(1, 28), rows(1, 40))
        assertTrue(worst.filter { it.slot < 4 }.all { it.sharedValid && it.aBlocks >= 8 })
        // the shortest shared time that still counts: 50 ms minimum, then blocks need block + guard = 26 ms of it
        val edge = compute(rows(1, 30), rows(1, 30 + 77))                             // shared = 201 - (1+107+42) = 51 ms
        val e = edge.first { it.slot == 1L }
        assertEquals(51.0, e.overlapMs, 1e-9)
        assertTrue("blocks ${e.aBlocks}", e.aBlocks in 2..3)
        // block timestamps 16 ms late (the full anchor uncertainty) do not invalidate typical slots
        val late = compute(rows(1, 30), rows(2, 33), blocks(-20.0, skewMs = 16), blocks(-26.0, skewMs = 16))
        assertTrue(late.filter { it.slot < 4 }.all { it.sharedValid })
    }

    @Test fun `overlap below the minimum, no overlap, a failed or missed retune are never shared`() {
        val partial = compute(rows(1, 30), rows(1, 130)).first { it.slot == 1L }       // B valid from 173 ms: 28 ms shared
        assertFalse(partial.sharedValid); assertTrue(partial.invalidReason!!.contains("shared valid time"))
        assertNull(partial.powerDiffDb)
        val none = compute(rows(1, 30), rows(1, 170)).first { it.slot == 1L }          // B valid from 213 ms: nothing shared
        assertEquals(0.0, none.overlapMs, 0.0); assertFalse(none.sharedValid)
        val failed = compute(rows(1, 30), rows(1, 30) { k -> if (k == 2L) "RETUNE_FAILED" else "OK" }).first { it.slot == 2L }
        assertFalse(failed.sharedValid); assertTrue(failed.invalidReason!!.contains("RX-B retune failed"))
        val missedRows = rows(1, 30).mapValues { (k, r) -> if (k == 3L) r.copy(status = "MISSED_DEADLINE", tRequestNs = null, tAckNs = null) else r }
        val missed = compute(rows(1, 30), missedRows)
        assertTrue(missed.first { it.slot == 3L }.invalidReason!!.contains("RX-B did not retune"))
        // a missed slot keeps the receiver on its previous frequency: the previous slot's window does not end at the
        // missed slot's planned time, but the shared window still ends at the OTHER receiver's next request
        assertEquals(128.0, missed.first { it.slot == 2L }.overlapMs, 1e-9)               // [401+30+42, 601]
    }

    @Test fun `blocks outside a receiver's attributed bytes for the slot never count`() {
        val a = rows(1, 30)
        // B's bytes lag its time by 300 ms (impossible attribution): its blocks fall outside its valid bytes
        val bShift = rows(1, 30).mapValues { (_, r) -> r.copy(acceptedAtRequest = r.acceptedAtRequest!! + 300 * bps,
            validFromAccepted = r.validFromAccepted!! + 300 * bps) }
        val s = compute(a, bShift).filter { it.slot in 1L..2L }
        assertTrue(s.all { !it.sharedValid && it.bBlocks < 3 })
    }
}

class M3ProtocolPinTest {
    /** the Windows verifier's registry (verify_android_dual_sweep_session.py) holds this hash: changing the definition
     *  requires a deliberate, versioned registry update */
    @Test fun `the M3-DS1 definition is the registered one`() =
        assertEquals("7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790", M3Protocol.sha256)

    @Test fun `production overlap rule and lateness limit are the protocol's`() {
        val c = DualConfig(); val r = M3Protocol.definition["overlap_rule"] as Map<*, *>
        assertEquals(r["min_overlap_ms"], c.minOverlapMs); assertEquals(r["min_blocks_per_receiver"], c.minBlocks)
        assertEquals((r["max_start_lateness_ms"] as Double).toLong(), c.maxStartLatenessMs)
        assertEquals(200, c.base.sweep.dwellMs); assertEquals(10_240, c.blockSamples)
        assertEquals(42_000_000L, c.overlapParams.exclusionNs); assertEquals(16_000_000L, c.overlapParams.guardNs)
    }
}
