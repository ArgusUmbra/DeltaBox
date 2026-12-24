package org.deltabox.android.m4

import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.record.hex
import java.io.InputStream
import java.security.MessageDigest

/** Why a baseline's audio history is or is not usable (4F.4A-M1). Only [AVAILABLE] carries rows. */
enum class HistoryLoadStatus { AVAILABLE, NOT_LISTED, MISSING, READ_ERROR, TOO_LARGE, HASH_MISMATCH, MALFORMED, EXCLUSIONS_MALFORMED }

/**
 * The baseline session's voice-activity classes, one per slot. [rows] is non-null only for [HistoryLoadStatus.AVAILABLE];
 * [rowCount] counts file rows, which exceeds the slot count when a long dwell has several VAD windows.
 */
class BaselineHistory(val status: HistoryLoadStatus, val note: String, val rows: List<Pair<Long, String>>? = null, val rowCount: Int = 0)

/**
 * 4F.4A-M1: reads a line-based evidence file of an existing session in one bounded pass, hashing every byte while
 * parsing. Nothing parsed may be used unless the result is [Status.OK]: the hash is only known at the end.
 */
object AuthenticatedLines {
    enum class Status { OK, READ_ERROR, TOO_LARGE, HASH_MISMATCH, MALFORMED }
    class Result(val status: Status, val sha256: String?, val detail: String?)
    /** thrown by a line consumer whose own bound is exceeded */
    class LimitExceeded(message: String) : Exception(message)

    fun read(stream: InputStream, wantSha256: String, maxBytes: Long, maxLineBytes: Int, onLine: (String) -> Unit): Result {
        val md = MessageDigest.getInstance("SHA-256")
        val buf = ByteArray(64 * 1024)
        val line = java.io.ByteArrayOutputStream(512)
        var total = 0L
        var bad: String? = null                  // the first parse problem; hashing continues, a hash mismatch outranks it
        fun flush() {
            if (bad == null && line.size() > 0) {
                val s = line.toString("UTF-8")
                if (s.isNotBlank()) try { onLine(s) } catch (e: LimitExceeded) { throw e } catch (e: Exception) { bad = e.toString() }
            }
            line.reset()
        }
        try {
            while (true) {
                val n = stream.read(buf)
                if (n < 0) break
                total += n
                if (total > maxBytes) return Result(Status.TOO_LARGE, null, "more than $maxBytes bytes")
                md.update(buf, 0, n)
                var from = 0
                for (i in 0 until n) if (buf[i] == '\n'.code.toByte()) {
                    if (bad == null && line.size() + i - from > maxLineBytes) bad = "a line exceeds $maxLineBytes bytes"
                    if (bad == null) line.write(buf, from, i - from)
                    flush(); from = i + 1
                }
                if (bad == null && line.size() + n - from > maxLineBytes) bad = "a line exceeds $maxLineBytes bytes"
                if (bad == null) line.write(buf, from, n - from)
            }
            flush()
        } catch (e: LimitExceeded) {
            return Result(Status.TOO_LARGE, null, e.message)
        } catch (e: Exception) {
            return Result(Status.READ_ERROR, null, e.javaClass.simpleName)
        }
        val got = hex(md.digest())
        return when {
            got != wantSha256 -> Result(Status.HASH_MISMATCH, got, null)
            bad != null -> Result(Status.MALFORMED, got, bad)
            else -> Result(Status.OK, got, null)
        }
    }
}

/**
 * 4F.4A-M1: the single loader of baseline audio history, used by both VPR start and the Baseline Lab so that they
 * cannot disagree. Read-only; never searches other folders and never substitutes another file.
 */
object BaselineHistoryLoader {
    /** about 5 times a 120-minute continuous scan at the 200 ms minimum dwell */
    const val MAX_BYTES = 64L shl 20
    const val MAX_LINE_BYTES = 64 * 1024
    const val MAX_SLOTS = 200_000
    private val RANK = mapOf("VOICE_LIKE" to 4, "UNCERTAIN" to 3, "NOT_VOICE_LIKE" to 2, "SILENT" to 1)

    fun load(storage: StorageTarget, model: Map<String, Any?>): BaselineHistory =
        load(model) { storage.openSessionFile(model["baseline_id"].toString(), M4AudioRecorder.VAD_FILE) }

    /** [open]: the file's bytes, null when the file does not exist; an exception is a read error, not an absence */
    fun load(model: Map<String, Any?>, open: () -> InputStream?): BaselineHistory {
        val file = M4AudioRecorder.VAD_FILE; val id = model["baseline_id"]
        val want = (model["source_files"] as? Map<*, *>)?.get(file) as? String
            ?: return BaselineHistory(HistoryLoadStatus.NOT_LISTED, "unavailable: the baseline model lists no $file")
        if (VprCalibration.excludedSlots(model) == null)
            return BaselineHistory(HistoryLoadStatus.EXCLUSIONS_MALFORMED,
                "refused: the acquisition exclusion record of $id is malformed, so excluded visits cannot be identified")
        val stream = try { open() } catch (e: Exception) {
            return BaselineHistory(HistoryLoadStatus.READ_ERROR, "unavailable: $file of $id could not be read (${e.javaClass.simpleName})")
        } ?: return BaselineHistory(HistoryLoadStatus.MISSING, "unavailable: $file of $id was not found on the selected storage")
        val perSlot = LinkedHashMap<Long, String>(); var n = 0
        // a failing close (drive removed) must not escape into VPR start; every byte was already read and hashed
        val r = try {
            AuthenticatedLines.read(stream, want, MAX_BYTES, MAX_LINE_BYTES) { l ->
                val m = JsonRead.parse(l) as Map<*, *>
                val slot = (m["slot"] as Number).toLong(); val cls = m["class"] as String
                require(slot >= 0) { "negative slot $slot" }
                val prev = perSlot[slot]
                if (prev == null || (RANK[cls] ?: 0) > (RANK[prev] ?: 0)) perSlot[slot] = cls.intern()
                if (perSlot.size > MAX_SLOTS) throw AuthenticatedLines.LimitExceeded("more than $MAX_SLOTS slots")
                n++
            }
        } finally { runCatching { stream.close() } }
        return when (r.status) {
            AuthenticatedLines.Status.OK -> BaselineHistory(HistoryLoadStatus.AVAILABLE,
                "$id/$file sha256 ${r.sha256} (authenticated by the baseline model's source_files)", perSlot.toList(), n)
            AuthenticatedLines.Status.HASH_MISMATCH -> BaselineHistory(HistoryLoadStatus.HASH_MISMATCH,
                "refused: $file of $id hashes to ${r.sha256}, the model lists $want")
            AuthenticatedLines.Status.TOO_LARGE -> BaselineHistory(HistoryLoadStatus.TOO_LARGE,
                "unavailable: $file of $id exceeds the supported size (${r.detail})")
            AuthenticatedLines.Status.READ_ERROR -> BaselineHistory(HistoryLoadStatus.READ_ERROR,
                "unavailable: $file of $id could not be read (${r.detail})")
            AuthenticatedLines.Status.MALFORMED -> BaselineHistory(HistoryLoadStatus.MALFORMED,
                "unavailable: $file unreadable (${r.detail})")
        }
    }
}
