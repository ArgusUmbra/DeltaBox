package org.deltabox.android.m4

import org.deltabox.android.m3.DualConfig
import java.util.concurrent.Callable
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong

/** Lifecycle state of asynchronous BaselineRegistry operations. */
enum class BaselineOpKind {
    IDLE,
    INITIALIZING,
    REFRESHING,
    INSPECTING,
    ACTIVATING,
    REJECTING,
    CONSIDERING,
}

/**
 * Durable outcome of the most recent baseline registry mutation or initialization.
 * Explicitly distinguishes [BaselinePersistenceStatus.REFUSED], [BaselinePersistenceStatus.COMMITTED],
 * [BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING], [BaselinePersistenceStatus.FAILED_UNCOMMITTED],
 * and [BaselinePersistenceStatus.INDETERMINATE].
 */
data class BaselineOpOutcome(
    val kind: BaselineOpKind,
    val persistenceStatus: BaselinePersistenceStatus,
    val success: Boolean,
    val baselineId: String?,
    val sha256: String?,
    val message: String,
    val reasons: List<String> = emptyList(),
    val warnings: List<String> = emptyList(),
    val txId: String? = null,
    val verifiedActiveSha: String? = null,
    val atMs: Long = System.currentTimeMillis(),
)

/**
 * Immutable snapshot of BaselineRegistry state published strictly in monotonic [stateVersion] order.
 * Clearly separates the active calibration model ([activeEntry]/[activeModel]/[activeSha]) from the model selected
 * for read-only inspection ([inspectedEntry]/[inspectedModelResult]/[inspectedKey]), and surfaces recovery or
 * audit-integrity issues explicitly so UI and acquisition gates fail closed on unresolved uncertainty.
 */
data class BaselineRegistrySnapshot(
    val initialized: Boolean = false,
    val stateVersion: Long = 0L,
    val activeUse: BaselineUse = BaselineUse.Refused("baseline registry loading…"),
    val activeEntry: Map<String, Any?>? = null,
    val activeModel: Map<String, Any?>? = null,
    val activeSha: String? = null,
    val pendingCandidate: Map<String, Any?>? = null,
    val pendingCandidateModel: Map<String, Any?>? = null,
    val latestOutcome: Map<String, Any?>? = null,
    val entries: List<Map<String, Any?>> = emptyList(),
    val events: List<Map<String, Any?>> = emptyList(),
    val inspectedIndex: Int? = null,
    val inspectedKey: String? = null,
    val inspectedEntry: Map<String, Any?>? = null,
    val inspectedModelResult: ModelLoadResult? = null,
    val opKind: BaselineOpKind = BaselineOpKind.IDLE,
    val mutationInFlight: Boolean = false,
    val lastOutcome: BaselineOpOutcome? = null,
    val lastError: String? = null,
    val recoveryReport: RegistryRecoveryReport? = null,
    val auditIntegrityWarnings: List<String> = emptyList(),
    val unresolvedIssueDetail: String? = null,
) {
    val activeUsableModel: Map<String, Any?>?
        get() = (activeUse as? BaselineUse.Usable)?.model

    val activeUsableSha: String?
        get() = (activeUse as? BaselineUse.Usable)?.sha256

    val activeProblem: String?
        get() = (activeUse as? BaselineUse.Refused)?.reason

    val inspectedVerifiedModel: Map<String, Any?>?
        get() = (inspectedModelResult as? ModelLoadResult.Verified)?.model

    val hasUnresolvedPersistenceIssue: Boolean
        get() = !unresolvedIssueDetail.isNullOrBlank()
}

/**
 * Serialized, off-main-thread coordinator for [BaselineRegistry] backed by [OperationAdmissionGate].
 *
 * Guarantees:
 * - All disk reads, startup transaction recovery, JSON parsing, SHA-256 verification, and journaled mutations execute
 *   on a single serialized worker thread, never on the Android main thread.
 * - Operator mutations (`activateCandidateAsync`, `rejectCandidateAsync`) acquire an atomic [AdmissionLease] from
 *   [admissionGate], making them strictly mutually exclusive with acquisitions and with each other.
 * - Mutation leases stay held until the authoritative post-mutation disk snapshot has been published, and are always
 *   released in a `finally` block (including when `executor.execute` throws).
 * - All [onSnapshot] deliveries are serialized under [publishLock] with strictly monotonic [BaselineRegistrySnapshot.stateVersion],
 *   so out-of-order thread delivery can never regress snapshot state.
 * - `inspectEntryAsync` and `refreshAsync` never overwrite `opKind` while a mutation lease is active, and `refreshAsync`
 *   reads the latest `inspectedIndex` inside the worker thread rather than capturing a stale value at enqueue time.
 * - Process-wide [onOutcome] reporting runs unconditionally on durable completion (surviving Activity destruction/rotation),
 *   separate from Activity-scoped per-call `onComplete` callbacks gated by [invalidatePendingCallbacks].
 */
class AsyncBaselineRegistryController(
    private val registry: BaselineRegistry,
    val admissionGate: OperationAdmissionGate = OperationAdmissionGate(),
    private val executor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "dbx-baseline-reg").apply { isDaemon = true }
    },
    private val nowMs: () -> Long = System::currentTimeMillis,
    private val onSnapshot: (BaselineRegistrySnapshot) -> Unit = {},
    private val onOutcome: (BaselineOpOutcome) -> Unit = {},
) {
    private val publishLock = Any()
    private val stateVersion = AtomicLong(0L)
    private val readGen = AtomicLong(0L)
    private val inspectGen = AtomicLong(0L)
    private val callbackEpoch = AtomicLong(0L)

    @Volatile
    private var lastCfg: DualConfig? = null

    @Volatile
    private var lastSetupLabel: String = ""

    @Volatile
    var snapshot: BaselineRegistrySnapshot = BaselineRegistrySnapshot()
        private set

    fun entryKey(index: Int, entry: Map<String, Any?>): String {
        val id = entry["baseline_id"]?.toString().orEmpty()
        val sha = entry["sha256"]?.toString().orEmpty()
        return "$index:$id:$sha"
    }

    /**
     * Lock-free, non-blocking check returning a non-null reason if unresolved recovery/persistence uncertainty
     * currently blocks mutations or acquisition starts. Never acquires `BaselineRegistry`'s disk I/O lock or
     * touches the filesystem on the calling (UI) thread.
     */
    fun unresolvedBlockReason(): String? =
        registry.blockedReason() ?: snapshot.unresolvedIssueDetail

    /**
     * Invalidates pending per-call Activity UI callbacks (e.g., Activity destroy/recreation) without interrupting
     * durable writes, releasing admission leases prematurely, or suppressing process-wide [onSnapshot]/[onOutcome].
     */
    fun invalidatePendingCallbacks(): Long = callbackEpoch.incrementAndGet()

    /**
     * Initializes the registry off the main thread:
     * 1. Runs idempotent startup transaction recovery ([BaselineRegistry.recoverIfNeeded]) BEFORE any mutation.
     * 2. If recovery is clean/reconciled, runs legacy migration & old-gate requalification.
     * 3. Loads the authoritative disk snapshot (preserving any recovery block or audit integrity warnings).
     */
    fun initializeAsync(
        cfg: DualConfig,
        setupLabel: String,
        onDemoted: ((List<Map<String, Any?>>) -> Unit)? = null,
        onComplete: ((BaselineRegistrySnapshot) -> Unit)? = null,
    ) {
        lastCfg = cfg
        lastSetupLabel = setupLabel
        val cbEpoch = callbackEpoch.get()
        val myReadGen = readGen.incrementAndGet()
        publishProgress(BaselineOpKind.INITIALIZING)
        try {
            executor.execute {
                val recovery = registry.recoverIfNeeded()
                if (recovery.isBlocked) {
                    val outcome = BaselineOpOutcome(
                        kind = BaselineOpKind.INITIALIZING,
                        persistenceStatus = BaselinePersistenceStatus.INDETERMINATE,
                        success = false,
                        baselineId = null,
                        sha256 = null,
                        message = "baseline registry recovery blocked: ${recovery.blockingReason ?: recovery.message}",
                        reasons = listOf(recovery.blockingReason ?: recovery.message),
                        warnings = recovery.auditIntegrityWarnings,
                        txId = recovery.txId,
                        atMs = nowMs(),
                    )
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = null,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = admissionGate.isRegistryMutationActive,
                        outcome = outcome,
                        error = outcome.message,
                        recoveryReport = recovery,
                    )
                    publishFinal(snap, outcome, cbEpoch) { onComplete?.invoke(snap) }
                    return@execute
                }

                val demoted = try {
                    registry.migrateLegacy()
                    registry.requalify()
                } catch (e: Throwable) {
                    val err = "baseline registry initialization failed: ${e.message ?: e}"
                    val outcome = BaselineOpOutcome(
                        kind = BaselineOpKind.INITIALIZING,
                        persistenceStatus = BaselinePersistenceStatus.INDETERMINATE,
                        success = false,
                        baselineId = null,
                        sha256 = null,
                        message = err,
                        reasons = listOf(err),
                        warnings = recovery.auditIntegrityWarnings,
                        atMs = nowMs(),
                    )
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = null,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = admissionGate.isRegistryMutationActive,
                        outcome = outcome,
                        error = err,
                        recoveryReport = recovery,
                    )
                    publishFinal(snap, outcome, cbEpoch) { onComplete?.invoke(snap) }
                    return@execute
                }
                if (demoted.isNotEmpty() && callbackEpoch.get() == cbEpoch) {
                    onDemoted?.invoke(demoted)
                }
                if (readGen.get() != myReadGen) return@execute
                val initMsg = when (recovery.status) {
                    RecoveryStatus.RECOVERED_COMMITTED -> recovery.message
                    RecoveryStatus.RECOVERED_ROLLED_BACK -> recovery.message
                    else -> "baseline registry loaded"
                }
                val outcome = BaselineOpOutcome(
                    kind = BaselineOpKind.INITIALIZING,
                    persistenceStatus = BaselinePersistenceStatus.COMMITTED,
                    success = true,
                    baselineId = null,
                    sha256 = null,
                    message = initMsg,
                    warnings = recovery.auditIntegrityWarnings,
                    txId = recovery.txId,
                    atMs = nowMs(),
                )
                val snap = buildSnapshotFromDisk(
                    cfg = cfg,
                    setupLabel = setupLabel,
                    preferredInspectIndex = null,
                    opKind = BaselineOpKind.IDLE,
                    mutationInFlightNow = admissionGate.isRegistryMutationActive,
                    outcome = outcome,
                    error = null,
                    recoveryReport = recovery,
                )
                publishFinal(snap, outcome, cbEpoch) { onComplete?.invoke(snap) }
            }
        } catch (submitErr: Throwable) {
            val err = "baseline registry initialization dispatch failed: ${submitErr.message ?: submitErr}"
            val outcome = BaselineOpOutcome(
                kind = BaselineOpKind.INITIALIZING,
                persistenceStatus = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                success = false,
                baselineId = null,
                sha256 = null,
                message = err,
                reasons = listOf(err),
                atMs = nowMs(),
            )
            val snap = synchronized(publishLock) {
                snapshot.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    opKind = if (admissionGate.isRegistryMutationActive) snapshot.opKind else BaselineOpKind.IDLE,
                    lastOutcome = outcome,
                    lastError = err,
                ).also {
                    snapshot = it
                    onSnapshot(it)
                }
            }
            onOutcome(outcome)
            if (callbackEpoch.get() == cbEpoch) onComplete?.invoke(snap)
        }
    }

    /** Re-evaluates active usability, pending candidates, and historical entries off the main thread. */
    fun refreshAsync(
        cfg: DualConfig,
        setupLabel: String,
        onComplete: ((BaselineRegistrySnapshot) -> Unit)? = null,
    ) {
        lastCfg = cfg
        lastSetupLabel = setupLabel
        val cbEpoch = callbackEpoch.get()
        val myReadGen = readGen.incrementAndGet()
        publishProgress(BaselineOpKind.REFRESHING)
        try {
            executor.execute {
                if (readGen.get() != myReadGen) return@execute
                // Read inspectedIndex INSIDE the serialized worker so a newer inspectEntryAsync is never reverted!
                val latestInspected = snapshot.inspectedIndex
                val snap = buildSnapshotFromDisk(
                    cfg = cfg,
                    setupLabel = setupLabel,
                    preferredInspectIndex = latestInspected,
                    opKind = if (admissionGate.isRegistryMutationActive) snapshot.opKind else BaselineOpKind.IDLE,
                    mutationInFlightNow = admissionGate.isRegistryMutationActive,
                    outcome = snapshot.lastOutcome,
                    error = snapshot.lastError,
                    recoveryReport = snapshot.recoveryReport,
                )
                if (readGen.get() != myReadGen) return@execute
                publishSnapshotOnly(snap, cbEpoch, onComplete)
            }
        } catch (_: Throwable) {
            publishIdleIfNotMutating()
        }
    }

    /**
     * Read-only selection of any historical registry entry for inspection in Baseline Lab.
     * NEVER activates or modifies any baseline. Discards stale completions when a newer selection arrives,
     * and never overwrites `opKind` while a registry mutation lease is held.
     */
    fun inspectEntryAsync(
        entryIndex: Int,
        cfg: DualConfig? = lastCfg,
        setupLabel: String = lastSetupLabel,
        onComplete: ((BaselineRegistrySnapshot) -> Unit)? = null,
    ) {
        val cbEpoch = callbackEpoch.get()
        val myInspectGen = inspectGen.incrementAndGet()
        publishProgress(BaselineOpKind.INSPECTING)
        try {
            executor.execute {
                if (inspectGen.get() != myInspectGen) return@execute
                val cur = snapshot
                val entries = cur.entries.ifEmpty { runCatching { registry.entries() }.getOrDefault(emptyList()) }
                val chosenIdx = entryIndex.takeIf { it in entries.indices }
                val chosenEntry = chosenIdx?.let { entries[it] }
                val sha = chosenEntry?.get("sha256") as? String
                val modelResult = if (chosenEntry != null) registry.inspectModel(sha) else null
                if (inspectGen.get() != myInspectGen) return@execute
                val updated = synchronized(publishLock) {
                    val latest = snapshot
                    val mutating = admissionGate.isRegistryMutationActive
                    latest.copy(
                        stateVersion = stateVersion.incrementAndGet(),
                        entries = entries,
                        inspectedIndex = chosenIdx,
                        inspectedKey = if (chosenIdx != null && chosenEntry != null) entryKey(chosenIdx, chosenEntry) else null,
                        inspectedEntry = chosenEntry,
                        inspectedModelResult = modelResult,
                        opKind = if (mutating) latest.opKind else BaselineOpKind.IDLE,
                        mutationInFlight = mutating,
                    ).also {
                        snapshot = it
                        onSnapshot(it)
                    }
                }
                if (callbackEpoch.get() == cbEpoch) {
                    onComplete?.invoke(updated)
                }
            }
        } catch (_: Throwable) {
            publishIdleIfNotMutating()
        }
    }

    /**
     * Explicit operator activation of a pending CANDIDATE baseline off the main thread.
     *
     * Atomically reserves [admissionGate] (mutually exclusive with acquisitions and concurrent mutations).
     * Holds the lease until durable persistence AND authoritative disk snapshot publication complete.
     * Safely releases the lease if executor submission fails.
     */
    fun activateCandidateAsync(
        baselineId: String?,
        sha: String?,
        by: String,
        note: String? = null,
        cfg: DualConfig,
        setupLabel: String,
        onComplete: ((BaselineOpOutcome, BaselineRegistrySnapshot) -> Unit)? = null,
    ): Boolean {
        val cbEpoch = callbackEpoch.get()
        val admission = admissionGate.tryAcquireForRegistryMutation(
            label = "activate:$baselineId",
            registryBlockedReason = unresolvedBlockReason(),
        )
        if (admission is AdmissionResult.Denied) {
            val refused = BaselineOpOutcome(
                kind = BaselineOpKind.ACTIVATING,
                persistenceStatus = BaselinePersistenceStatus.REFUSED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = admission.reason,
                reasons = listOf(admission.reason),
                verifiedActiveSha = snapshot.activeSha,
                atMs = nowMs(),
            )
            val snap = synchronized(publishLock) {
                snapshot.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    lastOutcome = refused,
                    lastError = refused.message,
                ).also {
                    snapshot = it
                    onSnapshot(it)
                }
            }
            onOutcome(refused)
            if (callbackEpoch.get() == cbEpoch) onComplete?.invoke(refused, snap)
            return false
        }
        val lease = (admission as AdmissionResult.Granted).lease
        lastCfg = cfg
        lastSetupLabel = setupLabel
        readGen.incrementAndGet()
        publishProgress(BaselineOpKind.ACTIVATING, forceMutationFlag = true)

        try {
            executor.execute {
                var publishedSnap: BaselineRegistrySnapshot? = null
                var finalOutcome: BaselineOpOutcome? = null
                try {
                    val res = registry.activateCandidateDetailed(
                        baselineId = baselineId,
                        sha = sha,
                        by = by,
                        note = note,
                        cfg = cfg,
                        setupLabel = setupLabel,
                    )
                    val entriesNow = runCatching { registry.entries() }.getOrDefault(emptyList())
                    val focusIdx = if (res.status == BaselinePersistenceStatus.COMMITTED || res.status == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING) {
                        entriesNow.indexOfLast { it["baseline_id"] == baselineId && it["sha256"] == sha }
                            .takeIf { it >= 0 } ?: snapshot.inspectedIndex
                    } else snapshot.inspectedIndex

                    val outcome = toOutcome(BaselineOpKind.ACTIVATING, baselineId, sha, by, res)
                    val errMsg = when (res.status) {
                        BaselinePersistenceStatus.COMMITTED -> null
                        BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING -> outcome.message
                        BaselinePersistenceStatus.REFUSED -> outcome.message
                        BaselinePersistenceStatus.FAILED_UNCOMMITTED -> outcome.message
                        BaselinePersistenceStatus.INDETERMINATE -> outcome.message
                    }
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = focusIdx,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = false,
                        outcome = outcome,
                        error = errMsg,
                        recoveryReport = registry.recoveryReport(),
                    )
                    synchronized(publishLock) {
                        snapshot = snap
                        onSnapshot(snap)
                    }
                    publishedSnap = snap
                    finalOutcome = outcome
                } catch (e: Throwable) {
                    val msg = "unexpected error during activation of $baselineId: ${e.message ?: e}"
                    val outcome = BaselineOpOutcome(
                        kind = BaselineOpKind.ACTIVATING,
                        persistenceStatus = BaselinePersistenceStatus.INDETERMINATE,
                        success = false,
                        baselineId = baselineId,
                        sha256 = sha,
                        message = msg,
                        reasons = listOf(msg),
                        verifiedActiveSha = runCatching { registry.activeSha() }.getOrNull(),
                        atMs = nowMs(),
                    )
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = snapshot.inspectedIndex,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = false,
                        outcome = outcome,
                        error = msg,
                        recoveryReport = registry.recoveryReport(),
                    )
                    synchronized(publishLock) {
                        snapshot = snap
                        onSnapshot(snap)
                    }
                    publishedSnap = snap
                    finalOutcome = outcome
                } finally {
                    // Lease is released ONLY AFTER authoritative post-mutation snapshot publication completes!
                    admissionGate.release(lease)
                }
                val out = finalOutcome!!
                val snap = publishedSnap!!
                onOutcome(out)
                if (callbackEpoch.get() == cbEpoch) {
                    onComplete?.invoke(out, snap)
                }
            }
            return true
        } catch (submitErr: Throwable) {
            admissionGate.release(lease)
            val msg = "baseline $baselineId activation dispatch failed (uncommitted): ${submitErr.message ?: submitErr}"
            val out = BaselineOpOutcome(
                kind = BaselineOpKind.ACTIVATING,
                persistenceStatus = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = msg,
                reasons = listOf(msg),
                verifiedActiveSha = snapshot.activeSha,
                atMs = nowMs(),
            )
            val snap = synchronized(publishLock) {
                snapshot.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    opKind = BaselineOpKind.IDLE,
                    mutationInFlight = false,
                    lastOutcome = out,
                    lastError = msg,
                ).also {
                    snapshot = it
                    onSnapshot(it)
                }
            }
            onOutcome(out)
            if (callbackEpoch.get() == cbEpoch) onComplete?.invoke(out, snap)
            return false
        }
    }

    /**
     * Explicit operator rejection of a pending CANDIDATE baseline off the main thread.
     * Uses the same atomic [admissionGate] reservation and durable publication semantics as activation.
     */
    fun rejectCandidateAsync(
        baselineId: String?,
        sha: String?,
        reason: String,
        by: String,
        cfg: DualConfig,
        setupLabel: String,
        onComplete: ((BaselineOpOutcome, BaselineRegistrySnapshot) -> Unit)? = null,
    ): Boolean {
        val cbEpoch = callbackEpoch.get()
        val admission = admissionGate.tryAcquireForRegistryMutation(
            label = "reject:$baselineId",
            registryBlockedReason = unresolvedBlockReason(),
        )
        if (admission is AdmissionResult.Denied) {
            val refused = BaselineOpOutcome(
                kind = BaselineOpKind.REJECTING,
                persistenceStatus = BaselinePersistenceStatus.REFUSED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = admission.reason,
                reasons = listOf(admission.reason),
                verifiedActiveSha = snapshot.activeSha,
                atMs = nowMs(),
            )
            val snap = synchronized(publishLock) {
                snapshot.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    lastOutcome = refused,
                    lastError = refused.message,
                ).also {
                    snapshot = it
                    onSnapshot(it)
                }
            }
            onOutcome(refused)
            if (callbackEpoch.get() == cbEpoch) onComplete?.invoke(refused, snap)
            return false
        }
        val lease = (admission as AdmissionResult.Granted).lease
        lastCfg = cfg
        lastSetupLabel = setupLabel
        readGen.incrementAndGet()
        publishProgress(BaselineOpKind.REJECTING, forceMutationFlag = true)

        try {
            executor.execute {
                var publishedSnap: BaselineRegistrySnapshot? = null
                var finalOutcome: BaselineOpOutcome? = null
                try {
                    val res = registry.rejectCandidateDetailed(
                        baselineId = baselineId,
                        sha = sha,
                        reason = reason,
                        by = by,
                    )
                    val entriesNow = runCatching { registry.entries() }.getOrDefault(emptyList())
                    val focusIdx = if (res.status == BaselinePersistenceStatus.COMMITTED || res.status == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING) {
                        entriesNow.indexOfLast { it["baseline_id"] == baselineId && it["sha256"] == sha }
                            .takeIf { it >= 0 } ?: snapshot.inspectedIndex
                    } else snapshot.inspectedIndex

                    val outcome = toOutcome(BaselineOpKind.REJECTING, baselineId, sha, by, res, rejectReason = reason)
                    val errMsg = if (res.status == BaselinePersistenceStatus.COMMITTED) null else outcome.message
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = focusIdx,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = false,
                        outcome = outcome,
                        error = errMsg,
                        recoveryReport = registry.recoveryReport(),
                    )
                    synchronized(publishLock) {
                        snapshot = snap
                        onSnapshot(snap)
                    }
                    publishedSnap = snap
                    finalOutcome = outcome
                } catch (e: Throwable) {
                    val msg = "unexpected error during rejection of $baselineId: ${e.message ?: e}"
                    val outcome = BaselineOpOutcome(
                        kind = BaselineOpKind.REJECTING,
                        persistenceStatus = BaselinePersistenceStatus.INDETERMINATE,
                        success = false,
                        baselineId = baselineId,
                        sha256 = sha,
                        message = msg,
                        reasons = listOf(msg),
                        verifiedActiveSha = runCatching { registry.activeSha() }.getOrNull(),
                        atMs = nowMs(),
                    )
                    val snap = buildSnapshotFromDisk(
                        cfg = cfg,
                        setupLabel = setupLabel,
                        preferredInspectIndex = snapshot.inspectedIndex,
                        opKind = BaselineOpKind.IDLE,
                        mutationInFlightNow = false,
                        outcome = outcome,
                        error = msg,
                        recoveryReport = registry.recoveryReport(),
                    )
                    synchronized(publishLock) {
                        snapshot = snap
                        onSnapshot(snap)
                    }
                    publishedSnap = snap
                    finalOutcome = outcome
                } finally {
                    admissionGate.release(lease)
                }
                val out = finalOutcome!!
                val snap = publishedSnap!!
                onOutcome(out)
                if (callbackEpoch.get() == cbEpoch) {
                    onComplete?.invoke(out, snap)
                }
            }
            return true
        } catch (submitErr: Throwable) {
            admissionGate.release(lease)
            val msg = "baseline $baselineId rejection dispatch failed (uncommitted): ${submitErr.message ?: submitErr}"
            val out = BaselineOpOutcome(
                kind = BaselineOpKind.REJECTING,
                persistenceStatus = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                success = false,
                baselineId = baselineId,
                sha256 = sha,
                message = msg,
                reasons = listOf(msg),
                verifiedActiveSha = snapshot.activeSha,
                atMs = nowMs(),
            )
            val snap = synchronized(publishLock) {
                snapshot.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    opKind = BaselineOpKind.IDLE,
                    mutationInFlight = false,
                    lastOutcome = out,
                    lastError = msg,
                ).also {
                    snapshot = it
                    onSnapshot(it)
                }
            }
            onOutcome(out)
            if (callbackEpoch.get() == cbEpoch) onComplete?.invoke(out, snap)
            return false
        }
    }

    /**
     * Serialized blocking BES candidate registration for SessionService's background `dbx-session` thread (NEVER call
     * from the Android main thread). Runs inside an already-admitted `ACQUISITION_ACTIVE` session without competing for
     * an operator mutation lease, preventing self-deadlock while remaining mutually exclusive with operator UI mutations.
     */
    fun considerBaselineBlocking(
        manifest: Map<String, Any?>,
        model: Map<String, Any?>?,
        sha: String?,
        cfg: DualConfig,
        setupLabel: String,
    ): Pair<BaselineMutationResult, BaselineRegistrySnapshot> {
        lastCfg = cfg
        lastSetupLabel = setupLabel
        readGen.incrementAndGet()
        return executor.submit(Callable {
            val res = registry.considerDetailed(manifest, model, sha)
            val entriesNow = runCatching { registry.entries() }.getOrDefault(emptyList())
            val newIdx = entriesNow.lastIndex.takeIf { it >= 0 }
            val outcome = BaselineOpOutcome(
                kind = BaselineOpKind.CONSIDERING,
                persistenceStatus = res.status,
                success = res.status == BaselinePersistenceStatus.COMMITTED || res.status == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING,
                baselineId = res.entry?.get("baseline_id")?.toString() ?: model?.get("baseline_id")?.toString(),
                sha256 = res.entry?.get("sha256")?.toString() ?: sha,
                message = res.message,
                reasons = res.reasons,
                warnings = res.warnings,
                txId = res.txId,
                verifiedActiveSha = res.verifiedActiveSha,
                atMs = nowMs(),
            )
            val errMsg = if (res.status == BaselinePersistenceStatus.COMMITTED) null else outcome.message
            val snap = buildSnapshotFromDisk(
                cfg = cfg,
                setupLabel = setupLabel,
                preferredInspectIndex = newIdx,
                opKind = BaselineOpKind.IDLE,
                mutationInFlightNow = admissionGate.isRegistryMutationActive,
                outcome = outcome,
                error = errMsg,
                recoveryReport = registry.recoveryReport(),
            )
            synchronized(publishLock) {
                snapshot = snap
                onSnapshot(snap)
            }
            onOutcome(outcome)
            res to snap
        }).get()
    }

    /**
     * Serialized blocking preflight baseline check for SessionService's background thread (NEVER call on main thread).
     */
    fun forInvestigationBlocking(cfg: DualConfig, setupLabel: String): BaselineUse =
        executor.submit(Callable { registry.forInvestigation(cfg, setupLabel) }).get()

    fun shutdown() {
        executor.shutdown()
    }

    private fun toOutcome(
        kind: BaselineOpKind,
        baselineId: String?,
        sha: String?,
        by: String,
        res: BaselineMutationResult,
        rejectReason: String? = null,
    ): BaselineOpOutcome {
        val committed = res.status == BaselinePersistenceStatus.COMMITTED || res.status == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING
        val idOut = res.entry?.get("baseline_id")?.toString() ?: baselineId
        val shaOut = res.entry?.get("sha256")?.toString() ?: sha
        val msg = when (res.status) {
            BaselinePersistenceStatus.COMMITTED ->
                if (kind == BaselineOpKind.ACTIVATING) "baseline $idOut ACTIVATED by $by"
                else "baseline $idOut REJECTED by $by${rejectReason?.let { ": $it" } ?: ""}"
            BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING -> res.message
            BaselinePersistenceStatus.REFUSED -> res.message
            BaselinePersistenceStatus.FAILED_UNCOMMITTED -> res.message
            BaselinePersistenceStatus.INDETERMINATE -> res.message
        }
        return BaselineOpOutcome(
            kind = kind,
            persistenceStatus = res.status,
            success = committed,
            baselineId = idOut,
            sha256 = shaOut,
            message = msg,
            reasons = res.reasons,
            warnings = res.warnings,
            txId = res.txId,
            verifiedActiveSha = res.verifiedActiveSha,
            atMs = nowMs(),
        )
    }

    private fun publishProgress(kind: BaselineOpKind, forceMutationFlag: Boolean = false) {
        synchronized(publishLock) {
            val cur = snapshot
            val mutating = forceMutationFlag || admissionGate.isRegistryMutationActive
            // Never allow REFRESHING/INSPECTING to overwrite an active ACTIVATING/REJECTING progress state!
            val nextOp = if (mutating && kind != BaselineOpKind.ACTIVATING && kind != BaselineOpKind.REJECTING) {
                cur.opKind
            } else {
                kind
            }
            val snap = cur.copy(
                stateVersion = stateVersion.incrementAndGet(),
                opKind = nextOp,
                mutationInFlight = mutating,
            )
            snapshot = snap
            onSnapshot(snap)
        }
    }

    private fun publishIdleIfNotMutating() {
        synchronized(publishLock) {
            val cur = snapshot
            val mutating = admissionGate.isRegistryMutationActive
            if (!mutating && cur.opKind != BaselineOpKind.IDLE) {
                val snap = cur.copy(
                    stateVersion = stateVersion.incrementAndGet(),
                    opKind = BaselineOpKind.IDLE,
                    mutationInFlight = false,
                )
                snapshot = snap
                onSnapshot(snap)
            }
        }
    }

    private fun publishSnapshotOnly(
        snap: BaselineRegistrySnapshot,
        cbEpoch: Long,
        onComplete: ((BaselineRegistrySnapshot) -> Unit)?,
    ) {
        synchronized(publishLock) {
            snapshot = snap
            onSnapshot(snap)
        }
        if (callbackEpoch.get() == cbEpoch) {
            onComplete?.invoke(snap)
        }
    }

    private fun publishFinal(
        snap: BaselineRegistrySnapshot,
        outcome: BaselineOpOutcome,
        cbEpoch: Long,
        onComplete: () -> Unit,
    ) {
        synchronized(publishLock) {
            snapshot = snap
            onSnapshot(snap)
        }
        onOutcome(outcome)
        if (callbackEpoch.get() == cbEpoch) {
            onComplete()
        }
    }

    private fun buildSnapshotFromDisk(
        cfg: DualConfig,
        setupLabel: String,
        preferredInspectIndex: Int?,
        opKind: BaselineOpKind,
        mutationInFlightNow: Boolean,
        outcome: BaselineOpOutcome?,
        error: String?,
        recoveryReport: RegistryRecoveryReport?,
    ): BaselineRegistrySnapshot {
        var readErr: String? = null
        val entries = try {
            registry.entriesStrict()
        } catch (e: Throwable) {
            readErr = e.message ?: e.toString()
            emptyList()
        }
        val events = runCatching { registry.events() }.getOrDefault(emptyList())
        val auditWarns = registry.auditIntegrityWarnings()
        val blocked = registry.blockedReason()
            ?: readErr
            ?: if (registry.hasUnresolvedTransaction()) "unresolved transaction journal (${BaselineRegistry.TX_FILE})" else null
        val activeUse = if (blocked != null) {
            BaselineUse.Refused("baseline registry blocked: $blocked")
        } else {
            runCatching { registry.forInvestigation(cfg, setupLabel) }
                .getOrElse { BaselineUse.Refused("baseline registry unreadable: ${it.message ?: it}") }
        }
        val activeIdx = entries.indexOfLast { it["status"] == "VALID" && it["active"] == true }.takeIf { it >= 0 }
        val activeEntry = activeIdx?.let { entries[it] }
        val activeSha = activeEntry?.get("sha256") as? String
        val activeModelResult = activeSha?.let { registry.inspectModel(it) }
        val activeModel = (activeModelResult as? ModelLoadResult.Verified)?.model

        val candIdx = entries.indexOfLast { it["status"] == "CANDIDATE" && it["active"] != true }.takeIf { it >= 0 }
        val candEntry = candIdx?.let { entries[it] }
        val candSha = candEntry?.get("sha256") as? String
        val candModel = candSha?.let { registry.loadVerifiedModel(it) }

        val chosenIdx = when {
            preferredInspectIndex != null && preferredInspectIndex in entries.indices -> preferredInspectIndex
            activeIdx != null -> activeIdx
            candIdx != null -> candIdx
            entries.isNotEmpty() -> entries.lastIndex
            else -> null
        }
        val inspectedEntry = chosenIdx?.let { entries[it] }
        val inspectedSha = inspectedEntry?.get("sha256") as? String
        val inspectedModelResult = when {
            inspectedEntry == null -> null
            inspectedSha != null && inspectedSha == activeSha && activeModelResult != null -> activeModelResult
            else -> registry.inspectModel(inspectedSha)
        }

        val combinedErr = error ?: blocked
        return BaselineRegistrySnapshot(
            initialized = true,
            stateVersion = stateVersion.incrementAndGet(),
            activeUse = activeUse,
            activeEntry = activeEntry,
            activeModel = activeModel,
            activeSha = activeSha,
            pendingCandidate = candEntry,
            pendingCandidateModel = candModel,
            latestOutcome = entries.lastOrNull(),
            entries = entries,
            events = events,
            inspectedIndex = chosenIdx,
            inspectedKey = if (chosenIdx != null && inspectedEntry != null) entryKey(chosenIdx, inspectedEntry) else null,
            inspectedEntry = inspectedEntry,
            inspectedModelResult = inspectedModelResult,
            opKind = opKind,
            mutationInFlight = mutationInFlightNow,
            lastOutcome = outcome,
            lastError = combinedErr,
            recoveryReport = recoveryReport,
            auditIntegrityWarnings = auditWarns,
            unresolvedIssueDetail = blocked,
        )
    }
}
