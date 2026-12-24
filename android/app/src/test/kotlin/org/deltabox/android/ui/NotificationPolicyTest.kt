package org.deltabox.android.ui

import org.deltabox.android.ui.shell.NotificationAvailability
import org.deltabox.android.ui.shell.NotificationPermissionEvaluator
import org.deltabox.android.ui.shell.NotificationStopDecision
import org.deltabox.android.ui.shell.SessionNotificationCoordinator
import org.deltabox.android.ui.shell.StatusTone
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Targeted tests for Android 13+ POST_NOTIFICATIONS availability evaluation,
 * session-scoped notification Stop token isolation, and rate-limited notification updates
 * (Phase 4F.3 / 0.12.3-p4f3).
 */
class NotificationPolicyTest {

    @Test fun `Android 13+ permission lifecycle covers granted, not requested, denied, dismissed, and revoked`() {
        // Pre-Android 13 (API 32) with app notifications enabled -> GRANTED
        val api32 = NotificationPermissionEvaluator.evaluate(
            sdkInt = 32,
            postNotificationsGranted = false,
            appNotificationsEnabled = true,
            channelBlocked = false,
            previouslyRequested = false,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.GRANTED, api32.availability)
        assertTrue(api32.isVisibleInShade)
        assertTrue(api32.acquisitionAllowed)
        assertNull(api32.actionLabel)

        // Android 13+ (API 35) never requested -> NOT_REQUESTED (in-app Stop & acquisition allowed)
        val notReq = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = false,
            appNotificationsEnabled = false,
            channelBlocked = false,
            previouslyRequested = false,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.NOT_REQUESTED, notReq.availability)
        assertFalse(notReq.isVisibleInShade)
        assertFalse(notReq.openSystemSettings)
        assertTrue(notReq.acquisitionAllowed)
        assertEquals(StatusTone.WARN, notReq.tone)

        // Denied once (rationale available) -> DENIED_CAN_RETRY
        val deniedOnce = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = false,
            appNotificationsEnabled = false,
            channelBlocked = false,
            previouslyRequested = true,
            shouldShowRationale = true,
        )
        assertEquals(NotificationAvailability.DENIED_CAN_RETRY, deniedOnce.availability)
        assertFalse(deniedOnce.openSystemSettings)
        assertTrue(deniedOnce.acquisitionAllowed)

        // Permanently denied or dismissed after prior request -> DENIED_OPEN_SETTINGS
        val deniedPerm = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = false,
            appNotificationsEnabled = false,
            channelBlocked = false,
            previouslyRequested = true,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.DENIED_OPEN_SETTINGS, deniedPerm.availability)
        assertTrue(deniedPerm.openSystemSettings)
        assertTrue(deniedPerm.acquisitionAllowed)

        // Granted runtime permission -> GRANTED
        val granted = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = true,
            appNotificationsEnabled = true,
            channelBlocked = false,
            previouslyRequested = true,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.GRANTED, granted.availability)
        assertTrue(granted.isVisibleInShade)
        assertEquals(StatusTone.OK, granted.tone)
        assertTrue(granted.acquisitionAllowed)

        // Granted runtime permission, then channel or app notifications subsequently revoked in Android Settings
        val revokedChannel = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = true,
            appNotificationsEnabled = true,
            channelBlocked = true,
            previouslyRequested = true,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.DENIED_OPEN_SETTINGS, revokedChannel.availability)
        assertTrue(revokedChannel.openSystemSettings)
        assertFalse(revokedChannel.isVisibleInShade)
        assertTrue(revokedChannel.acquisitionAllowed)

        val revokedApp = NotificationPermissionEvaluator.evaluate(
            sdkInt = 35,
            postNotificationsGranted = true,
            appNotificationsEnabled = false,
            channelBlocked = false,
            previouslyRequested = true,
            shouldShowRationale = false,
        )
        assertEquals(NotificationAvailability.DENIED_OPEN_SETTINGS, revokedApp.availability)
        assertTrue(revokedApp.openSystemSettings)
        assertTrue(revokedApp.acquisitionAllowed)
    }

    @Test fun `session-scoped notification Stop rejects duplicate, missing, idle, and stale-session tokens`() {
        val coord = SessionNotificationCoordinator()

        // Idle: Stop ignored cleanly
        assertEquals(NotificationStopDecision.IGNORED_NOT_BUSY, coord.handleStopAction("any", sessionBusy = false))

        // Session 1 starts
        val tok1 = coord.beginSession()
        assertEquals(tok1, coord.currentToken())
        assertFalse(coord.isStopDispatched())

        // Missing or wrong token cannot stop Session 1
        assertEquals(NotificationStopDecision.IGNORED_STALE_TOKEN, coord.handleStopAction(null, sessionBusy = true))
        assertEquals(NotificationStopDecision.IGNORED_STALE_TOKEN, coord.handleStopAction("", sessionBusy = true))
        assertEquals(NotificationStopDecision.IGNORED_STALE_TOKEN, coord.handleStopAction("wrong-token", sessionBusy = true))
        assertFalse(coord.isStopDispatched())

        // Valid Stop accepted exactly once; duplicate Stop tap ignored
        assertEquals(NotificationStopDecision.ACCEPT_STOP, coord.handleStopAction(tok1, sessionBusy = true))
        assertTrue(coord.isStopDispatched())
        assertEquals(NotificationStopDecision.IGNORED_DUPLICATE, coord.handleStopAction(tok1, sessionBusy = true))

        // Session 1 ends; late Stop from Session 1 ignored while idle
        coord.endSession(tok1)
        assertNull(coord.currentToken())
        assertEquals(NotificationStopDecision.IGNORED_NOT_BUSY, coord.handleStopAction(tok1, sessionBusy = false))

        // Session 2 starts with a distinct token; delayed Stop carrying Session 1 token MUST NOT stop Session 2
        val tok2 = coord.beginSession()
        assertNotEquals(tok1, tok2)
        assertEquals(NotificationStopDecision.IGNORED_STALE_TOKEN, coord.handleStopAction(tok1, sessionBusy = true))
        assertFalse(coord.isStopDispatched())

        // Ending Session 1 late cannot clear Session 2's active token
        coord.endSession(tok1)
        assertEquals(tok2, coord.currentToken())

        // Valid Stop for Session 2 succeeds
        assertEquals(NotificationStopDecision.ACCEPT_STOP, coord.handleStopAction(tok2, sessionBusy = true))
    }

    @Test fun `notification progress updates are rate-limited and deduplicated while forced transitions post immediately`() {
        val coord = SessionNotificationCoordinator(minProgressIntervalMs = 3_000L)
        coord.beginSession()

        // Initial Start transition posts immediately
        assertTrue(coord.shouldPostUpdate("DeltaBox — Starting", "Preparing…", showStop = true, nowMs = 1_000L, force = true))

        // Within 3 s window -> throttled
        assertFalse(coord.shouldPostUpdate("DeltaBox BES", "00:01 • sweep 1", showStop = true, nowMs = 2_000L, force = false))
        assertFalse(coord.shouldPostUpdate("DeltaBox BES", "00:02 • sweep 1", showStop = true, nowMs = 3_999L, force = false))

        // At >= 3 s -> posts
        assertTrue(coord.shouldPostUpdate("DeltaBox BES", "00:03 • sweep 1", showStop = true, nowMs = 4_000L, force = false))

        // Identical payload after >= 3 s -> deduplicated (no unnecessary NotificationManager wakeup)
        assertFalse(coord.shouldPostUpdate("DeltaBox BES", "00:03 • sweep 1", showStop = true, nowMs = 8_000L, force = false))

        // Forced lifecycle transition (Stopping, showStop=false) posts immediately even inside 3 s window
        assertTrue(coord.shouldPostUpdate("DeltaBox — Stopping", "Draining streams…", showStop = false, nowMs = 4_500L, force = true))
    }
}
