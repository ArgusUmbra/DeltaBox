package org.deltabox.android.ui.shell

import org.deltabox.android.m4.BaselineHistoryLoader
import org.deltabox.android.m4.HistoryLoadStatus
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.VprCalibration
import org.deltabox.android.record.StartGate
import org.deltabox.android.record.StorageDecision
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.ui.AsyncStorageGate
import org.deltabox.android.ui.SessionPhase
import org.deltabox.android.usb.Readiness
import org.deltabox.android.usb.SerialStatus
import java.time.Instant

/** Top-level DeltaBox Phase 4 navigation destinations. */
enum class DeltaBoxTab(val key: String, val label: String) {
    LIVE("live", "Live"),
    BASELINE("baseline", "Baseline"),
    LAB("lab", "Lab"),
    EVENTS("events", "Events"),
    SETUP("setup", "Setup");

    companion object {
        fun fromKey(key: String?): DeltaBoxTab = entries.firstOrNull { it.key == key } ?: LIVE
    }
}

/**
 * Presentation-only experience mode aligned with Aural Umbra's ExperienceModeStore.
 * SIMPLE prioritizes essential controls and readable status; ADVANCED exposes full engineering diagnostics.
 * Presentation mode NEVER changes acquisition, DSP, storage, or scientific processing behavior.
 */
enum class ExperienceMode {
    SIMPLE,
    ADVANCED,
}

/** Minimal key-value abstraction so persistence is pure-JVM unit-testable without Android dependencies. */
interface KeyValueStore {
    fun getString(key: String): String?
    fun putString(key: String, value: String)
}

class ExperienceModeStore(private val store: KeyValueStore) {
    fun get(): ExperienceMode {
        val raw = store.getString(KEY_MODE) ?: return ExperienceMode.ADVANCED
        return runCatching { ExperienceMode.valueOf(raw) }.getOrDefault(ExperienceMode.ADVANCED)
    }

    fun set(mode: ExperienceMode) {
        store.putString(KEY_MODE, mode.name)
    }

    companion object {
        const val PREFS_NAME = "deltabox_experience"
        const val KEY_MODE = "experience_mode"
    }
}

enum class StatusTone { BRAND, OK, WARN, ERROR, MUTED }

data class ShellStatusBadge(
    val label: String,
    val tone: StatusTone,
    val detail: String,
)

enum class BaselineHistoryStatus { NO_ACTIVE_BASELINE, NO_STORAGE, CHECKING, AVAILABLE, UNAVAILABLE, MISMATCH }

data class BaselineHistoryState(
    val status: BaselineHistoryStatus,
    val baselineId: String?,
    val baselineSha: String?,
    val storageFolder: String?,
    val detail: String,
    val hint: String? = null,
    val perFrequencyVad: Map<Int, Map<String, Int>>? = null,
)

/**
 * Read-only evaluator checking whether the active baseline's authenticated vad_slots.jsonl audio history is directly
 * readable inside the currently selected SAF/storage folder. Never searches unrelated folders, never substitutes
 * another baseline, and never mutates any file. Intended to run on SessionHub's background storageExecutor only.
 */
object BaselineHistoryInspector {
    private fun hintFor(s: HistoryLoadStatus): String = when (s) {
        HistoryLoadStatus.READ_ERROR -> "The file exists or may exist but could not be read. Check that the drive is still connected, then retry."
        HistoryLoadStatus.TOO_LARGE -> "The history file is larger than DeltaBox supports. This is not a storage fault; the sealed evidence is unchanged."
        HistoryLoadStatus.EXCLUSIONS_MALFORMED -> "Excluded visits cannot be identified in this baseline model, so its audio history is not used."
        else -> "The history file or its record in the model cannot be used. VPR will treat audio history as unavailable."
    }

    fun inspect(
        storage: StorageTarget?,
        baseline: Map<String, Any?>?,
        baselineSha: String?,
    ): BaselineHistoryState {
        val id = baseline?.get("baseline_id")?.toString()
        if (baseline == null || id.isNullOrBlank()) {
            return BaselineHistoryState(
                status = BaselineHistoryStatus.NO_ACTIVE_BASELINE,
                baselineId = null,
                baselineSha = null,
                storageFolder = storage?.selectedFolderLabel,
                detail = "No active baseline",
            )
        }
        if (storage == null) {
            return BaselineHistoryState(
                status = BaselineHistoryStatus.NO_STORAGE,
                baselineId = id,
                baselineSha = baselineSha,
                storageFolder = null,
                detail = "No removable storage selected",
                hint = "Select the established removable storage folder (e.g. DeltaBox) in Setup so VPR can authenticate baseline audio history.",
            )
        }
        val folder = storage.selectedFolderLabel
        val hist = BaselineHistoryLoader.load(storage, baseline)
        val rows = hist.rows; val note = hist.note
        val channels = (baseline["frequencies"] as? List<*>)
            ?.mapNotNull { (it as? Map<*, *>)?.get("hz") as? Number }
            ?.map { it.toInt() }
            .orEmpty()
        return when {
            rows != null -> {
                val perFreq = if (channels.isNotEmpty()) {
                    VprCalibration.excludedSlots(baseline)?.let { ex -> runCatching { VprCalibration.vadHistory(rows, channels, ex) }.getOrNull() }
                } else null
                BaselineHistoryState(
                    status = BaselineHistoryStatus.AVAILABLE,
                    baselineId = id,
                    baselineSha = baselineSha,
                    storageFolder = folder,
                    detail = "Authenticated (${hist.rowCount} baseline VAD rows from $id/${M4AudioRecorder.VAD_FILE})",
                    perFrequencyVad = perFreq,
                )
            }
            hist.status == HistoryLoadStatus.HASH_MISMATCH -> BaselineHistoryState(
                status = BaselineHistoryStatus.MISMATCH,
                baselineId = id,
                baselineSha = baselineSha,
                storageFolder = folder,
                detail = note,
                hint = "Baseline audio history hash did not match the active baseline model; VPR will treat audio history as unavailable.",
            )
            else -> BaselineHistoryState(
                status = BaselineHistoryStatus.UNAVAILABLE,
                baselineId = id,
                baselineSha = baselineSha,
                storageFolder = folder,
                detail = note,
                hint = if (hist.status != HistoryLoadStatus.MISSING) hintFor(hist.status)
                else "Baseline folder '$id' was not found directly inside $folder. If your baseline sessions live inside the established DeltaBox folder on removable storage, select that folder in Setup to restore calibrated audio history.",
            )
        }
    }
}

/**
 * Maps process-wide SessionHub lifecycle & readiness facts into the persistent header status chip.
 * Pure JVM so status mapping is unit-tested exhaustively across all lifecycle states.
 */
object ShellStatusMapper {
    fun map(
        phase: SessionPhase,
        readiness: Readiness,
        attachedCount: Int,
        storageVerified: Boolean,
        storageChecking: Boolean,
        storageSelected: Boolean = storageVerified,
        serialStatus: SerialStatus = SerialStatus.UNIQUE,
    ): ShellStatusBadge = when (phase) {
        SessionPhase.STARTING -> ShellStatusBadge("STARTING", StatusTone.BRAND, "Preflight & receiver setup")
        SessionPhase.RUNNING -> ShellStatusBadge("RECORDING", StatusTone.OK, "Dual-RX acquisition active")
        SessionPhase.STOPPING -> ShellStatusBadge("STOPPING", StatusTone.WARN, "Draining streams cleanly")
        SessionPhase.FINALIZING -> ShellStatusBadge("FINALIZING", StatusTone.BRAND, "Sealing evidence & analysis")
        SessionPhase.COMPLETED -> ShellStatusBadge("COMPLETE", StatusTone.OK, "Last session sealed")
        SessionPhase.INCOMPLETE -> ShellStatusBadge("INCOMPLETE", StatusTone.WARN, "Last session ended partial")
        SessionPhase.ABORTED -> ShellStatusBadge("ABORTED", StatusTone.ERROR, "Last session aborted")
        SessionPhase.FAILED -> ShellStatusBadge("FAILED", StatusTone.ERROR, "Last session failed")
        SessionPhase.IDLE -> when {
            attachedCount == 0 ->
                ShellStatusBadge("RX OFFLINE", StatusTone.MUTED, "0/2 SDR receivers connected")
            attachedCount == 1 ->
                ShellStatusBadge("1/2 RX", StatusTone.MUTED, "Connect second SDR receiver")
            readiness == Readiness.TOO_MANY_RECEIVERS ->
                ShellStatusBadge(">2 RX", StatusTone.WARN, "Exactly 2 SDR receivers required")
            readiness == Readiness.PERMISSION_DENIED ->
                ShellStatusBadge("USB DENIED", StatusTone.ERROR, "USB permission denied — grant in Setup")
            readiness == Readiness.PERMISSION_PENDING ->
                ShellStatusBadge("USB PERM", StatusTone.WARN, "Grant USB permission in Setup")
            readiness == Readiness.ROLE_BINDING_REQUIRED ->
                ShellStatusBadge("BIND RX", StatusTone.WARN, "Assign RX-A & RX-B serials in Setup")
            readiness == Readiness.ROLE_BINDING_MISMATCH ->
                ShellStatusBadge("RX MISMATCH", StatusTone.ERROR, "Attached receivers do not match bound RX-A/RX-B")
            readiness != Readiness.READY ->
                ShellStatusBadge("USB PERM", StatusTone.WARN, "Grant USB permission in Setup")
            storageChecking ->
                ShellStatusBadge("CHECKING", StatusTone.BRAND, "Verifying removable storage")
            !storageSelected ->
                ShellStatusBadge("NO STORAGE", StatusTone.WARN, "Select removable storage in Setup")
            !storageVerified ->
                ShellStatusBadge("VERIFY STORAGE", StatusTone.WARN, "Verify removable storage in Setup")
            serialStatus == SerialStatus.UNREADABLE ->
                ShellStatusBadge("RX ID CHECK", StatusTone.WARN, "Receiver serial unreadable — tap Rescan USB in Setup")
            else ->
                ShellStatusBadge("READY", StatusTone.OK, "D1/D3 & removable storage ready")
        }
    }

    fun formatVersionSubtitle(versionName: String?, versionCode: Long?): String {
        val clean = versionName?.trim().orEmpty().ifBlank { "unknown" }
        val codeSuffix = versionCode?.takeIf { it > 0L }?.let { " ($it)" } ?: ""
        return "DUAL-RX RF LAB  •  v$clean$codeSuffix"
    }
}

/**
 * Pure presentation controller for active tab + Simple/Advanced mode.
 * Explicitly owns NO acquisition session, receiver driver, or storage target.
 */
class ShellNavigationController(
    private val modeStore: ExperienceModeStore,
    initialTab: DeltaBoxTab = DeltaBoxTab.LIVE,
) {
    var activeTab: DeltaBoxTab = initialTab
        private set
    var experienceMode: ExperienceMode = modeStore.get()
        private set
    var tabSwitches: Int = 0
        private set
    var modeSwitches: Int = 0
        private set

    fun selectTab(tab: DeltaBoxTab): Boolean {
        if (tab == activeTab) return false
        activeTab = tab
        tabSwitches++
        return true
    }

    fun setExperienceMode(mode: ExperienceMode): Boolean {
        if (mode == experienceMode) return false
        experienceMode = mode
        modeStore.set(mode)
        modeSwitches++
        return true
    }

    val isAdvanced: Boolean get() = experienceMode == ExperienceMode.ADVANCED
}

/** Authoritative storage-verification presentation reusing [StartGate.VERIFY_MAX_AGE_MS] without altering TTL. */
enum class StorageReadinessStatus {
    NO_STORAGE,
    CHECKING,
    UNVERIFIED,
    VERIFIED_READY,
    VERIFICATION_EXPIRED,
    REFUSED,
}

data class StorageReadinessState(
    val status: StorageReadinessStatus,
    val isVerifiedFresh: Boolean,
    val ageMs: Long?,
    val remainingMs: Long?,
    val summaryLine: String,
    val compactBadge: String,
    val tone: StatusTone,
)

object StorageReadinessEvaluator {
    fun evaluate(
        storageSelected: Boolean,
        storageChecking: Boolean,
        verifiedSnapshot: AsyncStorageGate.Snapshot?,
        cachedDecision: StorageDecision?,
        nowMs: Long,
        maxAgeMs: Long = StartGate.VERIFY_MAX_AGE_MS,
    ): StorageReadinessState {
        if (!storageSelected) {
            return StorageReadinessState(
                status = StorageReadinessStatus.NO_STORAGE,
                isVerifiedFresh = false,
                ageMs = null,
                remainingMs = null,
                summaryLine = "Removable storage: NONE SELECTED (choose removable folder in Setup)",
                compactBadge = "NO STORAGE",
                tone = StatusTone.WARN,
            )
        }
        if (storageChecking) {
            return StorageReadinessState(
                status = StorageReadinessStatus.CHECKING,
                isVerifiedFresh = false,
                ageMs = null,
                remainingMs = null,
                summaryLine = "Removable storage: checking in background…",
                compactBadge = "CHECKING",
                tone = StatusTone.BRAND,
            )
        }
        if (verifiedSnapshot != null) {
            val ageMs = nowMs - verifiedSnapshot.atMs
            if (!verifiedSnapshot.decision.ok) {
                return StorageReadinessState(
                    status = StorageReadinessStatus.REFUSED,
                    isVerifiedFresh = false,
                    ageMs = ageMs,
                    remainingMs = null,
                    summaryLine = "Removable storage: REFUSED (${verifiedSnapshot.decision.reasons.joinToString("; ")})",
                    compactBadge = "REFUSED",
                    tone = StatusTone.ERROR,
                )
            }
            if (ageMs in 0L..maxAgeMs) {
                val remMs = maxOf(0L, maxAgeMs - ageMs)
                val remMin = remMs / 60_000L
                val remSec = (remMs % 60_000L) / 1_000L
                return StorageReadinessState(
                    status = StorageReadinessStatus.VERIFIED_READY,
                    isVerifiedFresh = true,
                    ageMs = ageMs,
                    remainingMs = remMs,
                    summaryLine = "Removable storage: VERIFIED READY (valid %dm %02ds; re-measured on drive before opening receivers)".format(remMin, remSec),
                    compactBadge = "VERIFIED",
                    tone = StatusTone.OK,
                )
            }
            val expiredMin = maxOf(0L, ageMs) / 60_000L
            return StorageReadinessState(
                status = StorageReadinessStatus.VERIFICATION_EXPIRED,
                isVerifiedFresh = false,
                ageMs = ageMs,
                remainingMs = 0L,
                summaryLine = "Removable storage: VERIFICATION EXPIRED (%d min old; limit %d min — tap Verify storage)".format(expiredMin, maxAgeMs / 60_000L),
                compactBadge = "VERIFY EXPIRED",
                tone = StatusTone.WARN,
            )
        }
        if (cachedDecision != null && !cachedDecision.ok) {
            return StorageReadinessState(
                status = StorageReadinessStatus.REFUSED,
                isVerifiedFresh = false,
                ageMs = null,
                remainingMs = null,
                summaryLine = "Removable storage: REFUSED (${cachedDecision.reasons.joinToString("; ")})",
                compactBadge = "REFUSED",
                tone = StatusTone.ERROR,
            )
        }
        return StorageReadinessState(
            status = StorageReadinessStatus.UNVERIFIED,
            isVerifiedFresh = false,
            ageMs = null,
            remainingMs = null,
            summaryLine = "Removable storage: UNVERIFIED (tap Verify storage before acquisition)",
            compactBadge = "UNVERIFIED",
            tone = StatusTone.WARN,
        )
    }
}

/** Pure-JVM live baseline age formatter (reuses existing 24 h expiration threshold without altering registry logic). */
object BaselineAgeFormatter {
    const val DEFAULT_MAX_AGE_HOURS = 24.0

    fun ageHours(createdIso: String?, nowMs: Long): Double? {
        if (createdIso.isNullOrBlank()) return null
        val createdMs = runCatching { Instant.parse(createdIso).toEpochMilli() }.getOrNull() ?: return null
        return maxOf(0.0, (nowMs - createdMs) / 3_600_000.0)
    }

    fun isExpired(createdIso: String?, nowMs: Long, maxAgeHours: Double = DEFAULT_MAX_AGE_HOURS): Boolean {
        val h = ageHours(createdIso, nowMs) ?: return false
        return h >= maxAgeHours
    }

    fun formatAge(createdIso: String?, nowMs: Long, maxAgeHours: Double = DEFAULT_MAX_AGE_HOURS): String {
        val h = ageHours(createdIso, nowMs) ?: return "?"
        val base = if (h < 1.0) {
            val mins = Math.round(h * 60.0)
            "$mins min (%.1f h)".format(h)
        } else {
            "%.1f h".format(h)
        }
        return if (h >= maxAgeHours) "$base [EXPIRED]" else base
    }
}

/** Maps authoritative [Readiness] into precise operator-facing refusal reasons rather than generic USB-permission copy. */
object AcquisitionRefusalFormatter {
    private const val GENERIC_RX_REASON = "both receivers must be attached and GRANTED"

    fun receiverRefusal(readiness: Readiness, attachedCount: Int): String? = when {
        readiness == Readiness.READY && attachedCount == 2 -> null
        attachedCount == 0 -> "attach both SDR receivers (RX-A & RX-B)"
        attachedCount == 1 -> "connect second SDR receiver (1/2 attached)"
        readiness == Readiness.TOO_MANY_RECEIVERS -> "more than 2 SDR receivers attached (exactly 2 required)"
        readiness == Readiness.PERMISSION_DENIED -> "USB permission denied — grant in Setup"
        readiness == Readiness.PERMISSION_PENDING -> "grant USB permission for both receivers in Setup"
        readiness == Readiness.ROLE_BINDING_REQUIRED -> "assign RX-A / RX-B receiver role bindings in Setup"
        readiness == Readiness.ROLE_BINDING_MISMATCH -> "attached receivers do not match bound RX-A / RX-B serials in Setup"
        else -> GENERIC_RX_REASON
    }

    fun refineStartGateReasons(
        startGateReasons: List<String>,
        readiness: Readiness,
        attachedCount: Int,
    ): List<String> {
        val specificRx = receiverRefusal(readiness, attachedCount)
        return startGateReasons.map { reason ->
            if (reason == GENERIC_RX_REASON && specificRx != null) specificRx else reason
        }
    }
}

enum class LiveAcquisitionMode(val shortLabel: String, val startLabel: String) {
    SB_DS1("SB-DS1", "START\nSB-DS1"),
    VPR("VPR 60s", "START\nVPR"),
}

enum class PrimaryControlAction { START, STOP, NONE }

data class PrimaryControlState(
    val action: PrimaryControlAction,
    val enabled: Boolean,
    val circleLabel: String,
    val helperText: String,
    val tone: StatusTone,
    val confirmStopRequired: Boolean,
)

/** Pure-JVM lifecycle state mapper for the circular Simple/Live Start/Stop control. */
object PrimaryControlMapper {
    fun map(
        phase: SessionPhase,
        mode: LiveAcquisitionMode,
        startReasons: List<String>,
    ): PrimaryControlState = when (phase) {
        SessionPhase.STARTING -> PrimaryControlState(
            action = PrimaryControlAction.STOP,
            enabled = true,
            circleLabel = "STOP",
            helperText = "Starting (preflight & receiver setup) — tap Stop to abort",
            tone = StatusTone.ERROR,
            confirmStopRequired = true,
        )
        SessionPhase.RUNNING -> PrimaryControlState(
            action = PrimaryControlAction.STOP,
            enabled = true,
            circleLabel = "STOP",
            helperText = "Recording active — tap Stop (confirmation required)",
            tone = StatusTone.ERROR,
            confirmStopRequired = true,
        )
        SessionPhase.STOPPING -> PrimaryControlState(
            action = PrimaryControlAction.NONE,
            enabled = false,
            circleLabel = "STOPPING",
            helperText = "Draining receiver streams cleanly…",
            tone = StatusTone.WARN,
            confirmStopRequired = false,
        )
        SessionPhase.FINALIZING -> PrimaryControlState(
            action = PrimaryControlAction.NONE,
            enabled = false,
            circleLabel = "SEALING",
            helperText = "Finalizing — sealing evidence & post-acquisition analysis…",
            tone = StatusTone.BRAND,
            confirmStopRequired = false,
        )
        SessionPhase.IDLE,
        SessionPhase.COMPLETED,
        SessionPhase.INCOMPLETE,
        SessionPhase.ABORTED,
        SessionPhase.FAILED,
        -> {
            if (startReasons.isEmpty()) {
                val prefix = when (phase) {
                    SessionPhase.COMPLETED -> "Last session COMPLETE • "
                    SessionPhase.INCOMPLETE -> "Last session INCOMPLETE • "
                    SessionPhase.ABORTED -> "Last session ABORTED • "
                    SessionPhase.FAILED -> "Last session FAILED • "
                    else -> ""
                }
                PrimaryControlState(
                    action = PrimaryControlAction.START,
                    enabled = true,
                    circleLabel = mode.startLabel,
                    helperText = "${prefix}Ready — tap to review & confirm ${mode.shortLabel}",
                    tone = StatusTone.BRAND,
                    confirmStopRequired = false,
                )
            } else {
                PrimaryControlState(
                    action = PrimaryControlAction.NONE,
                    enabled = false,
                    circleLabel = "BLOCKED",
                    helperText = startReasons.first(),
                    tone = StatusTone.MUTED,
                    confirmStopRequired = false,
                )
            }
        }
    }
}
