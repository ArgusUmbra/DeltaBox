package org.deltabox.android.record

/**
 * Storage capacity, established fail-closed.  Pure logic; the Android sources are in AndroidStorage.kt.
 *
 * A capacity is VERIFIED only when a measurement of the selected storage itself succeeded: a statvfs result with a
 * positive total size and 0 <= free <= total, taken from a file descriptor the storage provider handed out for a
 * document inside the selected tree (or, for an app folder, from that folder's own file system).  An API that failed,
 * a value that is missing or inconsistent, or a measurement that cannot be tied to the selected volume is UNKNOWN,
 * never a number.  In particular java.io.File.getUsableSpace() is not used: it returns 0 when statfs fails, which is
 * indistinguishable from a full drive (the cause of the "free 0 B" report for the SAF-selected USB drive).
 */
enum class CapacityStatus { VERIFIED_FREE_SPACE, CAPACITY_UNKNOWN, INSUFFICIENT_SPACE, STORAGE_UNAVAILABLE }

/** one statvfs-style measurement: bytes available to this app and the file system's total size */
data class VfsStat(val availableBytes: Long, val totalBytes: Long, val fsId: Long? = null)

/** the outcome of trying to measure; [stat] is null when nothing usable was measured */
data class CapacityReading(
    val stat: VfsStat?,
    val source: String,                  // how it was measured (or attempted)
    val available: Boolean = true,       // false: the storage itself is gone / not mounted / not accessible
    val notes: List<String> = emptyList(),
) {
    fun toMap(): Map<String, Any?> = mapOf("available_bytes" to stat?.availableBytes, "total_bytes" to stat?.totalBytes,
        "source" to source, "storage_available" to available, "notes" to notes)
}

data class CapacityResult(val status: CapacityStatus, val freeBytes: Long?, val requiredBytes: Long, val reading: CapacityReading,
                          val reason: String) {
    val ok: Boolean get() = status == CapacityStatus.VERIFIED_FREE_SPACE
    fun toMap(): Map<String, Any?> = mapOf("status" to status, "free_bytes" to freeBytes, "required_bytes" to requiredBytes,
        "reason" to reason, "reading" to reading.toMap())
}

object Capacity {
    fun classify(r: CapacityReading, requiredBytes: Long): CapacityResult {
        val s = r.stat
        fun res(st: CapacityStatus, why: String) = CapacityResult(st, if (st == CapacityStatus.VERIFIED_FREE_SPACE ||
            st == CapacityStatus.INSUFFICIENT_SPACE) s?.availableBytes else null, requiredBytes, r, why)
        return when {
            !r.available -> res(CapacityStatus.STORAGE_UNAVAILABLE, "storage not available: ${r.notes.joinToString("; ")}")
            s == null -> res(CapacityStatus.CAPACITY_UNKNOWN, "no capacity measurement (${r.source}): ${r.notes.joinToString("; ")}")
            s.totalBytes <= 0 -> res(CapacityStatus.CAPACITY_UNKNOWN, "incomplete metadata: total size ${s.totalBytes}")
            s.availableBytes < 0 || s.availableBytes > s.totalBytes ->
                res(CapacityStatus.CAPACITY_UNKNOWN, "inconsistent metadata: free ${s.availableBytes} of ${s.totalBytes}")
            s.availableBytes < requiredBytes ->
                res(CapacityStatus.INSUFFICIENT_SPACE, "measured free ${s.availableBytes} B < required $requiredBytes B (${r.source})")
            else -> res(CapacityStatus.VERIFIED_FREE_SPACE, "measured free ${s.availableBytes} B >= required $requiredBytes B (${r.source})")
        }
    }

    /**
     * A reading from a path-based statfs of the volume directory is accepted only when it is clearly the selected
     * removable volume: never when it reproduces the internal storage's statistics (a path that silently resolved to,
     * or a provider that reported, internal storage).
     */
    fun rejectIfInternal(r: CapacityReading, internal: VfsStat?): CapacityReading {
        val s = r.stat ?: return r
        val same = internal != null && ((s.fsId != null && s.fsId == internal.fsId) ||
            (s.totalBytes == internal.totalBytes && s.availableBytes == internal.availableBytes))
        return if (same) r.copy(stat = null, notes = r.notes + "measurement matches internal phone storage: not used")
        else r
    }
}

/** What Android reports about the volume a SAF tree belongs to (all optional: providers may report nothing). */
data class SafVolumeFacts(
    val authorityIsExternalStorage: Boolean,
    val treeVolumeId: String?,          // the part of the tree document id before ':' ("primary" or a volume uuid)
    val resolvedUuid: String?,          // the StorageVolume found for it, if any
    val resolvedPrimary: Boolean?,
    val resolvedRemovable: Boolean?,
    val resolvedState: String?,         // Environment.MEDIA_* of that volume
)

/** 010R: a read-only measurement taken through an existing check file */
data class CheckFileStat(val folder: String, val stat: VfsStat)

/**
 * 010R: the existing storage-check files a read-only measurement may go through.  When the selected folder holds only
 * folders (every DeltaBox record is a folder) and the check-folder limit stops Verify storage from writing, capacity is
 * measured through `dbx_storage_check_<yyyyMMdd_HHmmss>/preflight.bin`, newest first.  Only recognised check folders,
 * at most [StorageCheck.MAX_CHECK_FOLDERS] of them, are tried; a missing, empty or unreadable file is skipped with a
 * note; nothing is written.  [probe] opens the file read-only, reads it, and measures the file system through that
 * same descriptor (it returns null or throws when it cannot).
 */
object CheckFiles {
    val FOLDER = Regex("""dbx_storage_check_(\d{8}_\d{6})""")

    /** recognised check folders among [names], newest first (by the time in the name) */
    fun newestFirst(names: List<String>): List<String> =
        names.filter { FOLDER.matches(it) }.sortedByDescending { FOLDER.matchEntire(it)!!.groupValues[1] }

    fun measure(names: List<String>, notes: MutableList<String>, probe: (folder: String) -> VfsStat?): CheckFileStat? {
        val folders = newestFirst(names)
        if (folders.isEmpty()) { notes += "no storage-check folder to measure through"; return null }
        for (f in folders.take(StorageCheck.MAX_CHECK_FOLDERS)) {
            try {
                probe(f)?.let { return CheckFileStat(f, it) }
                notes += "$f/${PreflightResult.FILE}: missing or empty"
            } catch (e: Exception) { notes += "$f/${PreflightResult.FILE}: not readable (${e.javaClass.simpleName})" }
        }
        return null
    }
}

object SafCapacity {
    /**
     * Read-only capacity of a SAF tree.  Order of evidence:
     *  1. statvfs of a file descriptor the provider hands out for an existing document inside the tree (this measures
     *     the file system that really holds the tree, whatever its path);
     *  2. (010R) the same, through an existing check file one level down ([CheckFiles]), when the tree holds no file;
     *  3. only if the tree's volume resolved exactly (same uuid, not primary, removable): statfs of that volume's
     *     directory, rejected when it reproduces internal storage.
     * A failed call is never a number; nothing is written.  Every lambda may throw.
     */
    fun measure(f: SafVolumeFacts, treeQuery: () -> Unit, childStat: () -> VfsStat?, volumeDirStat: () -> VfsStat?,
                internalStat: () -> VfsStat?, checkFile: (MutableList<String>) -> CheckFileStat? = { null }): CapacityReading {
        val notes = ArrayList<String>()
        if (!f.authorityIsExternalStorage || f.treeVolumeId == null)
            return CapacityReading(null, "saf", notes = listOf("not an external-storage provider tree: capacity cannot be tied to a volume"))
        val resolved = f.resolvedUuid != null && f.resolvedUuid == f.treeVolumeId && f.resolvedPrimary == false && f.resolvedRemovable == true
        if (f.resolvedUuid == null && f.treeVolumeId != "primary")
            return CapacityReading(null, "saf", available = false,
                                   notes = listOf("volume ${f.treeVolumeId} of the selected tree is not among the mounted storage volumes"))
        if (!resolved) notes += "volume resolution mismatch (tree ${f.treeVolumeId}, resolved ${f.resolvedUuid}, primary " +
                                "${f.resolvedPrimary}, removable ${f.resolvedRemovable}): no volume-path measurement"
        if (f.resolvedState != null && f.resolvedState != "mounted")
            return CapacityReading(null, "saf", available = false, notes = notes + "volume state ${f.resolvedState}")
        try { treeQuery() } catch (e: Exception) {
            return CapacityReading(null, "saf", available = false, notes = notes + "selected tree not accessible: ${e.javaClass.simpleName}")
        }
        try {
            childStat()?.let { return CapacityReading(it, "fstatvfs of an existing document in the selected tree", notes = notes) }
            notes += "the selected folder contains no file to measure through"
        } catch (e: Exception) { notes += "fstatvfs through the provider failed: ${e.javaClass.simpleName}" }
        try {
            checkFile(notes)?.let {
                return CapacityReading(it.stat, "fstatvfs of the existing check file ${it.folder}/${PreflightResult.FILE} (read-only)", notes = notes)
            }
        } catch (e: Exception) { notes += "check-file measurement failed: ${e.javaClass.simpleName}" }
        if (resolved) {
            try {
                val r = Capacity.rejectIfInternal(CapacityReading(volumeDirStat(), "statfs of the resolved volume directory", notes = notes),
                                                  runCatching(internalStat).getOrNull())
                if (r.stat != null) return r
                return r.copy(source = "saf", notes = r.notes + "volume directory gave no usable measurement")
            } catch (e: Exception) { notes += "statfs of the volume directory failed: ${e.javaClass.simpleName}" }
        }
        return CapacityReading(null, "saf", notes = notes)
    }
}

/**
 * Establish capacity ON the selected storage: create a new folder, write and re-read a small preflight file there,
 * then measure the file system that holds that file (statvfs of its own descriptor).  Used by the operator's explicit
 * "Verify storage" action and, with the full preflight, before any receiver is opened.  Nothing is deleted or
 * overwritten; the folder and its storage_check.json stay as the record.
 */
object StorageCheck {
    const val RECORD = "storage_check.json"

    fun onSessionDir(t: StorageTarget, dir: SessionDir, plannedBytes: Long, pf: PreflightResult, allowInternal: Boolean = false): StorageDecision {
        val reading = if (pf.readbackOk) dir.capacityOf(PreflightResult.FILE)
                      else CapacityReading(null, "preflight", available = false, notes = listOf("preflight re-read failed"))
        val d = StoragePolicy.check(t, plannedBytes, allowInternal, reading)
        dir.create(RECORD).also {
            it.stream.write(Json.write(mapOf("schema" to "deltabox.android.storage_check/1", "kind" to t.kind,
                "description" to t.description, "planned_bytes" to plannedBytes, "preflight" to pf.toMap(),
                "decision" to d.toMap())).toByteArray())
            it.sync(); it.stream.close()
        }
        return d
    }

    fun run(t: StorageTarget, plannedBytes: Long, folder: String, preflightBytes: Int = 1 shl 20): StorageDecision {
        val dir = try { t.createSession(folder) } catch (e: Exception) {
            val avail = runCatching { t.capacity().available }.getOrDefault(false)   // gone, or present but not writable here
            return StoragePolicy.check(t, plannedBytes, reading = CapacityReading(null, "verify storage", available = avail,
                                                                              notes = listOf("cannot create $folder: ${e.message}")))
        }
        val pf = try { Preflight.run(dir, preflightBytes) } catch (e: Exception) {
            return StoragePolicy.check(t, plannedBytes, reading = CapacityReading(null, "verify storage", available = false,
                                                                              notes = listOf("preflight write failed: ${e.javaClass.simpleName}")))
        }
        return onSessionDir(t, dir, plannedBytes, pf)
    }

    const val PREFIX = "dbx_storage_check_"
    const val MAX_CHECK_FOLDERS = 10

    /** a check folder made in this app run, re-used by further presses of Verify storage */
    class State(val target: StorageTarget, val dir: SessionDir, val preflightSha256: String)

    /**
     * Bounded Verify storage.  The first press for a selected storage writes one check folder (1 MiB); further presses
     * re-hash that same file and re-measure through it, writing nothing.  No new folder is made once
     * [MAX_CHECK_FOLDERS] exist (or their number cannot be read): the read-only measurement is used instead.
     */
    fun verify(t: StorageTarget, plannedBytes: Long, prev: State?, folder: String, preflightBytes: Int = 1 shl 20): Pair<StorageDecision, State?> {
        if (prev != null && prev.target === t) {
            val reading = try {
                val (n, sha) = RecordingSink.rehash(prev.dir, PreflightResult.FILE)
                if (sha != prev.preflightSha256) CapacityReading(null, "re-check", available = false,
                                                                 notes = listOf("check file changed or unreadable ($n B)"))
                else prev.dir.capacityOf(PreflightResult.FILE).let { it.copy(notes = it.notes + "re-measured through the existing check file") }
            } catch (e: Exception) {
                CapacityReading(null, "re-check", available = false, notes = listOf("check file not readable: ${e.javaClass.simpleName}"))
            }
            return StoragePolicy.check(t, plannedBytes, reading = reading) to prev
        }
        val existing = runCatching { t.countFolders(PREFIX) }.getOrNull()
        if (existing == null || existing >= MAX_CHECK_FOLDERS) {
            val r = t.capacity()
            val why = if (existing == null) "number of existing check folders unknown" else "$existing check folders exist (limit $MAX_CHECK_FOLDERS)"
            return StoragePolicy.check(t, plannedBytes, reading = r.copy(notes = r.notes + "no new check folder written: $why")) to null
        }
        val dir = try { t.createSession(folder) } catch (e: Exception) {
            val avail = runCatching { t.capacity().available }.getOrDefault(false)
            return StoragePolicy.check(t, plannedBytes, reading = CapacityReading(null, "verify storage", available = avail,
                notes = listOf("cannot create $folder: ${e.message}"))) to null
        }
        val pf = try { Preflight.run(dir, preflightBytes) } catch (e: Exception) {
            return StoragePolicy.check(t, plannedBytes, reading = CapacityReading(null, "verify storage", available = false,
                notes = listOf("preflight write failed: ${e.javaClass.simpleName}"))) to null
        }
        return onSessionDir(t, dir, plannedBytes, pf) to (if (pf.readbackOk) State(t, dir, pf.sha256) else null)
    }
}

object StartGate {
    const val VERIFY_MAX_AGE_MS = 600_000L

    /**
     * Start M1 is offered only when exactly two receivers are attached and GRANTED, the selected storage passed an
     * on-drive Verify storage (VERIFIED_FREE_SPACE) within [VERIFY_MAX_AGE_MS], and no session runs.  The session
     * still re-measures on the drive before any receiver opens.  Returns the reasons it is not offered (empty = allowed).
     */
    fun reasons(receiversReady: Boolean, verified: StorageDecision?, verifiedAgeMs: Long?, sessionRunning: Boolean): List<String> {
        val r = ArrayList<String>()
        if (!receiversReady) r += "both receivers must be attached and GRANTED"
        when {
            verified == null || verifiedAgeMs == null -> r += "run Verify storage on the selected storage"
            !verified.ok -> r += "storage verification did not pass: ${verified.capacity.status}"
            verifiedAgeMs > VERIFY_MAX_AGE_MS || verifiedAgeMs < 0 -> r += "storage verification is older than ${VERIFY_MAX_AGE_MS / 60_000} min: verify again"
        }
        if (sessionRunning) r += "a session is running"
        return r
    }
}
