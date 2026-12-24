package org.deltabox.android.m5

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 011A-M1.6 follow-up: targeted simulation cases (deterministic clock, mock receivers, reproducible inputs) */
class ScanSimulationTest {
    private val band = Envelope.BAND
    private val epoch = 1_000_000L
    private fun rx(a: Faults = Faults(), b: Faults = Faults()) = listOf(SimReceiver("RX-A", faults = a), SimReceiver("RX-B", faults = b))
    private fun run(c: ScanConfig, receivers: List<MockReceiver> = rx(), stopAtMs: Long? = null) =
        ScanExecutor.run(c, receivers, ManualClock(epoch), stopAtMs)
    private fun row(rec: ExecutionRecord, k: Int, role: String = "RX-A") = rec.actual.single { it.k == k && it.role == role }
    private val four = ScanConfig(ScanMode.MANUAL, band.take(4), 200, 800)

    @Test fun `variable retune acknowledgement latency`() {
        val rec = run(four, rx(a = Faults(ackDelayMs = mapOf(1 to 38L, 2 to 150L, 3 to 216L))))
        assertEquals(listOf(126L, 126L, 50L, 0L), (0..3).map { row(rec, it).usableMs })     // valid from max(ack, 74 ms)
        assertEquals(listOf(SlotOutcome.OK, SlotOutcome.OK, SlotOutcome.OK, SlotOutcome.NO_USABLE_DATA), (0..3).map { row(rec, it).outcome })
        assertEquals(5, row(rec, 2).blocksDelivered)
        assertEquals(16L, Execution.report(rec).durationOverrunMs)                         // the last acknowledgement at 816 ms
    }

    @Test fun `variable tuner settling`() {
        val rec = run(four, rx(a = Faults(excludedMs = mapOf(0 to 90L, 1 to 150L, 2 to 190L))))
        assertEquals(listOf(110L, 50L, 10L, 126L), (0..3).map { row(rec, it).usableMs })
        assertEquals(SlotOutcome.INSUFFICIENT_DATA, row(rec, 2).outcome)                     // 1 block < 3
        assertEquals(90L + 150 + 190 + 74, Execution.report(rec).retuneExclusionMs.getValue("RX-A"))
    }

    @Test fun `a USB callback delay is a timing violation even when data arrived`() {
        val rec = run(ScanConfig.QUICK_SURVEY, rx(a = Faults(callbackGapMs = mapOf(10 to 35.0))))
        val r = Execution.report(rec)
        assertEquals(SlotOutcome.OK, row(rec, 10).outcome)
        assertEquals(listOf("RX-A slot 10: late callback: gap 35.0 ms > 30.0 ms"), r.timingViolations)
        assertEquals("COMPLETE", rec.status); assertFalse(r.eligibility.eligible)
        assertTrue(r.eligibility.reasons.contains("late callback(s): acquisition hard limit"))
        assertTrue(Execution.report(run(ScanConfig.QUICK_SURVEY, rx(a = Faults(callbackGapMs = mapOf(10 to 30.0))))).eligibility.eligible)
    }

    @Test fun `ring-buffer pressure warns, and an overflow drops whole chunks`() {
        val rec = run(four, rx(b = Faults(ringFill = mapOf(1 to 0.7, 2 to 1.25))))
        assertEquals(listOf("ring fill 0.7 > 0.5"), row(rec, 1, "RX-B").timingFlags)
        assertEquals(12, row(rec, 1, "RX-B").blocksDelivered)
        assertEquals(9, row(rec, 2, "RX-B").blocksDelivered); assertEquals(SlotOutcome.MISSING_MEASUREMENTS, row(rec, 2, "RX-B").outcome)
        assertEquals(listOf("ring overflow (fill 1.25)"), row(rec, 2, "RX-B").timingFlags)
    }

    @Test fun `receiver stalls and missing measurement intervals in long dwells`() {
        val deep = ScanConfig(ScanMode.DEEP, listOf(band[10], band[20], band[30]), 60_000)
        val short = run(deep, rx(a = Faults(stalls = listOf(epoch + 20_000 to 500L))))
        assertEquals(5_942, row(short, 0).blocksDelivered); assertEquals(5_992, row(short, 0).blocksExpected)
        assertEquals(500L, row(short, 0).stalledMs); assertEquals(SlotOutcome.MISSING_MEASUREMENTS, row(short, 0).outcome)
        assertEquals("COMPLETE", short.status)
        val long = run(deep, rx(a = Faults(stalls = listOf(epoch + 20_000 to 1_500L))))
        assertTrue("stall watchdog: receiver failed" in row(long, 0).timingFlags)
        assertEquals(SlotOutcome.RECEIVER_FAILED, row(long, 1).outcome); assertEquals(SlotOutcome.OK, row(long, 1, "RX-B").outcome)
        assertEquals("PARTIAL", long.status); assertFalse(Execution.report(long).eligibility.eligible)
    }

    @Test fun `long-dwell timing is exact and continuous`() {
        val rec = run(ScanConfig(ScanMode.DEEP, listOf(band[10], band[20]), 60_000, repeats = 2))
        val r = Execution.report(rec)
        assertEquals(240_000L, r.actualEndMs); assertTrue(r.continuityProblems.isEmpty()); assertTrue(r.dwellDeviations.isEmpty())
        assertTrue(rec.actual.all { it.usableMs == 59_926L && it.blocksDelivered == 5_992 })
        assertEquals(listOf(120_000L), r.perChannel.getValue("RX-A").getValue(band[10]).revisitGapsMs)
    }

    @Test fun `out-of-order completion timestamps are rejected, not used`() {
        val rec = run(four, rx(a = Faults(ackBeforeRequest = setOf(2))))
        assertEquals(SlotOutcome.INVALID_TIMING, row(rec, 2).outcome); assertEquals(0L, row(rec, 2).usableMs)
        assertTrue("out-of-order timestamps" in Execution.report(rec).eligibility.reasons)
        assertEquals(SlotOutcome.OK, row(rec, 3).outcome)
    }

    @Test fun `deadline recovery after a long retune`() {
        val rec = run(ScanConfig(ScanMode.MANUAL, band.take(6), 200, 1_600), rx(a = Faults(ackDelayMs = mapOf(1 to 700L))))
        assertEquals(SlotOutcome.NO_USABLE_DATA, row(rec, 1).outcome)
        assertEquals(listOf(SlotOutcome.MISSED_DEADLINE, SlotOutcome.MISSED_DEADLINE, SlotOutcome.MISSED_DEADLINE), (2..4).map { row(rec, it).outcome })
        assertEquals(listOf(SlotOutcome.OK, SlotOutcome.OK, SlotOutcome.OK), (5..7).map { row(rec, it).outcome })   // back on the plan
        assertEquals(epoch + 1_000, row(rec, 5).requestMs)
    }

    @Test fun `partial-session sealing requirements`() {
        val partial = run(ScanConfig.QUICK_SURVEY, stopAtMs = 10_100)
        assertEquals(emptyList<String>(), ScanExecutor.sealProblems(partial))
        assertEquals(emptyList<String>(), ScanExecutor.sealProblems(run(ScanConfig.QUICK_SURVEY)))
        assertTrue(ScanExecutor.sealProblems(partial.copy(reasons = emptyList())).any { "without a recorded reason" in it })
        assertTrue(ScanExecutor.sealProblems(partial.copy(actual = partial.actual.drop(1))).any { "not exactly one execution row" in it })
        assertTrue(ScanExecutor.sealProblems(partial.copy(executionComplete = true)).any { "marked complete" in it })
        assertTrue(ScanExecutor.sealProblems(partial.copy(status = "COMPLETE")).any { "COMPLETE with unexecuted" in it })
        val reordered = partial.actual.map { if (it.k == 120 && it.role == "RX-A") it.copy(outcome = SlotOutcome.OK) else it }
        assertTrue(ScanExecutor.sealProblems(partial.copy(actual = reordered)).any { "executed slots after the stop" in it })
        val r = Execution.report(partial.copy(reasons = emptyList()))
        assertFalse(r.eligibility.eligible); assertTrue(r.eligibility.reasons.any { "record inconsistent" in it })
    }

    @Test fun `COMPLETE is never enough for baseline eligibility`() {
        val vpr = Execution.report(run(ScanConfig(ScanMode.MANUAL, band, 200, 60_000)))
        assertEquals("COMPLETE", vpr.status); assertFalse(vpr.eligibility.eligible)                // 3 visits per channel
        assertEquals(Decision.NOT_ELIGIBLE, vpr.eligibility.decision)
        assertTrue(vpr.eligibility.channels.values.all { c -> c.reasons.any { "3 separated 200 ms visits (< 5)" in it } })
        val fast = Execution.report(run(ScanConfig(ScanMode.MANUAL, band.take(5), 200, 25_000)))  // 25 visits, 1 s apart
        assertFalse(fast.eligibility.eligible)                                                     // 800 ms gaps: 1 separated visit
        val oneRx = Execution.report(run(ScanConfig.QUICK_SURVEY, rx(b = Faults(missingBlocks = (0 until 900).associateWith { 12 }))))
        assertFalse(oneRx.eligibility.eligible)                                                    // RX-B has no usable visit
        assertTrue(Execution.report(run(ScanConfig.QUICK_SURVEY)).eligibility.eligible)
    }
}
