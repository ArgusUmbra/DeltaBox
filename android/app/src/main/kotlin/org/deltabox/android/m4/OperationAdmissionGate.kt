package org.deltabox.android.m4

import java.util.concurrent.atomic.AtomicLong

/** Exclusive operational state enforced by [OperationAdmissionGate]. */
enum class AdmissionState {
    IDLE,
    ACQUISITION_ACTIVE,
    REGISTRY_MUTATION_ACTIVE,
}

/** Opaque lease proving ownership of an exclusive [AdmissionState] transition. */
data class AdmissionLease(
    val id: Long,
    val kind: AdmissionState,
    val label: String,
)

/** Atomic admission outcome for acquisition starts and operator registry mutations. */
sealed class AdmissionResult {
    data class Granted(val lease: AdmissionLease) : AdmissionResult()
    data class Denied(val reason: String, val blockingState: AdmissionState) : AdmissionResult()
}

/**
 * Shared atomic mutual-exclusion gate coordinating acquisition starts (`SessionService`) and operator baseline
 * registry mutations (`AsyncBaselineRegistryController`).
 *
 * Replaces independent non-atomic `busy` / `mutationInFlight` checks:
 * - Operator baseline activation/rejection CANNOT begin while an acquisition is active.
 * - Acquisition CANNOT begin while an operator baseline activation/rejection is active OR while unresolved
 *   baseline persistence/recovery uncertainty exists (for baseline-dependent runs, or globally when supplied).
 * - Internal acquisition finalization (e.g. BES `considerBaselineBlocking` inside an already-admitted
 *   `ACQUISITION_ACTIVE` session) runs on the serialized registry executor without requesting a competing
 *   operator mutation lease, preventing self-deadlock while remaining mutually exclusive with UI mutations.
 */
class OperationAdmissionGate {
    private val lock = Any()
    private val nextLeaseId = AtomicLong(0L)
    private var activeLease: AdmissionLease? = null

    val state: AdmissionState
        get() = synchronized(lock) { activeLease?.kind ?: AdmissionState.IDLE }

    val activeLabel: String?
        get() = synchronized(lock) { activeLease?.label }

    val isAcquisitionActive: Boolean
        get() = state == AdmissionState.ACQUISITION_ACTIVE

    val isRegistryMutationActive: Boolean
        get() = state == AdmissionState.REGISTRY_MUTATION_ACTIVE

    val isIdle: Boolean
        get() = state == AdmissionState.IDLE

    /**
     * Atomically reserves the gate for an acquisition session.
     * Refuses if any acquisition or registry mutation is active, or if [registryBlockedReason] is non-null.
     */
    fun tryAcquireForAcquisition(
        label: String,
        registryBlockedReason: String? = null,
    ): AdmissionResult = synchronized(lock) {
        val cur = activeLease
        if (cur != null) {
            return@synchronized AdmissionResult.Denied(
                reason = "cannot start acquisition ($label) while ${cur.kind.name} (${cur.label}) is in progress",
                blockingState = cur.kind,
            )
        }
        if (!registryBlockedReason.isNullOrBlank()) {
            return@synchronized AdmissionResult.Denied(
                reason = "acquisition blocked by unresolved baseline registry state: $registryBlockedReason",
                blockingState = AdmissionState.IDLE,
            )
        }
        val lease = AdmissionLease(nextLeaseId.incrementAndGet(), AdmissionState.ACQUISITION_ACTIVE, label)
        activeLease = lease
        AdmissionResult.Granted(lease)
    }

    /**
     * Atomically reserves the gate for an operator baseline registry mutation (activation or rejection).
     * Refuses if any acquisition or registry mutation is active, or if [registryBlockedReason] is non-null.
     */
    fun tryAcquireForRegistryMutation(
        label: String,
        registryBlockedReason: String? = null,
    ): AdmissionResult = synchronized(lock) {
        val cur = activeLease
        if (cur != null) {
            return@synchronized AdmissionResult.Denied(
                reason = "cannot mutate baseline registry ($label) while ${cur.kind.name} (${cur.label}) is in progress",
                blockingState = cur.kind,
            )
        }
        if (!registryBlockedReason.isNullOrBlank()) {
            return@synchronized AdmissionResult.Denied(
                reason = "registry mutation blocked by unresolved baseline registry state: $registryBlockedReason",
                blockingState = AdmissionState.IDLE,
            )
        }
        val lease = AdmissionLease(nextLeaseId.incrementAndGet(), AdmissionState.REGISTRY_MUTATION_ACTIVE, label)
        activeLease = lease
        AdmissionResult.Granted(lease)
    }

    /** Releases [lease] iff it is still the active lease. Idempotent and safe against mismatched releases. */
    fun release(lease: AdmissionLease?): Boolean = synchronized(lock) {
        if (lease == null) return@synchronized false
        val cur = activeLease ?: return@synchronized false
        if (cur.id != lease.id) return@synchronized false
        activeLease = null
        true
    }
}

/**
 * Pure-JVM confirmation-dialog revalidation helper ensuring the baseline (or candidate) explicitly confirmed by the
 * operator matches the authoritative current state at execution time.
 */
object ConfirmationIdentityGuard {
    /**
     * Verifies that the usable baseline resolved during VPR preflight matches the exact `(expectedId, expectedSha)`
     * displayed in the operator's start confirmation dialog. Returns null if valid, or an actionable refusal string.
     */
    fun verifyConfirmedVprBaseline(
        expectedBaselineId: String?,
        expectedSha256: String?,
        resolved: BaselineUse,
    ): String? {
        if (resolved is BaselineUse.Refused) {
            return "VPR refused: ${resolved.reason}"
        }
        val usable = resolved as BaselineUse.Usable
        if (!expectedSha256.isNullOrBlank() && usable.sha256 != expectedSha256) {
            return "VPR refused: active baseline changed since confirmation " +
                "(confirmed ${expectedBaselineId ?: "?"}/${expectedSha256.take(12)}, " +
                "current ${usable.baselineId}/${usable.sha256.take(12)})"
        }
        if (!expectedBaselineId.isNullOrBlank() && usable.baselineId != expectedBaselineId) {
            return "VPR refused: active baseline ID changed since confirmation " +
                "(confirmed $expectedBaselineId, current ${usable.baselineId})"
        }
        return null
    }

    /**
     * Revalidates a candidate baseline confirmation dialog before dispatching an activation/rejection request.
     * Returns null if the candidate is still pending and eligible for dispatch, or an actionable refusal string.
     */
    fun verifyConfirmedCandidate(
        expectedBaselineId: String,
        expectedSha256: String,
        snapshot: BaselineRegistrySnapshot,
    ): String? {
        if (snapshot.hasUnresolvedPersistenceIssue) {
            return "baseline registry has an unresolved persistence/recovery issue: ${snapshot.unresolvedIssueDetail}"
        }
        val match = snapshot.entries.lastOrNull {
            it["baseline_id"] == expectedBaselineId && it["sha256"] == expectedSha256
        } ?: return "confirmed candidate $expectedBaselineId (${expectedSha256.take(12)}) is no longer present in registry"
        val status = match["status"]?.toString()
        if (status != "CANDIDATE") {
            return "confirmed candidate $expectedBaselineId (${expectedSha256.take(12)}) is now $status, not a pending CANDIDATE"
        }
        return null
    }
}
