package org.deltabox.android.m4

import org.deltabox.android.m3.DualConfig
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.hex
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.channels.FileChannel
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.FileAlreadyExistsException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.nio.file.StandardOpenOption
import java.security.MessageDigest
import java.time.Instant
import java.util.UUID

/**
 * Whether a BES session's model may become the active baseline.  Decided after the session is sealed, from its own
 * manifest: sealed, not simulated, a BASELINE whose model has the session's fingerprint, every M3-DS1 / M4-DS1
 * acceptance criterion as the independent verifier applies it ([DualAcceptance], 010Q), and the BES coverage criterion
 * of M4.1-BASELINE/1.  A device-side gate is necessary, not sufficient: the verifier recomputes from the raw evidence
 * and stays authoritative.
 *
 * 010Q: version 1 (010N) applied only the synchronisation criteria and missed/failed slots, and promoted a session the
 * verifier failed (RX-B max callback gap 32.2 ms).  Entries recorded by an older gate are re-qualified on load.
 */
object BaselineGate {
    /** Historical gate/3 (010S): decisions on the canonical (serialised) manifest; preserved unchanged for frozen compatibility. */
    const val VERSION_V3 = "deltabox.baseline_gate/3"
    /** Current gate/4 (Phase 2.2): four-level resilient quality gate ([BaselineGateV4]). */
    const val VERSION_V4 = BaselineGateV4.VERSION
    /** Active gate version applied to newly considered BES sessions. */
    const val VERSION = VERSION_V4
    /** Gate versions accepted for already-recorded VALID or CANDIDATE baselines (gate/3 is strictly stricter than gate/4). */
    val ACCEPTED_GATES = setOf(VERSION_V3, VERSION_V4)
    /** BES coverage: at most 5 % of the frequencies INSUFFICIENT (M4.1-BASELINE/1, tests/unit/data/m4_1_baseline_policy.json) */
    const val MAX_INSUFFICIENT_FRACTION = 0.05

    /** reasons the baseline is unusable; empty when it may be promoted */
    fun evaluate(inMemory: Map<String, Any?>, modelIn: Map<String, Any?>?): List<String> {
        val why = ArrayList<String>()
        if (modelIn == null) return listOf("no baseline model was produced")
        val manifest = DualAcceptance.canonical(inMemory); val model = DualAcceptance.canonical(modelIn)
        if (manifest["seal_sha256"] == null) why += "session not sealed"
        if (manifest["simulated"] != false) why += "simulated session (simulated=${manifest["simulated"]}): never a baseline"
        if (DualAcceptance.statusOf(manifest) != org.deltabox.android.m2.M2Status.COMPLETE || manifest["aborted"] == true)
            why += "acquisition ${manifest["status"]}: ${manifest["incomplete_reasons"]}"
        val an = manifest["analysis"] as? Map<*, *>
        if (an?.get("purpose") != Purpose.BASELINE.name) why += "not a BASELINE session"
        if (an != null && an["fingerprint"].toString() != model["fingerprint"].toString()) why += "model fingerprint differs from the session's"
        if (!Bes.isSupportedBaseline(model)) why += "unsupported baseline schema/rules ${model["schema"]} ${(model["rules"] as? Map<*, *>)?.get("version")}"
        if ((manifest["clock"] as? Map<*, *>)?.get("consistent") != true) why += "clock domains inconsistent"
        val dwell = ((model["fingerprint"] as? Map<*, *>)?.get("dwell_ms") as? Number)?.toInt()
        if (dwell == null || dwell <= 0) why += "model fingerprint has no plan dwell"
        else why += DualAcceptance.evaluate(manifest, dwell).problems.map { "acquisition criterion $it${detail(manifest, it)}" }
        val freqs = (model["frequencies"] as? List<*>)?.size ?: 0
        val insufficient = ((model["class_counts"] as? Map<*, *>)?.get("INSUFFICIENT") as? Number)?.toDouble() ?: freqs.toDouble()
        if (freqs == 0 || insufficient / freqs > MAX_INSUFFICIENT_FRACTION)
            why += "coverage: ${insufficient.toInt()}/$freqs frequencies INSUFFICIENT (allowed ${(MAX_INSUFFICIENT_FRACTION * 100).toInt()} %)"
        return why
    }

    /** the measured figure behind a failed criterion, for the operator (the criterion name is the verifier's) */
    private fun detail(m: Map<String, Any?>, problem: String): String {
        val role = problem.substringBefore(":"); val name = problem.substringAfter(": ")
        fun sub(vararg path: String): Any? = path.fold(m as Any?) { o, k -> (o as? Map<*, *>)?.get(k) }
        val v: Any? = when (name) {
            "max_callback_gap_le_30ms" -> (sub("receivers", role, "stats", "max_callback_gap_ns") as? Number)?.let { "%.3f ms".format(it.toDouble() / 1e6) }
            "no_missed_slots" -> sub("sweep", role, "slots_missed")
            "no_failed_retunes" -> sub("sweep", role, "slots_failed")
            "no_ring_drops" -> sub("receivers", role, "stats", "drop_chunks")
            "delivered_over_expected_ge_0.999" -> sub("receivers", role, "derived", "delivered_over_expected")
            "request_lateness_p99_le_20ms" -> sub("sweep", role, "request_lateness_ms_p99")
            "shared_valid_slots_ge_90pct" -> sub("dual", "shared_valid_fraction")
            "request_skew_abs_p99_le_5ms" -> sub("dual", "request_skew_ms", "abs_p99")
            "completion_skew_abs_p99_le_15ms" -> sub("dual", "completion_skew_ms", "abs_p99")
            "median_overlap_ge_80ms" -> sub("dual", "overlap_ms_p50")
            else -> null
        }
        return v?.let { " ($it)" } ?: ""
    }
}

/** why a baseline-dependent detector may not run, or the baseline it may use */
sealed class BaselineUse {
    data class Usable(val model: Map<String, Any?>, val sha256: String, val baselineId: String) : BaselineUse()
    data class Refused(val reason: String) : BaselineUse()
}

/** Outcome of a single file-level durable operation, explicitly reporting parent-directory metadata sync status. */
data class AtomicWriteResult(
    val dirSynced: Boolean,
    val dirSyncWarning: String? = null,
)

/** Pre-commit atomic replacement failure; destination file was NEVER deleted prior to replacement. */
class AtomicReplaceFailedException(
    message: String,
    cause: Throwable? = null,
) : IOException(message, cause)

/**
 * Thrown when atomic replacement (or file creation/move) succeeded in kernel namespace, yet subsequent
 * parent-directory metadata synchronization (`fsync(dirfd)`) failed. Explicitly distinguishes post-commit
 * durability uncertainty from a pre-commit failure.
 */
open class PostCommitDirSyncException(
    message: String,
    cause: Throwable? = null,
) : IOException(message, cause)

/**
 * Thrown when unlinking a transaction journal succeeded (journal is no longer linked in the active directory entry),
 * yet subsequent parent-directory metadata synchronization failed. Callers must NOT claim the journal remains present.
 */
class PostUnlinkDirSyncException(
    message: String,
    cause: Throwable? = null,
) : PostCommitDirSyncException(message, cause)

/** Thrown when unlinking a transaction journal failed prior to removing it (journal may still remain on disk). */
class JournalUnlinkException(
    message: String,
    cause: Throwable? = null,
) : IOException(message, cause)

/** Thrown when a quarantine destination already exists; existing artifacts are never overwritten. */
class QuarantineCollisionException(
    message: String,
    cause: Throwable? = null,
) : IOException(message, cause)

/** Thrown when existing registry storage is corrupt, unreadable, or missing alongside historical artifacts. */
class RegistryIntegrityException(
    message: String,
    cause: Throwable? = null,
) : IOException(message, cause)

/** Thrown when a mutation is refused because an unresolved transaction journal or ambiguous recovery state exists. */
class RegistryRecoveryBlockedException(
    message: String,
) : IOException(message)

/**
 * Durable persistence contract for [BaselineRegistry].
 *
 * Guarantees of [DEFAULT]:
 * - [writeAtomic]: writes to a unique same-directory temporary file, calls `flush()` and `fd.sync()`, then invokes
 *   `Files.move(..., StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)` with ZERO destructive
 *   `target.delete()` fallback, followed by [syncDirectory]. Fails closed with [AtomicReplaceFailedException] if atomic
 *   move is unsupported or fails, and [PostCommitDirSyncException] if post-replacement directory sync fails on POSIX/Android.
 * - [moveAtomicNoReplace]: atomically moves a file on the same filesystem without `REPLACE_EXISTING`, failing closed
 *   with [QuarantineCollisionException] if the destination already exists, then synchronizes BOTH destination and
 *   source directories (and parent directory metadata if the destination directory was newly created).
 * - [syncDirectory]: executes `FileChannel.open(dir, READ).force(true)` on POSIX/Android (`ext4`/`f2fs`), throwing
 *   [PostCommitDirSyncException] on failure; on Windows host JVMs where directory `FileChannel.open` is unsupported,
 *   explicitly reports `dirSynced = false`.
 * - [deleteIfExists]: explicitly distinguishes [JournalUnlinkException] (unlink failed before removal) from
 *   [PostUnlinkDirSyncException] (unlink succeeded, post-unlink parent-directory sync failed).
 * - [appendLine]: preserves existing bytes verbatim; if an existing non-empty file does not end with `\n`, prepends `\n`
 *   before the new record so a prior torn line can never fuse into subsequent records, then flushes and `fd.sync()`s.
 */
interface DurableFileWriter {
    @Throws(IOException::class)
    fun writeAtomic(target: File, content: String): AtomicWriteResult

    @Throws(IOException::class)
    fun appendLine(target: File, line: String): AtomicWriteResult

    @Throws(IOException::class)
    fun deleteIfExists(target: File): AtomicWriteResult

    @Throws(IOException::class)
    fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult

    @Throws(IOException::class)
    fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult

    companion object {
        private val isWindowsHost: Boolean
            get() = System.getProperty("os.name").orEmpty().lowercase().startsWith("windows")

        fun syncParentDir(parent: File?, contextLabel: String): AtomicWriteResult {
            if (parent == null || !parent.isDirectory) {
                return AtomicWriteResult(dirSynced = false, dirSyncWarning = "parent directory absent for $contextLabel")
            }
            return try {
                FileChannel.open(parent.toPath(), StandardOpenOption.READ).use { ch ->
                    ch.force(true)
                }
                AtomicWriteResult(dirSynced = true)
            } catch (e: Throwable) {
                if (isWindowsHost) {
                    AtomicWriteResult(
                        dirSynced = false,
                        dirSyncWarning = "parent directory fsync unsupported on Windows host JVM ($contextLabel)",
                    )
                } else {
                    throw PostCommitDirSyncException(
                        "post-commit parent directory sync failed after $contextLabel: ${e.message ?: e}",
                        e,
                    )
                }
            }
        }

        val DEFAULT: DurableFileWriter = object : DurableFileWriter {
            override fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult =
                syncParentDir(dir, contextLabel)

            private fun ensureDirSynced(dir: File?, contextLabel: String) {
                if (dir == null) return
                if (dir.isDirectory) return
                val missingAncestors = ArrayList<File>()
                var cur: File? = dir
                while (cur != null && !cur.exists()) {
                    missingAncestors += cur
                    cur = cur.parentFile
                }
                if (!dir.mkdirs() && !dir.isDirectory) {
                    throw AtomicReplaceFailedException("unable to create directory $dir for $contextLabel")
                }
                // Sync the pre-existing parent and each newly created directory from top down
                val highestParent = missingAncestors.lastOrNull()?.parentFile
                if (highestParent != null && highestParent.isDirectory) {
                    syncDirectory(highestParent, "mkdir parent for $contextLabel")
                }
                for (created in missingAncestors.asReversed()) {
                    syncDirectory(created, "mkdir ${created.name} for $contextLabel")
                }
            }

            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                val parent = target.parentFile
                ensureDirSynced(parent, "write ${target.name}")
                val tmp = File(parent, "${target.name}.${UUID.randomUUID().toString().take(8)}.tmp")
                val bytes = content.toByteArray(Charsets.UTF_8)
                try {
                    FileOutputStream(tmp).use { out ->
                        out.write(bytes)
                        out.flush()
                        out.fd.sync()
                    }
                } catch (e: Throwable) {
                    runCatching { if (tmp.exists()) tmp.delete() }
                    throw AtomicReplaceFailedException("temp file write/sync failed for ${target.name}: ${e.message ?: e}", e)
                }
                try {
                    Files.move(
                        tmp.toPath(),
                        target.toPath(),
                        StandardCopyOption.ATOMIC_MOVE,
                        StandardCopyOption.REPLACE_EXISTING,
                    )
                } catch (e: AtomicMoveNotSupportedException) {
                    runCatching { if (tmp.exists()) tmp.delete() }
                    throw AtomicReplaceFailedException(
                        "atomic replacement unsupported for ${target.name}; refusing non-atomic fallback",
                        e,
                    )
                } catch (e: Throwable) {
                    runCatching { if (tmp.exists()) tmp.delete() }
                    throw AtomicReplaceFailedException(
                        "atomic replacement failed for ${target.name}: ${e.message ?: e}",
                        e,
                    )
                }
                return if (parent != null) syncDirectory(parent, "atomic replace ${target.name}")
                else AtomicWriteResult(dirSynced = false, dirSyncWarning = "parent directory absent for ${target.name}")
            }

            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult {
                if (target.exists()) {
                    throw QuarantineCollisionException("quarantine destination already exists: ${target.name}")
                }
                val dstParent = target.parentFile
                ensureDirSynced(dstParent, "quarantine ${target.name}")
                if (target.exists()) {
                    throw QuarantineCollisionException("quarantine destination already exists: ${target.name}")
                }
                try {
                    Files.move(source.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE)
                } catch (e: FileAlreadyExistsException) {
                    throw QuarantineCollisionException("quarantine destination already exists: ${target.name}", e)
                } catch (e: AtomicMoveNotSupportedException) {
                    throw AtomicReplaceFailedException(
                        "atomic quarantine move unsupported for ${target.name}; refusing non-atomic fallback",
                        e,
                    )
                } catch (e: Throwable) {
                    throw AtomicReplaceFailedException(
                        "atomic quarantine move failed for ${target.name}: ${e.message ?: e}",
                        e,
                    )
                }
                var synced = true
                val warns = ArrayList<String>()
                if (dstParent != null) {
                    val rDst = syncDirectory(dstParent, "quarantine dst ${target.name}")
                    if (!rDst.dirSynced) synced = false
                    rDst.dirSyncWarning?.let { warns += it }
                }
                val srcParent = source.parentFile
                if (srcParent != null && srcParent != dstParent) {
                    val rSrc = syncDirectory(srcParent, "quarantine src ${source.name}")
                    if (!rSrc.dirSynced) synced = false
                    rSrc.dirSyncWarning?.let { warns += it }
                }
                return AtomicWriteResult(
                    dirSynced = synced,
                    dirSyncWarning = warns.takeIf { it.isNotEmpty() }?.joinToString("; "),
                )
            }

            override fun appendLine(target: File, line: String): AtomicWriteResult {
                val parent = target.parentFile
                ensureDirSynced(parent, "append ${target.name}")
                val existed = target.isFile
                val needsLeadingNewline = if (existed && target.length() > 0L) {
                    RandomAccessFile(target, "r").use { raf ->
                        raf.seek(raf.length() - 1L)
                        raf.read() != '\n'.code
                    }
                } else false
                val payload = (if (needsLeadingNewline) "\n" else "") + line + "\n"
                val bytes = payload.toByteArray(Charsets.UTF_8)
                FileOutputStream(target, true).use { out ->
                    out.write(bytes)
                    out.flush()
                    out.fd.sync()
                }
                return if (!existed && parent != null) syncDirectory(parent, "create ${target.name}")
                else AtomicWriteResult(dirSynced = true)
            }

            override fun deleteIfExists(target: File): AtomicWriteResult {
                val existed = try {
                    Files.deleteIfExists(target.toPath())
                } catch (e: Throwable) {
                    throw JournalUnlinkException("failed to unlink ${target.name}: ${e.message ?: e}", e)
                }
                if (!existed) return AtomicWriteResult(dirSynced = true)
                val parent = target.parentFile ?: return AtomicWriteResult(dirSynced = false)
                return try {
                    syncDirectory(parent, "delete ${target.name}")
                } catch (e: PostCommitDirSyncException) {
                    throw PostUnlinkDirSyncException(
                        "${target.name} was unlinked, but parent directory sync failed: ${e.message ?: e}",
                        e,
                    )
                }
            }
        }
    }
}

/** Honest persistence classification for every baseline registry mutation. */
enum class BaselinePersistenceStatus {
    /** Rejected during read-only pre-validation; zero files modified. */
    REFUSED,
    /** Registry atomically committed + dir-synced, audit events appended, and transaction journal finalized. */
    COMMITTED,
    /** Registry commit is visible on disk, yet directory sync, audit append, or finalization durability is unresolved. */
    COMMITTED_AUDIT_WARNING,
    /** Mutation failed prior to registry replacement; disk verification confirmed previous registry state intact. */
    FAILED_UNCOMMITTED,
    /** Persistence error left disk state ambiguous, unreadable, or inconsistent; blocked fail-closed until resolved. */
    INDETERMINATE,
}

/** Detailed outcome of a registry mutation, carrying verified disk state rather than inferring from exception alone. */
data class BaselineMutationResult(
    val status: BaselinePersistenceStatus,
    val entry: Map<String, Any?>? = null,
    val reasons: List<String> = emptyList(),
    val warnings: List<String> = emptyList(),
    val txId: String? = null,
    val verifiedActiveSha: String? = null,
    val message: String = "",
)

/** Startup and pre-mutation recovery state of the baseline registry. */
enum class RecoveryStatus {
    CLEAN,
    RECOVERED_ROLLED_BACK,
    RECOVERED_COMMITTED,
    BLOCKED_AMBIGUOUS,
}

/** Report returned by [BaselineRegistry.recoverIfNeeded], preserving integrity diagnostics explicitly. */
data class RegistryRecoveryReport(
    val status: RecoveryStatus,
    val message: String,
    val txId: String? = null,
    val reconciledEventCount: Int = 0,
    val quarantinedModelPath: String? = null,
    val auditIntegrityWarnings: List<String> = emptyList(),
    val blockingReason: String? = null,
) {
    val isBlocked: Boolean get() = status == RecoveryStatus.BLOCKED_AMBIGUOUS || !blockingReason.isNullOrBlank()
}

/** Explicit read-only result of inspecting a stored baseline model file (`baselines/<sha>.json`). */
sealed class ModelLoadResult {
    data class Verified(val model: Map<String, Any?>, val sha256: String) : ModelLoadResult()
    data class Missing(val sha256: String?) : ModelLoadResult()
    data class Corrupt(val sha256: String, val reason: String) : ModelLoadResult()
    data class HashMismatch(val expectedSha256: String, val actualSha256: String) : ModelLoadResult()
}

/**
 * The active-baseline registry in app-private storage (010N / 010Q / Phase 4F.2).
 *
 * Strict persistence ordering:
 * 1. Strict registry & transaction validation.
 * 2. Durable transaction intent creation (`baseline_registry_tx.json`, schema `deltabox.baseline_registry_tx/1`).
 * 3. Durable content-addressed model persistence (`baselines/<sha>.json` + model dir sync), when required.
 * 4. Atomic registry replacement (`ATOMIC_MOVE`, zero destructive `target.delete()` fallback).
 * 5. Registry parent-directory synchronization (`syncDirectory(dir)`).
 *    - If Step 5 fails after Step 4 succeeded, the transaction journal is RETAINED, committed audit events are
 *      DEFERRED until recovery establishes directory durability, and further mutations & acquisitions are BLOCKED.
 * 6. Idempotent post-commit audit-event persistence (`baseline_registry_events.jsonl` by stable `event_id`).
 * 7. Durable transaction finalization (`deleteIfExists(txFile)` distinguishing unlink failure vs post-unlink dir sync).
 */
class BaselineRegistry private constructor(
    private val dir: File,
    private val nowMs: () -> Long,
    private val writer: DurableFileWriter,
) {
    constructor(dir: File, nowMs: () -> Long = System::currentTimeMillis) :
        this(dir, nowMs, DurableFileWriter.DEFAULT)

    private val lock = Any()
    private val file = File(dir, REGISTRY_FILE)
    private val models = File(dir, "baselines")
    private val uncommittedModels = File(models, UNCOMMITTED_SUBDIR)
    private val eventsFile = File(dir, EVENTS_FILE)
    private val txFile = File(dir, TX_FILE)

    @Volatile
    private var recoveryBlockedReason: String? = null

    @Volatile
    private var lastRecoveryReport: RegistryRecoveryReport =
        RegistryRecoveryReport(RecoveryStatus.CLEAN, "not yet recovered")

    @Volatile
    private var auditWarnings: List<String> = emptyList()

    fun recoveryReport(): RegistryRecoveryReport = lastRecoveryReport
    fun blockedReason(): String? = recoveryBlockedReason
    fun auditIntegrityWarnings(): List<String> = auditWarnings
    fun hasUnresolvedTransaction(): Boolean = synchronized(lock) { txFile.exists() || recoveryBlockedReason != null }

    private data class ValidatedRegistryState(
        val exists: Boolean,
        val rawSha256: String?,
        val entries: List<Map<String, Any?>>,
    )

    private data class AuditLogSnapshot(
        val validEvents: List<Map<String, Any?>>,
        val eventIds: Set<String>,
        val seqToEventId: Map<Long, String?>,
        val lastSeq: Long,
        val warnings: List<String>,
    )

    private data class StagedModelSpec(
        val sha256: String,
        val canonicalJson: String,
        val existedBefore: Boolean,
    )

    private fun sha256Bytes(bytes: ByteArray): String =
        hex(MessageDigest.getInstance("SHA-256").digest(bytes))

    private fun quarantineFileFor(txId: String, sha: String): File =
        File(uncommittedModels, "${txId}_${sha}.json")

    private fun verifyModelFileIntegrity(modelFile: File, expectedSha: String): ModelLoadResult {
        if (!modelFile.isFile) return ModelLoadResult.Missing(expectedSha)
        val parsed = runCatching { JsonRead.parse(modelFile.readText()) }.getOrElse { err ->
            return ModelLoadResult.Corrupt(expectedSha, "JSON parse error: ${err.message ?: err}")
        }
        @Suppress("UNCHECKED_CAST")
        val model = parsed as? Map<String, Any?>
            ?: return ModelLoadResult.Corrupt(expectedSha, "model root is not a JSON object")
        val actual = runCatching { Bes.sha256(model) }.getOrElse { err ->
            return ModelLoadResult.Corrupt(expectedSha, "canonical hash error: ${err.message ?: err}")
        }
        if (actual != expectedSha) return ModelLoadResult.HashMismatch(expectedSha, actual)
        return ModelLoadResult.Verified(model, expectedSha)
    }

    private fun hasOrphanHistoricalArtifacts(
        allowUnresolvedTxArtifact: Boolean = false,
        allowedUncommittedFirstInitModelSha: String? = null,
    ): List<String> {
        val found = ArrayList<String>()
        if (models.isDirectory) {
            val jsonFiles = models.listFiles()?.filter { it.isFile && it.name.endsWith(".json") }.orEmpty()
            val unexpected = if (allowedUncommittedFirstInitModelSha != null) {
                jsonFiles.filterNot { it.name == "$allowedUncommittedFirstInitModelSha.json" }
            } else {
                jsonFiles
            }
            if (unexpected.isNotEmpty()) {
                found += "${unexpected.size} model file(s) under baselines/"
            }
        }
        if (eventsFile.isFile && eventsFile.length() > 0L) {
            found += "$EVENTS_FILE (${eventsFile.length()} B)"
        }
        if (txFile.isFile && !allowUnresolvedTxArtifact) {
            found += "$TX_FILE (unresolved transaction journal)"
        }
        return found
    }

    /**
     * Strictly validates `baseline_registry.json`, distinguishing genuinely uninitialized storage from missing,
     * unreadable, or malformed existing registry state. Never silently resets damaged history.
     *
     * [allowedUncommittedFirstInitModelSha] is ONLY supplied by recovery when a valid transaction journal proves an
     * interrupted first-ever initialization (`prev_registry_exists == false` AND `staged_model_created == true`) and
     * `eventsFile` is absent/empty; any additional model file or existing audit history still fails closed.
     */
    @Suppress("UNCHECKED_CAST")
    private fun readValidatedRegistryState(
        allowUnresolvedTxArtifact: Boolean = false,
        allowedUncommittedFirstInitModelSha: String? = null,
    ): ValidatedRegistryState {
        if (!file.exists()) {
            val artifacts = hasOrphanHistoricalArtifacts(
                allowUnresolvedTxArtifact = allowUnresolvedTxArtifact,
                allowedUncommittedFirstInitModelSha = allowedUncommittedFirstInitModelSha,
            )
            if (artifacts.isNotEmpty()) {
                throw RegistryIntegrityException(
                    "$REGISTRY_FILE is missing while existing historical evidence is present: ${artifacts.joinToString(", ")}",
                )
            }
            return ValidatedRegistryState(exists = false, rawSha256 = null, entries = emptyList())
        }
        if (!file.isFile) {
            throw RegistryIntegrityException("$REGISTRY_FILE exists but is not a regular file")
        }
        val bytes = try {
            file.readBytes()
        } catch (e: Throwable) {
            throw RegistryIntegrityException("$REGISTRY_FILE unreadable: ${e.message ?: e}", e)
        }
        val rawSha = sha256Bytes(bytes)
        val parsed = try {
            JsonRead.parse(bytes.toString(Charsets.UTF_8))
        } catch (e: Throwable) {
            throw RegistryIntegrityException("$REGISTRY_FILE JSON malformed: ${e.message ?: e}", e)
        }
        val root = parsed as? Map<*, *>
            ?: throw RegistryIntegrityException("$REGISTRY_FILE root is not a JSON object")
        val schema = root["schema"]?.toString()
        if (schema != SCHEMA) {
            throw RegistryIntegrityException("$REGISTRY_FILE unsupported or missing schema '$schema' (expected $SCHEMA)")
        }
        val rawEntries = root["entries"] as? List<*>
            ?: throw RegistryIntegrityException("$REGISTRY_FILE missing valid 'entries' array")
        val entries = ArrayList<Map<String, Any?>>(rawEntries.size)
        for ((i, item) in rawEntries.withIndex()) {
            val m = item as? Map<String, Any?>
                ?: throw RegistryIntegrityException("$REGISTRY_FILE entries[$i] is not a JSON object")
            entries += m
        }
        return ValidatedRegistryState(exists = true, rawSha256 = rawSha, entries = entries)
    }

    /**
     * Reads `baseline_registry_events.jsonl` preserving malformed/torn lines untouched while recording explicit
     * integrity warnings and tracking existing stable `event_id`s and sequence numbers.
     */
    @Suppress("UNCHECKED_CAST")
    private fun readAuditLog(): AuditLogSnapshot {
        if (!eventsFile.isFile) {
            return AuditLogSnapshot(emptyList(), emptySet(), emptyMap(), 0L, emptyList())
        }
        val rawLines = eventsFile.readBytes().toString(Charsets.UTF_8).split('\n')
        val valid = ArrayList<Map<String, Any?>>()
        val ids = HashSet<String>()
        val seqMap = HashMap<Long, String?>()
        val warns = ArrayList<String>()
        var lastSeq = 0L
        for ((idx, rawLine) in rawLines.withIndex()) {
            val trimmed = rawLine.trimEnd('\r')
            if (trimmed.isEmpty()) continue
            val parsed = runCatching { JsonRead.parse(trimmed) as? Map<String, Any?> }.getOrNull()
            if (parsed == null) {
                warns += "malformed or torn audit record at $EVENTS_FILE line ${idx + 1} (preserved byte-for-byte)"
                continue
            }
            valid += parsed
            val seq = (parsed["seq"] as? Number)?.toLong()
            val eid = parsed["event_id"]?.toString()?.takeIf { it.isNotBlank() }
            if (eid != null) ids += eid
            if (seq != null) {
                if (seq > lastSeq) lastSeq = seq
                seqMap[seq] = eid
            }
        }
        auditWarnings = warns
        return AuditLogSnapshot(valid, ids, seqMap, lastSeq, warns)
    }

    /**
     * Restart-safe, idempotent quarantine helper for an uncommitted staged model file.
     * - Verifies staged model SHA-256 before moving (never moves corrupt/mismatched data).
     * - Never overwrites an existing quarantine destination (`QuarantineCollisionException`).
     * - Recognizes an already-quarantined model on repeated recovery after verifying its SHA-256 and syncing both dirs.
     * - Returns the quarantine file path if a model was quarantined or already quarantined, or null if no model existed.
     */
    private fun reconcileUncommittedStagedModel(
        txId: String,
        stagedModelSha: String,
        quarantineRelPath: String?,
    ): String? {
        val stagedFile = File(models, "$stagedModelSha.json")
        val quarantineFile = if (!quarantineRelPath.isNullOrBlank()) File(dir, quarantineRelPath)
        else quarantineFileFor(txId, stagedModelSha)

        val stagedExists = stagedFile.exists()
        val quarantineExists = quarantineFile.exists()

        if (stagedExists && quarantineExists) {
            throw QuarantineCollisionException(
                "quarantine collision for tx $txId: both ${stagedFile.name} and ${quarantineFile.name} exist; refusing to overwrite",
            )
        }
        if (stagedExists) {
            // Verify staged model SHA-256 BEFORE moving!
            when (val check = verifyModelFileIntegrity(stagedFile, stagedModelSha)) {
                is ModelLoadResult.Verified -> Unit
                is ModelLoadResult.HashMismatch -> throw RegistryIntegrityException(
                    "staged model ${stagedFile.name} SHA-256 mismatch (expected ${check.expectedSha256.take(12)}, actual ${check.actualSha256.take(12)}); refusing quarantine move",
                )
                is ModelLoadResult.Corrupt -> throw RegistryIntegrityException(
                    "staged model ${stagedFile.name} corrupt (${check.reason}); refusing quarantine move",
                )
                is ModelLoadResult.Missing -> throw RegistryIntegrityException("staged model ${stagedFile.name} disappeared")
            }
            writer.moveAtomicNoReplace(stagedFile, quarantineFile)
            return quarantineFile.path
        }
        if (quarantineExists) {
            // Already quarantined in a previous interrupted recovery -> verify integrity and re-sync both directories!
            when (val check = verifyModelFileIntegrity(quarantineFile, stagedModelSha)) {
                is ModelLoadResult.Verified -> Unit
                is ModelLoadResult.HashMismatch -> throw RegistryIntegrityException(
                    "already-quarantined model ${quarantineFile.name} SHA-256 mismatch (expected ${check.expectedSha256.take(12)}, actual ${check.actualSha256.take(12)})",
                )
                is ModelLoadResult.Corrupt -> throw RegistryIntegrityException(
                    "already-quarantined model ${quarantineFile.name} corrupt (${check.reason})",
                )
                is ModelLoadResult.Missing -> throw RegistryIntegrityException("quarantined model ${quarantineFile.name} disappeared")
            }
            quarantineFile.parentFile?.let { writer.syncDirectory(it, "verify quarantined model dir ${quarantineFile.name}") }
            if (models.isDirectory) writer.syncDirectory(models, "verify baselines dir after quarantine")
            return quarantineFile.path
        }
        // Neither staged nor quarantined exists (interrupted BEFORE model creation!)
        return null
    }

    /**
     * Startup & pre-mutation recovery state machine. Restart-safe and idempotent across repeated restarts.
     *
     * - Establishes required directory synchronization BEFORE reconciling committed audit events or finalizing
     *   a recovered transaction.
     * - Handles interrupted first-ever initialization by verifying & atomically moving any uncommitted staged model
     *   into `baselines/uncommitted/<txId>_<sha>.json` without weakening missing-historical-registry detection.
     * - Preserves malformed/ambiguous journals untouched and fails closed (`BLOCKED_AMBIGUOUS`).
     */
    @Suppress("UNCHECKED_CAST")
    fun recoverIfNeeded(): RegistryRecoveryReport = synchronized(lock) {
        val audit = runCatching { readAuditLog() }.getOrElse { err ->
            val reason = "audit log $EVENTS_FILE unreadable during recovery: ${err.message ?: err}"
            recoveryBlockedReason = reason
            return@synchronized RegistryRecoveryReport(
                status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                message = reason,
                blockingReason = reason,
            ).also { lastRecoveryReport = it }
        }

        if (!txFile.exists()) {
            return@synchronized try {
                readValidatedRegistryState()
                recoveryBlockedReason = null
                RegistryRecoveryReport(
                    status = RecoveryStatus.CLEAN,
                    message = if (audit.warnings.isEmpty()) "registry clean" else "registry clean with ${audit.warnings.size} audit warning(s)",
                    auditIntegrityWarnings = audit.warnings,
                ).also { lastRecoveryReport = it }
            } catch (e: Throwable) {
                val reason = e.message ?: e.toString()
                recoveryBlockedReason = reason
                RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }
        }

        // Transaction journal exists -> parse strictly; never discard or overwrite malformed/ambiguous journal!
        val tx = try {
            val raw = JsonRead.parse(txFile.readText()) as? Map<String, Any?>
                ?: throw RegistryIntegrityException("$TX_FILE root is not a JSON object")
            if (raw["schema"] != TX_SCHEMA) {
                throw RegistryIntegrityException("$TX_FILE unsupported schema '${raw["schema"]}'")
            }
            val txId = raw["tx_id"]?.toString()?.takeIf { it.isNotBlank() }
                ?: throw RegistryIntegrityException("$TX_FILE missing tx_id")
            val intendedSha = raw["intended_registry_sha256"]?.toString()?.takeIf { it.length == 64 }
                ?: throw RegistryIntegrityException("$TX_FILE missing valid intended_registry_sha256")
            val eventsList = (raw["intended_events"] as? List<*>)?.mapIndexed { i, ev ->
                ev as? Map<String, Any?>
                    ?: throw RegistryIntegrityException("$TX_FILE intended_events[$i] is not a JSON object")
            } ?: throw RegistryIntegrityException("$TX_FILE missing intended_events array")
            Triple(txId, intendedSha, raw to eventsList)
        } catch (e: Throwable) {
            val reason = "malformed transaction journal $TX_FILE (preserved for inspection): ${e.message ?: e}"
            recoveryBlockedReason = reason
            return@synchronized RegistryRecoveryReport(
                status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                message = reason,
                auditIntegrityWarnings = audit.warnings,
                blockingReason = reason,
            ).also { lastRecoveryReport = it }
        }

        val txId = tx.first
        val intendedSha = tx.second
        val txMap = tx.third.first
        val intendedEvents = tx.third.second
        val prevExists = txMap["prev_registry_exists"] == true
        val prevSha = txMap["prev_registry_sha256"] as? String
        val stagedModelSha = txMap["staged_model_sha256"]?.toString()?.takeIf { it.length == 64 }
        val stagedModelCreated = txMap["staged_model_created"] == true
        val quarantineRelPath = txMap["quarantine_rel_path"]?.toString()?.takeIf { it.isNotBlank() }
        val isFirstInitWithStagedModel = !prevExists && stagedModelCreated && stagedModelSha != null

        val actualState = try {
            readValidatedRegistryState(
                allowUnresolvedTxArtifact = true,
                allowedUncommittedFirstInitModelSha = if (isFirstInitWithStagedModel) stagedModelSha else null,
            )
        } catch (e: Throwable) {
            val reason = "registry state unreadable/invalid while recovering tx $txId: ${e.message ?: e}"
            recoveryBlockedReason = reason
            return@synchronized RegistryRecoveryReport(
                status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                message = reason,
                txId = txId,
                auditIntegrityWarnings = audit.warnings,
                blockingReason = reason,
            ).also { lastRecoveryReport = it }
        }

        val matchesPrev = (!prevExists && !actualState.exists) ||
            (prevExists && actualState.exists && actualState.rawSha256 == prevSha)
        val matchesIntended = actualState.exists && actualState.rawSha256 == intendedSha

        if (matchesPrev && !matchesIntended) {
            // Interrupted BEFORE registry replacement. Verify no phantom events for this tx_id exist!
            val phantom = audit.validEvents.filter { it["tx_id"] == txId }
            if (phantom.isNotEmpty()) {
                val reason = "ambiguous recovery for tx $txId: registry still matches previous hash " +
                    "(${prevSha?.take(12) ?: "NONE"}), yet ${phantom.size} audit event(s) for tx $txId already exist"
                recoveryBlockedReason = reason
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }

            // Handle any staged uncommitted model without deleting evidence (quarantine to baselines/uncommitted/)
            val quarantinedPath = if (stagedModelCreated && stagedModelSha != null) {
                val referencedByExisting = actualState.entries.any { it["sha256"] == stagedModelSha }
                if (!referencedByExisting) {
                    try {
                        reconcileUncommittedStagedModel(txId, stagedModelSha, quarantineRelPath)
                    } catch (e: Throwable) {
                        val reason = "failed to quarantine uncommitted staged model for tx $txId (journal preserved): ${e.message ?: e}"
                        recoveryBlockedReason = reason
                        return@synchronized RegistryRecoveryReport(
                            status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                            message = reason,
                            txId = txId,
                            auditIntegrityWarnings = audit.warnings,
                            blockingReason = reason,
                        ).also { lastRecoveryReport = it }
                    }
                } else null
            } else null

            // Establish parent-directory durability BEFORE finalizing transaction journal deletion
            try {
                if (dir.isDirectory) writer.syncDirectory(dir, "recover rollback dir for tx $txId")
                writer.deleteIfExists(txFile)
                recoveryBlockedReason = null
                val qNote = quarantinedPath?.let { "; preserved uncommitted model at $it" } ?: ""
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.RECOVERED_ROLLED_BACK,
                    message = "recovered uncommitted tx $txId: verified previous registry intact; cleared journal with zero phantom events$qNote",
                    txId = txId,
                    reconciledEventCount = 0,
                    quarantinedModelPath = quarantinedPath,
                    auditIntegrityWarnings = audit.warnings,
                ).also { lastRecoveryReport = it }
            } catch (e: PostUnlinkDirSyncException) {
                val reason = "uncommitted tx $txId rolled back and journal unlinked, but post-unlink directory sync failed: ${e.message ?: e}"
                recoveryBlockedReason = reason
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    quarantinedModelPath = quarantinedPath,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            } catch (e: Throwable) {
                val reason = "uncommitted tx $txId verified intact, but finalizing journal cleanup failed (journal may remain on disk): ${e.message ?: e}"
                recoveryBlockedReason = reason
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    quarantinedModelPath = quarantinedPath,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }
        }

        if (matchesIntended) {
            // Step R1: Verify staged model (if referenced) and ESTABLISH DIRECTORY DURABILITY FIRST
            // before reconciling committed audit events or finalizing the transaction journal!
            try {
                if (stagedModelSha != null) {
                    val mCheck = inspectModel(stagedModelSha)
                    if (mCheck !is ModelLoadResult.Verified) {
                        throw RegistryIntegrityException(
                            "committed tx $txId references model ${stagedModelSha.take(12)} which failed verification ($mCheck)",
                        )
                    }
                    if (models.isDirectory) {
                        writer.syncDirectory(models, "recover committed model dir for tx $txId")
                    }
                }
                writer.syncDirectory(dir, "recover committed registry dir for tx $txId")
            } catch (e: Throwable) {
                val reason = "committed tx $txId visible on disk, but required directory/model verification failed " +
                    "(audit reconciliation deferred; journal preserved): ${e.message ?: e}"
                recoveryBlockedReason = reason
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }

            // Step R2: Reconcile missing intended audit events idempotently (zero duplicates, zero seq collisions)
            var reconciled = 0
            val missing = ArrayList<Map<String, Any?>>()
            for (ev in intendedEvents) {
                val eid = ev["event_id"]?.toString()
                val seq = (ev["seq"] as? Number)?.toLong()
                val alreadyPresent = (eid != null && eid in audit.eventIds) ||
                    (eid == null && seq != null && audit.validEvents.any {
                        (it["seq"] as? Number)?.toLong() == seq && it["event"] == ev["event"] && it["sha256"] == ev["sha256"]
                    })
                if (alreadyPresent) continue
                if (seq != null && audit.seqToEventId.containsKey(seq)) {
                    val existingEid = audit.seqToEventId[seq]
                    if (existingEid != eid) {
                        val reason = "audit sequence collision during tx $txId recovery at seq=$seq (existing=$existingEid, intended=$eid)"
                        recoveryBlockedReason = reason
                        return@synchronized RegistryRecoveryReport(
                            status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                            message = reason,
                            txId = txId,
                            auditIntegrityWarnings = audit.warnings,
                            blockingReason = reason,
                        ).also { lastRecoveryReport = it }
                    }
                }
                missing += ev
            }

            try {
                for (ev in missing) {
                    val recLine = LinkedHashMap<String, Any?>(ev).apply { put("recovered", true) }
                    writer.appendLine(eventsFile, Json.write(recLine, indent = 0).replace("\n", ""))
                    reconciled++
                }
                if (reconciled > 0) {
                    val markerId = "$txId:tx_recovered"
                    if (markerId !in audit.eventIds) {
                        val updatedAudit = readAuditLog()
                        val markerSeq = updatedAudit.lastSeq + 1L
                        val marker = linkedMapOf<String, Any?>(
                            "schema" to EVENT_SCHEMA,
                            "seq" to markerSeq,
                            "at" to Instant.ofEpochMilli(nowMs()).toString(),
                            "event" to "TX_RECOVERED",
                            "tx_id" to txId,
                            "event_id" to markerId,
                            "mutation" to txMap["mutation"],
                            "baseline_id" to txMap["baseline_id"],
                            "sha256" to txMap["sha256"],
                            "reconciled_events" to reconciled,
                            "by" to "registry recovery",
                        )
                        writer.appendLine(eventsFile, Json.write(marker, indent = 0).replace("\n", ""))
                    }
                }
            } catch (e: Throwable) {
                val reason = "committed tx $txId directory synced, but audit event reconciliation failed (journal preserved): ${e.message ?: e}"
                recoveryBlockedReason = reason
                return@synchronized RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    reconciledEventCount = reconciled,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }

            // Step R3: Finalize journal deletion cleanly (distinguishing unlink failure vs post-unlink dir sync failure)
            return@synchronized try {
                writer.deleteIfExists(txFile)
                val postAudit = readAuditLog()
                recoveryBlockedReason = null
                RegistryRecoveryReport(
                    status = RecoveryStatus.RECOVERED_COMMITTED,
                    message = "recovered committed tx $txId: directory synced, registry hash ${intendedSha.take(12)} verified, reconciled $reconciled missing audit event(s)",
                    txId = txId,
                    reconciledEventCount = reconciled,
                    auditIntegrityWarnings = postAudit.warnings,
                ).also { lastRecoveryReport = it }
            } catch (e: PostUnlinkDirSyncException) {
                val reason = "committed tx $txId reconciled and journal unlinked, but post-unlink directory sync failed (finalization durability unresolved): ${e.message ?: e}"
                recoveryBlockedReason = reason
                RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    reconciledEventCount = reconciled,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            } catch (e: Throwable) {
                val reason = "committed tx $txId reconciled, but unlinking tx journal $TX_FILE failed (journal preserved): ${e.message ?: e}"
                recoveryBlockedReason = reason
                RegistryRecoveryReport(
                    status = RecoveryStatus.BLOCKED_AMBIGUOUS,
                    message = reason,
                    txId = txId,
                    reconciledEventCount = reconciled,
                    auditIntegrityWarnings = audit.warnings,
                    blockingReason = reason,
                ).also { lastRecoveryReport = it }
            }
        }

        // Neither previous nor intended hash matches -> FAIL CLOSED, preserve tx journal!
        val reason = "ambiguous transaction recovery for tx $txId: actual $REGISTRY_FILE hash " +
            "${actualState.rawSha256?.take(12) ?: "MISSING"} matches neither previous ${prevSha?.take(12) ?: "NONE"} " +
            "nor intended ${intendedSha.take(12)}; journal $TX_FILE preserved"
        recoveryBlockedReason = reason
        RegistryRecoveryReport(
            status = RecoveryStatus.BLOCKED_AMBIGUOUS,
            message = reason,
            txId = txId,
            auditIntegrityWarnings = audit.warnings,
            blockingReason = reason,
        ).also { lastRecoveryReport = it }
    }

    /**
     * Executes one strictly ordered, journaled registry transaction:
     * 1. Pre-validated state + audit snapshot (passed in under [lock]).
     * 2. Durable transaction intent creation (`baseline_registry_tx.json` + dir sync).
     *    - Aborts BEFORE model or registry writes if intent durability is not established!
     * 3. Durable content-addressed model persistence (`baselines/<sha>.json` + model dir sync), when required.
     *    - Aborts BEFORE registry replacement if model durability is not established!
     * 4. Atomic registry replacement (`ATOMIC_MOVE`, zero destructive `target.delete()` fallback).
     * 5. Registry parent-directory synchronization.
     *    - On `PostCommitDirSyncException`, verifies visible registry identity, RETAINS `txFile`, DEFERS committed
     *      audit events, blocks further mutations/acquisitions, and returns `COMMITTED_AUDIT_WARNING`.
     * 6. Idempotent audit-event persistence (`baseline_registry_events.jsonl`).
     * 7. Durable transaction finalization (`deleteIfExists(txFile)` distinguishing unlink vs post-unlink dir sync).
     */
    private fun executeTransaction(
        mutation: String,
        baselineId: String?,
        sha: String?,
        prevState: ValidatedRegistryState,
        nextEntries: List<Map<String, Any?>>,
        rawEvents: List<Map<String, Any?>>,
        primaryEntry: Map<String, Any?>?,
        auditBefore: AuditLogSnapshot,
        stagedModel: StagedModelSpec? = null,
    ): BaselineMutationResult {
        val txId = UUID.randomUUID().toString()
        val nowIso = Instant.ofEpochMilli(nowMs()).toString()
        val intendedEvents = rawEvents.mapIndexed { idx, ev ->
            val seq = auditBefore.lastSeq + 1L + idx
            linkedMapOf<String, Any?>(
                "schema" to EVENT_SCHEMA,
                "seq" to seq,
                "tx_id" to txId,
                "event_id" to "$txId:$idx",
                "at" to nowIso,
            ) + ev
        }
        val intendedJson = Json.write(mapOf("schema" to SCHEMA, "entries" to nextEntries))
        val intendedSha = sha256Bytes(intendedJson.toByteArray(Charsets.UTF_8))
        val stagedModelCreated = stagedModel != null && !stagedModel.existedBefore
        val quarantineRelPath = if (stagedModelCreated) "baselines/$UNCOMMITTED_SUBDIR/${txId}_${stagedModel!!.sha256}.json" else null

        val txDoc = linkedMapOf<String, Any?>(
            "schema" to TX_SCHEMA,
            "tx_id" to txId,
            "mutation" to mutation,
            "created_at" to nowIso,
            "baseline_id" to baselineId,
            "sha256" to sha,
            "prev_registry_exists" to prevState.exists,
            "prev_registry_sha256" to prevState.rawSha256,
            "intended_registry_sha256" to intendedSha,
            "intended_events" to intendedEvents,
            "staged_model_sha256" to stagedModel?.sha256,
            "staged_model_created" to stagedModelCreated,
            "quarantine_rel_path" to quarantineRelPath,
            "state" to "INTENT_WRITTEN",
        )
        val warnings = ArrayList<String>()
        val prevActiveSha = prevState.entries.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String

        // Step 2: Durable transaction intent creation (MUST succeed before any model or registry write!)
        try {
            val intentRes = writer.writeAtomic(txFile, Json.write(txDoc))
            intentRes.dirSyncWarning?.let { warnings += it }
        } catch (e: PostCommitDirSyncException) {
            // Intent file written in dcache but parent-dir sync failed -> DO NOT advance to model/registry writes!
            // Attempt clean unlink of the unsynced intent journal; fail closed if cleanup fails.
            val cleanupNote = try {
                writer.deleteIfExists(txFile)
                null
            } catch (ce: PostUnlinkDirSyncException) {
                val msg = "intent journal unlinked after dir-sync failure, but post-unlink dir sync also failed: ${ce.message}"
                recoveryBlockedReason = msg
                msg
            } catch (ce: Throwable) {
                val msg = "intent journal dir-sync failed and unlinking $TX_FILE failed (journal may remain on disk): ${ce.message}"
                recoveryBlockedReason = msg
                msg
            }
            if (cleanupNote != null) warnings += cleanupNote
            return BaselineMutationResult(
                status = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                reasons = listOf("transaction intent parent-directory sync failed before commit (aborted safely): ${e.message ?: e}"),
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = prevActiveSha,
                message = "$mutation failed before commit (intent directory sync failed): ${e.message ?: e}",
            )
        } catch (e: Throwable) {
            return BaselineMutationResult(
                status = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                reasons = listOf("transaction intent write failed before commit: ${e.message ?: e}"),
                txId = txId,
                verifiedActiveSha = prevActiveSha,
                message = "$mutation failed before commit (journal write failed): ${e.message ?: e}",
            )
        }

        // Step 3: Durable content-addressed model persistence (when required) BEFORE registry replacement!
        if (stagedModelCreated) {
            val staged = stagedModel!!
            val dst = File(models, "${staged.sha256}.json")
            try {
                val modelRes = writer.writeAtomic(dst, staged.canonicalJson)
                modelRes.dirSyncWarning?.let { warnings += it }
            } catch (e: PostCommitDirSyncException) {
                // Model file exists in dcache but model-directory sync failed -> DO NOT commit registry!
                // Retain txFile so startup recovery can quarantine the uncommitted model safely and block mutations until resolved.
                val msg = "model-directory sync failed before registry commit (registry unchanged; tx journal retained for recovery): ${e.message ?: e}"
                recoveryBlockedReason = msg
                warnings += msg
                return BaselineMutationResult(
                    status = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                    reasons = listOf(msg),
                    warnings = warnings,
                    txId = txId,
                    verifiedActiveSha = prevActiveSha,
                    message = "$mutation aborted before registry commit (model directory sync failed): ${e.message ?: e}",
                )
            } catch (e: Throwable) {
                // Model write failed pre-commit -> clean up txFile if model file does not exist; else retain txFile for quarantine recovery!
                if (!dst.exists()) {
                    try {
                        writer.deleteIfExists(txFile)
                    } catch (ce: Throwable) {
                        val warn = "model write failed before commit, and clearing tx journal failed: ${ce.message}"
                        recoveryBlockedReason = warn
                        warnings += warn
                    }
                } else {
                    val warn = "model write threw (${e.message}), yet ${dst.name} exists; tx journal retained for recovery"
                    recoveryBlockedReason = warn
                    warnings += warn
                }
                return BaselineMutationResult(
                    status = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                    reasons = listOf("candidate model persistence failed before registry commit: ${e.message ?: e}"),
                    warnings = warnings,
                    txId = txId,
                    verifiedActiveSha = prevActiveSha,
                    message = "$mutation failed before commit (model write failed): ${e.message ?: e}",
                )
            }
        }

        // Steps 4 & 5 (COMMIT BOUNDARY): Atomic replacement of baseline_registry.json + registry parent-dir sync
        try {
            val regRes = writer.writeAtomic(file, intendedJson)
            regRes.dirSyncWarning?.let { warnings += it }
        } catch (e: PostCommitDirSyncException) {
            // Replacement succeeded in kernel, parent-dir sync failed!
            // Verify visible registry identity, RETAIN txFile, DEFER committed audit events, and BLOCK further mutations/acquisitions!
            val diskSha = readRegistryHashOrNull()
            if (diskSha != intendedSha) {
                val msg = "indeterminate state after post-replacement dir sync error for tx $txId: visible disk hash ${diskSha?.take(12) ?: "MISSING"} != intended ${intendedSha.take(12)}; journal retained"
                recoveryBlockedReason = msg
                return BaselineMutationResult(
                    status = BaselinePersistenceStatus.INDETERMINATE,
                    reasons = listOf(msg),
                    txId = txId,
                    verifiedActiveSha = runCatching { activeSha() }.getOrNull(),
                    message = msg,
                )
            }
            val visibleActive = nextEntries.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String
            val durabilityWarn = "visible registry updated on disk (hash ${intendedSha.take(12)}), but registry parent-directory sync failed " +
                "(durability unresolved across power loss; tx journal retained and committed audit events deferred until recovery syncs directory): ${e.message ?: e}"
            recoveryBlockedReason = durabilityWarn
            warnings += durabilityWarn
            return BaselineMutationResult(
                status = BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING,
                entry = primaryEntry,
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = visibleActive,
                message = "$mutation visible on disk with UNRESOLVED DIRECTORY DURABILITY: $durabilityWarn",
            )
        } catch (e: Throwable) {
            // Pre-commit replacement error (e.g., AtomicReplaceFailedException): NEVER assume intact without verifying disk!
            val diskState = runCatching {
                readValidatedRegistryState(
                    allowUnresolvedTxArtifact = true,
                    allowedUncommittedFirstInitModelSha = if (!prevState.exists && stagedModelCreated) stagedModel?.sha256 else null,
                )
            }.getOrNull()
            val matchesPrev = diskState != null && (
                (!prevState.exists && !diskState.exists) ||
                    (prevState.exists && diskState.exists && diskState.rawSha256 == prevState.rawSha256)
                )
            if (matchesPrev) {
                // Disk verified strictly equal to previous state. If we created a new model file, quarantine it first!
                var rollbackBlocked: String? = null
                if (stagedModelCreated) {
                    val staged = stagedModel!!
                    val referencedByPrev = diskState!!.entries.any { it["sha256"] == staged.sha256 }
                    if (!referencedByPrev) {
                        try {
                            reconcileUncommittedStagedModel(txId, staged.sha256, quarantineRelPath)
                        } catch (qe: Throwable) {
                            rollbackBlocked = "uncommitted tx $txId verified intact, but quarantining staged model failed (journal retained): ${qe.message}"
                        }
                    }
                }
                if (rollbackBlocked == null) {
                    try {
                        writer.deleteIfExists(txFile)
                    } catch (ce: PostUnlinkDirSyncException) {
                        rollbackBlocked = "uncommitted tx $txId verified intact and journal unlinked, but post-unlink dir sync failed: ${ce.message}"
                    } catch (ce: Throwable) {
                        rollbackBlocked = "uncommitted tx $txId verified intact, but unlinking tx journal failed (journal may remain on disk): ${ce.message}"
                    }
                }
                if (rollbackBlocked != null) {
                    recoveryBlockedReason = rollbackBlocked
                    warnings += rollbackBlocked
                }
                val verifiedActive = diskState!!.entries.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String
                return BaselineMutationResult(
                    status = BaselinePersistenceStatus.FAILED_UNCOMMITTED,
                    reasons = listOf("registry atomic replacement failed (previous registry verified intact on disk): ${e.message ?: e}"),
                    warnings = warnings,
                    txId = txId,
                    verifiedActiveSha = verifiedActive,
                    message = "$mutation failed before commit (previous registry verified intact): ${e.message ?: e}",
                )
            }
            val matchesIntended = diskState != null && diskState.exists && diskState.rawSha256 == intendedSha
            val detail = if (matchesIntended) {
                "ambiguous replacement error for tx $txId: exception thrown (${e.message}), yet disk matches intended hash ${intendedSha.take(12)}; journal preserved"
            } else {
                "ambiguous replacement error for tx $txId: exception thrown (${e.message}), and disk hash ${diskState?.rawSha256?.take(12) ?: "UNREADABLE"} matches neither previous nor intended; journal preserved"
            }
            recoveryBlockedReason = detail
            return BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(detail),
                txId = txId,
                verifiedActiveSha = diskState?.entries?.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String,
                message = detail,
            )
        }

        // Step 6: Idempotent post-commit audit-event persistence (runs ONLY AFTER registry + parent-dir sync succeeded!)
        var auditFailure: String? = null
        try {
            val currentAudit = readAuditLog()
            for (ev in intendedEvents) {
                val eid = ev["event_id"]?.toString()
                if (eid != null && eid in currentAudit.eventIds) continue
                val evRes = writer.appendLine(eventsFile, Json.write(ev, indent = 0).replace("\n", ""))
                evRes.dirSyncWarning?.let { warnings += it }
            }
        } catch (e: PostCommitDirSyncException) {
            auditFailure = "audit log created/appended, but parent directory sync failed (tx journal retained): ${e.message ?: e}"
            warnings += auditFailure
        } catch (e: Throwable) {
            auditFailure = "registry committed, but audit event append failed (tx journal retained for recovery): ${e.message ?: e}"
            warnings += auditFailure
        }

        val verifiedActive = nextEntries.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String

        if (auditFailure != null) {
            recoveryBlockedReason = auditFailure
            return BaselineMutationResult(
                status = BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING,
                entry = primaryEntry,
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = verifiedActive,
                message = "$mutation COMMITTED on disk with audit warning: $auditFailure",
            )
        }

        // Step 7: Durable transaction finalization — explicitly distinguish unlink failure vs post-unlink dir sync failure!
        return try {
            val delRes = writer.deleteIfExists(txFile)
            delRes.dirSyncWarning?.let { warnings += it }
            BaselineMutationResult(
                status = BaselinePersistenceStatus.COMMITTED,
                entry = primaryEntry,
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = verifiedActive,
                message = "$mutation committed durably (tx ${txId.take(8)})",
            )
        } catch (e: PostUnlinkDirSyncException) {
            val cleanupWarn = "registry and audit log committed and tx journal unlinked, but post-unlink parent directory sync failed (finalization durability unresolved): ${e.message ?: e}"
            warnings += cleanupWarn
            recoveryBlockedReason = cleanupWarn
            BaselineMutationResult(
                status = BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING,
                entry = primaryEntry,
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = verifiedActive,
                message = "$mutation COMMITTED with post-unlink directory sync warning: $cleanupWarn",
            )
        } catch (e: Throwable) {
            val cleanupWarn = "registry and audit log committed, but unlinking tx journal $TX_FILE failed (journal may remain on disk for idempotent recovery): ${e.message ?: e}"
            warnings += cleanupWarn
            recoveryBlockedReason = cleanupWarn
            BaselineMutationResult(
                status = BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING,
                entry = primaryEntry,
                warnings = warnings,
                txId = txId,
                verifiedActiveSha = verifiedActive,
                message = "$mutation COMMITTED with journal unlink failure: $cleanupWarn",
            )
        }
    }

    private fun readRegistryHashOrNull(): String? = runCatching {
        if (!file.isFile) null else sha256Bytes(file.readBytes())
    }.getOrNull()

    private fun ensureMutationAllowed() {
        val blocked = recoveryBlockedReason
        if (blocked != null) {
            throw RegistryRecoveryBlockedException("registry mutations blocked until recovery resolves: $blocked")
        }
        if (txFile.exists()) {
            throw RegistryRecoveryBlockedException("unresolved transaction journal $TX_FILE present; run recovery before mutating")
        }
    }

    @Suppress("UNCHECKED_CAST")
    fun entries(): List<Map<String, Any?>> = synchronized(lock) {
        runCatching { readValidatedRegistryState().entries }.getOrDefault(emptyList())
    }

    /** Strict read used by controllers and diagnostics to surface missing/malformed registry errors explicitly. */
    @Throws(RegistryIntegrityException::class)
    fun entriesStrict(): List<Map<String, Any?>> = synchronized(lock) {
        readValidatedRegistryState().entries
    }

    fun activeSha(): String? = synchronized(lock) {
        entries().lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as String?
    }

    /** gate-passed baselines awaiting explicit operator activation or rejection */
    fun pendingCandidates(): List<Map<String, Any?>> = synchronized(lock) {
        entries().filter { it["status"] == "CANDIDATE" && it["active"] != true }
    }

    fun latestPendingCandidate(): Map<String, Any?>? = synchronized(lock) { pendingCandidates().lastOrNull() }

    /** load and hash-verify a stored model file (baselines/<sha>.json) without changing registry state */
    fun loadVerifiedModel(sha: String): Map<String, Any?>? =
        (inspectModel(sha) as? ModelLoadResult.Verified)?.model

    /**
     * Read-only inspection of a stored baseline model file, distinguishing missing, malformed, and hash-mismatched
     * files explicitly without mutating any registry state.
     */
    fun inspectModel(sha: String?): ModelLoadResult = synchronized(lock) {
        if (sha.isNullOrBlank()) return@synchronized ModelLoadResult.Missing(sha)
        verifyModelFileIntegrity(File(models, "$sha.json"), sha)
    }

    /** 010Q: the audit trail, one JSON object per line, oldest first (torn lines preserved on disk and reported via [auditIntegrityWarnings]) */
    fun events(): List<Map<String, Any?>> = synchronized(lock) {
        runCatching { readAuditLog().validEvents }.getOrDefault(emptyList())
    }

    /**
     * 010Q: every VALID entry recorded by an older gate is demoted (kept, never deleted): it was promoted without the
     * criteria the current gate applies.  Returns the demoted entries.
     */
    fun requalify(): List<Map<String, Any?>> = synchronized(lock) {
        ensureMutationAllowed()
        val stale = readValidatedRegistryState().entries.filter { it["status"] == "VALID" && it["gate"] !in BaselineGate.ACCEPTED_GATES }
        for (e in stale) demote(
            e["baseline_id"]?.toString(),
            e["sha256"]?.toString(),
            "recorded by ${e["gate"] ?: "deltabox.baseline_gate/1"}, which did not apply every acquisition criterion of the " +
                "registered protocol; re-qualification under ${BaselineGate.VERSION} requires a new BES",
            "requalify on load",
        )
        stale
    }

    /**
     * 010Q: records that a baseline must not be used (for example after the independent verifier failed it): the entry
     * becomes INVALID and inactive with [reason]; its model file and the session evidence are kept.
     */
    fun demote(baselineId: String?, sha: String?, reason: String, by: String): Boolean = synchronized(lock) {
        ensureMutationAllowed()
        val prev = readValidatedRegistryState()
        val list = prev.entries
        val i = list.indexOfFirst { it["baseline_id"] == baselineId && it["sha256"] == sha && it["status"] == "VALID" }
        if (i < 0) return@synchronized false
        val audit = readAuditLog()
        val nextSeq = audit.lastSeq + 1L
        val ev = linkedMapOf<String, Any?>(
            "event" to "DEMOTED",
            "baseline_id" to baselineId,
            "sha256" to sha,
            "from" to mapOf("status" to "VALID", "active" to list[i]["active"]),
            "to" to mapOf("status" to "INVALID", "active" to false),
            "reason" to reason,
            "by" to by,
        )
        val e = list[i] + mapOf(
            "status" to "INVALID",
            "active" to false,
            "reasons" to listOf(reason),
            "promoted" to mapOf("status" to "VALID", "active" to list[i]["active"], "reasons" to list[i]["reasons"], "gate" to list[i]["gate"]),
            "demoted" to mapOf("at" to Instant.ofEpochMilli(nowMs()).toString(), "by" to by, "event_seq" to nextSeq),
        )
        val next = list.toMutableList().also { it[i] = e }
        val res = executeTransaction("DEMOTE", baselineId, sha, prev, next, listOf(ev), e, audit)
        if (res.status == BaselinePersistenceStatus.FAILED_UNCOMMITTED || res.status == BaselinePersistenceStatus.INDETERMINATE) {
            throw IOException(res.message)
        }
        true
    }

    /**
     * a baseline file written before this registry existed (bes_latest.json) was promoted without any acquisition gate:
     * it is recorded INVALID (kept, not deleted) and never used
     */
    fun migrateLegacy() = synchronized(lock) {
        val legacy = File(dir, LEGACY_FILE)
        if (!legacy.isFile) return@synchronized
        ensureMutationAllowed()
        val prev = readValidatedRegistryState()
        val sha = runCatching {
            @Suppress("UNCHECKED_CAST") Bes.sha256(JsonRead.parse(legacy.readText()) as Map<String, Any?>)
        }.getOrNull()
        if (prev.entries.any { it["sha256"] == sha && it["source"] == LEGACY_FILE }) return@synchronized
        @Suppress("UNCHECKED_CAST") val m = runCatching { JsonRead.parse(legacy.readText()) as Map<String, Any?> }.getOrNull()
        val coverage = (m?.get("class_counts") as? Map<*, *>)?.let { " class counts $it" } ?: ""
        val e = linkedMapOf<String, Any?>(
            "baseline_id" to m?.get("baseline_id"),
            "sha256" to sha,
            "status" to "INVALID",
            "active" to false,
            "source" to LEGACY_FILE,
            "reasons" to listOf("promoted before the 010N gate: acquisition validity never checked$coverage"),
            "recorded" to Instant.ofEpochMilli(nowMs()).toString(),
        )
        val ev = linkedMapOf<String, Any?>(
            "event" to "RECORDED",
            "baseline_id" to e["baseline_id"],
            "sha256" to sha,
            "status" to "INVALID",
            "active" to false,
            "reasons" to e["reasons"],
            "by" to "legacy migration",
        )
        val audit = readAuditLog()
        val res = executeTransaction("MIGRATE_LEGACY", e["baseline_id"]?.toString(), sha, prev, prev.entries + listOf(e), listOf(ev), e, audit)
        if (res.status == BaselinePersistenceStatus.FAILED_UNCOMMITTED || res.status == BaselinePersistenceStatus.INDETERMINATE) {
            throw IOException(res.message)
        }
    }

    /** Detailed journaled candidate consideration using strict intent-before-model-before-registry ordering. */
    fun considerDetailed(manifest: Map<String, Any?>, model: Map<String, Any?>?, sha: String?): BaselineMutationResult = synchronized(lock) {
        try {
            ensureMutationAllowed()
        } catch (e: Throwable) {
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(e.message ?: e.toString()),
                verifiedActiveSha = runCatching { activeSha() }.getOrNull(),
                message = e.message ?: e.toString(),
            )
        }
        val prev = try {
            readValidatedRegistryState()
        } catch (e: Throwable) {
            val msg = e.message ?: e.toString()
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }
        val audit = try {
            readAuditLog()
        } catch (e: Throwable) {
            val msg = "audit log unreadable: ${e.message ?: e}"
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }

        val assessment = BaselineGateV4.evaluate(manifest, model)
        val why = assessment.reasons.toMutableList()
        if (model != null && sha != Bes.sha256(model)) why += "model SHA-256 does not match"
        val passedGate = why.isEmpty()
        val effectiveVerdict = if (!passedGate) BaselineQualityVerdict.INELIGIBLE else assessment.verdict

        val stagedModel = if (passedGate && model != null && !sha.isNullOrBlank()) {
            val dst = File(models, "$sha.json")
            StagedModelSpec(
                sha256 = sha,
                canonicalJson = Bes.canonical(model),
                existedBefore = dst.isFile,
            )
        } else null

        val status = if (passedGate) "CANDIDATE" else "INVALID"
        val nowIso = Instant.ofEpochMilli(nowMs()).toString()
        val e = linkedMapOf<String, Any?>(
            "baseline_id" to model?.get("baseline_id"),
            "sha256" to sha,
            "status" to status,
            "quality_verdict" to effectiveVerdict.name,
            "active" to false,
            "source" to "session ${manifest["run_id"]} seal ${manifest["seal_sha256"]}",
            "reasons" to why,
            "warnings" to assessment.warnings,
            "excluded_slot_count" to assessment.excludedSlotCount,
            "excluded_slots" to assessment.excludedSlots.toSortedMap().mapKeys { it.key.toString() },
            "coverage_summary" to assessment.coverageSummary,
            "recorded" to nowIso,
            "gate" to BaselineGateV4.VERSION,
        ) + (if (passedGate && model != null) mapOf(
            "schema" to model["schema"],
            "rules_version" to (model["rules"] as? Map<*, *>)?.get("version"),
            "setup_label" to (model["fingerprint"] as? Map<*, *>)?.get("setup_label"),
        ) else emptyMap())

        val ev = linkedMapOf<String, Any?>(
            "event" to if (passedGate) "CANDIDATE_RECORDED" else "RECORDED",
            "baseline_id" to e["baseline_id"],
            "sha256" to sha,
            "status" to status,
            "quality_verdict" to effectiveVerdict.name,
            "active" to false,
            "reasons" to why,
            "warnings" to assessment.warnings,
            "excluded_slot_count" to assessment.excludedSlotCount,
            "gate" to BaselineGateV4.VERSION,
            "by" to "BES gate",
        )
        executeTransaction(
            mutation = "CONSIDER",
            baselineId = e["baseline_id"]?.toString(),
            sha = sha,
            prevState = prev,
            nextEntries = prev.entries + listOf(e),
            rawEvents = listOf(ev),
            primaryEntry = e,
            auditBefore = audit,
            stagedModel = stagedModel,
        )
    }

    /** Backward-compatible consider() delegating to [considerDetailed]. */
    fun consider(manifest: Map<String, Any?>, model: Map<String, Any?>?, sha: String?): Map<String, Any?> {
        val res = considerDetailed(manifest, model, sha)
        if (res.entry != null && (res.status == BaselinePersistenceStatus.COMMITTED || res.status == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING)) {
            return res.entry
        }
        throw IOException(res.message.ifBlank { "consider failed (${res.status})" })
    }

    /** Detailed journaled operator activation returning honest [BaselineMutationResult]. */
    fun activateCandidateDetailed(
        baselineId: String?,
        sha: String?,
        by: String,
        note: String? = null,
        cfg: DualConfig? = null,
        setupLabel: String? = null,
    ): BaselineMutationResult = synchronized(lock) {
        try {
            ensureMutationAllowed()
        } catch (e: Throwable) {
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(e.message ?: e.toString()),
                verifiedActiveSha = runCatching { activeSha() }.getOrNull(),
                message = e.message ?: e.toString(),
            )
        }
        val prev = try {
            readValidatedRegistryState()
        } catch (e: Throwable) {
            val msg = e.message ?: e.toString()
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }
        val audit = try {
            readAuditLog()
        } catch (e: Throwable) {
            val msg = "audit log unreadable: ${e.message ?: e}"
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }

        val why = ArrayList<String>()
        if (by.isBlank()) why += "operator identity/attribution required"
        val list = prev.entries
        val idx = list.indexOfLast { it["baseline_id"] == baselineId && it["sha256"] == sha }
        val verifiedActiveNow = list.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String
        if (idx < 0) {
            val r = why + "no registry entry for $baselineId / $sha"
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.REFUSED,
                reasons = r,
                verifiedActiveSha = verifiedActiveNow,
                message = "baseline $baselineId activation refused: ${r.joinToString("; ")}",
            )
        }
        val cur = list[idx]
        if (cur["status"] != "CANDIDATE") why += "entry for $baselineId is ${cur["status"]}, not a pending CANDIDATE"
        if (cur["gate"] !in BaselineGate.ACCEPTED_GATES) why += "candidate gate ${cur["gate"]} not in ${BaselineGate.ACCEPTED_GATES}"

        val modelRes = inspectModel(sha)
        val model = (modelRes as? ModelLoadResult.Verified)?.model
        when (modelRes) {
            is ModelLoadResult.Missing -> why += "candidate model file unreadable or missing"
            is ModelLoadResult.Corrupt -> why += "candidate model file unreadable or malformed (${modelRes.reason})"
            is ModelLoadResult.HashMismatch -> why += "candidate model integrity: does not hash to $sha"
            is ModelLoadResult.Verified -> {
                if (!Bes.isSupportedBaseline(model!!))
                    why += "unsupported baseline schema/rules ${model["schema"]} ${(model["rules"] as? Map<*, *>)?.get("version")}"
                val created = runCatching { Instant.parse(model["created"] as String).toEpochMilli() }.getOrNull()
                val maxAge = ((model["rules"] as? Map<*, *>)?.get("max_age_hours") as? Number)?.toDouble()
                    ?: (Bes.RULES["max_age_hours"] as Number).toDouble()
                val ageH = created?.let { (nowMs() - it) / 3.6e6 }
                if (ageH == null) why += "candidate creation time unreadable"
                else if (ageH < 0) why += "candidate created in the future (%.1f h)".format(ageH)
                else if (ageH > maxAge) why += "candidate age %.1f h exceeds %.0f h".format(ageH, maxAge)
                if (cfg != null && setupLabel != null) {
                    val nowFp = M4Analyzer.fingerprint(cfg, emptyMap(), setupLabel, null)
                    val skip = setOf("app_version", "tuner_type_rx_a", "tuner_type_rx_b")
                    val diff = Bes.incompatibilities(model, nowFp.filterKeys { it !in skip }).filter { d -> skip.none { d.startsWith("$it:") } }
                    if (diff.isNotEmpty()) why += "candidate incompatible with current configuration: $diff"
                }
            }
        }

        if (why.isNotEmpty()) {
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.REFUSED,
                reasons = why,
                verifiedActiveSha = verifiedActiveNow,
                message = "baseline $baselineId activation refused: ${why.joinToString("; ")}",
            )
        }

        val superseded = list.filter { it["active"] == true }
        val eventsToAppend = ArrayList<Map<String, Any?>>(superseded.size + 1)
        for (old in superseded) {
            eventsToAppend += linkedMapOf<String, Any?>(
                "event" to "SUPERSEDED",
                "baseline_id" to old["baseline_id"],
                "sha256" to old["sha256"],
                "by" to baselineId,
                "operator" to by,
            )
        }
        val createdMs = Instant.parse(model!!["created"] as String).toEpochMilli()
        val ageH = (nowMs() - createdMs) / 3.6e6
        val at = Instant.ofEpochMilli(nowMs()).toString()
        val activatedSeq = audit.lastSeq + 1L + superseded.size
        eventsToAppend += linkedMapOf<String, Any?>(
            "event" to "ACTIVATED",
            "baseline_id" to baselineId,
            "sha256" to sha,
            "status" to "VALID",
            "active" to true,
            "gate" to cur["gate"],
            "age_hours" to ageH,
            "by" to by,
            "note" to note,
            "supersedes_sha256" to superseded.mapNotNull { it["sha256"] },
        )
        val updated = cur + mapOf(
            "status" to "VALID",
            "active" to true,
            "candidate_recorded" to cur["recorded"],
            "activation" to linkedMapOf(
                "at" to at,
                "by" to by,
                "note" to note,
                "event_seq" to activatedSeq,
                "age_hours" to ageH,
            ),
        )
        val next = list.mapIndexed { i, item ->
            when {
                i == idx -> updated
                item["active"] == true -> item + ("active" to false)
                else -> item
            }
        }
        executeTransaction("ACTIVATE", baselineId, sha, prev, next, eventsToAppend, updated, audit)
    }

    /** Backward-compatible activateCandidate() delegating to [activateCandidateDetailed]. */
    fun activateCandidate(
        baselineId: String?,
        sha: String?,
        by: String,
        note: String? = null,
        cfg: DualConfig? = null,
        setupLabel: String? = null,
    ): Pair<Map<String, Any?>?, List<String>> {
        val res = activateCandidateDetailed(baselineId, sha, by, note, cfg, setupLabel)
        return when (res.status) {
            BaselinePersistenceStatus.COMMITTED, BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING -> res.entry to emptyList()
            BaselinePersistenceStatus.REFUSED -> null to res.reasons
            BaselinePersistenceStatus.FAILED_UNCOMMITTED, BaselinePersistenceStatus.INDETERMINATE -> throw IOException(res.message)
        }
    }

    /** Detailed journaled operator rejection returning honest [BaselineMutationResult]. */
    fun rejectCandidateDetailed(
        baselineId: String?,
        sha: String?,
        reason: String,
        by: String,
    ): BaselineMutationResult = synchronized(lock) {
        try {
            ensureMutationAllowed()
        } catch (e: Throwable) {
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(e.message ?: e.toString()),
                verifiedActiveSha = runCatching { activeSha() }.getOrNull(),
                message = e.message ?: e.toString(),
            )
        }
        val prev = try {
            readValidatedRegistryState()
        } catch (e: Throwable) {
            val msg = e.message ?: e.toString()
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }
        val audit = try {
            readAuditLog()
        } catch (e: Throwable) {
            val msg = "audit log unreadable: ${e.message ?: e}"
            recoveryBlockedReason = msg
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.INDETERMINATE,
                reasons = listOf(msg),
                message = msg,
            )
        }

        val why = ArrayList<String>()
        if (by.isBlank()) why += "operator identity/attribution required"
        if (reason.isBlank()) why += "rejection reason required"
        val list = prev.entries
        val idx = list.indexOfLast { it["baseline_id"] == baselineId && it["sha256"] == sha }
        val verifiedActiveNow = list.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String
        if (idx < 0) {
            val r = why + "no registry entry for $baselineId / $sha"
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.REFUSED,
                reasons = r,
                verifiedActiveSha = verifiedActiveNow,
                message = "baseline $baselineId rejection refused: ${r.joinToString("; ")}",
            )
        }
        val cur = list[idx]
        if (cur["status"] != "CANDIDATE") why += "entry for $baselineId is ${cur["status"]}, not a pending CANDIDATE"
        if (why.isNotEmpty()) {
            return@synchronized BaselineMutationResult(
                status = BaselinePersistenceStatus.REFUSED,
                reasons = why,
                verifiedActiveSha = verifiedActiveNow,
                message = "baseline $baselineId rejection refused: ${why.joinToString("; ")}",
            )
        }
        val at = Instant.ofEpochMilli(nowMs()).toString()
        val seq = audit.lastSeq + 1L
        val ev = linkedMapOf<String, Any?>(
            "event" to "REJECTED",
            "baseline_id" to baselineId,
            "sha256" to sha,
            "status" to "REJECTED",
            "active" to false,
            "reason" to reason,
            "by" to by,
        )
        val updated = cur + mapOf(
            "status" to "REJECTED",
            "active" to false,
            "reasons" to listOf("rejected by operator: $reason"),
            "rejection" to linkedMapOf("at" to at, "by" to by, "reason" to reason, "event_seq" to seq),
        )
        val next = list.toMutableList().also { it[idx] = updated }
        executeTransaction("REJECT", baselineId, sha, prev, next, listOf(ev), updated, audit)
    }

    /** Backward-compatible rejectCandidate() delegating to [rejectCandidateDetailed]. */
    fun rejectCandidate(baselineId: String?, sha: String?, reason: String, by: String): Pair<Map<String, Any?>?, List<String>> {
        val res = rejectCandidateDetailed(baselineId, sha, reason, by)
        return when (res.status) {
            BaselinePersistenceStatus.COMMITTED, BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING -> res.entry to emptyList()
            BaselinePersistenceStatus.REFUSED -> null to res.reasons
            BaselinePersistenceStatus.FAILED_UNCOMMITTED, BaselinePersistenceStatus.INDETERMINATE -> throw IOException(res.message)
        }
    }

    /**
     * the active baseline for an investigation with [cfg] and [setupLabel], or the precise reason it is refused.  Checks
     * recovery health, strict registry integrity, presence, validity, integrity, schema and rules, age, and every
     * fingerprint field known before acquisition.
     */
    fun forInvestigation(cfg: DualConfig, setupLabel: String): BaselineUse = synchronized(lock) {
        val blocked = recoveryBlockedReason
        if (blocked != null) {
            return@synchronized BaselineUse.Refused("baseline registry blocked by unresolved persistence/recovery issue: $blocked")
        }
        if (txFile.exists()) {
            return@synchronized BaselineUse.Refused("baseline registry has an unresolved transaction journal ($TX_FILE); recovery required")
        }
        val state = try {
            readValidatedRegistryState()
        } catch (e: Throwable) {
            return@synchronized BaselineUse.Refused("baseline registry integrity error: ${e.message ?: e}")
        }
        val entriesList = state.entries
        val sha = entriesList.lastOrNull { it["status"] == "VALID" && it["active"] == true }?.get("sha256") as? String
            ?: return@synchronized BaselineUse.Refused(
                entriesList.lastOrNull { it["status"] == "CANDIDATE" && it["active"] != true }?.let { c ->
                    "no active baseline: candidate ${c["baseline_id"]} passed gate checks and awaits explicit operator activation"
                } ?: ("no valid baseline: " + (entriesList.lastOrNull()?.let {
                    "the last baseline (${it["baseline_id"]}) is ${it["status"]}: ${it["reasons"]}"
                } ?: "none has been recorded")),
            )
        val gate = entriesList.last { it["sha256"] == sha && it["status"] == "VALID" }["gate"]
        if (gate !in BaselineGate.ACCEPTED_GATES) {
            return@synchronized BaselineUse.Refused(
                "active baseline was recorded by ${gate ?: "deltabox.baseline_gate/1"}, not ${BaselineGate.VERSION}: it must be re-qualified",
            )
        }
        val model = when (val mr = inspectModel(sha)) {
            is ModelLoadResult.Verified -> mr.model
            is ModelLoadResult.HashMismatch -> return@synchronized BaselineUse.Refused("active baseline integrity: its model no longer hashes to $sha")
            is ModelLoadResult.Missing -> return@synchronized BaselineUse.Refused("active baseline $sha unreadable: model file missing")
            is ModelLoadResult.Corrupt -> return@synchronized BaselineUse.Refused("active baseline $sha unreadable: ${mr.reason}")
        }
        if (!Bes.isSupportedBaseline(model)) {
            return@synchronized BaselineUse.Refused("baseline schema/rules ${model["schema"]} ${(model["rules"] as? Map<*, *>)?.get("version")} not supported")
        }
        val created = runCatching { Instant.parse(model["created"] as String).toEpochMilli() }.getOrNull()
            ?: return@synchronized BaselineUse.Refused("baseline creation time unreadable")
        val ageH = (nowMs() - created) / 3.6e6
        val maxAge = ((model["rules"] as? Map<*, *>)?.get("max_age_hours") as? Number)?.toDouble()
            ?: (Bes.RULES["max_age_hours"] as Number).toDouble()
        if (ageH < 0) return@synchronized BaselineUse.Refused("baseline created in the future (%.1f h)".format(ageH))
        if (ageH > maxAge) return@synchronized BaselineUse.Refused("baseline age %.1f h exceeds %.0f h".format(ageH, maxAge))
        val now = M4Analyzer.fingerprint(cfg, emptyMap(), setupLabel, null)
        val skip = setOf("app_version", "tuner_type_rx_a", "tuner_type_rx_b")
        val diff = Bes.incompatibilities(model, now.filterKeys { it !in skip }).filter { d -> skip.none { d.startsWith("$it:") } }
        if (diff.isNotEmpty()) return@synchronized BaselineUse.Refused("baseline incompatible with this configuration: $diff")
        BaselineUse.Usable(model, sha, model["baseline_id"].toString())
    }

    /**
     * 010S: re-qualifies a BES that an earlier gate refused, from its sealed evidence, without new acquisition.
     * Applies the exact same intent-before-model-before-registry ordering as [considerDetailed].
     */
    fun requalifyRecorded(
        manifest: Map<String, Any?>,
        model: Map<String, Any?>,
        sha: String,
        seal: String,
        verifier: Map<String, Any?>,
        by: String,
    ): Pair<Map<String, Any?>?, List<String>> = synchronized(lock) {
        ensureMutationAllowed()
        val prev = readValidatedRegistryState()
        val audit = readAuditLog()
        val why = ArrayList<String>()
        val id = model["baseline_id"]?.toString()
        val refused = prev.entries.lastOrNull { it["baseline_id"] == id && it["sha256"] == sha }
        if (refused == null) why += "no registry entry for $id / $sha"
        else if (refused["status"] != "INVALID") why += "entry for $id is ${refused["status"]}, not a refused baseline"
        if (refused?.get("source")?.toString()?.endsWith("seal $seal") != true) why += "registry entry does not name seal $seal"
        if (Bes.sha256(model) != sha) why += "model does not hash to $sha"
        why += BaselineGate.evaluate(manifest + ("seal_sha256" to seal), model)
        val ba = verifier["baseline_assessment"] as? Map<*, *>
        if (verifier["verifier"] != "verify_android_m4_session/2" || verifier["verdict"] != "PASS" || verifier["session"] != manifest["run_id"] ||
            (ba?.get("eligibility") as? Map<*, *>)?.get("pass") != true || ba["baseline_sha256"] != sha
        ) {
            why += "independent verifier result is not PASS with an eligible baseline $sha for ${manifest["run_id"]}"
        }
        val created = runCatching { Instant.parse(model["created"] as String).toEpochMilli() }.getOrNull()
        val maxAge = (Bes.RULES["max_age_hours"] as Number).toDouble()
        val ageH = created?.let { (nowMs() - it) / 3.6e6 }
        if (ageH == null || ageH < 0 || ageH > maxAge) why += "baseline age ${ageH?.let { "%.2f h".format(it) }} outside 0..${maxAge.toInt()} h"
        if (why.isNotEmpty()) return@synchronized null to why

        val stagedModel = StagedModelSpec(
            sha256 = sha,
            canonicalJson = Bes.canonical(model),
            existedBefore = File(models, "$sha.json").isFile,
        )
        val prior = audit.validEvents.lastOrNull { it["baseline_id"] == id && it["sha256"] == sha }?.get("seq")
        val superseded = prev.entries.filter { it["active"] == true }
        val eventsToAppend = ArrayList<Map<String, Any?>>(superseded.size + 1)
        val reqSeq = audit.lastSeq + 1L
        eventsToAppend += linkedMapOf<String, Any?>(
            "event" to "REQUALIFIED",
            "baseline_id" to id,
            "sha256" to sha,
            "status" to "VALID",
            "active" to true,
            "supersedes_event_seq" to prior,
            "gate" to BaselineGate.VERSION,
            "verifier" to verifier["verifier"],
            "age_hours" to ageH,
            "by" to by,
        )
        for (old in superseded) {
            eventsToAppend += linkedMapOf<String, Any?>(
                "event" to "SUPERSEDED",
                "baseline_id" to old["baseline_id"],
                "sha256" to old["sha256"],
                "by" to id,
            )
        }
        val e = linkedMapOf<String, Any?>(
            "baseline_id" to id,
            "sha256" to sha,
            "status" to "VALID",
            "active" to true,
            "source" to refused!!["source"],
            "reasons" to emptyList<String>(),
            "recorded" to Instant.ofEpochMilli(nowMs()).toString(),
            "gate" to BaselineGate.VERSION,
            "supersedes" to mapOf(
                "recorded" to refused["recorded"],
                "gate" to refused["gate"],
                "reasons" to refused["reasons"],
                "event_seq" to prior,
            ),
            "requalified" to mapOf(
                "event_seq" to reqSeq,
                "by" to by,
                "verifier" to verifier["verifier"],
                "age_hours_at_requalification" to ageH,
            ),
        )
        val next = prev.entries.map { it + ("active" to false) } + listOf(e)
        val res = executeTransaction(
            mutation = "REQUALIFY_RECORDED",
            baselineId = id,
            sha = sha,
            prevState = prev,
            nextEntries = next,
            rawEvents = eventsToAppend,
            primaryEntry = e,
            auditBefore = audit,
            stagedModel = stagedModel,
        )
        if (res.status == BaselinePersistenceStatus.FAILED_UNCOMMITTED || res.status == BaselinePersistenceStatus.INDETERMINATE) {
            throw IOException(res.message)
        }
        e to emptyList()
    }

    companion object {
        const val SCHEMA = "deltabox.baseline_registry/1"
        const val REGISTRY_FILE = "baseline_registry.json"
        const val LEGACY_FILE = "bes_latest.json"
        const val EVENTS_FILE = "baseline_registry_events.jsonl"
        const val EVENT_SCHEMA = "deltabox.baseline_registry_event/1"
        const val TX_FILE = "baseline_registry_tx.json"
        const val TX_SCHEMA = "deltabox.baseline_registry_tx/1"
        const val UNCOMMITTED_SUBDIR = "uncommitted"

        fun withWriter(
            dir: File,
            nowMs: () -> Long = System::currentTimeMillis,
            writer: DurableFileWriter = DurableFileWriter.DEFAULT,
        ): BaselineRegistry = BaselineRegistry(dir, nowMs, writer)
    }
}
