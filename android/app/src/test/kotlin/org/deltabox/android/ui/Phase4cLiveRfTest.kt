package org.deltabox.android.ui

import org.deltabox.android.record.CapacityReading
import org.deltabox.android.record.CapacityResult
import org.deltabox.android.record.CapacityStatus
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.StartGate
import org.deltabox.android.record.StorageDecision
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.VfsStat
import org.deltabox.android.ui.rf.LiveDisplayStabilizer
import org.deltabox.android.ui.rf.LiveRfEvaluator
import org.deltabox.android.ui.rf.LiveStatusTone
import org.deltabox.android.ui.rf.ReceiverObsState
import org.deltabox.android.ui.rf.RollingRfHistory
import org.deltabox.android.ui.shell.AcquisitionRefusalFormatter
import org.deltabox.android.ui.shell.BaselineAgeFormatter
import org.deltabox.android.ui.shell.LiveAcquisitionMode
import org.deltabox.android.ui.shell.PrimaryControlAction
import org.deltabox.android.ui.shell.PrimaryControlMapper
import org.deltabox.android.ui.shell.ShellStatusMapper
import org.deltabox.android.ui.shell.StorageReadinessEvaluator
import org.deltabox.android.ui.shell.StorageReadinessStatus
import org.deltabox.android.usb.Readiness
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.time.Instant

class Phase4cLiveRfTest {

    private fun rxMap(
        role: String,
        observedHz: Int? = 90_500_000,
        obsHz: Int? = 90_500_000,
        slot: Long? = 12L,
        retuning: Boolean = false,
        obsValid: Boolean = true,
        powerDbfs: Double? = -18.5,
        floorDbfs: Double? = -42.0,
        obsTsNs: Long? = 10_000_000_000L,
        obsAgeMs: Long? = 25L,
        monitorActive: Boolean = true,
    ): Map<String, Any?> = mapOf(
        "role" to role,
        "observed_hz" to observedHz,
        "active_slot" to slot,
        "retuning" to retuning,
        "monitor_active" to monitorActive,
        "obs_valid" to obsValid,
        "obs_hz" to obsHz,
        "obs_slot" to slot,
        "obs_index" to 42L,
        "obs_t_end_ns" to obsTsNs,
        "obs_age_ms" to obsAgeMs,
        "power_dbfs" to powerDbfs,
        "noise_floor_dbfs_per_bin" to floorDbfs,
        "ring_drops" to 0L,
        "usb_lost" to 0L,
        "monitor_drops" to 0L,
        "retune_failures" to 0L,
        "missed_slots" to 0L,
    )

    private fun dualLive(
        rxA: Map<String, Any?>,
        rxB: Map<String, Any?>,
        elapsedMs: Long = 12_400L,
        plannedMs: Long = 30_000L,
    ): Map<String, Any?> = mapOf(
        "mode" to "dual",
        "rx_a_hz" to rxA["observed_hz"],
        "rx_b_hz" to rxB["observed_hz"],
        "elapsed_ms" to elapsedMs,
        "planned_duration_ms" to plannedMs,
        "swept_frequency" to true,
        "protocol_id" to "SB-DS1",
        "dual_audio" to true,
        "receivers" to linkedMapOf("RX-A" to rxA, "RX-B" to rxB),
    )

    // 1. Active vs. historical frequency presentation
    @Test
    fun activeVsHistoricalFrequencyNeverClaimsIdleIsActive() {
        val idle = LiveRfEvaluator.evaluate(SessionPhase.IDLE, null, null, 1_000L)
        assertEquals("IDLE", idle.heroFrequencyText)
        assertEquals(ReceiverObsState.IDLE, idle.receivers["RX-A"]?.state)
        assertEquals("00:00", idle.formatElapsedTimer())

        val live = dualLive(rxMap("RX-A", powerDbfs = -14.0), rxMap("RX-B", powerDbfs = -20.0))
        val running = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, live, 5_000L, 5_050L)
        assertEquals("90.500 MHz", running.heroFrequencyText)
        assertTrue(running.heroFrequencySubtitle.contains("Observed active"))
        assertEquals("00:12.4", running.formatElapsedTimer())
        assertTrue(running.receivers["RX-A"]!!.formatPowerDbfs().endsWith("dBFS"))
        assertFalse(running.receivers["RX-A"]!!.formatPowerDbfs().contains("dBm"))

        val completed = LiveRfEvaluator.evaluate(SessionPhase.COMPLETED, live, 5_000L, 9_000L)
        assertEquals("Last: 90.500 MHz", completed.heroFrequencyText)
        assertTrue(completed.heroFrequencySubtitle.contains("Historical"))
        assertEquals(ReceiverObsState.HISTORICAL, completed.receivers["RX-A"]?.state)
        assertFalse(completed.comparison.valid)
    }

    // 2. Retuning, stale, and invalid observation states
    @Test
    fun retuningStaleAndInvalidStatesHideInvalidPowerAndScheduledFrequency() {
        val retuneLive = dualLive(
            rxMap("RX-A", observedHz = null, obsHz = null, retuning = true, obsValid = false, powerDbfs = -12.0),
            rxMap("RX-B", observedHz = null, obsHz = null, retuning = true, obsValid = false, powerDbfs = -15.0),
        )
        val retuning = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, retuneLive, 1_000L, 1_050L)
        assertEquals("RETUNING…", retuning.heroFrequencyText)
        assertEquals(ReceiverObsState.RETUNING, retuning.receivers["RX-A"]?.state)
        assertNull(retuning.receivers["RX-A"]?.observedHz)
        assertNull(retuning.receivers["RX-A"]?.powerDbfs)
        assertEquals("RETUNING", retuning.receivers["RX-A"]?.formatPowerDbfs())
        assertFalse(retuning.comparison.valid)

        val staleAgeLive = dualLive(
            rxMap("RX-A", obsAgeMs = LiveRfEvaluator.STALE_OBS_MS + 200L),
            rxMap("RX-B", obsAgeMs = LiveRfEvaluator.STALE_OBS_MS + 200L),
        )
        val stale = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, staleAgeLive, 1_000L, 1_050L)
        assertEquals("STALE", stale.heroFrequencyText)
        assertEquals(ReceiverObsState.STALE, stale.receivers["RX-A"]?.state)
        assertTrue(stale.receivers["RX-A"]!!.formatPowerDbfs().contains("stale"))
        assertFalse(stale.comparison.valid)

        val feedStaleLive = dualLive(rxMap("RX-A", obsAgeMs = 10L), rxMap("RX-B", obsAgeMs = 10L))
        val feedStale = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            feedStaleLive,
            lastLiveWallMs = 1_000L,
            nowWallMs = 1_000L + LiveRfEvaluator.STALE_FEED_WALL_MS + 250L,
        )
        assertEquals(ReceiverObsState.STALE, feedStale.receivers["RX-A"]?.state)
        assertFalse(feedStale.comparison.valid)

        val invalidLive = dualLive(
            rxMap("RX-A", obsValid = false, obsHz = null, retuning = false),
            rxMap("RX-B", obsValid = true),
        )
        val invalid = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, invalidLive, 1_000L, 1_020L)
        assertEquals(ReceiverObsState.INVALID, invalid.receivers["RX-A"]?.state)
        assertNull(invalid.receivers["RX-A"]?.powerDbfs)
        assertFalse(invalid.comparison.valid)
    }

    // 3. Cross-receiver comparison validity
    @Test
    fun comparisonValidOnlyForSameObservedFrequencySlotAndFreshWindow() {
        val validLive = dualLive(
            rxMap("RX-A", obsHz = 98_500_000, observedHz = 98_500_000, slot = 52L, powerDbfs = -15.0, obsTsNs = 10_000_000_000L),
            rxMap("RX-B", obsHz = 98_500_000, observedHz = 98_500_000, slot = 52L, powerDbfs = -21.5, obsTsNs = 10_012_000_000L),
        )
        val ok = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, validLive, 2_000L, 2_020L)
        assertTrue(ok.comparison.valid)
        assertEquals(6.5, ok.comparison.deltaDb!!, 1e-6)
        assertEquals("+6.5 dB", ok.comparison.formatDelta())
        assertEquals("SHARED VALID", ok.comparison.statusLabel)

        // Different frequencies (e.g., Mode 2 fixed RX-B vs sweeping RX-A) -> must refuse comparison
        val diffFreqLive = dualLive(
            rxMap("RX-A", obsHz = 91_300_000, observedHz = 91_300_000, slot = 16L, powerDbfs = -15.0),
            rxMap("RX-B", obsHz = 99_000_000, observedHz = 99_000_000, slot = null, powerDbfs = -20.0),
        )
        val diffFreq = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, diffFreqLive, 2_000L, 2_020L)
        assertFalse(diffFreq.comparison.valid)
        assertNull(diffFreq.comparison.deltaDb)
        assertEquals("--", diffFreq.comparison.formatDelta())
        assertEquals("FREQ MISMATCH", diffFreq.comparison.statusLabel)

        // Different sweep slots -> must refuse comparison
        val diffSlotLive = dualLive(
            rxMap("RX-A", obsHz = 98_500_000, slot = 52L, powerDbfs = -15.0),
            rxMap("RX-B", obsHz = 98_500_000, slot = 53L, powerDbfs = -20.0),
        )
        val diffSlot = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, diffSlotLive, 2_000L, 2_020L)
        assertFalse(diffSlot.comparison.valid)
        assertEquals("SLOT MISMATCH", diffSlot.comparison.statusLabel)

        // Excessive observation timestamp skew -> must refuse comparison
        val skewLive = dualLive(
            rxMap("RX-A", obsHz = 98_500_000, slot = 52L, obsTsNs = 10_000_000_000L),
            rxMap("RX-B", obsHz = 98_500_000, slot = 52L, obsTsNs = 10_350_000_000L),
        )
        val skew = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, skewLive, 2_000L, 2_020L)
        assertFalse(skew.comparison.valid)
        assertEquals("TIME SKEW", skew.comparison.statusLabel)
    }

    // 4. Bounded graph history and gap / swept-frequency segmentation
    @Test
    fun rollingHistoryIsBoundedAndNeverInterpolatesAcrossGapsOrFrequencyHops() {
        val hist = RollingRfHistory(capacity = 8)
        // Record 12 samples to prove strict capacity bound
        for (i in 0 until 12) {
            val hz = if (i < 4) 88_100_000 else if (i == 6) null else if (i < 9) 88_300_000 else 88_500_000
            val retuning = (i == 6)
            val slot = if (i < 4) 0L else if (i < 9) 1L else 2L
            val live = dualLive(
                rxMap("RX-A", observedHz = hz, obsHz = hz, slot = slot, retuning = retuning, obsValid = !retuning, powerDbfs = -20.0 - i, obsTsNs = i * 100_000_000L),
                rxMap("RX-B", observedHz = hz, obsHz = hz, slot = slot, retuning = retuning, obsValid = !retuning, powerDbfs = -25.0 - i, obsTsNs = i * 100_000_000L),
                elapsedMs = i * 125L,
            )
            val snap = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, live, i * 125L, i * 125L)
            hist.record(snap, i * 125L)
        }
        assertEquals(8, hist.size("RX-A"))
        assertEquals(8, hist.size("RX-B"))
        // Remaining 8 indices are i = 4,5 (88.3 slot 1), 6 (RETUNING gap), 7,8 (88.3 slot 1), 9,10,11 (88.5 slot 2)
        // Must split into 3 segments: [4,5], [7,8], [9,10,11] — NEVER bridging across i=6 gap or 88.3->88.5 hop!
        val segsA = hist.traceSegments("RX-A")
        assertEquals(3, segsA.size)
        assertEquals(2, segsA[0].points.size)
        assertEquals(88_300_000, segsA[0].observedHz)
        assertEquals(2, segsA[1].points.size)
        assertEquals(88_300_000, segsA[1].observedHz)
        assertEquals(3, segsA[2].points.size)
        assertEquals(88_500_000, segsA[2].observedHz)
        assertTrue(hist.points("RX-A").any { it.state == ReceiverObsState.RETUNING && it.powerDbfs == null })
    }

    // 5. Storage TTL readiness presentation (deferred UI fix #1)
    @Test
    fun storageReadinessExpiresCleanlyAtTtlBoundaryInHeaderAndSetup() {
        val target = FileStorageTarget(File("."), StorageKind.REMOVABLE, "test SanDisk")
        val okDecision = StorageDecision(
            ok = true,
            reasons = emptyList(),
            internalOverride = false,
            capacity = CapacityResult(
                status = CapacityStatus.VERIFIED_FREE_SPACE,
                freeBytes = 10_000_000_000L,
                requiredBytes = 500_000_000L,
                reading = CapacityReading(VfsStat(10_000_000_000L, 64_000_000_000L), "verify"),
                reason = "ok",
            ),
        )
        val verifiedAt = 1_000_000L
        val snap = AsyncStorageGate.Snapshot(target, okDecision, atMs = verifiedAt, explicitVerify = true)

        // Fresh (5 minutes old) -> VERIFIED_READY and header READY
        val freshNow = verifiedAt + 300_000L
        val fresh = StorageReadinessEvaluator.evaluate(true, false, snap, okDecision, freshNow)
        assertEquals(StorageReadinessStatus.VERIFIED_READY, fresh.status)
        assertTrue(fresh.isVerifiedFresh)
        val freshBadge = ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, fresh.isVerifiedFresh, false, storageSelected = true)
        assertEquals("READY", freshBadge.label)

        // Expired (10 min + 1 ms old) even while cachedDecision still returns old okDecision -> VERIFICATION_EXPIRED & VERIFY STORAGE!
        val expiredNow = verifiedAt + StartGate.VERIFY_MAX_AGE_MS + 1L
        val expired = StorageReadinessEvaluator.evaluate(true, false, snap, okDecision, expiredNow)
        assertEquals(StorageReadinessStatus.VERIFICATION_EXPIRED, expired.status)
        assertFalse(expired.isVerifiedFresh)
        assertTrue(expired.summaryLine.contains("VERIFICATION EXPIRED"))
        val expiredBadge = ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, expired.isVerifiedFresh, false, storageSelected = true)
        assertEquals("VERIFY STORAGE", expiredBadge.label)
    }

    // 6. Baseline age and receiver-binding refusal wording (deferred UI fixes #2 & #3)
    @Test
    fun baselineAgeUpdatesDynamicallyAndReceiverBindingRefusalWordingIsSpecific() {
        val created = "2026-12-17T05:00:00Z"
        val createdMs = Instant.parse(created).toEpochMilli()

        val at30m = BaselineAgeFormatter.formatAge(created, createdMs + 30L * 60_000L)
        assertTrue(at30m.contains("30 min"))
        assertFalse(BaselineAgeFormatter.isExpired(created, createdMs + 30L * 60_000L))

        val at2h = BaselineAgeFormatter.formatAge(created, createdMs + 2L * 3_600_000L)
        assertEquals("2.0 h", at2h)

        val at25h = BaselineAgeFormatter.formatAge(created, createdMs + 25L * 3_600_000L)
        assertTrue(at25h.contains("EXPIRED"))
        assertTrue(BaselineAgeFormatter.isExpired(created, createdMs + 25L * 3_600_000L))

        // Unconfigured receiver role bindings must NOT say "both receivers must be attached and GRANTED"
        val rawGate = StartGate.reasons(receiversReady = false, verified = null, verifiedAgeMs = null, sessionRunning = false)
        val refinedUnbound = AcquisitionRefusalFormatter.refineStartGateReasons(rawGate, Readiness.ROLE_BINDING_REQUIRED, attachedCount = 2)
        assertTrue(refinedUnbound.first().contains("role bindings"))
        assertFalse(refinedUnbound.first().contains("GRANTED"))

        val refinedMismatch = AcquisitionRefusalFormatter.refineStartGateReasons(rawGate, Readiness.ROLE_BINDING_MISMATCH, attachedCount = 2)
        assertTrue(refinedMismatch.first().contains("do not match bound"))
    }

    // 7. Start/Stop lifecycle presentation
    @Test
    fun primaryControlLifecycleDistinguishesStartStopStoppingSealingAndBlocked() {
        val blocked = PrimaryControlMapper.map(SessionPhase.IDLE, LiveAcquisitionMode.SB_DS1, listOf("assign RX-A / RX-B receiver role bindings in Setup"))
        assertEquals(PrimaryControlAction.NONE, blocked.action)
        assertFalse(blocked.enabled)
        assertEquals("BLOCKED", blocked.circleLabel)
        assertTrue(blocked.helperText.contains("role bindings"))

        val ready = PrimaryControlMapper.map(SessionPhase.IDLE, LiveAcquisitionMode.SB_DS1, emptyList())
        assertEquals(PrimaryControlAction.START, ready.action)
        assertTrue(ready.enabled)
        assertTrue(ready.circleLabel.contains("START"))

        val starting = PrimaryControlMapper.map(SessionPhase.STARTING, LiveAcquisitionMode.SB_DS1, emptyList())
        assertEquals(PrimaryControlAction.STOP, starting.action)
        assertTrue(starting.enabled)
        assertTrue(starting.confirmStopRequired)

        val running = PrimaryControlMapper.map(SessionPhase.RUNNING, LiveAcquisitionMode.VPR, emptyList())
        assertEquals(PrimaryControlAction.STOP, running.action)
        assertTrue(running.enabled)
        assertTrue(running.confirmStopRequired)

        val stopping = PrimaryControlMapper.map(SessionPhase.STOPPING, LiveAcquisitionMode.VPR, emptyList())
        assertEquals(PrimaryControlAction.NONE, stopping.action)
        assertFalse(stopping.enabled)
        assertEquals("STOPPING", stopping.circleLabel)

        val finalizing = PrimaryControlMapper.map(SessionPhase.FINALIZING, LiveAcquisitionMode.VPR, emptyList())
        assertEquals(PrimaryControlAction.NONE, finalizing.action)
        assertFalse(finalizing.enabled)
        assertEquals("SEALING", finalizing.circleLabel)

        val completed = PrimaryControlMapper.map(SessionPhase.COMPLETED, LiveAcquisitionMode.SB_DS1, emptyList())
        assertEquals(PrimaryControlAction.START, completed.action)
        assertTrue(completed.enabled)
        assertTrue(completed.helperText.contains("COMPLETE"))
    }

    // 8. Regression: INVALID observation with active monitor must NOT be labeled NO MONITOR
    @Test
    fun invalidObservationWithActiveMonitorIsNotLabeledNoMonitor() {
        val activeMonInvalid = dualLive(
            rxMap("RX-A", observedHz = 92_500_000, obsHz = null, obsValid = false, retuning = false, monitorActive = true),
            rxMap("RX-B", observedHz = 92_500_000, obsHz = 92_500_000, obsValid = true, retuning = false, monitorActive = true),
        )
        val snap = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, activeMonInvalid, 1_000L, 1_020L)
        val rxA = snap.receivers["RX-A"]!!
        assertEquals(ReceiverObsState.INVALID, rxA.state)
        assertEquals("INVALID OBS", rxA.healthLabel)
        assertFalse(rxA.healthLabel.contains("NO MONITOR"))

        val deadMonInvalid = dualLive(
            rxMap("RX-A", observedHz = 92_500_000, obsHz = null, obsValid = false, retuning = false, monitorActive = false),
            rxMap("RX-B", observedHz = 92_500_000, obsHz = 92_500_000, obsValid = true, retuning = false, monitorActive = true),
        )
        val snapDead = LiveRfEvaluator.evaluate(SessionPhase.RUNNING, deadMonInvalid, 1_000L, 1_020L)
        assertEquals("NO MONITOR", snapDead.receivers["RX-A"]!!.healthLabel)
    }

    // 9. Regression: Hero frequency stabilizes across rapid retuning and marks Last observed + small status indicator
    @Test
    fun heroDisplayStabilizesDuringRapidSweepRetuningAndMarksLastObserved() {
        val stabilizer = LiveDisplayStabilizer(transientHoldMs = 450L)

        // Before any valid observation in session: never fabricates frequency
        val initialRetune = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = null, obsHz = null, retuning = true, obsValid = false),
                rxMap("RX-B", observedHz = null, obsHz = null, retuning = true, obsValid = false),
            ),
            1_000L,
            1_020L,
        )
        val d0 = stabilizer.stabilize(initialRetune, 1_020L)
        assertEquals("RETUNING…", d0.heroFrequencyText)
        assertEquals("RETUNING", d0.statusBadgeText)
        assertEquals(LiveStatusTone.WARN, d0.statusBadgeTone)

        // Valid shared observation at 92.500 MHz
        val valid1 = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_500_000, obsHz = 92_500_000, slot = 22L, powerDbfs = -31.2),
                rxMap("RX-B", observedHz = 92_500_000, obsHz = 92_500_000, slot = 22L, powerDbfs = -42.0),
            ),
            1_100L,
            1_120L,
        )
        val d1 = stabilizer.stabilize(valid1, 1_120L)
        assertEquals("92.500 MHz", d1.heroFrequencyText)
        assertTrue(d1.heroSubtitleText.contains("Observed active"))
        assertEquals("LIVE", d1.statusBadgeText)
        assertEquals(LiveStatusTone.OK, d1.statusBadgeTone)

        // Retune hop starts: keeps last valid observed frequency, clearly marked Last observed, small RETUNING badge
        val retune = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = null, obsHz = null, retuning = true, obsValid = false),
                rxMap("RX-B", observedHz = null, obsHz = null, retuning = true, obsValid = false),
            ),
            1_200L,
            1_220L,
        )
        val d2 = stabilizer.stabilize(retune, 1_220L)
        assertEquals("92.500 MHz", d2.heroFrequencyText)
        assertEquals("Last observed", d2.heroSubtitleText)
        assertEquals("RETUNING", d2.statusBadgeText)
        assertEquals(LiveStatusTone.WARN, d2.statusBadgeTone)
        // Underlying scientific comparison remains strictly invalid during retuning
        assertFalse(retune.comparison.valid)

        // Brief post-retune boundary (RX-A INVALID with monitorActive, RX-B already VALID on 92.700 MHz)
        val boundary = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_700_000, obsHz = null, retuning = false, obsValid = false, monitorActive = true),
                rxMap("RX-B", observedHz = 92_700_000, obsHz = 92_700_000, slot = 23L, retuning = false, obsValid = true, powerDbfs = -40.5),
            ),
            1_250L,
            1_270L,
        )
        val d3 = stabilizer.stabilize(boundary, 1_270L)
        assertEquals("92.500 MHz", d3.heroFrequencyText)
        assertEquals("Last observed", d3.heroSubtitleText)
        assertEquals("SETTLING", d3.statusBadgeText)

        // Both settle on 92.700 MHz -> steps cleanly without flashing words
        val valid2 = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_700_000, obsHz = 92_700_000, slot = 23L, powerDbfs = -29.0),
                rxMap("RX-B", observedHz = 92_700_000, obsHz = 92_700_000, slot = 23L, powerDbfs = -40.5),
            ),
            1_300L,
            1_310L,
        )
        val d4 = stabilizer.stabilize(valid2, 1_310L)
        assertEquals("92.700 MHz", d4.heroFrequencyText)
        assertEquals("LIVE", d4.statusBadgeText)

        // Sustained INVALID past transientHoldMs must NOT be masked
        val sustainedInvalid = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_700_000, obsHz = null, retuning = false, obsValid = false, monitorActive = true),
                rxMap("RX-B", observedHz = 92_700_000, obsHz = 92_700_000, slot = 23L, retuning = false, obsValid = true, powerDbfs = -40.5),
            ),
            1_850L,
            1_860L,
        )
        val d5 = stabilizer.stabilize(sustainedInvalid, 1_860L)
        assertEquals("RX-A INVALID", d5.statusBadgeText)
        assertTrue(d5.heroSubtitleText.contains("RX-A INVALID"))

        // STALE must NEVER be masked as live
        val staleSnap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", obsAgeMs = LiveRfEvaluator.STALE_OBS_MS + 100L),
                rxMap("RX-B", obsAgeMs = LiveRfEvaluator.STALE_OBS_MS + 100L),
            ),
            1_900L,
            1_920L,
        )
        val d6 = stabilizer.stabilize(staleSnap, 1_920L)
        assertEquals("STALE", d6.statusBadgeText)
        assertEquals(LiveStatusTone.ERROR, d6.statusBadgeTone)
        assertTrue(d6.heroSubtitleText.contains("stale"))
    }

    // 10. Regression: Receiver cards avoid flashing status words while preserving validity, freshness, and faults
    @Test
    fun receiverCardsAvoidFlashingStatusWordsWhilePreservingValidityFreshnessAndFaults() {
        val stabilizer = LiveDisplayStabilizer(transientHoldMs = 450L)
        val valid = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_500_000, obsHz = 92_500_000, powerDbfs = -31.2, obsAgeMs = 15L),
                rxMap("RX-B", observedHz = 92_500_000, obsHz = 92_500_000, powerDbfs = -42.0, obsAgeMs = 18L),
            ),
            2_000L,
            2_010L,
        )
        val cValid = stabilizer.stabilize(valid, 2_010L).receivers["RX-A"]!!
        assertFalse(cValid.heldLastValid)
        assertTrue(cValid.compactText.startsWith("RX-A • HEALTHY\n-31.2 dBFS\nLIVE 92.500 MHz"))

        // Brief transient INVALID right after retune: stays HEALTHY on header, clearly marks Last, never flashes NO MONITOR
        val briefInvalid = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 92_700_000, obsHz = null, retuning = false, obsValid = false, monitorActive = true, obsAgeMs = 30L),
                rxMap("RX-B", observedHz = 92_700_000, obsHz = 92_700_000, powerDbfs = -41.0, obsAgeMs = 20L),
            ),
            2_100L,
            2_120L,
        )
        val cTransient = stabilizer.stabilize(briefInvalid, 2_120L).receivers["RX-A"]!!
        assertTrue(cTransient.heldLastValid)
        assertTrue(cTransient.compactText.startsWith("RX-A • HEALTHY\nLast -31.2 dBFS\nLAST 92.500 MHz"))
        assertFalse(cTransient.compactText.contains("NO MONITOR"))
        assertTrue(cTransient.advancedText.contains("SETTLING (last valid)"))
        assertTrue(cTransient.advancedText.contains("Obs age: 50 ms"))

        // Sustained INVALID past transientHoldMs surfaces INVALID OBS (never NO MONITOR)
        val sustained = stabilizer.stabilize(briefInvalid, 2_600L).receivers["RX-A"]!!
        assertFalse(sustained.heldLastValid)
        assertTrue(sustained.compactText.contains("INVALID OBS"))
        assertFalse(sustained.compactText.contains("NO MONITOR"))

        // Hardware drop fault immediately overrides hold even during retuning
        val faultMap = rxMap("RX-A", observedHz = null, obsHz = null, retuning = true, obsValid = false) + ("ring_drops" to 2L)
        val faultSnap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(faultMap, rxMap("RX-B", observedHz = 92_700_000, obsHz = 92_700_000)),
            2_150L,
            2_160L,
        )
        val cFault = stabilizer.stabilize(faultSnap, 2_160L).receivers["RX-A"]!!
        assertFalse(cFault.heldLastValid)
        assertTrue(cFault.compactText.contains("RF/USB LOSS"))
    }

    // 11. Regression: RollingRfHistory version increments only on mutation and snapshot matches points
    @Test
    fun rollingHistoryVersionTracksMutationsAndSnapshotMatchesPoints() {
        val hist = RollingRfHistory(capacity = 8)
        assertEquals(0L, hist.version)
        val snap = LiveRfEvaluator.evaluate(
            SessionPhase.RUNNING,
            dualLive(
                rxMap("RX-A", observedHz = 88_100_000, obsHz = 88_100_000, slot = 0L, powerDbfs = -22.0, obsTsNs = 100L),
                rxMap("RX-B", observedHz = 88_100_000, obsHz = 88_100_000, slot = 0L, powerDbfs = -25.0, obsTsNs = 100L),
            ),
            1_000L,
            1_010L,
        )
        hist.record(snap, 100L)
        assertEquals(1L, hist.version)
        // Duplicate identical record must NOT bump version (avoids unnecessary chart invalidations)
        hist.record(snap, 100L)
        assertEquals(1L, hist.version)

        val copy = hist.snapshot()
        assertEquals(hist.points("RX-A"), copy["RX-A"])
        assertEquals(hist.points("RX-B"), copy["RX-B"])

        hist.clear()
        assertEquals(2L, hist.version)
        assertTrue(hist.snapshot().isEmpty())
    }
}
