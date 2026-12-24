package org.deltabox.android.m5

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 011A-M1.7: scan_acceptance/1, scan-mode-aware acceptance on the deterministic simulation (no hardware, no driver) */
class ScanAcceptanceTest {
    private val band = Envelope.BAND
    private val epoch = 1_000_000L
    private fun rx(a: Faults = Faults(), b: Faults = Faults()) = listOf(SimReceiver("RX-A", faults = a), SimReceiver("RX-B", faults = b))
    private fun run(c: ScanConfig, receivers: List<MockReceiver> = rx(), stopAtMs: Long? = null) =
        ScanExecutor.run(c, receivers, ManualClock(epoch), stopAtMs)
    private val deep = ScanConfig(ScanMode.DEEP, listOf(band[10], band[20], band[30]), 60_000)
    private val hybrid = ScanConfig(ScanMode.HYBRID, listOf(band[50], band[60]), 20_000, surveyChannelsHz = band.take(6), surveyMs = 6_000)

    @Test fun `quick survey keeps the validated policy and its decision`() {
        val r = Execution.report(run(ScanConfig.QUICK_SURVEY))
        assertEquals(Decision.ELIGIBLE, r.eligibility.decision); assertEquals("bes_accept_quick/1", r.eligibility.policy)
        assertTrue(r.channelValidity.values.flatMap { it.values }.all { it.validity == Validity.VALID && it.separatedVisits == 9 && it.completeness == 1.0 })
        val cut = Execution.report(run(ScanConfig.QUICK_SURVEY, stopAtMs = 60_000))
        assertEquals(Decision.NOT_ELIGIBLE, cut.eligibility.decision); assertEquals("session PARTIAL", cut.eligibility.reasons.first())
        assertTrue(cut.eligibility.channels.values.all { c -> c.reasons.any { "separated usable visits (< 5)" in it } })
    }

    @Test fun `deep dwells are evaluated on their measurements, never on the visit count`() {
        val rec = run(deep)
        val r = Execution.report(rec)
        assertEquals("COMPLETE", rec.status)
        assertEquals(Decision.NOT_DETERMINED, r.eligibility.decision); assertEquals("bes_accept_deep/0", r.eligibility.policy)
        assertTrue(r.eligibility.channels.values.all { it.decision == Decision.NOT_DETERMINED })
        assertFalse((r.eligibility.reasons + r.eligibility.channels.values.flatMap { it.reasons }).any { "separated" in it })
        val c = r.channelValidity.getValue("RX-A").getValue(band[10])
        assertEquals(Validity.VALID, c.validity); assertEquals(59_926L, c.usableMs); assertEquals(5_992, c.blocksDelivered)
        assertEquals(1.0, c.completeness!!, 0.0); assertEquals(1, c.separatedVisits)
        assertEquals(Basis.NOT_MEASURED, c.uncertainty.basis); assertNull(c.medianPowerDbfs)       // simulation: no signal, no estimate
    }

    @Test fun `deep channel validity follows the evidence actually delivered`() {
        val stall = Execution.report(run(deep, rx(a = Faults(stalls = listOf(epoch + 20_000 to 500L)))))
        val a = stall.channelValidity.getValue("RX-A").getValue(band[10])
        assertEquals(Validity.DEGRADED, a.validity); assertEquals(5_942, a.blocksDelivered)
        assertEquals(5_942.0 / 5_992, a.completeness!!, 1e-12)
        assertTrue(a.reasons.single().contains("missing_measurements, stall 500 ms"))
        assertEquals(Decision.NOT_DETERMINED, stall.eligibility.decision)                           // reported, not judged
        val late = Execution.report(run(deep, rx(b = Faults(callbackGapMs = mapOf(1 to 42.0)))))
        assertEquals(Decision.NOT_ELIGIBLE, late.eligibility.decision)
        assertEquals(Validity.INSUFFICIENT, late.channelValidity.getValue("RX-B").getValue(band[20]).validity)  // the only dwell excluded
        val partial = Execution.report(run(deep, stopAtMs = 90_000))
        assertEquals(Decision.NOT_ELIGIBLE, partial.eligibility.decision)
        assertEquals(listOf(Validity.VALID, Validity.DEGRADED, Validity.NOT_OBSERVED),
            listOf(band[10], band[20], band[30]).map { partial.channelValidity.getValue("RX-A").getValue(it).validity })
        assertEquals(29_926L, partial.channelValidity.getValue("RX-A").getValue(band[20]).usableMs)      // the cut dwell's data is kept
        assertEquals(listOf(Decision.NOT_DETERMINED, Decision.NOT_DETERMINED, Decision.NOT_ELIGIBLE),
            listOf(band[10], band[20], band[30]).map { partial.eligibility.channels.getValue(it).decision })
    }

    @Test fun `uncertainty uses the effective sample size, as an estimate`() {
        val alt = Uncertainty.of(List(20) { if (it % 2 == 0) -39.0 else -41.0 })
        assertEquals(20.0, alt.nEff!!, 1e-12); assertEquals(0.22941573387056172, alt.seDb!!, 1e-12); assertEquals(Basis.ESTIMATE, alt.basis)
        val runs = Uncertainty.of(List(40) { if ((it / 4) % 2 == 0) -40.0 else -42.0 })
        assertEquals(18.604651162790695, runs.nEff!!, 1e-9); assertEquals(0.23479396314259263, runs.seDb!!, 1e-12)
        val ramp = Uncertainty.of(List(40) { -50.0 + it * 0.1 })
        assertEquals(2.8708971553610514, ramp.nEff!!, 1e-9); assertEquals(0.6899577281737386, ramp.seDb!!, 1e-9)
        assertNull(Uncertainty.of(listOf(-40.0, -40.0, -40.0)).nEff); assertNull(Uncertainty.of(listOf(-40.0, -41.0)).nEff)
        val series = mapOf("RX-A" to mapOf(band[10] to ChannelSeries(List(40) { if ((it / 4) % 2 == 0) -40.0 else -42.0 }, List(40) { -75.0 })))
        val c = Acceptance.evaluate(run(deep), series = series).channels.getValue("RX-A").getValue(band[10])
        assertEquals(-41.0, c.medianPowerDbfs!!, 0.0); assertEquals(-75.0, c.medianFloorDbfs!!, 0.0)
        assertEquals(18.604651162790695, c.uncertainty.nEff!!, 1e-9)
    }

    @Test fun `hybrid and manual report per channel and stay provisional`() {
        val r = Execution.report(run(hybrid))
        assertEquals("COMPLETE", r.status); assertEquals(Decision.PER_CHANNEL, r.eligibility.decision)
        assertEquals("bes_accept_sweep_channel/1", r.eligibility.policy)
        band.take(6).forEach { assertEquals(Decision.PROVISIONAL, r.eligibility.channels.getValue(it).decision) }
        listOf(band[50], band[60]).forEach { assertEquals(Decision.NOT_DETERMINED, r.eligibility.channels.getValue(it).decision) }
        assertEquals(5, r.channelValidity.getValue("RX-B").getValue(band[0]).validatedDwellSeparated)
        val slow = Execution.report(run(ScanConfig(ScanMode.MANUAL, band.take(3), 1_000, 30_000)))  // 1 s dwells: not the validated dwell
        assertEquals(Decision.NOT_DETERMINED, slow.eligibility.decision)
        val sweep = Execution.report(run(ScanConfig(ScanMode.MANUAL, band.take(6), 200, 6_000)))
        assertEquals(Decision.PROVISIONAL, sweep.eligibility.decision); assertFalse(sweep.eligibility.eligible)
    }

    @Test fun `a baseline can serve one analysis and not another`() {
        val qs = Acceptance.evaluate(run(ScanConfig.QUICK_SURVEY))
        assertTrue(Acceptance.compatibility(qs, band, AnalysisRequirement.VPR_SWEEP).values.all { it.status == "COMPARABLE" })
        assertTrue(Acceptance.compatibility(qs, band, AnalysisRequirement.LONG_DWELL).values.all { it.status == "NOT DETERMINED" })
        val hy = Acceptance.evaluate(run(hybrid))
        val v = Acceptance.compatibility(hy, listOf(band[0], band[50], band[70]), AnalysisRequirement.VPR_SWEEP)
        assertEquals(listOf("COMPARABLE (PROVISIONAL)", "NOT COMPARABLE", "NOT COMPARABLE"), v.values.map { it.status })
        assertTrue("NOT_DETERMINED" in v.getValue(band[50]).reason); assertTrue("never planned" in v.getValue(band[70]).reason)
        val broken = Acceptance.evaluate(run(ScanConfig.QUICK_SURVEY, rx(a = Faults(callbackGapMs = mapOf(3 to 31.0)))))
        assertTrue(Acceptance.compatibility(broken, band, AnalysisRequirement.VPR_SWEEP).values.all { it.status == "NOT COMPARABLE" })
    }
}
