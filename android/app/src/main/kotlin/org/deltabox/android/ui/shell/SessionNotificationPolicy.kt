package org.deltabox.android.ui.shell

import java.util.UUID
import java.util.concurrent.atomic.AtomicLong

/**
 * Pure-JVM Android 13+ notification availability model and session-scoped notification
 * lifecycle coordinator (Phase 4F.3 / 0.12.3-p4f3).
 *
 * Notification denial NEVER blocks or invalidates a scientific acquisition: safe in-app Stop
 * always remains available, and foreground-service scientific recording continues normally.
 */
enum class NotificationAvailability {
    /** Notifications are enabled and can be displayed in the shade. */
    GRANTED,
    /** Android 13+ runtime permission has not been requested yet. */
    NOT_REQUESTED,
    /** Android 13+ runtime permission was denied once and can still be requested via system prompt. */
    DENIED_CAN_RETRY,
    /** Android 13+ permission is permanently denied/dismissed, or app/channel notifications are disabled in Android Settings. */
    DENIED_OPEN_SETTINGS,
}

data class NotificationStatusSnapshot(
    val availability: NotificationAvailability,
    val badgeLabel: String,
    val tone: StatusTone,
    val summary: String,
    val detail: String,
    val actionLabel: String?,
    val openSystemSettings: Boolean,
    val acquisitionAllowed: Boolean = true,
) {
    val isVisibleInShade: Boolean get() = availability == NotificationAvailability.GRANTED
}

object NotificationPermissionEvaluator {
    const val ANDROID_TIRAMISU_SDK = 33

    fun evaluate(
        sdkInt: Int,
        postNotificationsGranted: Boolean,
        appNotificationsEnabled: Boolean,
        channelBlocked: Boolean,
        previouslyRequested: Boolean,
        shouldShowRationale: Boolean,
    ): NotificationStatusSnapshot {
        val runtimeGranted = sdkInt < ANDROID_TIRAMISU_SDK || postNotificationsGranted
        if (runtimeGranted && appNotificationsEnabled && !channelBlocked) {
            return NotificationStatusSnapshot(
                availability = NotificationAvailability.GRANTED,
                badgeLabel = "ENABLED",
                tone = StatusTone.OK,
                summary = "Foreground status & notification Stop button available",
                detail = "DeltaBox can display live elapsed time, sweep progress, and a safe Stop button while backgrounded or screen-off.",
                actionLabel = null,
                openSystemSettings = false,
            )
        }
        if (runtimeGranted && (!appNotificationsEnabled || channelBlocked)) {
            val what = if (!appNotificationsEnabled) "app notifications" else "the 'Delta Box session' notification channel"
            return NotificationStatusSnapshot(
                availability = NotificationAvailability.DENIED_OPEN_SETTINGS,
                badgeLabel = "OFF IN SETTINGS",
                tone = StatusTone.WARN,
                summary = "Notifications disabled in Android Settings (in-app Stop still works)",
                detail = "Android has $what disabled. Scientific acquisition and in-app Stop continue normally, " +
                    "but background shade progress and the notification Stop button will not appear until re-enabled in Android Settings.",
                actionLabel = "Open Notification Settings…",
                openSystemSettings = true,
            )
        }
        if (!previouslyRequested) {
            return NotificationStatusSnapshot(
                availability = NotificationAvailability.NOT_REQUESTED,
                badgeLabel = "NOT ENABLED",
                tone = StatusTone.WARN,
                summary = "Notification permission not yet granted (in-app Stop still works)",
                detail = "Allow notifications so DeltaBox can show live progress and a safe Stop button during background or screen-off acquisitions. " +
                    "Optional: denying notifications never blocks or invalidates scientific recording.",
                actionLabel = "Enable Notifications…",
                openSystemSettings = false,
            )
        }
        if (shouldShowRationale) {
            return NotificationStatusSnapshot(
                availability = NotificationAvailability.DENIED_CAN_RETRY,
                badgeLabel = "DENIED",
                tone = StatusTone.WARN,
                summary = "Notification permission denied (in-app Stop still works)",
                detail = "Notifications were denied. Scientific recording and in-app Stop continue normally; " +
                    "enable notifications anytime to see background status and the shade Stop button.",
                actionLabel = "Allow Notifications…",
                openSystemSettings = false,
            )
        }
        return NotificationStatusSnapshot(
            availability = NotificationAvailability.DENIED_OPEN_SETTINGS,
            badgeLabel = "DENIED",
            tone = StatusTone.WARN,
            summary = "Notifications blocked/dismissed (in-app Stop still works)",
            detail = "Android will not re-prompt automatically. Scientific acquisition and in-app Stop continue normally; " +
                "open Android App Settings if you want foreground status and the notification Stop button.",
            actionLabel = "Open Notification Settings…",
            openSystemSettings = true,
        )
    }
}

enum class NotificationStopDecision {
    /** Valid active session token and first Stop for this session: invoke SessionHub.stopAny(). */
    ACCEPT_STOP,
    /** No active session running when Stop arrived. */
    IGNORED_NOT_BUSY,
    /** Missing or mismatched token (stale PendingIntent from a prior session): must NOT stop current acquisition. */
    IGNORED_STALE_TOKEN,
    /** Duplicate Stop tap for the same session token: harmless no-op. */
    IGNORED_DUPLICATE,
}

/**
 * Coordinates session-scoped notification Stop tokens and rate-limited/deduplicated progress updates.
 * Thread-safe and independent of Android framework classes for direct JVM regression testing.
 */
class SessionNotificationCoordinator(
    private val minProgressIntervalMs: Long = DEFAULT_PROGRESS_INTERVAL_MS,
) {
    private val lock = Any()
    private val seq = AtomicLong(0L)
    private var activeToken: String? = null
    private var stopDispatchedForToken: Boolean = false
    private var lastPostedMs: Long = Long.MIN_VALUE
    private var lastTitle: String? = null
    private var lastText: String? = null
    private var lastShowStop: Boolean = false

    fun beginSession(): String = synchronized(lock) {
        val n = seq.incrementAndGet()
        val token = "dbx-notif-$n-${UUID.randomUUID().toString().take(8)}"
        activeToken = token
        stopDispatchedForToken = false
        lastPostedMs = Long.MIN_VALUE
        lastTitle = null
        lastText = null
        lastShowStop = false
        token
    }

    fun currentToken(): String? = synchronized(lock) { activeToken }

    fun endSession(token: String) = synchronized(lock) {
        if (activeToken == token) {
            activeToken = null
            stopDispatchedForToken = false
            lastTitle = null
            lastText = null
            lastShowStop = false
            lastPostedMs = Long.MIN_VALUE
        }
    }

    fun handleStopAction(incomingToken: String?, sessionBusy: Boolean): NotificationStopDecision = synchronized(lock) {
        val cur = activeToken
        if (!sessionBusy || cur == null) return@synchronized NotificationStopDecision.IGNORED_NOT_BUSY
        if (incomingToken.isNullOrBlank() || incomingToken != cur) {
            return@synchronized NotificationStopDecision.IGNORED_STALE_TOKEN
        }
        if (stopDispatchedForToken) {
            return@synchronized NotificationStopDecision.IGNORED_DUPLICATE
        }
        stopDispatchedForToken = true
        NotificationStopDecision.ACCEPT_STOP
    }

    fun isStopDispatched(): Boolean = synchronized(lock) { stopDispatchedForToken }

    /**
     * Returns true when a foreground notification update should be posted to NotificationManager.
     * - Routine progress updates are rate-limited to [minProgressIntervalMs] and deduplicated on content.
     * - Forced lifecycle transitions (Starting, Stopping, Finalizing, resource warning) bypass the interval
     *   unless the exact same content was already posted.
     */
    fun shouldPostUpdate(
        title: String,
        text: String,
        showStop: Boolean,
        nowMs: Long,
        force: Boolean = false,
    ): Boolean = synchronized(lock) {
        val samePayload = (title == lastTitle && text == lastText && showStop == lastShowStop)
        if (samePayload && !force) return@synchronized false
        if (!force && lastPostedMs != Long.MIN_VALUE && (nowMs - lastPostedMs) < minProgressIntervalMs) {
            return@synchronized false
        }
        lastPostedMs = nowMs
        lastTitle = title
        lastText = text
        lastShowStop = showStop
        true
    }

    companion object {
        /** 3-second minimum interval for routine progress updates (reduces NotificationManager wakeups by ~67% vs 1 s). */
        const val DEFAULT_PROGRESS_INTERVAL_MS = 3_000L
    }
}
