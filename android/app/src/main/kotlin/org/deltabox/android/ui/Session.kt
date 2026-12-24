package org.deltabox.android.ui

import org.deltabox.android.record.BesDiagnostics
import org.deltabox.android.record.BesDiagnostics.Stage

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.hardware.usb.UsbDeviceConnection
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import org.deltabox.android.record.CapacityStatus
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.StorageCheck
import org.deltabox.android.record.StorageDecision
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.m2.AndroidAudioDeviceProbe
import org.deltabox.android.m2.AndroidAudioSink
import org.deltabox.android.m2.AndroidStereoAudioSink
import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m2.AudioOutputDeviceInfo
import org.deltabox.android.m2.AudioRoutingStore
import org.deltabox.android.m2.DualAudioPlaybackRouter
import org.deltabox.android.m2.FmDemod
import org.deltabox.android.m2.M2Config
import org.deltabox.android.m2.M2Session
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.M21Session
import org.deltabox.android.m21.NativeDsp
import org.deltabox.android.m21.NativeM21
import org.deltabox.android.m21.NativeM21Receiver
import org.deltabox.android.m21.ProtocolDeclaration
import org.deltabox.android.m22.M22Protocol
import org.deltabox.android.m21.OperatingMode
import org.deltabox.android.m21.TunerRange
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.LedgerPersistenceState
import org.deltabox.android.m3.MarkAttemptResult
import org.deltabox.android.m3.MarkAttemptStatus
import org.deltabox.android.m3.OperatorEventCategory
import org.deltabox.android.m3.OperatorEventLedger
import org.deltabox.android.m3.OperatorMarkLog
import org.deltabox.android.m3.OperatorMarkRecord
import org.deltabox.android.stream.M1Plan
import org.deltabox.android.stream.M1Session
import org.deltabox.android.stream.NativeReceiverDriver
import org.deltabox.android.stream.NativeRtlSdr
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.usb.AndroidUsb
import org.deltabox.android.usb.BaselineReceiverSuggestion
import org.deltabox.android.usb.BindingLoadResult
import org.deltabox.android.usb.ReceiverRegistry
import org.deltabox.android.usb.RoleBindingStore
import org.deltabox.android.usb.RoleBindings
import java.time.ZoneOffset
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

/** Process-wide state shared by the activity and the foreground service. */
object SessionHub {
    val registry = ReceiverRegistry(logSink = { android.util.Log.i("DeltaBoxUsb", it) }, requireBindings = true)   // transitions; no serials
    private var roleBindingStore: RoleBindingStore? = null
    @Volatile var baselineReceiverSuggestion: BaselineReceiverSuggestion? = null
        private set
    lateinit var usb: AndroidUsb
    val configCache = SpiritBoxConfigCache()
    val storageGate = AsyncStorageGate()
    val perfStats = UiPerfStats()
    private val storageExecutor = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "dbx-storage-io").apply { isDaemon = true }
    }
    @Volatile var storage: StorageTarget? = null
        set(v) {
            field = v
            storageGate.setTarget(v)
        }
    /** non-null when a previously saved removable SAF URI could not be restored (never falls back to internal storage) */
    @Volatile var savedStorageNote: String? = null
    @Volatile var phase: SessionPhase = SessionPhase.IDLE
        private set
    @Volatile private var finalizingStartedMs: Long = 0L
    @Volatile var status: String = "idle"
        private set
    @Volatile var spiritBoxConfig: org.deltabox.android.sb.SpiritBoxConfig = org.deltabox.android.sb.SpiritBoxConfig.LEGACY_FM
        private set
    private var spiritBoxPrefs: org.deltabox.android.sb.SpiritBoxPrefs? = null
    /** Phase 4F.3: persistent operator Extended BES configuration (default 00:03:00, 200 ms, Silent ON). */
    @Volatile var besConfig: org.deltabox.android.m4.BesAcquisitionConfig = org.deltabox.android.m4.BesAcquisitionConfig.LEGACY_DEFAULT
        private set
    private var besConfigStore: org.deltabox.android.m4.BesConfigStore? = null
    /** Saved preferred listening mode when a BES session temporarily overrides live playback to SILENT. */
    @Volatile private var listeningModeBeforeSessionOverride: AudioListeningMode? = null
    @Volatile var running: M1Session? = null
    @Volatile var runningM2: M2Session? = null
    @Volatile var runningM21: M21Session? = null
    @Volatile var runningM3: DualSweepSession? = null
    /** the operator's mode choice: synchronised dual sweep is primary and the default */
    @Volatile var mode: OperatingMode = OperatingMode.SYNCHRONISED_DUAL_SWEEP
    /** Mode 2 only: RX-B's fixed frequency (Hz), default 99.000 MHz, checked against the tuner range */
    @Volatile var fixedMonitorHz: Int = 99_000_000
    /** latest M2/M3/SB live telemetry snapshot for the screen (sanitized to inactive on session termination) */
    @Volatile var m2Live: Map<String, Any?>? = null
    /** wall-clock timestamp (ms) of the latest live telemetry delivery, for stale-observation detection */
    @Volatile var lastLiveWallMs: Long? = null
        private set
    /** bounded receiver-keyed rolling RF power history (120 samples/receiver) for Phase 4C live chart */
    val rfHistory = org.deltabox.android.ui.rf.RollingRfHistory()
    /** presentation-only stabilizer for hero frequency & receiver cards during rapid sweeps */
    val displayStabilizer = org.deltabox.android.ui.rf.LiveDisplayStabilizer()
    @Volatile private var lastRfHistoryRecordMs: Long = 0L
    @Volatile var audio: AndroidAudioSink? = null
    @Volatile var audioRouter: DualAudioPlaybackRouter? = null
    private var audioRoutingStore: AudioRoutingStore? = null
    @Volatile var listeningMode: AudioListeningMode = AudioListeningMode.RX_A_ONLY
        private set
    @Volatile var outputDevice: AudioOutputDeviceInfo = AudioOutputDeviceInfo.UNKNOWN
        private set
    @Volatile var volume: Float = 0.5f
        set(v) {
            val clamped = v.coerceIn(0f, 1f)
            field = clamped
            audio?.volume = clamped
            audioRouter?.output?.volume = clamped
        }

    /** Phase 4D: selects listening mode; persists preference and switches live playback safely if a session is active. */
    fun setListeningMode(next: AudioListeningMode): Boolean {
        val prev = listeningMode
        listeningMode = next
        // Do not overwrite saved preferred VPR listening mode while a BES silent-override session is running
        if (listeningModeBeforeSessionOverride == null) {
            audioRoutingStore?.set(next)
        }
        val switchedLive = audioRouter?.setMode(next) ?: false
        if (prev != next || switchedLive) {
            changed()
            return true
        }
        return false
    }

    /** Phase 4F.3: temporarily applies Silent Monitoring for a BES session while preserving saved VPR preference. */
    fun applyBesSilentMonitoringOverride(silentRequested: Boolean): AudioListeningMode {
        if (!silentRequested) {
            listeningModeBeforeSessionOverride = null
            return listeningMode
        }
        val prev = listeningMode
        listeningModeBeforeSessionOverride = prev
        listeningMode = AudioListeningMode.SILENT
        changed()
        return AudioListeningMode.SILENT
    }

    /** Phase 4F.3: restores the operator's preferred listening mode after a silent-override BES session ends. */
    fun restoreListeningModeAfterSession() {
        val prev = listeningModeBeforeSessionOverride ?: return
        listeningModeBeforeSessionOverride = null
        listeningMode = prev
        changed()
    }

    fun updateBesConfig(cfg: org.deltabox.android.m4.BesAcquisitionConfig) {
        besConfig = cfg
        besConfigStore?.save(cfg)
        changed()
    }

    /** Updates observed Android output device (headphones, USB audio, Bluetooth, phone speaker). */
    fun updateOutputDevice(dev: AudioOutputDeviceInfo) {
        if (dev != AudioOutputDeviceInfo.UNKNOWN && dev != outputDevice) {
            outputDevice = dev
            changed()
        }
    }

    /** Phase 4E: persistent app-private operator event ledger (never mutates sealed session folders). */
    @Volatile var eventLedger: OperatorEventLedger? = null
        private set
    @Volatile var activeSessionId: String? = null
    @Volatile var lastMarkedEvent: OperatorMarkRecord? = null
        private set
    /** Phase 4E.1: explicit operator-visible mark/ledger write error (queue overflow, session writer failure, or ledger I/O failure). */
    @Volatile var lastMarkError: String? = null
        private set

    fun onMarkWriterFailed(err: Throwable) {
        lastMarkError = "Session operator_marks.jsonl write failed: ${err.message ?: err}"
        changed()
    }

    /**
     * Phase 4E + 4E.1: one-tap MARK EVENT during an active session.
     * Captures live monotonic receiver observations directly at mark time, performs ZERO main-thread
     * disk I/O, and distinguishes PENDING / SAVED / FAILED persistence explicitly.
     */
    fun markOperatorEvent(): MarkAttemptResult {
        val session = runningM3
        if (session == null || phase != SessionPhase.RUNNING) {
            return MarkAttemptResult(
                status = MarkAttemptStatus.SESSION_INACTIVE,
                reason = "MARK EVENT requires an active running session",
            )
        }
        val dev = audioRouter?.currentDevice()?.takeIf { it != AudioOutputDeviceInfo.UNKNOWN } ?: outputDevice
        val attempt = session.tryMarkEvent(listeningMode, dev.label)
        if (!attempt.accepted || attempt.record == null) {
            lastMarkError = "Mark not recorded (${attempt.status.name}): ${attempt.reason ?: "unknown error"}"
            changed()
            return attempt
        }
        val rec = attempt.record
        val ledger = eventLedger
        val pendingRec = ledger?.addPendingInMemory(rec) ?: rec.copy(persistenceState = LedgerPersistenceState.PENDING)
        lastMarkedEvent = pendingRec
        if (ledger == null || ledger.failedCount() == 0) {
            lastMarkError = null
        }
        changed()
        if (ledger != null) {
            storageExecutor.execute {
                val res = ledger.persistMarkLine(rec)
                val updated = ledger.findById(rec.eventId)
                if (updated != null && lastMarkedEvent?.eventId == rec.eventId) {
                    lastMarkedEvent = updated
                }
                if (res.isFailure) {
                    val err = res.exceptionOrNull()
                    lastMarkError = "Companion ledger write failed for mark #${rec.seq}: ${err?.message ?: err}"
                }
                changed()
            }
        }
        return attempt.copy(record = pendingRec)
    }

    /**
     * Phase 4E + 4E.1: adds or updates optional category & note after marking.
     * While the session is still RUNNING, attempts pre-seal append into live `operator_marks.jsonl`;
     * surfaces queue/writer failures explicitly and tracks companion ledger PENDING -> SAVED / FAILED.
     */
    fun annotateOperatorEvent(
        eventId: String,
        sessionId: String,
        category: OperatorEventCategory,
        note: String,
    ) {
        val isActiveSameSession = sessionId == activeSessionId && phase == SessionPhase.RUNNING && runningM3 != null
        val preSealAttempt = if (isActiveSameSession) runningM3?.tryAnnotateMark(eventId, category, note) else null
        val writtenPreSeal = preSealAttempt?.status == MarkAttemptStatus.ACCEPTED
        if (preSealAttempt != null && (preSealAttempt.status == MarkAttemptStatus.QUEUE_OVERFLOW || preSealAttempt.status == MarkAttemptStatus.WRITER_FAILED)) {
            lastMarkError = "Pre-seal annotation queued to companion ledger only (${preSealAttempt.status.name}): ${preSealAttempt.reason}"
        }
        val postSeal = !writtenPreSeal
        val ledger = eventLedger ?: return
        val pending = ledger.beginAnnotateInMemory(eventId, category, note, postSeal = postSeal)
        if (pending != null && lastMarkedEvent?.eventId == eventId) {
            lastMarkedEvent = pending
        }
        changed()
        storageExecutor.execute {
            val res = ledger.persistAnnotationLine(eventId, sessionId, category, note, postSeal = postSeal)
            val updated = ledger.findById(eventId)
            if (updated != null && lastMarkedEvent?.eventId == eventId) {
                lastMarkedEvent = updated
            }
            if (res.isFailure) {
                val err = res.exceptionOrNull()
                lastMarkError = "Companion ledger annotation save failed: ${err?.message ?: err}"
            }
            changed()
        }
    }

    fun onSessionFinalized(
        sessionId: String?,
        status: String,
        sealSha256: String?,
        operatorMarksManifest: Map<*, *>? = null,
    ) {
        if (sessionId.isNullOrBlank()) return
        val ledger = eventLedger ?: return
        val marksSealedOk = when {
            operatorMarksManifest == null -> sealSha256 != null
            else -> (operatorMarksManifest["sealed_ok"] as? Boolean == true) && sealSha256 != null
        }
        val marksError = if (!marksSealedOk && operatorMarksManifest != null) {
            buildString {
                val err = operatorMarksManifest["writer_error"]?.toString()
                val unwr = (operatorMarksManifest["unwritten_records"] as? Number)?.toLong() ?: 0L
                val drop = (operatorMarksManifest["dropped_marks"] as? Number)?.toLong() ?: 0L
                val written = operatorMarksManifest["file_written"] as? Boolean ?: false
                if (!err.isNullOrBlank()) append("writer_error=$err")
                if (unwr > 0L) { if (isNotEmpty()) append("; "); append("unwritten=$unwr") }
                if (drop > 0L) { if (isNotEmpty()) append("; "); append("dropped=$drop") }
                if (!written) { if (isNotEmpty()) append("; "); append("operator_marks.jsonl not sealed") }
                if (isEmpty()) append("session mark evidence incomplete")
            }
        } else null
        if (marksError != null) {
            lastMarkError = "Session mark sealing failed: $marksError"
        }
        storageExecutor.execute {
            val res = ledger.markSessionFinalized(
                sessionId = sessionId,
                status = status,
                sealSha256 = sealSha256,
                marksSealedOk = marksSealedOk,
                sessionMarksError = marksError,
            )
            if (res.isFailure) {
                val err = res.exceptionOrNull()
                lastMarkError = "Ledger finalization update failed: ${err?.message ?: err}"
            }
            if (lastMarkedEvent?.sessionId == sessionId) {
                lastMarkedEvent = ledger.eventsForSession(sessionId).lastOrNull() ?: lastMarkedEvent
            }
            changed()
        }
    }
    val busy: Boolean get() = phase.isActive || running != null || runningM2 != null || runningM21 != null || runningM3 != null || admissionGate.isAcquisitionActive
    /** Phase 4F.1: shared atomic mutual-exclusion gate for acquisitions and baseline registry mutations */
    val admissionGate = org.deltabox.android.m4.OperationAdmissionGate()
    private val baselineSnapLock = Any()

    fun tryBeginSessionAdmission(mode: String): org.deltabox.android.m4.AdmissionResult =
        admissionGate.tryAcquireForAcquisition(
            label = mode,
            registryBlockedReason = baselineController?.unresolvedBlockReason(),
        )

    fun releaseSessionAdmission(lease: org.deltabox.android.m4.AdmissionLease?) {
        admissionGate.release(lease)
        changed()
    }
    fun stopAny(reason: String, operatorRequested: Boolean = false) {
        if (phase == SessionPhase.STARTING || phase == SessionPhase.RUNNING) {
            setPhase(SessionPhase.STOPPING, "stop requested ($reason); draining streams…")
        }
        running?.requestStop(reason); runningM2?.requestStop(reason); runningM21?.requestStop(reason)
        if (operatorRequested) runningM3?.requestOperatorStop(reason) else runningM3?.requestStop(reason)
    }
    @Volatile var lastResult: Map<String, Any?>? = null
    // M4: the active VALID baseline (BES model and its SHA-256) from the app-private registry; the operator's setup label
    @Volatile var baseline: Map<String, Any?>? = null
    @Volatile var baselineSha: String? = null
    /** why there is no usable baseline (shown to the operator), or null */
    @Volatile var baselineProblem: String? = null
    /** gate-passed BES candidate awaiting explicit operator activation or rejection, if any */
    @Volatile var pendingCandidate: Map<String, Any?>? = null
    @Volatile var pendingCandidateModel: Map<String, Any?>? = null
    /** most recent BES registry entry (VALID, CANDIDATE, INVALID or REJECTED); persists across app restarts */
    @Volatile var latestBaselineOutcome: Map<String, Any?>? = null
    /** asynchronous read-only check of whether the active baseline's vad_slots.jsonl is readable in selected storage */
    @Volatile var baselineHistory: org.deltabox.android.ui.shell.BaselineHistoryState =
        org.deltabox.android.ui.shell.BaselineHistoryState(
            org.deltabox.android.ui.shell.BaselineHistoryStatus.NO_ACTIVE_BASELINE, null, null, null, "No active baseline")
    /** Phase 4F: immutable snapshot from the serialized off-main-thread AsyncBaselineRegistryController */
    @Volatile var baselineSnapshot: org.deltabox.android.m4.BaselineRegistrySnapshot =
        org.deltabox.android.m4.BaselineRegistrySnapshot()
        private set
    /** Phase 4F: read-only authenticated audio history for the currently inspected baseline (distinct from active when viewing history) */
    @Volatile var inspectedBaselineHistory: org.deltabox.android.ui.shell.BaselineHistoryState =
        org.deltabox.android.ui.shell.BaselineHistoryState(
            org.deltabox.android.ui.shell.BaselineHistoryStatus.NO_ACTIVE_BASELINE, null, null, null, "No baseline selected")
        private set
    /** Phase 4F: read-only receiver serials extracted from the inspected baseline's manifest.json (if available on storage) */
    @Volatile var inspectedReceiverSuggestion: BaselineReceiverSuggestion? = null
        private set
    private val historyGen = java.util.concurrent.atomic.AtomicLong(0)
    private val inspectedHistoryGen = java.util.concurrent.atomic.AtomicLong(0)
    private var baselines: org.deltabox.android.m4.BaselineRegistry? = null
    @Volatile var baselineController: org.deltabox.android.m4.AsyncBaselineRegistryController? = null
        private set
    /** 010Q: kept in app preferences (an update or restart no longer resets it); blank until the operator declares one */
    @Volatile var setupLabel: String = ""
        private set
    private var prefs: android.content.SharedPreferences? = null

    /** the operator's setup label: stored, and the baseline it allows re-evaluated off the main thread */
    fun declareSetupLabel(label: String) {
        setupLabel = label.trim()
        prefs?.edit()?.putString(PREF_SETUP_LABEL, setupLabel)?.apply()
        if (baselineController != null) refreshBaselineAsync(defaultInvestigationConfig())
    }
    private const val PREF_SETUP_LABEL = "setup_label"
    private const val PREF_SAF_TREE_URI = "saf_tree_uri"
    @Volatile var lastAnalysis: Map<*, *>? = null

    fun updateSpiritBoxConfig(cfg: org.deltabox.android.sb.SpiritBoxConfig) {
        spiritBoxConfig = cfg
        spiritBoxPrefs?.save(cfg)
    }

    /** Records an operator-chosen SAF tree off the main thread; persists its URI only when it is REMOVABLE (never internal). */
    fun setSafStorage(ctx: Context, uri: android.net.Uri, plan: M1Plan) {
        val appCtx = ctx.applicationContext
        savedStorageNote = "resolving selected removable storage…"
        changed()
        storageExecutor.execute {
            val target = runCatching { org.deltabox.android.record.SafStorageTarget(appCtx, uri) }.getOrNull()
            if (target == null) {
                savedStorageNote = "selected storage URI unreadable"
                changed()
                return@execute
            }
            storage = target
            if (target.kind == org.deltabox.android.record.StorageKind.REMOVABLE) {
                prefs?.edit()?.putString(PREF_SAF_TREE_URI, uri.toString())?.apply()
                savedStorageNote = null
            } else {
                savedStorageNote = "selected storage is ${target.kind}; only removable storage is persisted"
            }
            changed()
            refreshStorageAsync(plan)
            refreshBaselineHistoryAsync()
        }
    }

    /**
     * Revalidates a previously persisted removable SAF tree URI off the main thread on startup/resume.
     * Never falls back to internal storage: if permission is gone or the drive is detached, leaves [storage] null.
     */
    fun restoreSafStorageAsync(ctx: Context, plan: M1Plan? = null) {
        if (storage != null || busy) return
        val saved = prefs?.getString(PREF_SAF_TREE_URI, null)?.takeIf { it.isNotBlank() } ?: return
        val appCtx = ctx.applicationContext
        storageExecutor.execute {
            if (storage != null || busy) return@execute
            val uri = runCatching { android.net.Uri.parse(saved) }.getOrNull() ?: return@execute
            val perms = runCatching { appCtx.contentResolver.persistedUriPermissions }.getOrDefault(emptyList())
            val hasPerm = perms.any { it.uri == uri && it.isReadPermission && it.isWritePermission }
            if (!hasPerm) {
                savedStorageNote = "saved removable storage permission lost; reselect SanDisk"
                changed()
                return@execute
            }
            val target = runCatching { org.deltabox.android.record.SafStorageTarget(appCtx, uri) }.getOrNull()
            if (target != null && target.kind == org.deltabox.android.record.StorageKind.REMOVABLE) {
                storage = target
                savedStorageNote = null
                changed()
                if (plan != null) refreshStorageAsync(plan)
                refreshBaselineHistoryAsync()
            } else {
                savedStorageNote = "saved removable storage unavailable (drive detached?); attach SanDisk or reselect"
                changed()
            }
        }
    }

    /** a BES session's outcome: recorded CANDIDATE (awaits operator approval) or INVALID; never replaces the active baseline */
    fun considerBaseline(manifest: Map<String, Any?>, analysis: org.deltabox.android.m4.M4Analysis): String? {
        val ctrl = baselineController ?: return null
        val (res, _) = runCatching {
            ctrl.considerBaselineBlocking(
                manifest = manifest,
                model = analysis.produced?.first,
                sha = analysis.produced?.second,
                cfg = defaultInvestigationConfig(),
                setupLabel = setupLabel,
            )
        }.getOrElse { val msg = "baseline registry not updated: $it"; report(msg); return msg }
        val e = res.entry
        val statusMsg = if (e != null && (res.status == org.deltabox.android.m4.BaselinePersistenceStatus.COMMITTED || res.status == org.deltabox.android.m4.BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING)) {
            val verdict = e["quality_verdict"]?.toString() ?: e["status"]?.toString() ?: "UNKNOWN"
            val reasons = (e["reasons"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { " reasons=$it" } ?: ""
            val warnings = (e["warnings"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { " warnings=$it" } ?: ""
            val excl = ((e["excluded_slot_count"] as? Number)?.toInt() ?: 0).let { if (it > 0) " excluded_slots=$it" else "" }
            val persistWarn = if (res.status == org.deltabox.android.m4.BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING)
                " [PERSISTENCE WARNING: ${res.warnings.joinToString("; ")}]" else ""
            if (e["status"] == "CANDIDATE")
                "baseline ${e["baseline_id"]} $verdict [CANDIDATE; awaiting explicit operator activation]$excl$warnings$persistWarn"
            else
                "baseline ${e["baseline_id"]} $verdict [${e["status"]}]$excl$reasons$warnings$persistWarn"
        } else {
            "baseline registry ${res.status.name}: ${res.message}"
        }
        report(statusMsg)
        return statusMsg
    }

    /**
     * Phase 4F.1: explicit operator activation of a pending CANDIDATE baseline off the main thread.
     * Mutually exclusive with acquisitions and concurrent mutations via [admissionGate]; publishes durable
     * persistence outcomes honestly (`REFUSED`, `COMMITTED`, `COMMITTED_AUDIT_WARNING`, `FAILED_UNCOMMITTED`, `INDETERMINATE`).
     */
    fun activateCandidateAsync(
        baselineId: String,
        sha: String,
        note: String? = null,
        onComplete: ((org.deltabox.android.m4.BaselineOpOutcome) -> Unit)? = null,
    ): Boolean {
        val ctrl = baselineController
        if (ctrl == null) {
            val out = org.deltabox.android.m4.BaselineOpOutcome(
                kind = org.deltabox.android.m4.BaselineOpKind.ACTIVATING,
                persistenceStatus = org.deltabox.android.m4.BaselinePersistenceStatus.REFUSED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = "baseline registry not loaded",
                reasons = listOf("baseline registry not loaded"),
            )
            report(out.message)
            onComplete?.invoke(out)
            return false
        }
        return ctrl.activateCandidateAsync(
            baselineId = baselineId,
            sha = sha,
            by = "operator",
            note = note,
            cfg = defaultInvestigationConfig(),
            setupLabel = setupLabel,
            onComplete = { outcome, _ -> onComplete?.invoke(outcome) },
        )
    }

    /** Phase 4F.1: explicit operator rejection of a pending CANDIDATE baseline off the main thread. */
    fun rejectCandidateAsync(
        baselineId: String,
        sha: String,
        reason: String,
        onComplete: ((org.deltabox.android.m4.BaselineOpOutcome) -> Unit)? = null,
    ): Boolean {
        val ctrl = baselineController
        if (ctrl == null) {
            val out = org.deltabox.android.m4.BaselineOpOutcome(
                kind = org.deltabox.android.m4.BaselineOpKind.REJECTING,
                persistenceStatus = org.deltabox.android.m4.BaselinePersistenceStatus.REFUSED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = "baseline registry not loaded",
                reasons = listOf("baseline registry not loaded"),
            )
            report(out.message)
            onComplete?.invoke(out)
            return false
        }
        return ctrl.rejectCandidateAsync(
            baselineId = baselineId,
            sha = sha,
            reason = reason,
            by = "operator",
            cfg = defaultInvestigationConfig(),
            setupLabel = setupLabel,
            onComplete = { outcome, _ -> onComplete?.invoke(outcome) },
        )
    }

    /** Phase 4F: read-only inspection of any historical baseline entry off the main thread (never activates!). */
    fun inspectBaselineEntryAsync(entryIndex: Int) {
        val ctrl = baselineController ?: return
        ctrl.inspectEntryAsync(
            entryIndex = entryIndex,
            cfg = defaultInvestigationConfig(),
            setupLabel = setupLabel,
        )
    }

    fun defaultInvestigationConfig() = org.deltabox.android.m3.DualConfig(
        base = org.deltabox.android.m21.M21Config(streamMs = org.deltabox.android.m4.M4Protocol.INVESTIGATION_STREAM_MS))

    /** the baseline an investigation with [cfg] may use now, or the precise refusal (called on SessionService worker thread) */
    fun investigationBaseline(cfg: org.deltabox.android.m3.DualConfig): org.deltabox.android.m4.BaselineUse =
        baselineController?.forInvestigationBlocking(cfg, setupLabel)
            ?: org.deltabox.android.m4.BaselineUse.Refused("baseline registry not loaded")

    fun refreshBaselineAsync(cfg: org.deltabox.android.m3.DualConfig = defaultInvestigationConfig()) {
        baselineController?.refreshAsync(cfg, setupLabel)
    }

    private fun applyBaselineSnapshot(snap: org.deltabox.android.m4.BaselineRegistrySnapshot) {
        val prevActiveSha: String?
        val prevInspectedKey: String?
        val prevInspectedModelOk: Boolean
        synchronized(baselineSnapLock) {
            if (snap.stateVersion < baselineSnapshot.stateVersion) return
            prevActiveSha = baselineSha
            prevInspectedKey = baselineSnapshot.inspectedKey
            prevInspectedModelOk = baselineSnapshot.inspectedVerifiedModel != null
            baselineSnapshot = snap
            when (val u = snap.activeUse) {
                is org.deltabox.android.m4.BaselineUse.Usable -> {
                    baseline = u.model
                    baselineSha = u.sha256
                    baselineProblem = null
                }
                is org.deltabox.android.m4.BaselineUse.Refused -> {
                    baseline = null
                    baselineSha = null
                    baselineProblem = u.reason
                }
            }
            pendingCandidate = snap.pendingCandidate
            pendingCandidateModel = snap.pendingCandidateModel
            latestBaselineOutcome = snap.latestOutcome
        }
        if (prevActiveSha != baselineSha || baselineHistory.baselineSha != baselineSha) {
            refreshBaselineHistoryAsync()
        }
        val curInspectedModelOk = snap.inspectedVerifiedModel != null
        if (prevInspectedKey != snap.inspectedKey || prevInspectedModelOk != curInspectedModelOk) {
            refreshInspectedBaselineHistoryAsync()
        }
        changed()
    }

    /**
     * Bounded, read-only background check of whether the active baseline's authenticated audio history
     * (`vad_slots.jsonl`) exists directly under the currently selected SAF folder. Never runs on the UI thread,
     * never searches unrelated folders, and discards stale completions via [historyGen].
     */
    fun refreshBaselineHistoryAsync() {
        val gen = historyGen.incrementAndGet()
        val t = storage
        val b = baseline
        val sha = baselineSha
        if (b == null) {
            baselineHistory = org.deltabox.android.ui.shell.BaselineHistoryInspector.inspect(t, null, null)
            baselineReceiverSuggestion = null
            refreshInspectedBaselineHistoryAsync()
            return
        }
        if (t == null) {
            baselineHistory = org.deltabox.android.ui.shell.BaselineHistoryInspector.inspect(null, b, sha)
            baselineReceiverSuggestion = null
            refreshInspectedBaselineHistoryAsync()
            return
        }
        if (busy) return
        baselineHistory = org.deltabox.android.ui.shell.BaselineHistoryState(
            status = org.deltabox.android.ui.shell.BaselineHistoryStatus.CHECKING,
            baselineId = b["baseline_id"]?.toString(),
            baselineSha = sha,
            storageFolder = t.selectedFolderLabel,
            detail = "Checking baseline audio history in ${t.selectedFolderLabel}…",
        )
        storageExecutor.execute {
            if (busy || historyGen.get() != gen) return@execute
            val result = org.deltabox.android.ui.shell.BaselineHistoryInspector.inspect(t, b, sha)
            val suggestion = BaselineReceiverSuggestion.fromStorage(t, b)
            if (historyGen.get() == gen && storage === t && baselineSha == sha) {
                baselineHistory = result
                baselineReceiverSuggestion = suggestion
                if (baselineSnapshot.inspectedEntry?.get("sha256") == sha) {
                    inspectedBaselineHistory = result
                    inspectedReceiverSuggestion = suggestion
                }
                changed()
            }
        }
        refreshInspectedBaselineHistoryAsync()
    }

    /**
     * Phase 4F: read-only background inspection of authenticated VAD history and manifest receiver serials for the
     * currently selected historical/candidate baseline (reuses active results when inspecting the active baseline;
     * never runs SAF I/O during active acquisition).
     */
    fun refreshInspectedBaselineHistoryAsync() {
        val gen = inspectedHistoryGen.incrementAndGet()
        val snap = baselineSnapshot
        val model = snap.inspectedVerifiedModel
        val sha = snap.inspectedEntry?.get("sha256") as? String
        if (model != null && sha != null && sha == baselineSha) {
            inspectedBaselineHistory = baselineHistory
            inspectedReceiverSuggestion = baselineReceiverSuggestion
            return
        }
        val t = storage
        if (model == null) {
            inspectedBaselineHistory = org.deltabox.android.ui.shell.BaselineHistoryState(
                status = org.deltabox.android.ui.shell.BaselineHistoryStatus.UNAVAILABLE,
                baselineId = snap.inspectedEntry?.get("baseline_id")?.toString(),
                baselineSha = sha,
                storageFolder = t?.selectedFolderLabel,
                detail = "Verified model unavailable; audio history cannot be authenticated",
            )
            inspectedReceiverSuggestion = null
            return
        }
        if (t == null) {
            inspectedBaselineHistory = org.deltabox.android.ui.shell.BaselineHistoryInspector.inspect(null, model, sha)
            inspectedReceiverSuggestion = null
            return
        }
        if (busy) return
        val id = model["baseline_id"]?.toString()
        inspectedBaselineHistory = org.deltabox.android.ui.shell.BaselineHistoryState(
            status = org.deltabox.android.ui.shell.BaselineHistoryStatus.CHECKING,
            baselineId = id,
            baselineSha = sha,
            storageFolder = t.selectedFolderLabel,
            detail = "Checking baseline audio history in ${t.selectedFolderLabel}…",
        )
        storageExecutor.execute {
            if (busy || inspectedHistoryGen.get() != gen) return@execute
            val result = org.deltabox.android.ui.shell.BaselineHistoryInspector.inspect(t, model, sha)
            val suggestion = BaselineReceiverSuggestion.fromStorage(t, model)
            if (inspectedHistoryGen.get() == gen && storage === t && baselineSnapshot.inspectedEntry?.get("sha256") == sha) {
                inspectedBaselineHistory = result
                inspectedReceiverSuggestion = suggestion
                changed()
            }
        }
    }

    private fun loadBaselineAsync(ctx: Context) {
        val reg = org.deltabox.android.m4.BaselineRegistry(ctx.applicationContext.filesDir)
        baselines = reg
        val ctrl = org.deltabox.android.m4.AsyncBaselineRegistryController(
            registry = reg,
            admissionGate = admissionGate,
            onSnapshot = { snap -> applyBaselineSnapshot(snap) },
            onOutcome = { outcome -> report(outcome.message) },
        )
        baselineController = ctrl
        ctrl.initializeAsync(
            cfg = defaultInvestigationConfig(),
            setupLabel = setupLabel,
            onDemoted = { demoted ->
                demoted.forEach { e ->
                    report("baseline ${e["baseline_id"]} demoted: recorded by an older gate (${e["gate"] ?: "deltabox.baseline_gate/1"})")
                }
            },
        )
    }
    private val main = Handler(Looper.getMainLooper())
    private val listeners = LinkedHashSet<(UiUpdateKind) -> Unit>()
    val coalescer = UiRenderCoalescer(
        minLiveIntervalMs = UiRenderCoalescer.DEFAULT_LIVE_INTERVAL_MS,
        postImmediate = { main.post(it) },
        postDelayed = { r, d -> main.postDelayed(r, d) },
        onDeliver = { kind -> synchronized(listeners) { listeners.toList() }.forEach { it(kind) } },
    )

    fun init(ctx: Context) {
        if (prefs == null) prefs = ctx.applicationContext.getSharedPreferences("deltabox", Context.MODE_PRIVATE).also {
            setupLabel = it.getString(PREF_SETUP_LABEL, "").orEmpty()
        }
        if (roleBindingStore == null) {
            val sp = ctx.applicationContext.getSharedPreferences(RoleBindingStore.PREFS_NAME, Context.MODE_PRIVATE)
            roleBindingStore = RoleBindingStore(object : org.deltabox.android.ui.shell.KeyValueStore {
                override fun getString(key: String): String? = sp.getString(key, null)
                override fun putString(key: String, value: String) { sp.edit().putString(key, value).apply() }
            }).also { store ->
                val loaded = store.load()
                registry.applyBindings(loaded)
                if (loaded is BindingLoadResult.Invalid) {
                    report("receiver role binding invalid: ${loaded.reason}")
                }
            }
        }
        if (spiritBoxPrefs == null) {
            spiritBoxPrefs = org.deltabox.android.sb.SpiritBoxPrefs(
                org.deltabox.android.sb.SharedPrefsStringStore(ctx, org.deltabox.android.sb.SpiritBoxPrefs.FILE)
            ).also { spiritBoxConfig = it.load() }
        }
        if (besConfigStore == null) {
            val sp = ctx.applicationContext.getSharedPreferences(org.deltabox.android.m4.BesConfigStore.PREFS_NAME, Context.MODE_PRIVATE)
            besConfigStore = org.deltabox.android.m4.BesConfigStore(object : org.deltabox.android.ui.shell.KeyValueStore {
                override fun getString(key: String): String? = sp.getString(key, null)
                override fun putString(key: String, value: String) { sp.edit().putString(key, value).apply() }
            }).also { besConfig = it.load() }
        }
        if (audioRoutingStore == null) {
            val sp = ctx.applicationContext.getSharedPreferences(AudioRoutingStore.PREFS_NAME, Context.MODE_PRIVATE)
            audioRoutingStore = AudioRoutingStore(object : org.deltabox.android.ui.shell.KeyValueStore {
                override fun getString(key: String): String? = sp.getString(key, null)
                override fun putString(key: String, value: String) { sp.edit().putString(key, value).apply() }
            }).also { store ->
                listeningMode = store.get()
            }
        }
        if (outputDevice == AudioOutputDeviceInfo.UNKNOWN) {
            outputDevice = AndroidAudioDeviceProbe.currentOutputDevice(ctx.applicationContext)
        }
        if (eventLedger == null) {
            eventLedger = OperatorEventLedger(java.io.File(ctx.applicationContext.filesDir, OperatorMarkLog.LEDGER_FILE))
        }
        restoreSafStorageAsync(ctx, M1Plan())
        if (baselineController == null) loadBaselineAsync(ctx)
        if (!::usb.isInitialized) {
            usb = AndroidUsb(ctx.applicationContext, registry) { detachedName -> onUsbChange(detachedName) }
            usb.register()
        }
    }

    /** Explicitly saves operator-confirmed RX-A/RX-B serial bindings; refused while any session is active or locked. */
    fun setRoleBindings(bindings: RoleBindings): String? {
        if (busy || registry.isRolesLocked()) {
            return "cannot modify receiver role bindings while a session is active or finalizing"
        }
        val clean = bindings.normalized()
        val refused = registry.setBindings(clean)
        if (refused != null) return refused
        roleBindingStore?.save(clean)
        report("receiver role bindings saved (operator confirmed)")
        return null
    }

    private fun onUsbChange(detachedName: String?) {
        if (detachedName != null) stopAny("receiver $detachedName detached")
        changed()
    }

    fun listen(l: (UiUpdateKind) -> Unit) { synchronized(listeners) { listeners += l } }
    fun unlisten(l: (UiUpdateKind) -> Unit) { synchronized(listeners) { listeners -= l } }
    fun changed() = coalescer.requestStructural()
    fun report(s: String) { status = s; coalescer.requestStructural() }

    /** Refreshes the active baseline asynchronously only if its live age just crossed the 24 h expiration limit. */
    fun refreshBaselineIfExpired(nowMs: Long = System.currentTimeMillis()): Boolean {
        val b = baseline ?: return false
        val created = b["created"]?.toString() ?: return false
        if (!org.deltabox.android.ui.shell.BaselineAgeFormatter.isExpired(created, nowMs)) return false
        refreshBaselineAsync(defaultInvestigationConfig())
        return true
    }

    /** Coalesced ~8 Hz live telemetry update during active acquisition (never triggers structural rebuilds or SAF I/O). */
    fun reportLive(live: Map<String, Any?>, s: String) {
        val nowMs = System.currentTimeMillis()
        m2Live = live
        lastLiveWallMs = nowMs
        status = s
        if (nowMs - lastRfHistoryRecordMs >= 100L) {
            lastRfHistoryRecordMs = nowMs
            val snap = org.deltabox.android.ui.rf.LiveRfEvaluator.evaluate(phase, live, nowMs, nowMs)
            val sampleMs = (live["elapsed_ms"] as? Number)?.toLong() ?: nowMs
            rfHistory.record(snap, sampleMs)
        }
        coalescer.requestLive()
    }

    /** Explicit lifecycle phase transition; immediately sanitizes stale ACTIVE flags upon terminal state. */
    fun setPhase(next: SessionPhase, statusMsg: String? = null) {
        val now = System.currentTimeMillis()
        if (next == SessionPhase.STARTING) {
            rfHistory.clear()
            displayStabilizer.clear()
            lastLiveWallMs = null
            lastRfHistoryRecordMs = 0L
            lastMarkError = null
        }
        if (next == SessionPhase.FINALIZING) {
            finalizingStartedMs = now
        } else if (phase == SessionPhase.FINALIZING && next.isTerminal && finalizingStartedMs > 0L) {
            perfStats.lastFinalizingMs.set(maxOf(0L, now - finalizingStartedMs))
            finalizingStartedMs = 0L
        }
        phase = next
        if (next.isTerminal) {
            m2Live = m2Live?.let { it + mapOf("sweep_active" to false, "monitor_active" to false, "phase" to next.name) }
        } else {
            m2Live = m2Live?.let { it + mapOf("phase" to next.name) }
        }
        if (statusMsg != null) status = statusMsg
        coalescer.requestStructural()
    }

    fun plannedBytes(plan: M1Plan) = plan.roles.size * plan.recordBytes

    /** Strictly non-blocking UI read: returns cached verified/probed decision, NEVER queries SAF on the main thread. */
    fun planDecision(plan: M1Plan): StorageDecision? = storageGate.cachedDecision(storage)

    /** Explicit verified snapshot for the current storage target (used by StartGate). */
    fun verifiedSnapshot(): AsyncStorageGate.Snapshot? = storageGate.verifiedFor(storage)

    /** Non-destructive background capacity check (skipped when busy or already in flight; stale completions discarded). */
    fun refreshStorageAsync(plan: M1Plan) {
        val t = storage ?: return
        val gen = storageGate.tryBeginPassiveProbe(t, busy) ?: return
        storageExecutor.execute {
            val t0 = System.currentTimeMillis()
            val d = runCatching { StoragePolicy.check(t, plannedBytes(plan)) }.getOrNull()
            val accepted = storageGate.completePassiveProbe(t, gen, d, System.currentTimeMillis() - t0)
            if (accepted) changed()
        }
    }

    @Volatile private var checkState: StorageCheck.State? = null

    /** Bounded explicit on-drive check (off main thread, serialized, stale-guarded, never opens a receiver). */
    fun verifyStorage(plan: M1Plan) {
        val t = storage ?: return
        if (busy) { report("cannot verify storage while a session is active"); return }
        val gen = storageGate.tryBeginVerify(t)
        if (gen == null) { report("storage check already running"); return }
        report("verifying storage (no receiver is opened)")
        storageExecutor.execute {
            val t0 = System.currentTimeMillis()
            var decision: StorageDecision? = null
            try {
                val name = StorageCheck.PREFIX + ZonedDateTime.now(ZoneOffset.UTC).format(DateTimeFormatter.ofPattern("yyyyMMdd_HHmmss"))
                val (d, st) = StorageCheck.verify(t, plannedBytes(plan), checkState, name)
                if (st != null) checkState = st
                decision = d
            } catch (e: Throwable) {
                report("storage check failed: $e")
            } finally {
                val accepted = storageGate.completeVerify(t, gen, decision, System.currentTimeMillis() - t0)
                if (accepted && decision != null) {
                    report("storage check: ${decision.capacity.status} ${decision.capacity.reason}")
                } else if (decision != null) {
                    changed() // discarded as stale because storage changed mid-flight
                }
                refreshBaselineHistoryAsync()
            }
        }
    }
}

/** Foreground service (type connectedDevice) that runs one M1, M2 or M2.1 session; started only by an explicit operator
 * action (intent extra [EXTRA_MODE]: "m3" Mode 1 synchronised dual sweep; "m21" Mode 2 sweep + fixed monitor (RX-B at
 * [EXTRA_FIXED_HZ]); "m2" the frozen M2; "m22" the unfinished M2.2 (not offered). */
class SessionService : Service() {
    private val wakeLockGuard = Any()
    @Volatile private var wake: PowerManager.WakeLock? = null
    private val notifCoordinator = org.deltabox.android.ui.shell.SessionNotificationCoordinator()
    private val stopPendingReqCode = java.util.concurrent.atomic.AtomicInteger(100)

    private fun acquireWakeLock(timeoutMs: Long) = synchronized(wakeLockGuard) {
        releaseWakeLock()
        wake = getSystemService(PowerManager::class.java).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "deltabox:m1").apply {
            setReferenceCounted(false)
            acquire(timeoutMs)
        }
    }

    private fun releaseWakeLock() = synchronized(wakeLockGuard) {
        wake?.let { if (it.isHeld) runCatching { it.release() } }
        wake = null
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP_FROM_NOTIFICATION) {
            val token = intent.getStringExtra(EXTRA_STOP_SESSION_TOKEN)
            when (notifCoordinator.handleStopAction(token, SessionHub.busy)) {
                org.deltabox.android.ui.shell.NotificationStopDecision.ACCEPT_STOP -> {
                    SessionHub.stopAny("operator stop (notification)", operatorRequested = true)
                    updateForegroundNotification(
                        "DeltaBox — Stopping",
                        "Draining streams and sealing evidence…",
                        force = true,
                        showStop = false,
                    )
                }
                org.deltabox.android.ui.shell.NotificationStopDecision.IGNORED_NOT_BUSY -> {
                    stopForegroundCompat()
                    stopSelf()
                }
                org.deltabox.android.ui.shell.NotificationStopDecision.IGNORED_STALE_TOKEN -> {
                    android.util.Log.i("DeltaBoxM3", "ignored stale notification Stop action (token mismatch)")
                }
                org.deltabox.android.ui.shell.NotificationStopDecision.IGNORED_DUPLICATE -> {
                    android.util.Log.i("DeltaBoxM3", "ignored duplicate notification Stop action")
                }
            }
            return START_NOT_STICKY
        }
        val mode = intent?.getStringExtra(EXTRA_MODE) ?: "m1"
        val fixedHz = intent?.getIntExtra(EXTRA_FIXED_HZ, 99_000_000) ?: 99_000_000
        val diag = if (mode == MODE_DIAG_W1) DiagRequest(intent?.getStringExtra(EXTRA_DIAG_VARIANT).orEmpty(),
            intent?.getStringExtra(EXTRA_DIAG_LABEL_A).orEmpty(), intent?.getStringExtra(EXTRA_DIAG_LABEL_B).orEmpty(),
            intent?.getStringExtra(EXTRA_DIAG_THERMAL).orEmpty(), intent?.getStringExtra(EXTRA_DIAG_DEVICE_A).orEmpty(),
            intent?.getStringExtra(EXTRA_DIAG_DEVICE_B).orEmpty()) else null
        val sbConfigJson = if (mode == MODE_SPIRIT_BOX) intent?.getStringExtra(EXTRA_SB_CONFIG_JSON) else null
        val besConfigJson = if (mode == "m4bes") intent?.getStringExtra(EXTRA_BES_CONFIG_JSON) else null
        val expectedVprId = intent?.getStringExtra(EXTRA_VPR_EXPECTED_BASELINE_ID)
        val expectedVprSha = intent?.getStringExtra(EXTRA_VPR_EXPECTED_BASELINE_SHA)
        when (val adm = SessionHub.tryBeginSessionAdmission(mode)) {
            is org.deltabox.android.m4.AdmissionResult.Denied -> {
                // Must still satisfy startForegroundService() contract if no session is active, then stop immediately.
                if (!SessionHub.busy && notifCoordinator.currentToken() == null) {
                    startInForeground(sessionToken = null)
                    stopForegroundCompat()
                    stopSelf()
                }
                SessionHub.report("session $mode refused: ${adm.reason}")
            }
            is org.deltabox.android.m4.AdmissionResult.Granted -> {
                val lease = adm.lease
                val sessionToken = notifCoordinator.beginSession()
                startInForeground(sessionToken)
                try {
                    Thread({
                        try {
                            runSession(mode, fixedHz, diag, sbConfigJson, expectedVprId, expectedVprSha, besConfigJson)
                        } finally {
                            notifCoordinator.endSession(sessionToken)
                            SessionHub.releaseSessionAdmission(lease)
                            stopForegroundCompat()
                            stopSelf()
                        }
                    }, "dbx-session").start()
                } catch (e: Throwable) {
                    notifCoordinator.endSession(sessionToken)
                    SessionHub.releaseSessionAdmission(lease)
                    SessionHub.report("session $mode failed to start thread: $e")
                    stopForegroundCompat()
                    stopSelf()
                }
            }
        }
        return START_NOT_STICKY   // never restarted automatically after being killed
    }

    override fun onDestroy() {
        if (SessionHub.busy) {
            SessionHub.stopAny("service destroyed", operatorRequested = false)
        }
        notifCoordinator.currentToken()?.let { notifCoordinator.endSession(it) }
        releaseWakeLock()
        super.onDestroy()
    }

    private fun stopForegroundCompat() {
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        runCatching { getSystemService(NotificationManager::class.java).cancel(1) }
    }

    private fun buildNotification(
        title: String,
        text: String,
        sessionToken: String?,
        showStop: Boolean,
    ): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        val openPi = PendingIntent.getActivity(this, 10, openIntent, piFlags)
        val b = Notification.Builder(this, CHANNEL)
            .setContentTitle(title)
            .setContentText(text)
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentIntent(openPi)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(Notification.VISIBILITY_PUBLIC)
        if (showStop && !sessionToken.isNullOrBlank()) {
            val stopIntent = Intent(this, SessionService::class.java).apply {
                action = ACTION_STOP_FROM_NOTIFICATION
                putExtra(EXTRA_STOP_SESSION_TOKEN, sessionToken)
            }
            val reqCode = stopPendingReqCode.get()
            val stopPi = PendingIntent.getService(this, reqCode, stopIntent, piFlags)
            val stopAction = Notification.Action.Builder(
                android.graphics.drawable.Icon.createWithResource(this, android.R.drawable.ic_media_pause),
                "Stop",
                stopPi,
            ).build()
            b.addAction(stopAction)
        }
        return b.build()
    }

    private fun startInForeground(sessionToken: String?) {
        stopPendingReqCode.incrementAndGet()
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Delta Box session", NotificationManager.IMPORTANCE_LOW))
        val title = "DeltaBox — Starting session"
        val text = "Two RTL-SDR receivers preparing…"
        val showStop = !sessionToken.isNullOrBlank()
        notifCoordinator.shouldPostUpdate(title, text, showStop, System.currentTimeMillis(), force = true)
        val n = buildNotification(title, text, sessionToken, showStop)
        if (Build.VERSION.SDK_INT >= 29) startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        else startForeground(1, n)
    }

    private fun updateForegroundNotification(
        title: String,
        text: String,
        force: Boolean = false,
        showStop: Boolean = !notifCoordinator.isStopDispatched(),
    ) {
        val token = notifCoordinator.currentToken()
        val effectiveShowStop = showStop && !token.isNullOrBlank()
        if (!notifCoordinator.shouldPostUpdate(title, text, effectiveShowStop, System.currentTimeMillis(), force = force)) {
            return
        }
        runCatching {
            val nm = getSystemService(NotificationManager::class.java)
            nm.notify(1, buildNotification(title, text, token, effectiveShowStop))
        }
    }

    /** 010W DIAG-W1: the operator's choices from the start dialog, including the USB devices it showed for each role */
    data class DiagRequest(val variant: String, val labelA: String, val labelB: String, val thermal: String,
                           val confirmedDeviceA: String, val confirmedDeviceB: String)

    private fun runSession(
        mode: String,
        fixedHz: Int = 99_000_000,
        diag: DiagRequest? = null,
        sbConfigJson: String? = null,
        expectedVprBaselineId: String? = null,
        expectedVprBaselineSha: String? = null,
        besConfigJson: String? = null,
    ) {
        val m2 = mode == "m2"; val m22 = mode == "m22"; val m21 = mode == "m21" || m22
        // Mode 1 variants: m3 = synchronised dual sweep; m4bes = baseline scan (BES); m4inv = investigation (VPR); spiritbox = SB-DS1 standalone
        val purpose = when (mode) { "m4bes" -> org.deltabox.android.m4.Purpose.BASELINE; "m4inv" -> org.deltabox.android.m4.Purpose.INVESTIGATION; else -> null }
        val isDiag = mode == MODE_DIAG_W1
        val isSpiritBox = mode == MODE_SPIRIT_BOX
        val sbCfg = if (isSpiritBox) (sbConfigJson?.let { org.deltabox.android.sb.SpiritBoxProtocol.fromJson(it) } ?: SessionHub.spiritBoxConfig) else null
        val besCfg = if (purpose == org.deltabox.android.m4.Purpose.BASELINE) {
            besConfigJson?.let { org.deltabox.android.m4.BesAcquisitionConfig.fromJson(it) } ?: SessionHub.besConfig
        } else null
        val besPlan = besCfg?.let { org.deltabox.android.m4.BesAcquisitionPlanner.plan(it) }
        val m3 = mode == "m3" || purpose != null || isDiag || isSpiritBox
        val cfg3 = when {
            isSpiritBox -> {
                val v = sbCfg!!.validate()
                check(v.ok) { "SB-DS1 refused before acquisition: ${v.errors.joinToString("; ")}" }
                sbCfg.toDualConfig()
            }
            isDiag -> org.deltabox.android.diag.DiagW1Protocol.config(diag?.variant.orEmpty())
            purpose == org.deltabox.android.m4.Purpose.BASELINE -> {
                check(besPlan!!.ok) { "BES refused before acquisition: ${besPlan.errors.joinToString("; ")}" }
                besCfg!!.toDualConfig()
            }
            purpose == org.deltabox.android.m4.Purpose.INVESTIGATION -> DualConfig(base = M21Config(streamMs = org.deltabox.android.m4.M4Protocol.INVESTIGATION_STREAM_MS))
            else -> DualConfig()
        }
        val plan = M1Plan()
        val cfg2 = M2Config()
        val cfg21 = if (m22) M22Protocol.config() else M21Config(rxbCenterHz = fixedHz)
        val recordAudioA = purpose != null || (isSpiritBox && sbCfg!!.recordAudio)
        val recordDualAudio = recordAudioA
        val planned = when {
            besPlan != null -> besPlan.storage.preflightRequiredBytes
            m3 -> cfg3.plannedRecordingBytes(recordAudioA, recordDualAudio)
            m21 -> cfg21.plannedRecordingBytes
            m2 -> cfg2.plannedRecordingBytes
            else -> SessionHub.plannedBytes(plan)
        }
        val reg = SessionHub.registry
        val conns = LinkedHashMap<String, UsbDeviceConnection>()
        val drivers = LinkedHashMap<String, ReceiverDriver>()
        acquireWakeLock((if (m3) cfg3.base.streamMs else if (m21) cfg21.streamMs else if (m2) cfg2.streamMs else plan.streamMs) + 300_000)
        SessionHub.perfStats.resetSessionCounters()
        SessionHub.m2Live = null
        SessionHub.setPhase(SessionPhase.STARTING, "starting session…")
        try {
            // 010W DIAG-W1: the operator's declarations are validated before anything is touched
            if (isDiag) {
                val d = diag ?: error("DIAG-W1 refused before acquisition: no operator declarations")
                org.deltabox.android.diag.DiagW1Protocol.declarationProblem(d.labelA, d.labelB, d.thermal)?.let {
                    error("DIAG-W1 refused before acquisition: $it") }
            }
            // M4 (010Q): BES and VPR need a deliberately declared setup identity; refused before anything is touched
            if (purpose != null) org.deltabox.android.m4.SetupIdentity.problem(SessionHub.setupLabel)?.let {
                error("${purpose.name} refused before acquisition: $it") }
            // M4 VPR: refused before anything is touched unless a VALID, compatible, intact, recent baseline exists
            // and matches the exact baseline identity explicitly confirmed by the operator
            val vprBaseline = if (purpose == org.deltabox.android.m4.Purpose.INVESTIGATION) {
                val u = SessionHub.investigationBaseline(cfg3)
                org.deltabox.android.m4.ConfirmationIdentityGuard.verifyConfirmedVprBaseline(
                    expectedBaselineId = expectedVprBaselineId,
                    expectedSha256 = expectedVprBaselineSha,
                    resolved = u,
                )?.let { mismatch -> error("VPR refused before acquisition: $mismatch") }
                u as org.deltabox.android.m4.BaselineUse.Usable
            } else null
            // M2.1: the device-side DSP throughput preflight runs first, before storage or any receiver is touched
            if (m21 && !m22) TunerRange.check(fixedHz)?.let { error("Mode 2 refused: RX-B fixed frequency $it") }
            val dsp = if (m3) {
                NativeM21.load(); NativeDsp.load()
                val fmCount = if (recordDualAudio) 2 else 1
                SessionHub.report("dual sweep DSP throughput preflight (2 monitors + ${if (fmCount > 1) "$fmCount FM" else "FM"}, about 1 s, no receiver)")
                DspPreflight.measureNativeDual(cfg3.base.rate, cfg3.base.dspRequiredFactor, cfg3.blockSamples, fmDemods = fmCount).also {
                    android.util.Log.i("DeltaBoxM3", "dsp preflight ${it.toMap()}")
                    check(it.passed) { "M3 refused: DSP throughput preflight ${it.reason}" }
                }
            } else if (m21) {
                NativeM21.load(); NativeDsp.load()
                SessionHub.report("M2.1 DSP throughput preflight (about 1 s, no receiver)")
                DspPreflight.measureNative(cfg21.rate, cfg21.dspRequiredFactor).also {
                    android.util.Log.i("DeltaBoxM21", "dsp preflight ${it.toMap()}")
                    check(it.passed) { "M2.1 refused: DSP throughput preflight ${it.reason}" }
                }
            } else null
            val storage = SessionHub.storage ?: error("no recording storage selected")
            check(StoragePolicy.check(storage, planned).capacity.status != CapacityStatus.STORAGE_UNAVAILABLE) {
                "storage unavailable" }
            // storage is established ON the drive before any receiver is opened (fail closed)
            val runId = ZonedDateTime.now(ZoneOffset.UTC).format(DateTimeFormatter.ofPattern("yyyyMMdd_HHmmss")) +
                if (purpose == org.deltabox.android.m4.Purpose.BASELINE) "_android_m4_bes" else if (purpose != null) "_android_m4_inv"
                else if (isSpiritBox) "_android_sb_ds1"
                else if (isDiag) "_android_diag_w1" else if (m3) "_android_m3" else if (m22) "_android_m22" else if (m21) "_android_m21" else if (m2) "_android_m2" else "_android_m1"
            val dir = storage.createSession(runId)
            SessionHub.report("preflight")
            val pf = Preflight.run(dir)
            val decision = StorageCheck.onSessionDir(storage, dir, planned, pf)
            check(decision.ok) { "storage refused before any receiver was opened: ${decision.reasons}" }
            val roles = reg.lockRoles()
            NativeRtlSdr.load()
            for (role in plan.roles) {
                val key = roles.getValue(role)
                conns[role] = SessionHub.usb.open(key)
                drivers[role] = NativeReceiverDriver.open(conns.getValue(role).fileDescriptor, plan.ringBytes)
            }
            val a = reg.assess()
            val identities = roles.mapValues { (_, k) ->
                val r = reg.receiver(k)!!
                mapOf("device_name" to r.id.deviceName, "device_id" to r.id.deviceId, "bus" to r.id.bus, "address" to r.id.address,
                      "serial" to r.info.serial, "vendor_id" to r.info.vendorId, "product_id" to r.info.productId,
                      "product" to r.info.product)
            }
            val pkg = packageManager.getPackageInfo(packageName, 0)
            val appVersionCode = if (Build.VERSION.SDK_INT >= 28) pkg.longVersionCode else @Suppress("DEPRECATION") pkg.versionCode.toLong()
            val meta = mapOf("run_id" to runId, "simulated" to false, "identities" to identities,
                "identity_assessment" to (mapOf("serial_status" to a.serialStatus, "notes" to a.notes, "binding_state" to a.bindingState.name) +
                    (a.configuredBindings?.let { mapOf("bound_serials" to mapOf("RX-A" to it.rxASerial, "RX-B" to it.rxBSerial)) } ?: emptyMap())),
                "host" to mapOf("platform" to "android", "sdk_int" to Build.VERSION.SDK_INT, "manufacturer" to Build.MANUFACTURER,
                                "model" to Build.MODEL, "application_id" to packageName, "app_version" to pkg.versionName,
                                "app_version_code" to appVersionCode, "native_build" to NativeRtlSdr.nativeBuildInfo()),
                "storage" to mapOf("kind" to storage.kind, "description" to storage.description, "decision" to decision.toMap()))
            if (m2) { runM2(cfg2, drivers, dir, meta, pf); return }
            if (isDiag) {
                // the devices the operator confirmed in the dialog must be the ones now bound to the roles (fail closed)
                val d = diag!!
                val now = identities.mapValues { it.value["device_name"]?.toString() }
                check(now["RX-A"] == d.confirmedDeviceA && now["RX-B"] == d.confirmedDeviceB) {
                    "DIAG-W1 refused: receivers changed since the operator confirmed the mapping " +
                        "(confirmed RX-A ${d.confirmedDeviceA} / RX-B ${d.confirmedDeviceB}, now ${now["RX-A"]} / ${now["RX-B"]})" }
                runM3(cfg3, drivers, dir, meta + mapOf("diagnostic" to org.deltabox.android.diag.DiagW1Protocol.declarations(
                    d.variant, d.labelA, d.labelB, d.thermal, identities)), pf, dsp!!, null, org.deltabox.android.diag.DiagW1Protocol)
                return
            }
            if (isSpiritBox) {
                val cfgSb = sbCfg!!
                runM3(
                    cfg = cfg3,
                    drivers = drivers,
                    dir = dir,
                    meta = meta,
                    pf = pf,
                    dsp = dsp!!,
                    analysis = null,
                    protocolOverride = org.deltabox.android.sb.SpiritBoxProtocol,
                    recordStandaloneAudio = cfgSb.recordAudio,
                    recordDualAudio = cfgSb.recordAudio,
                    chunkLongVadSlots = true,
                    extraManifestProvider = { rb -> org.deltabox.android.sb.SpiritBoxProtocol.sessionMetadata(cfgSb, rb, pkg.versionName) },
                )
                return
            }
            if (m3) {
                // 010U: the baseline's own audio history, read-only from its sealed session folder and authenticated by the model
                val history = vprBaseline?.let { u -> org.deltabox.android.m4.BaselineHistoryLoader.load(storage, u.model) }
                val analysis = purpose?.let { p ->
                    org.deltabox.android.m4.M4Analysis(p, SessionHub.setupLabel, vprBaseline?.model, vprBaseline?.sha256,
                        org.deltabox.android.m4.VadEngines.NATIVE, baselineVadRows = history?.rows, historyNote = history?.note,
                        besRulesVersion = org.deltabox.android.m4.Bes.RULES_V2_VERSION)
                }
                val resMon = if (besCfg != null) createResourceMonitor(dir) else null
                if (besCfg != null) SessionHub.applyBesSilentMonitoringOverride(besCfg.silentMonitoring)
                runM3(
                    cfg = cfg3,
                    drivers = drivers,
                    dir = dir,
                    meta = meta,
                    pf = pf,
                    dsp = dsp!!,
                    analysis = analysis,
                    protocolOverride = besCfg?.protocol,
                    recordDualAudio = recordDualAudio,
                    chunkLongVadSlots = besCfg?.chunkLongVadSlots ?: false,
                    besAcquisitionConfig = besCfg,
                    resourceMonitor = resMon,
                )
                return
            }
            if (m21) { runM21(cfg21, drivers, dir, meta, pf, dsp!!, if (m22) M22Protocol.declaration else null); return }
            val s = M1Session(plan, drivers, dir, meta, pf, onProgress = { st ->
                SessionHub.report(st.entries.joinToString("  ") { (r, x) ->
                    "$r ${x.state} ${x["bytes_delivered"] / 1_000_000} MB drops ${x["drop_chunks"]} usb_lost ${x["xfer_lost"]}" })
            })
            SessionHub.running = s
            if (reg.lostRoles().isNotEmpty()) s.requestStop("receiver lost before start: ${reg.lostRoles()}")
            SessionHub.setPhase(SessionPhase.RUNNING, "streaming")
            val m = s.run()
            SessionHub.lastResult = m
            SessionHub.setPhase(SessionPhase.fromManifestStatus(m["status"]), "finished: ${m["status"]} ${m["incomplete_reasons"]}")
        } catch (t: Throwable) {
            val isRefused = t.message?.contains("refused", ignoreCase = true) == true
            SessionHub.setPhase(if (isRefused) SessionPhase.ABORTED else SessionPhase.FAILED, "not run / aborted: $t")
            drivers.values.forEach { d -> if (d.stop(3_000)) d.close() }   // the session never started: close what was opened
        } finally {
            SessionHub.running = null
            SessionHub.runningM2 = null
            SessionHub.runningM21 = null
            SessionHub.runningM3 = null
            SessionHub.activeSessionId = null
            if (SessionHub.phase.isActive) SessionHub.setPhase(SessionPhase.FAILED)
            SessionHub.audioRouter?.let { runCatching { it.close() } }; SessionHub.audioRouter = null
            SessionHub.audio?.let { runCatching { it.close() } }; SessionHub.audio = null
            SessionHub.restoreListeningModeAfterSession()
            for ((role, c) in conns) {                                  // never pull the fd from under a live stream
                val d = drivers[role] as NativeReceiverDriver?
                if (d == null || d.closed) runCatching { c.close() }
                else SessionHub.report("${SessionHub.status}; $role USB connection left open (stream did not stop)")
            }
            runCatching { reg.unlockRoles() }
            releaseWakeLock()
            SessionHub.changed()
        }
    }

    private fun createAudioRouter(sampleRate: Int, hasRxBSource: Boolean): DualAudioPlaybackRouter {
        val tStartMs = System.currentTimeMillis()
        val initial = SessionHub.listeningMode
        val stereo = runCatching {
            AndroidStereoAudioSink(sampleRate, initialSilent = initial.isSilent) { dev ->
                SessionHub.updateOutputDevice(dev)
            }.also { sink ->
                sink.volume = SessionHub.volume
                val cur = sink.currentDevice()
                if (cur != AudioOutputDeviceInfo.UNKNOWN) SessionHub.updateOutputDevice(cur)
            }
        }.getOrNull()
        return DualAudioPlaybackRouter(
            output = stereo,
            initialMode = initial,
            hasRxBSource = hasRxBSource,
            elapsedMsProvider = { maxOf(0L, System.currentTimeMillis() - tStartMs) },
        ).also { SessionHub.audioRouter = it }
    }

    /** M2: RX-A sweeps and plays FM audio, RX-B observes a fixed frequency (no retune of RX-B, ever) */
    private fun runM2(cfg: M2Config, drivers: Map<String, ReceiverDriver>, dir: org.deltabox.android.record.SessionDir,
                      meta: Map<String, Any?>, pf: org.deltabox.android.record.PreflightResult) {
        val router = createAudioRouter(FmDemod(inRate = cfg.rate).audioRate, hasRxBSource = false)
        val out = router.output
        val s = M2Session(cfg, drivers.getValue("RX-A"), drivers.getValue("RX-B"), dir,
            meta + mapOf("audio_output" to if (out != null) "AudioTrack ${out.sampleRate} Hz stereo float (mode=${router.initialMode.name})" else "unavailable"),
            pf, router.rxASink, onProgress = { live ->
                SessionHub.reportLive(live, "M2 running: tuned RX-A ${(live["rx_a_hz"] as Int?)?.let { "%.1f MHz".format(it / 1e6) } ?: "UNKNOWN"}")
            })
        SessionHub.runningM2 = s
        if (SessionHub.registry.lostRoles().isNotEmpty()) s.requestStop("receiver lost before start: ${SessionHub.registry.lostRoles()}")
        SessionHub.setPhase(SessionPhase.RUNNING)
        val m = s.run()
        SessionHub.lastResult = m
        SessionHub.setPhase(SessionPhase.fromManifestStatus(m["status"]),
            "M2 finished: ${m["status"]} ${m["incomplete_reasons"]} degradations ${m["degradations"]} seal ${(m["seal_sha256"] as String?)?.take(12)}")
        android.util.Log.i("DeltaBoxM2", "session ${m["run_id"]} ${m["status"]} seal ${m["seal_sha256"]}")
    }

    /** M2.1: as M2, with one clock, native DSP (device preflight passed), instrumented retunes and a 200 ms dwell */
    private fun runM21(cfg: M21Config, drivers: Map<String, ReceiverDriver>, dir: org.deltabox.android.record.SessionDir,
                       meta: Map<String, Any?>, pf: org.deltabox.android.record.PreflightResult, dsp: DspPreflight,
                       protocol: ProtocolDeclaration?) {
        val label = protocol?.id ?: "M2.1"
        val rx = drivers.mapValues { (_, d) -> NativeM21Receiver(d as NativeReceiverDriver) }
        val fmRate = org.deltabox.android.m2.FmDemod(inRate = cfg.rate).audioRate
        val router = createAudioRouter(fmRate, hasRxBSource = false)
        val out = router.output
        val runtime = mapOf("debuggable" to ((applicationInfo.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0),
            "vm" to "${System.getProperty("java.vm.name")} ${System.getProperty("java.vm.version")}",
            "dalvik.vm.usejit" to getprop("dalvik.vm.usejit"), "dsp_version" to NativeDsp.nativeVersion(),
            "note" to "DSP hot paths run natively; the Kotlin runtime mode no longer limits them")
        val s = M21Session(cfg, rx.getValue("RX-A"), rx.getValue("RX-B"), dir,
            meta + mapOf("audio_output" to if (out != null) "AudioTrack ${out.sampleRate} Hz stereo float (mode=${router.initialMode.name})" else "unavailable",
                         "runtime" to runtime),
            pf, router.rxASink, dsp, DspEngines.NATIVE, protocol = protocol, onProgress = { live ->
                SessionHub.reportLive(live, "$label running: tuned RX-A ${(live["rx_a_hz"] as Int?)?.let { "%.1f MHz".format(it / 1e6) } ?: "UNKNOWN"}")
            })
        SessionHub.runningM21 = s
        if (SessionHub.registry.lostRoles().isNotEmpty()) s.requestStop("receiver lost before start: ${SessionHub.registry.lostRoles()}")
        SessionHub.setPhase(SessionPhase.RUNNING)
        val m = s.run()
        SessionHub.lastResult = m
        SessionHub.setPhase(SessionPhase.fromManifestStatus(m["status"]),
            "$label finished: ${m["status"]} ${m["incomplete_reasons"]} degradations ${m["degradations"]} seal ${(m["seal_sha256"] as String?)?.take(12)}")
        android.util.Log.i("DeltaBoxM21", "session ${m["run_id"]} ${m["status"]} seal ${m["seal_sha256"]}")
    }

    private fun createResourceMonitor(dir: org.deltabox.android.record.SessionDir): org.deltabox.android.m3.SessionResourceMonitor {
        val pm = getSystemService(PowerManager::class.java)
        return org.deltabox.android.m3.SessionResourceMonitor(
            storageMonitored = true,
            freeBytesProbe = { runCatching { dir.capacityOf(org.deltabox.android.record.PreflightResult.FILE).stat?.availableBytes }.getOrNull() },
            thermalProbe = { runCatching { pm?.currentThermalStatus }.getOrNull() },
            batteryProbe = {
                runCatching {
                    val b = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
                    val lvl = b?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
                    val plugged = (b?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
                    if (lvl in 0..100) lvl to plugged else null
                }.getOrNull()
            },
        )
    }

    /** Mode 1: synchronised dual sweep -- both receivers follow one plan; Phase 4D selectable live audio routing */
    private fun runM3(cfg: DualConfig, drivers: Map<String, ReceiverDriver>, dir: org.deltabox.android.record.SessionDir,
                      meta: Map<String, Any?>, pf: org.deltabox.android.record.PreflightResult, dsp: DspPreflight,
                      analysis: org.deltabox.android.m4.M4Analysis? = null,
                      protocolOverride: org.deltabox.android.m3.DualProtocol? = null,
                      recordStandaloneAudio: Boolean = false,
                      recordDualAudio: Boolean = false,
                      chunkLongVadSlots: Boolean = false,
                      extraManifestProvider: (Map<String, Any?>) -> Map<String, Any?> = { emptyMap() },
                      besAcquisitionConfig: org.deltabox.android.m4.BesAcquisitionConfig? = null,
                      resourceMonitor: org.deltabox.android.m3.SessionResourceMonitor? = null) {
        val rx = drivers.mapValues { (_, d) -> NativeM21Receiver(d as NativeReceiverDriver) }
        val dualAudioActive = recordDualAudio && (analysis != null || recordStandaloneAudio)
        val router = createAudioRouter(FmDemod(inRate = cfg.base.rate).audioRate, hasRxBSource = dualAudioActive)
        val out = router.output
        val runtime = mapOf("debuggable" to ((applicationInfo.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0),
            "vm" to "${System.getProperty("java.vm.name")} ${System.getProperty("java.vm.version")}",
            "dalvik.vm.usejit" to getprop("dalvik.vm.usejit"), "dsp_version" to NativeDsp.nativeVersion())
        val profile = if (besAcquisitionConfig == null) null else runCatching {
            BesDiagnostics(clock = android.os.SystemClock::elapsedRealtimeNanos)
        }.getOrNull()
        val env = runCatching { EnvironmentRecorder(this, diagnostics = profile).start() }.getOrNull()
        profile?.samplerAvailable = env != null
        val r1Shadow = runCatching {
            org.deltabox.android.r1.R1Flags(org.deltabox.android.r1.R1SharedPrefsFlagStore(this)).shadowEnabled()
        }.getOrDefault(false)
        val effectiveProtocol = protocolOverride ?: if (analysis != null) org.deltabox.android.m4.M4Protocol else org.deltabox.android.m3.M3Protocol
        val s = DualSweepSession(cfg, rx.getValue("RX-A"), rx.getValue("RX-B"), dir,
            meta + mapOf("audio_output" to if (out != null) "AudioTrack ${out.sampleRate} Hz stereo float (selectable routing; initial=${router.initialMode.name})" else "unavailable",
                         "runtime" to runtime),
            pf, router.rxASink, dsp, DspEngines.NATIVE,
            protocol = effectiveProtocol,
            analysis = analysis, onProgress = { live ->
                val elapsedSec = ((live["elapsed_ms"] as? Number)?.toDouble() ?: 0.0) / 1000.0
                val isCont = besAcquisitionConfig?.durationMode == org.deltabox.android.m4.BesDurationMode.CONTINUOUS
                val totalSec = ((live["planned_duration_ms"] as? Number)?.toDouble() ?: (cfg.base.streamMs.toDouble())) / 1000.0
                val progressLabel = if (isCont) {
                    "${effectiveProtocol.ID} continuous (%.1f s): sweep #${live["current_sweep"] ?: 1}".format(elapsedSec)
                } else {
                    "${effectiveProtocol.ID} running (%.1f/%.0f s): tuned RX-A %s MHz, RX-B %s MHz".format(
                        elapsedSec, totalSec,
                        (live["rx_a_hz"] as Int?)?.let { "%.3f".format(it / 1e6) } ?: "?",
                        (live["rx_b_hz"] as Int?)?.let { "%.3f".format(it / 1e6) } ?: "?")
                }
                SessionHub.reportLive(live, progressLabel)
                if (besAcquisitionConfig != null) {
                    val fmt = org.deltabox.android.m4.BesLiveProgressFormatter.format(
                        live, (live["free_bytes"] as? Number)?.toLong() ?: SessionHub.verifiedSnapshot()?.decision?.capacity?.freeBytes
                    )
                    updateForegroundNotification(fmt.notificationTitle, fmt.notificationText)
                } else {
                    updateForegroundNotification(
                        "DeltaBox ${effectiveProtocol.ID} — Recording",
                        "Elapsed ${org.deltabox.android.m4.BesAcquisitionConfig.formatHms(elapsedSec.toInt())} • ${router.mode.badgeLabel}",
                    )
                }
            }, environment = { env?.finish() ?: mapOf("error" to "environment recorder unavailable") },
            r1ShadowEnabled = r1Shadow,
            recordStandaloneAudio = recordStandaloneAudio,
            recordDualAudio = recordDualAudio,
            audioRouter = router,
            onMarkWriterError = { err -> SessionHub.onMarkWriterFailed(err) },
            vadEngine = org.deltabox.android.m4.VadEngines.NATIVE,
            chunkLongVadSlots = chunkLongVadSlots,
            extraManifestProvider = extraManifestProvider,
            besAcquisitionConfig = besAcquisitionConfig,
            resourceMonitor = resourceMonitor,
            onPhase = { p ->
                when (p) {
                    "RUNNING" -> SessionHub.setPhase(SessionPhase.RUNNING)
                    "STOPPING" -> {
                        SessionHub.setPhase(SessionPhase.STOPPING, "${effectiveProtocol.ID} stopping: draining streams…")
                        updateForegroundNotification("DeltaBox ${effectiveProtocol.ID} — Stopping", "Draining streams…", force = true, showStop = false)
                    }
                    "FINALIZING" -> {
                        SessionHub.setPhase(SessionPhase.FINALIZING, "${effectiveProtocol.ID} finalizing: sealing evidence & post-acquisition analysis…")
                        updateForegroundNotification("DeltaBox ${effectiveProtocol.ID} — Finalizing", "Sealing evidence & analysis…", force = true, showStop = false)
                    }
                }
            })
        SessionHub.activeSessionId = meta["run_id"]?.toString()
        SessionHub.runningM3 = s
        if (SessionHub.registry.lostRoles().isNotEmpty()) s.requestStop("receiver lost before start: ${SessionHub.registry.lostRoles()}")
        if (profile != null) BesDiagnostics.current.set(profile)
        try {
            val m = s.run()
            SessionHub.lastResult = m
            SessionHub.onSessionFinalized(
                sessionId = m["run_id"]?.toString(),
                status = m["status"]?.toString() ?: "UNKNOWN",
                sealSha256 = m["seal_sha256"] as? String,
                operatorMarksManifest = m["operator_marks"] as? Map<*, *>,
            )
            val gateSummary = if (analysis?.purpose == org.deltabox.android.m4.Purpose.BASELINE)
                BesDiagnostics.timed(Stage.REGISTRY) { SessionHub.considerBaseline(m, analysis) } else null
            profile?.registryResult = gateSummary?.take(512)
            profile?.mark("registry_returned")
            val d = m["dual"] as? Map<*, *>
            val summaryLine = "${effectiveProtocol.ID} acquisition ${m["status"]} ${m["incomplete_reasons"]} shared ${d?.get("shared_valid_slots")}/" +
                "${d?.get("slots_analysed")} seal ${(m["seal_sha256"] as String?)?.take(12)}"
            (m["analysis"] as? Map<*, *>)?.let { an -> SessionHub.lastAnalysis = an }
            val fullStatus = buildString {
                append(summaryLine)
                if (gateSummary != null) {
                    append("; ")
                    append(gateSummary)
                } else {
                    (m["analysis"] as? Map<*, *>)?.let { an ->
                        append("; analysis ${an["purpose"]}: ")
                        append((an["vpr"] ?: an["baseline"] ?: an["error"]).toString().take(300))
                    }
                }
            }
            SessionHub.setPhase(SessionPhase.fromManifestStatus(m["status"]), fullStatus)
            android.util.Log.i("DeltaBoxM3", "session ${m["run_id"]} ${m["status"]} seal ${m["seal_sha256"]}")
            profile?.mark("application_finalized")
            profile?.complete = true
        } finally {
            BesDiagnostics.current.remove()
            if (profile != null) runCatching {
                profile.queues = null
                env?.stopSampler()
                env?.sampleDiagnostics()
                profile.publish(filesDir, meta.getValue("run_id").toString())
            }.onFailure { android.util.Log.w("DeltaBoxM3", "Diagnostic receipt unavailable", it) }
        }
    }

    /** a read-only system property, bounded to 2 s; null when unavailable */
    private fun getprop(name: String): String? = runCatching {
        val p = ProcessBuilder("getprop", name).redirectErrorStream(true).start()
        if (!p.waitFor(2, java.util.concurrent.TimeUnit.SECONDS)) { p.destroy(); null }
        else p.inputStream.bufferedReader().readText().trim()
    }.getOrNull()

    companion object {
        const val CHANNEL = "deltabox_session"
        const val EXTRA_MODE = "org.deltabox.android.extra.MODE"
        const val EXTRA_FIXED_HZ = "org.deltabox.android.extra.FIXED_HZ"
        // 010W DIAG-W1 (isolated diagnostic; never selected by Mode 1, BES or VPR)
        const val MODE_DIAG_W1 = "diagw1"
        const val EXTRA_DIAG_VARIANT = "org.deltabox.android.extra.DIAG_VARIANT"
        const val EXTRA_DIAG_LABEL_A = "org.deltabox.android.extra.DIAG_LABEL_A"
        const val EXTRA_DIAG_LABEL_B = "org.deltabox.android.extra.DIAG_LABEL_B"
        const val EXTRA_DIAG_THERMAL = "org.deltabox.android.extra.DIAG_THERMAL"
        const val EXTRA_DIAG_DEVICE_A = "org.deltabox.android.extra.DIAG_DEVICE_A"
        const val EXTRA_DIAG_DEVICE_B = "org.deltabox.android.extra.DIAG_DEVICE_B"
        // Phase 2 SB-DS1: standalone configurable spirit-box dual sweep (no BES baseline required)
        const val MODE_SPIRIT_BOX = "spiritbox"
        const val EXTRA_SB_CONFIG_JSON = "org.deltabox.android.extra.SB_CONFIG_JSON"
        // Phase 4F.1: confirmed VPR baseline identity pinning (prevents confirmation-to-start baseline drift)
        const val EXTRA_VPR_EXPECTED_BASELINE_ID = "org.deltabox.android.extra.VPR_EXPECTED_BASELINE_ID"
        const val EXTRA_VPR_EXPECTED_BASELINE_SHA = "org.deltabox.android.extra.VPR_EXPECTED_BASELINE_SHA"
        // Phase 4F.3: Extended BES configuration & token-scoped notification safe-Stop action
        const val EXTRA_BES_CONFIG_JSON = "org.deltabox.android.extra.BES_CONFIG_JSON"
        const val ACTION_STOP_FROM_NOTIFICATION = "org.deltabox.android.action.STOP_SESSION"
        const val EXTRA_STOP_SESSION_TOKEN = "org.deltabox.android.extra.STOP_SESSION_TOKEN"
    }
}
