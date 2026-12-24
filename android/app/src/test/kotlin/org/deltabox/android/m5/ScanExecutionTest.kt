package org.deltabox.android.m5

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.M4Protocol
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 011A-M1.6: scan_execution/1 on a deterministic simulated clock and mock receivers (no hardware, no driver) */
class ScanExecutionTest {
    private val band = Envelope.BAND
    private fun rx(a: Faults = Faults(), b: Faults = Faults()) = listOf(SimReceiver("RX-A", faults = a), SimReceiver("RX-B", faults = b))
    private fun run(c: ScanConfig, receivers: List<MockReceiver> = rx(), stopAtMs: Long? = null, late: (Int) -> Long = { 0L }) =
        ScanExecutor.run(c, receivers, ManualClock(1_000_000), stopAtMs, lateMs = late)
    private val deep3 = ScanConfig(ScanMode.DEEP, listOf(band[5], band[55], band[96]), 20_000, repeats = 2)

    @Test fun `quick survey executes the validated legacy schedule exactly`() {
        val rec = run(ScanConfig.QUICK_SURVEY)
        val legacy = DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS)).plan
        assertEquals(900, rec.intended.size)
        rec.intended.forEach { assertEquals(legacy.frequencyOfSlot(it.k.toLong()), it.hz); assertEquals(legacy.startOffsetNs(it.k.toLong()) / 1_000_000, it.startMs) }
        rec.actual.forEach { assertEquals(rec.epochMs + rec.intended[it.k].startMs, it.plannedStartMs); assertEquals(rec.intended[it.k].hz, it.hz) }
        assertEquals("COMPLETE", rec.status); assertTrue(rec.executionComplete)
        val r = Execution.report(rec)
        assertTrue(r.dwellDeviations.isEmpty() && r.continuityProblems.isEmpty() && r.missingMeasurements.isEmpty())
        assertTrue(r.eligibility.reasons.toString(), r.eligibility.eligible)                // 9 separated visits on both receivers
        // the measured D1+D3 BES had 9 visits per channel and a median of 127 ms usable per 200 ms dwell
        r.perChannel.values.flatMap { it.values }.forEach { assertEquals(9, it.okVisits); assertEquals(9 * 126L, it.usableMs); assertEquals(9, it.separatedVisits) }
        assertEquals(180_000L, r.actualEndMs); assertEquals(0L, r.durationOverrunMs)
    }

    @Test fun `the intended plan is recorded apart from the execution and never edited`() {
        val rec = run(deep3, stopAtMs = 30_000)
        assertEquals(Scheduler.schedule(deep3), rec.intended)                       // the whole plan, including what never ran
        assertEquals(deep3.sha256, rec.configSha256)
        assertEquals(rec.intended.size * 2, rec.actual.size)                         // one row per slot and receiver
        assertTrue("SIMULATED" in rec.version && "disabled" in rec.protocol)
    }

    @Test fun `variable dwell, retune exclusion and timestamp continuity`() {
        val rec = run(ScanConfig(ScanMode.HYBRID, listOf(band[3], band[7]), 20_000, surveyChannelsHz = band.take(5), surveyMs = 2_000))
        val r = Execution.report(rec)
        assertEquals("COMPLETE", rec.status); assertTrue(r.continuityProblems.isEmpty()); assertTrue(r.dwellDeviations.isEmpty())
        val deep = rec.actual.filter { it.dwellMs == 20_000 && it.role == "RX-A" }
        assertEquals(2, deep.size); assertTrue(deep.all { it.usableMs == 20_000L - 74 && it.blocksDelivered == ((20_000 - 74) / 10).toInt() })
        assertEquals(rec.actual.count { it.role == "RX-A" } * 74L, r.retuneExclusionMs.getValue("RX-A"))
        assertEquals(42_000L, r.actualEndMs)
    }

    @Test fun `frequency coverage and revisit timing from the actual record`() {
        val r = Execution.report(run(ScanConfig(ScanMode.MANUAL, band.take(10), 200, 20_000)))
        assertEquals(mapOf("RX-A" to 10, "RX-B" to 10), r.coveredChannels)
        r.perChannel.getValue("RX-B").values.forEach { assertEquals(10, it.okVisits); assertTrue(it.revisitGapsMs.all { g -> g == 2_000L }) }
        val df = Execution.report(run(ScanConfig(ScanMode.MANUAL, band.take(10), 200, 20_000, revisit = Revisit.DEPTH_FIRST)))
        df.perChannel.getValue("RX-A").values.forEach { assertEquals(10, it.okVisits); assertEquals(1, it.separatedVisits) }
    }

    @Test fun `session interruption cuts the running dwell and reports a partial session`() {
        val rec = run(deep3, stopAtMs = 30_000)
        val r = Execution.report(rec)
        assertEquals("PARTIAL", rec.status); assertFalse(rec.executionComplete); assertFalse(r.eligibility.eligible)
        assertTrue("operator only" in rec.promotion)
        assertEquals(SlotOutcome.CUT, rec.actual.single { it.k == 1 && it.role == "RX-A" }.outcome)
        assertEquals(10_000L - 74, rec.actual.single { it.k == 1 && it.role == "RX-A" }.usableMs)
        assertEquals(4 * 2, rec.actual.count { it.outcome == SlotOutcome.NOT_EXECUTED })
        assertEquals("stopped at 30000 ms, slot 1 cut after 10000 ms", r.interruption)
        assertEquals(listOf(band[55], band[96]), r.uncoveredChannels.getValue("RX-A"))
        assertTrue(rec.reasons.any { "1 dwell(s) cut, 4 not executed" in it })
    }

    @Test fun `receiver failure is recorded per receiver and the session is not complete`() {
        val rec = run(deep3, rx(b = Faults(deadFromMs = 1_000_000 + 25_000)))
        val r = Execution.report(rec)
        assertEquals("PARTIAL", rec.status); assertFalse(r.eligibility.eligible)
        assertEquals(mapOf("RX-A" to null, "RX-B" to 2), r.receiverFailures)
        assertTrue(rec.actual.filter { it.role == "RX-A" }.all { it.outcome == SlotOutcome.OK })
        assertEquals(SlotOutcome.MISSING_MEASUREMENTS, rec.actual.single { it.k == 1 && it.role == "RX-B" }.outcome)   // died mid-dwell
        assertTrue(rec.actual.filter { it.role == "RX-B" && it.k >= 2 }.all { it.outcome == SlotOutcome.RECEIVER_FAILED })
        assertEquals("FAILED", run(deep3, rx(Faults(deadFromMs = 0), Faults(deadFromMs = 0))).status)
    }

    @Test fun `a slow retune overruns the dwell and the next request misses its deadline`() {
        val c = ScanConfig(ScanMode.MANUAL, band.take(5), 200, 1_000)
        val rec = run(c, rx(a = Faults(ackDelayMs = mapOf(1 to 260L))))
        val r = Execution.report(rec)
        assertEquals(SlotOutcome.NO_USABLE_DATA, rec.actual.single { it.k == 1 && it.role == "RX-A" }.outcome)
        assertEquals(SlotOutcome.MISSED_DEADLINE, rec.actual.single { it.k == 2 && it.role == "RX-A" }.outcome)   // 60 ms late > 50
        assertEquals(SlotOutcome.OK, rec.actual.single { it.k == 3 && it.role == "RX-A" }.outcome)
        assertEquals(listOf(band[1], band[2]), r.uncoveredChannels.getValue("RX-A"))
        val late = run(c, late = { if (it == 4) 40L else 0L })                     // within the deadline: runs, shorter
        val devs = Execution.report(late).dwellDeviations                       // one per receiver
        assertEquals(2, devs.size); assertTrue(devs.all { "slot 4: dwell 160 ms against 200 ms planned (request 40 ms late)" in it })
        val overrun = run(c, rx(a = Faults(ackDelayMs = mapOf(4 to 300L))))
        assertEquals(100L, Execution.report(overrun).durationOverrunMs)             // the last acknowledgement came 100 ms after the plan end
    }

    @Test fun `missing measurements and incomplete coverage are reported, not hidden`() {
        val c = ScanConfig(ScanMode.MANUAL, band.take(4), 200, 800)
        val rec = run(c, rx(a = Faults(missingBlocks = mapOf(0 to 2, 1 to 12), retuneFailAt = setOf(2))))
        val r = Execution.report(rec)
        assertEquals(SlotOutcome.MISSING_MEASUREMENTS, rec.actual.single { it.k == 0 && it.role == "RX-A" }.outcome)
        assertEquals(SlotOutcome.INSUFFICIENT_DATA, rec.actual.single { it.k == 1 && it.role == "RX-A" }.outcome)   // 0 of 12 blocks
        assertEquals(SlotOutcome.RETUNE_FAILED, rec.actual.single { it.k == 2 && it.role == "RX-A" }.outcome)
        assertEquals(listOf("RX-A slot 0 (${band[0]} Hz): 10 of 12 blocks", "RX-A slot 1 (${band[1]} Hz): 0 of 12 blocks"), r.missingMeasurements)
        assertEquals(listOf(band[1], band[2]), r.uncoveredChannels.getValue("RX-A"))
        assertEquals(emptyList<Int>(), r.uncoveredChannels.getValue("RX-B"))
        assertEquals("COMPLETE", rec.status)                // every slot ran; the losses are in the report, per slot
        assertFalse(r.eligibility.eligible)                 // COMPLETE is not eligibility: coverage and visits fail
    }

    @Test fun `baseline and VPR compatibility from actual observations`() {
        val keys = mapOf("rate" to 1_024_000, "fft" to 1024, "settle_ms" to 10)
        val base = Execution.report(run(ScanConfig.QUICK_SURVEY))
        val vpr = Execution.report(run(ScanConfig(ScanMode.MANUAL, band, 200, 60_000)))
        assertEquals("COMPATIBLE", Compatibility.check(base.observations("RX-A"), vpr.observations("RX-A"), keys, keys).verdict)
        val cut = Execution.report(run(ScanConfig.QUICK_SURVEY, stopAtMs = 60_000))      // only 3 visits per channel happened
        val c = Compatibility.check(cut.observations("RX-A"), vpr.observations("RX-A"), keys, keys)
        assertEquals("REFUSED", c.verdict); assertTrue(c.perChannel.values.all { "3 separated visits" in it.reason })
        assertFalse(cut.eligibility.eligible)
    }

    @Test fun `the live protocol is versioned separately and disabled`() {
        assertEquals("M5-PLAN/1", LiveProtocol.ID); assertFalse(LiveProtocol.ENABLED)
        assertTrue(runCatching { LiveProtocol.requireEnabled() }.exceptionOrNull() is IllegalStateException)
        assertTrue(runCatching { ScanExecutor.run(deep3, listOf(SimReceiver("RX-A")), ManualClock()) }.isFailure)   // two mock receivers only
        assertNull(run(ScanConfig.QUICK_SURVEY).stopRequestedAtMs)
    }
}
