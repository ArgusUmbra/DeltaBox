package org.deltabox.android.record

import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.security.MessageDigest

/** Minimal deterministic JSON writer (insertion order kept); no Android dependency, so evidence is JVM-tested. */
object Json {
    fun write(v: Any?, indent: Int = 1): String = StringBuilder().also { emit(it, v, indent, 0) }.append('\n').toString()

    private fun emit(sb: StringBuilder, v: Any?, ind: Int, depth: Int) {
        fun nl(d: Int) { sb.append('\n'); repeat(d * ind) { sb.append(' ') } }
        when (v) {
            null -> sb.append("null")
            is String -> str(sb, v)
            is Boolean, is Int, is Long -> sb.append(v.toString())
            is Double -> { require(v.isFinite()) { "non-finite number" }; sb.append(v.toString()) }
            is Float -> emit(sb, v.toDouble(), ind, depth)
            is Enum<*> -> str(sb, v.name)
            is Map<*, *> -> {
                if (v.isEmpty()) { sb.append("{}"); return }
                sb.append('{')
                v.entries.forEachIndexed { i, (k, x) ->
                    if (i > 0) sb.append(',')
                    nl(depth + 1); str(sb, k.toString()); sb.append(": "); emit(sb, x, ind, depth + 1)
                }
                nl(depth); sb.append('}')
            }
            is Iterable<*> -> {
                val l = v.toList()
                if (l.isEmpty()) { sb.append("[]"); return }
                sb.append('[')
                l.forEachIndexed { i, x -> if (i > 0) sb.append(','); nl(depth + 1); emit(sb, x, ind, depth + 1) }
                nl(depth); sb.append(']')
            }
            is LongArray -> emit(sb, v.toList(), ind, depth)
            else -> throw IllegalArgumentException("not JSON: ${v::class}")
        }
    }

    private fun str(sb: StringBuilder, s: String) {
        sb.append('"')
        for (c in s) when {
            c == '"' -> sb.append("\\\"")
            c == '\\' -> sb.append("\\\\")
            c == '\n' -> sb.append("\\n")
            c == '\r' -> sb.append("\\r")
            c == '\t' -> sb.append("\\t")
            c < ' ' -> sb.append(String.format("\\u%04x", c.code))
            else -> sb.append(c)
        }
        sb.append('"')
    }
}

fun hex(b: ByteArray) = b.joinToString("") { "%02x".format(it) }

/* --------------------------------------------------------------------------------------------- storage */

enum class StorageKind { REMOVABLE, INTERNAL, UNKNOWN }

/** Where a session folder lives: a removable volume's app folder, a SAF tree on a USB drive, or (tests) a dir. */
interface StorageTarget {
    val kind: StorageKind
    /** a human description without serials or user paths */
    val description: String
    /** human-readable selected folder label (e.g. "volume 1A2B-3C4D / DeltaBox" vs "volume 1A2B-3C4D (drive root)") */
    val selectedFolderLabel: String get() = description
    /** read-only capacity measurement of THIS storage (nothing is written); see Capacity.kt */
    fun capacity(): CapacityReading
    /** create a NEW session folder (fails if it exists) */
    fun createSession(name: String): SessionDir
    /** number of folders whose name starts with [prefix] directly in this storage (read-only) */
    fun countFolders(prefix: String): Int
    /** 010U: the bytes of [file] in the existing session folder [session] (read-only, at most [maxBytes]); null if absent */
    fun readSessionFile(session: String, file: String, maxBytes: Int = 8 shl 20): ByteArray? = null
    /**
     * 4F.4A-M1: [file] of the existing session folder [session] as a read-only stream; null if absent, an exception if
     * it cannot be read.  The caller bounds what it consumes.
     */
    fun openSessionFile(session: String, file: String): InputStream? = readSessionFile(session, file)?.inputStream()
}

/** Pure-JVM formatter for Android SAF tree document IDs (e.g. "1A2B-3C4D:" vs "1A2B-3C4D:DeltaBox"). */
object SafTreeLabel {
    fun isDriveRoot(treeDocId: String?): Boolean {
        val raw = treeDocId?.trim().orEmpty()
        if (raw.isEmpty() || !raw.contains(':')) return false
        return raw.substringAfter(':').trim('/').isEmpty()
    }

    fun formatTreeDocumentId(treeDocId: String?): String {
        val raw = treeDocId?.trim().orEmpty()
        if (raw.isEmpty()) return "selected SAF folder"
        if (!raw.contains(':')) return raw
        val vol = raw.substringBefore(':').ifBlank { "removable" }
        val rel = raw.substringAfter(':').trim('/')
        return if (rel.isEmpty()) "volume $vol (drive root)" else "volume $vol / $rel"
    }
}

interface SessionDir {
    val name: String
    /** create a NEW file (never overwrite) */
    fun create(file: String): Output
    fun openRead(file: String): InputStream
    fun exists(file: String): Boolean
    /** capacity measured on the file system that actually holds [file] (a file this session created) */
    fun capacityOf(file: String): CapacityReading
}

class Output(val stream: OutputStream, private val syncFn: () -> Unit) {
    fun sync() { stream.flush(); syncFn() }
}

/** statvfs of the file system holding [p] through java.nio (throws instead of returning 0 on failure) */
fun fileStoreStat(p: File, source: String): CapacityReading {
    if (!p.exists()) return CapacityReading(null, source, available = false, notes = listOf("path does not exist"))
    return try {
        val fs = java.nio.file.Files.getFileStore(p.toPath())
        CapacityReading(VfsStat(fs.usableSpace, fs.totalSpace), source)
    } catch (e: Exception) {
        CapacityReading(null, source, notes = listOf("file store query failed: ${e.javaClass.simpleName}"))
    }
}

/** java.io.File storage: app-specific dirs on a removable volume (kind decided by the caller) and tests. */
class FileStorageTarget(private val root: File, override val kind: StorageKind, override val description: String) : StorageTarget {
    override fun capacity(): CapacityReading = fileStoreStat(root, "file store of the app folder")
    override fun countFolders(prefix: String): Int =
        (root.listFiles() ?: error("cannot list the app folder")).count { it.isDirectory && it.name.startsWith(prefix) }
    override fun readSessionFile(session: String, file: String, maxBytes: Int): ByteArray? =
        File(File(root, session), file).takeIf { it.isFile && it.length() <= maxBytes }?.readBytes()
    override fun openSessionFile(session: String, file: String): InputStream? =
        File(File(root, session), file).takeIf { it.isFile }?.inputStream()
    override fun createSession(name: String): SessionDir {
        val d = File(root, name)
        check(!d.exists() && d.mkdirs()) { "session folder exists or cannot be created: $name" }
        return object : SessionDir {
            override val name = name
            override fun create(file: String): Output {
                val f = File(d, file)
                check(f.createNewFile()) { "exists: $file" }
                val s = FileOutputStream(f)
                return Output(s) { s.fd.sync() }
            }
            override fun openRead(file: String): InputStream = FileInputStream(File(d, file))
            override fun exists(file: String) = File(d, file).isFile
            override fun capacityOf(file: String) = fileStoreStat(File(d, file), "file store of $file")
        }
    }
}

data class StorageDecision(val ok: Boolean, val reasons: List<String>, val internalOverride: Boolean,
                           val capacity: CapacityResult) {
    fun toMap(): Map<String, Any?> = mapOf("ok" to ok, "reasons" to reasons, "internal_override" to internalOverride,
        "capacity" to capacity.toMap())
}

object StoragePolicy {
    const val MARGIN_BYTES = 256L shl 20

    fun requiredBytes(plannedBytes: Long) = 2 * plannedBytes + MARGIN_BYTES

    /**
     * Bulk IQ goes to removable operational storage only.  Internal phone storage is refused unless the operator
     * explicitly allowed it for this session (recorded as an override, never a silent fallback); unknown storage is
     * always refused.  The capacity must be VERIFIED_FREE_SPACE for twice the planned bytes plus a margin: an unknown
     * capacity, an unavailable storage and too little space all refuse (fail closed).
     */
    fun check(t: StorageTarget, plannedBytes: Long, allowInternal: Boolean = false,
              reading: CapacityReading = t.capacity()): StorageDecision {
        val r = ArrayList<String>()
        when (t.kind) {
            StorageKind.REMOVABLE -> {}
            StorageKind.INTERNAL -> if (!allowInternal) r += "internal phone storage refused for bulk IQ (no explicit override)"
            StorageKind.UNKNOWN -> r += "storage could not be verified as removable"
        }
        val c = Capacity.classify(reading, requiredBytes(plannedBytes))
        if (!c.ok) r += "${c.status}: ${c.reason}"
        return StorageDecision(r.isEmpty(), r, t.kind == StorageKind.INTERNAL && allowInternal && r.isEmpty(), c)
    }
}

/* --------------------------------------------------------------------------------------------- recording */

/** Streams bytes to a new file with a running SHA-256; [close] fsyncs; [verify] re-reads the file independently. */
class RecordingSink(private val dir: SessionDir, val file: String, private val syncEveryBytes: Long = 4L shl 20) {
    private val out = dir.create(file)
    private val md = MessageDigest.getInstance("SHA-256")
    var bytes = 0L; private set
    private var sinceSync = 0L
    var sha256: String? = null; private set

    fun write(b: ByteArray, off: Int, len: Int) {
        check(sha256 == null) { "closed" }
        BesDiagnostics.timed(BesDiagnostics.Stage.OUTPUT, len.toLong()) { out.stream.write(b, off, len) }
        BesDiagnostics.timed(BesDiagnostics.Stage.SHA256, len.toLong()) { md.update(b, off, len) }
        bytes += len
        sinceSync += len
        if (sinceSync >= syncEveryBytes) { BesDiagnostics.timed(BesDiagnostics.Stage.SYNC) { out.sync() }; sinceSync = 0 }
    }

    fun close(): String {
        if (sha256 == null) {
            BesDiagnostics.timed(BesDiagnostics.Stage.SYNC) { out.sync() }
            out.stream.close()
            sha256 = hex(md.digest())
        }
        return sha256!!
    }

    /** independent re-read: size and SHA-256 recomputed from the stored bytes */
    fun verify(): Pair<Long, String> = rehash(dir, file)

    companion object {
        fun rehash(dir: SessionDir, file: String): Pair<Long, String> {
            val md = MessageDigest.getInstance("SHA-256")
            var n = 0L
            BesDiagnostics.timed(BesDiagnostics.Stage.REHASH) { dir.openRead(file).use { s ->
                val buf = ByteArray(1 shl 16)
                while (true) {
                    val k = BesDiagnostics.timed(BesDiagnostics.Stage.HASH_READ) { s.read(buf) }
                    if (k < 0) break
                    BesDiagnostics.timed(BesDiagnostics.Stage.SHA256, k.toLong()) { md.update(buf, 0, k) }
                    n += k
                }
            } }
            return n to hex(md.digest())
        }
    }
}

data class PreflightResult(val bytes: Long, val sha256: String, val readbackOk: Boolean, val writeMbPerS: Double) {
    fun toMap() = mapOf("file" to FILE, "bytes" to bytes, "sha256" to sha256, "readback_ok" to readbackOk,
                        "write_mb_per_s" to writeMbPerS)
    companion object { const val FILE = "preflight.bin" }
}

object Preflight {
    /** write a deterministic pattern, fsync, re-read and compare; the file stays in the session (it is listed) */
    fun run(dir: SessionDir, bytes: Int = 8 shl 20, nanoTime: () -> Long = System::nanoTime): PreflightResult {
        val sink = RecordingSink(dir, PreflightResult.FILE)
        val block = ByteArray(1 shl 16) { (it * 31 + 7).toByte() }
        val t0 = nanoTime()
        var left = bytes
        while (left > 0) { val k = minOf(left, block.size); sink.write(block, 0, k); left -= k }
        val sha = sink.close()
        val dt = (nanoTime() - t0).coerceAtLeast(1)
        val (n, back) = sink.verify()
        return PreflightResult(n, sha, n == bytes.toLong() && back == sha, bytes / 1e6 / (dt / 1e9))
    }
}
