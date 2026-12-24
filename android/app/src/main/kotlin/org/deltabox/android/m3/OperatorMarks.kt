package org.deltabox.android.m3

import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m21.SessionFiles
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.ui.rf.LiveInstrumentationSnapshot
import org.deltabox.android.ui.rf.ReceiverObsState
import java.io.File
import java.io.FileOutputStream
import java.time.Instant
import java.util.UUID
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Operator-assigned event categories for Phase 4E MARK EVENT annotations.
 * Purely operator metadata — never alters RF measurements, recorded audio, or VPR/R1 logic.
 */
enum class OperatorEventCategory(val label: String) {
    UNCLASSIFIED("Unclassified"),
    VOICE_RESPONSE("Voice / Speech-like"),
    RF_ANOMALY("RF Change / Anomaly"),
    ENVIRONMENTAL("Environmental / Ambient"),
    EQUIPMENT("Equipment / Handling"),
    OPERATOR_NOTE("Operator Note");

    companion object {
        fun fromName(raw: String?): OperatorEventCategory {
            if (raw.isNullOrBlank()) return UNCLASSIFIED
            return runCatching { valueOf(raw.trim()) }.getOrDefault(UNCLASSIFIED)
        }
    }
}

/**
 * Companion ledger persistence state for operator marks and annotations.
 * Explicitly distinguishes queued in-memory records from durably persisted or failed writes.
 */
enum class LedgerPersistenceState(val badge: String) {
    PENDING("PENDING"),
    SAVED("SAVED"),
    FAILED("FAILED"),
}

/** Explicit outcome for every live MARK EVENT or pre-seal annotation attempt. */
enum class MarkAttemptStatus {
    ACCEPTED,
    SESSION_INACTIVE,
    QUEUE_OVERFLOW,
    WRITER_FAILED,
}

data class MarkAttemptResult(
    val status: MarkAttemptStatus,
    val record: OperatorMarkRecord? = null,
    val reason: String? = null,
) {
    val accepted: Boolean get() = status == MarkAttemptStatus.ACCEPTED && record != null
}

data class SessionMarkFinishResult(
    val workerFinished: Boolean,
    val sink: RecordingSink?,
    val expectedRecords: Long,
    val writtenRecords: Long,
    val unwrittenRecords: Long,
    val error: Throwable?,
) {
    val fullyDrained: Boolean get() = workerFinished && unwrittenRecords == 0L && error == null
}

/**
 * Per-receiver observation captured at the exact moment an operator taps MARK EVENT.
 * Preserves uncertainty strictly: [observedHz] and [powerDbfs] are non-null ONLY when the
 * receiver held a fresh, settled VALID observation (never substituting a scheduled frequency
 * or stabilized UI display value).
 */
data class ReceiverMarkSnapshot(
    val role: String,
    val obsState: String,
    val observedHz: Int?,
    val obsSlot: Long?,
    val obsAgeMs: Long?,
    val powerDbfs: Double?,
    val uncertainty: String?,
    val obsEndNs: Long? = null,
) {
    val isCertain: Boolean get() = obsState == ReceiverObsState.VALID.name && observedHz != null

    fun formatCompact(): String = when {
        isCertain -> {
            val mhz = "%.3f MHz".format(observedHz!! / 1e6)
            val pwr = powerDbfs?.let { " (%.1f dBFS)".format(it) } ?: ""
            val age = obsAgeMs?.let { ", ${it}ms" } ?: ""
            "$role: $mhz$pwr$age"
        }
        else -> "$role: $obsState${uncertainty?.let { " ($it)" } ?: ""}"
    }

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "role" to role,
        "obs_state" to obsState,
        "observed_hz" to observedHz,
        "obs_slot" to obsSlot,
        "obs_age_ms" to obsAgeMs,
        "obs_t_end_ns" to obsEndNs,
        "power_dbfs" to powerDbfs?.let { Math.round(it * 1000.0) / 1000.0 },
        "uncertainty" to uncertainty,
    )

    companion object {
        fun fromLiveSnapshot(snap: LiveInstrumentationSnapshot?): Map<String, ReceiverMarkSnapshot> {
            val roles = if (snap != null && snap.receivers.isNotEmpty()) snap.receivers.keys.toList() else listOf("RX-A", "RX-B")
            val out = LinkedHashMap<String, ReceiverMarkSnapshot>()
            for (role in roles) {
                val obs = snap?.receivers?.get(role)
                if (obs == null) {
                    out[role] = ReceiverMarkSnapshot(
                        role = role,
                        obsState = ReceiverObsState.UNAVAILABLE.name,
                        observedHz = null,
                        obsSlot = null,
                        obsAgeMs = null,
                        powerDbfs = null,
                        uncertainty = "no live receiver observation available at mark time",
                        obsEndNs = null,
                    )
                    continue
                }
                val valid = obs.state == ReceiverObsState.VALID && obs.observedHz != null
                val unc: String? = when (obs.state) {
                    ReceiverObsState.VALID -> if (obs.observedHz == null) "observed frequency unavailable" else null
                    ReceiverObsState.RETUNING -> "retune or settling exclusion active"
                    ReceiverObsState.STALE -> obs.ageMs?.let { "observation stale (${it} ms old)" } ?: "telemetry feed stale"
                    ReceiverObsState.INVALID -> "observation invalid or unsettled"
                    ReceiverObsState.STARTING -> "session starting; no settled observation yet"
                    ReceiverObsState.UNAVAILABLE -> "monitor unavailable"
                    ReceiverObsState.IDLE, ReceiverObsState.FINALIZING, ReceiverObsState.HISTORICAL ->
                        "receiver not in active live state (${obs.state.name})"
                }
                out[role] = ReceiverMarkSnapshot(
                    role = role,
                    obsState = obs.state.name,
                    observedHz = if (valid) obs.observedHz else null,
                    obsSlot = if (valid) obs.slot else null,
                    obsAgeMs = obs.ageMs,
                    powerDbfs = if (valid && obs.powerDbfs != null && obs.powerDbfs.isFinite()) obs.powerDbfs else null,
                    uncertainty = unc,
                    obsEndNs = obs.obsTimestampNs,
                )
            }
            return out
        }

        fun fromMap(roleKey: String, raw: Map<*, *>): ReceiverMarkSnapshot = ReceiverMarkSnapshot(
            role = raw["role"]?.toString() ?: roleKey,
            obsState = raw["obs_state"]?.toString() ?: ReceiverObsState.UNAVAILABLE.name,
            observedHz = (raw["observed_hz"] as? Number)?.toInt(),
            obsSlot = (raw["obs_slot"] as? Number)?.toLong(),
            obsAgeMs = (raw["obs_age_ms"] as? Number)?.toLong(),
            powerDbfs = (raw["power_dbfs"] as? Number)?.toDouble(),
            uncertainty = raw["uncertainty"]?.toString(),
            obsEndNs = (raw["obs_t_end_ns"] as? Number)?.toLong(),
        )
    }
}

/**
 * Immutable operator mark captured on a single MARK EVENT tap.
 * Uses a stable UUID ([eventId]) for future cross-ecosystem interoperability without replacing
 * DeltaBox's [sessionId] or introducing circular dependencies on final session seal hashes.
 */
data class OperatorMarkRecord(
    val eventId: String,
    val seq: Long,
    val sessionId: String,
    val clockDomain: String,
    val monotonicNs: Long,
    val elapsedMs: Long,
    val utcTimestamp: String,
    val listeningMode: String,
    val outputDevice: String,
    val receivers: Map<String, ReceiverMarkSnapshot>,
    val category: OperatorEventCategory = OperatorEventCategory.UNCLASSIFIED,
    val note: String = "",
    val annotationPostSeal: Boolean = false,
    val sessionStatus: String = "LIVE",
    val sessionSealPrefix: String? = null,
    val observationSource: String = "LIVE_MONOTONIC",
    val persistenceState: LedgerPersistenceState = LedgerPersistenceState.SAVED,
    val ledgerError: String? = null,
    val sessionMarksSealedOk: Boolean? = null,
    val sessionMarksError: String? = null,
) {
    val uncertaintyPresent: Boolean get() = receivers.values.any { !it.isCertain }

    fun formatElapsed(): String {
        val ms = maxOf(0L, elapsedMs)
        val totalTenths = (ms + 50L) / 100L
        val tenths = totalTenths % 10L
        val totalSec = totalTenths / 10L
        val mins = totalSec / 60L
        val secs = totalSec % 60L
        return "%02d:%02d.%d".format(mins, secs, tenths)
    }

    /** Canonical JSONL row for sealed session evidence (`operator_marks.jsonl`). Excludes post-seal/UI-only fields. */
    fun toSessionJsonlMap(): Map<String, Any?> = linkedMapOf(
        "schema" to OperatorMarkLog.SCHEMA,
        "record_type" to "MARK",
        "event_id" to eventId,
        "seq" to seq,
        "session_id" to sessionId,
        "clock_domain" to clockDomain,
        "monotonic_ns" to monotonicNs,
        "elapsed_ms" to elapsedMs,
        "utc_timestamp" to utcTimestamp,
        "listening_mode" to listeningMode,
        "output_device" to outputDevice,
        "observation_source" to observationSource,
        "uncertainty_present" to uncertaintyPresent,
        "receivers" to receivers.mapValues { it.value.toMap() },
        "category" to category.name,
        "note" to note,
    )
}

object OperatorMarkLog {
    const val SCHEMA = "deltabox.operator_marks/1"
    const val FILE = "operator_marks.jsonl"
    const val LEDGER_FILE = "operator_events_ledger.jsonl"
}

/**
 * Non-blocking, bounded, race-free operator-mark writer owned by an active session.
 *
 * Guarantees (Phase 4E + 4E.1 integrity hardening):
 * - Tapping MARK EVENT performs ZERO disk/SAF I/O on the calling (UI) thread and NEVER locks or
 *   blocks RF drains, retune workers, FM demodulators, audio recording, or live audio playback.
 * - A single [stateLock] serializes accepting-state transitions, monotonic timestamp/sequence
 *   assignment, writer-thread publication, non-blocking `queue.offer(...)`, and [finish] shutdown,
 *   eliminating all races between marking, pre-seal annotation, queue draining, and session sealing.
 * - Lazily opens `operator_marks.jsonl` only when the first mark is enqueued (0-mark sessions
 *   remain bit-identical to pre-4E sessions).
 * - Any queue overflow or writer I/O failure is explicitly counted and returned to the caller so
 *   failed or dropped events are never silently lost or falsely reported as persisted.
 */
class SessionMarkRecorder(
    private val dir: SessionDir,
    val sessionId: String,
    val clockDomain: String,
    private val clock: () -> Long,
    private val sessionStartNs: Long,
    private val nowUtc: () -> Instant = Instant::now,
    val queueCapacity: Int = 512,
    private val beforeWrite: (Map<String, Any?>) -> Unit = {},
    private val sinkFactory: (SessionDir, String) -> RecordingSink = { d, name -> RecordingSink(d, name) },
    private val onWriterFailure: (Throwable) -> Unit = {},
) {
    private val effectiveCapacity = maxOf(16, queueCapacity)
    private val queue = ArrayBlockingQueue<Map<String, Any?>>(effectiveCapacity)
    private val endSentinel = mapOf<String, Any?>("__end__" to true)
    private val stateLock = Any()

    private var accepting: Boolean = true
    private var writerFailed: Boolean = false
    private var worker: Thread? = null
    private var seqCounter: Long = 0L
    private var lastMonotonicNs: Long = sessionStartNs

    val marksAccepted = AtomicLong(0L)
    val marksDropped = AtomicLong(0L)
    val marksFailed = AtomicLong(0L)
    val annotationsAccepted = AtomicLong(0L)
    val annotationsDropped = AtomicLong(0L)
    val uncertaintyMarks = AtomicLong(0L)
    val writtenRecords = AtomicInteger(0)

    @Volatile var error: Throwable? = null
        private set
    @Volatile private var sink: RecordingSink? = null

    /** Must be invoked while holding [stateLock]; assigns [worker] before starting the thread. */
    private fun ensureWriterStartedLocked() {
        if (worker != null) return
        val th = Thread({
            try {
                while (true) {
                    val row = queue.poll(50, TimeUnit.MILLISECONDS) ?: continue
                    if (row === endSentinel) break
                    beforeWrite(row)
                    val s = sink ?: sinkFactory(dir, OperatorMarkLog.FILE).also { sink = it }
                    SessionFiles.writeLine(s, row)
                    writtenRecords.incrementAndGet()
                }
            } catch (t: Throwable) {
                synchronized(stateLock) {
                    if (error == null) error = t
                    writerFailed = true
                    accepting = false
                }
                runCatching { onWriterFailure(t) }
            }
        }, "dbx-operator-marks").apply {
            isDaemon = true
        }
        worker = th
        th.start()
    }

    /**
     * Records a single MARK EVENT immediately on the calling thread without blocking on disk I/O.
     * Captures per-receiver observations via [captureReceivers] using the exact monotonic timestamp
     * assigned to the mark.
     */
    fun tryRecordMark(
        listeningMode: AudioListeningMode,
        outputDeviceLabel: String,
        observationSource: String = "LIVE_MONOTONIC",
        eventId: String = UUID.randomUUID().toString(),
        captureReceivers: (monoNs: Long) -> Map<String, ReceiverMarkSnapshot>,
    ): MarkAttemptResult {
        synchronized(stateLock) {
            if (writerFailed || error != null) {
                marksFailed.incrementAndGet()
                return MarkAttemptResult(
                    status = MarkAttemptStatus.WRITER_FAILED,
                    reason = "session mark writer failed: ${error?.message ?: error}",
                )
            }
            if (!accepting) {
                return MarkAttemptResult(
                    status = MarkAttemptStatus.SESSION_INACTIVE,
                    reason = "session is finalizing or no longer accepting marks",
                )
            }
            val rawNs = clock()
            val monoNs = if (rawNs < lastMonotonicNs) lastMonotonicNs else rawNs
            val nextSeq = seqCounter + 1L
            val elapsedMs = maxOf(0L, (monoNs - sessionStartNs) / 1_000_000L)
            val rxSnaps = captureReceivers(monoNs)
            val rec = OperatorMarkRecord(
                eventId = eventId,
                seq = nextSeq,
                sessionId = sessionId,
                clockDomain = clockDomain,
                monotonicNs = monoNs,
                elapsedMs = elapsedMs,
                utcTimestamp = nowUtc().toString(),
                listeningMode = listeningMode.name,
                outputDevice = outputDeviceLabel,
                receivers = rxSnaps,
                observationSource = observationSource,
            )
            ensureWriterStartedLocked()
            if (!queue.offer(rec.toSessionJsonlMap())) {
                marksDropped.incrementAndGet()
                return MarkAttemptResult(
                    status = MarkAttemptStatus.QUEUE_OVERFLOW,
                    reason = "operator mark queue full (capacity $effectiveCapacity)",
                )
            }
            lastMonotonicNs = monoNs
            seqCounter = nextSeq
            marksAccepted.incrementAndGet()
            if (rec.uncertaintyPresent) uncertaintyMarks.incrementAndGet()
            return MarkAttemptResult(MarkAttemptStatus.ACCEPTED, rec)
        }
    }

    /** Convenience overload accepting a pre-evaluated [LiveInstrumentationSnapshot]. */
    fun tryRecordMark(
        liveSnapshot: LiveInstrumentationSnapshot?,
        listeningMode: AudioListeningMode,
        outputDeviceLabel: String,
        eventId: String = UUID.randomUUID().toString(),
    ): MarkAttemptResult = tryRecordMark(
        listeningMode = listeningMode,
        outputDeviceLabel = outputDeviceLabel,
        observationSource = "LIVE_SNAPSHOT",
        eventId = eventId,
        captureReceivers = { ReceiverMarkSnapshot.fromLiveSnapshot(liveSnapshot) },
    )

    /** Backward-compatible convenience wrapper returning the accepted record or null. */
    fun recordMark(
        liveSnapshot: LiveInstrumentationSnapshot?,
        listeningMode: AudioListeningMode,
        outputDeviceLabel: String,
        eventId: String = UUID.randomUUID().toString(),
    ): OperatorMarkRecord? = tryRecordMark(liveSnapshot, listeningMode, outputDeviceLabel, eventId).record

    /**
     * Appends an optional category/note annotation into the live `operator_marks.jsonl` BEFORE
     * session sealing. Never enqueues after [finish] begins.
     */
    fun tryAnnotatePreSeal(
        eventId: String,
        category: OperatorEventCategory,
        note: String,
    ): MarkAttemptResult {
        synchronized(stateLock) {
            if (writerFailed || error != null) {
                annotationsDropped.incrementAndGet()
                return MarkAttemptResult(
                    status = MarkAttemptStatus.WRITER_FAILED,
                    reason = "session mark writer failed: ${error?.message ?: error}",
                )
            }
            if (!accepting || marksAccepted.get() == 0L) {
                return MarkAttemptResult(
                    status = MarkAttemptStatus.SESSION_INACTIVE,
                    reason = "session finalizing or no live marks; note goes to companion ledger only",
                )
            }
            val row = linkedMapOf<String, Any?>(
                "schema" to OperatorMarkLog.SCHEMA,
                "record_type" to "ANNOTATION",
                "event_id" to eventId,
                "session_id" to sessionId,
                "category" to category.name,
                "note" to note.trim(),
                "updated_utc" to nowUtc().toString(),
                "post_seal" to false,
            )
            ensureWriterStartedLocked()
            if (!queue.offer(row)) {
                annotationsDropped.incrementAndGet()
                return MarkAttemptResult(
                    status = MarkAttemptStatus.QUEUE_OVERFLOW,
                    reason = "operator mark queue full (capacity $effectiveCapacity)",
                )
            }
            annotationsAccepted.incrementAndGet()
            return MarkAttemptResult(MarkAttemptStatus.ACCEPTED)
        }
    }

    fun annotatePreSeal(
        eventId: String,
        category: OperatorEventCategory,
        note: String,
    ): Boolean = tryAnnotatePreSeal(eventId, category, note).status == MarkAttemptStatus.ACCEPTED

    /**
     * Stops accepting new marks/annotations atomically, drains every already-accepted record in FIFO
     * order, joins the writer thread, and returns complete accounting of written vs unwritten records.
     * Must be called BEFORE `manifest.json` and `seal.json` are written.
     */
    fun finish(timeoutMs: Long = 5_000L): SessionMarkFinishResult {
        val th: Thread?
        synchronized(stateLock) {
            accepting = false
            th = worker
        }
        if (th != null) {
            val deadline = System.nanoTime() + timeoutMs * 1_000_000L
            while (th.isAlive && !queue.offer(endSentinel, 50, TimeUnit.MILLISECONDS)) {
                if (System.nanoTime() >= deadline) break
            }
            val remMs = maxOf(1L, (deadline - System.nanoTime()) / 1_000_000L)
            if (th.isAlive) th.join(remMs)
        }
        val expected = marksAccepted.get() + annotationsAccepted.get()
        val written = writtenRecords.get().toLong()
        val unwritten = maxOf(0L, expected - written)
        val workerFinished = th == null || !th.isAlive
        return SessionMarkFinishResult(
            workerFinished = workerFinished,
            sink = sink,
            expectedRecords = expected,
            writtenRecords = written,
            unwrittenRecords = unwritten,
            error = error,
        )
    }

    fun manifestSummary(
        fileSealed: Boolean = (sink != null && error == null),
        finishResult: SessionMarkFinishResult? = null,
    ): Map<String, Any?> {
        val unwritten = finishResult?.unwrittenRecords
            ?: maxOf(0L, (marksAccepted.get() + annotationsAccepted.get()) - writtenRecords.get().toLong())
        val err = finishResult?.error ?: error
        val sealedOk = fileSealed && unwritten == 0L && err == null && marksDropped.get() == 0L
        return linkedMapOf(
            "schema" to OperatorMarkLog.SCHEMA,
            "file" to if (fileSealed) OperatorMarkLog.FILE else null,
            "file_written" to fileSealed,
            "sealed_ok" to sealedOk,
            "clock_domain" to clockDomain,
            "queue_capacity" to effectiveCapacity,
            "mark_count" to marksAccepted.get(),
            "annotation_count" to annotationsAccepted.get(),
            "uncertainty_marks" to uncertaintyMarks.get(),
            "dropped_marks" to marksDropped.get(),
            "dropped_annotations" to annotationsDropped.get(),
            "failed_marks" to marksFailed.get(),
            "written_records" to writtenRecords.get(),
            "unwritten_records" to unwritten,
            "writer_error" to err?.toString(),
            "seal_note" to "operator_marks.jsonl is covered by seal.json when sealed_ok=true; post-seal notes are kept in app-private companion storage so sealed session files remain immutable",
        )
    }
}

/**
 * Persistent, append-only app-private ledger (`files/operator_events_ledger.jsonl`) backing the
 * Events workspace across session finalizations and app restarts without ever mutating sealed
 * session directories on removable storage.
 *
 * Phase 4E.1 hardening:
 * - Decouples [stateLock] (fast UI reads) from [ioLock] (serialized disk appends + fsync).
 * - Explicitly tracks [LedgerPersistenceState.PENDING], [LedgerPersistenceState.SAVED], and
 *   [LedgerPersistenceState.FAILED] per record and surfaces [writeFailures] / [lastWriteError]
 *   instead of silently swallowing I/O errors.
 */
class OperatorEventLedger(
    private val file: File,
    private val maxInMemoryEvents: Int = 1_000,
    private val lineWriter: (File, ByteArray) -> Unit = ::defaultAppendAndSync,
) {
    private data class SessionSealState(
        val status: String,
        val sealPrefix: String?,
        val marksSealedOk: Boolean,
        val marksError: String?,
    )

    private val stateLock = Any()
    private val ioLock = Any()
    private val eventsById = LinkedHashMap<String, OperatorMarkRecord>()
    private val sessionStatusById = LinkedHashMap<String, SessionSealState>()

    @Volatile var version: Long = 0L
        private set
    val writeFailures = AtomicLong(0L)
    @Volatile var lastWriteError: String? = null
        private set

    init {
        reload()
    }

    fun reload() {
        val lines = synchronized(ioLock) {
            if (!file.isFile) emptyList()
            else runCatching { file.readLines(Charsets.UTF_8) }.getOrElse { err ->
                writeFailures.incrementAndGet()
                lastWriteError = "ledger read failed: ${err.message ?: err}"
                emptyList()
            }
        }
        synchronized(stateLock) {
            eventsById.clear()
            sessionStatusById.clear()
            for (line in lines) {
                if (line.isBlank()) continue
                val obj = runCatching { JsonRead.parse(line) as? Map<*, *> }.getOrNull() ?: continue
                when (obj["record_type"]?.toString()) {
                    "MARK" -> {
                        val id = obj["event_id"]?.toString() ?: continue
                        val sid = obj["session_id"]?.toString() ?: continue
                        val rxRaw = obj["receivers"] as? Map<*, *>
                        val rxMap = LinkedHashMap<String, ReceiverMarkSnapshot>()
                        if (rxRaw != null) {
                            for ((k, v) in rxRaw) {
                                val role = k?.toString() ?: continue
                                val rm = v as? Map<*, *> ?: continue
                                rxMap[role] = ReceiverMarkSnapshot.fromMap(role, rm)
                            }
                        }
                        val st = sessionStatusById[sid]
                        eventsById[id] = OperatorMarkRecord(
                            eventId = id,
                            seq = (obj["seq"] as? Number)?.toLong() ?: 0L,
                            sessionId = sid,
                            clockDomain = obj["clock_domain"]?.toString().orEmpty(),
                            monotonicNs = (obj["monotonic_ns"] as? Number)?.toLong() ?: 0L,
                            elapsedMs = (obj["elapsed_ms"] as? Number)?.toLong() ?: 0L,
                            utcTimestamp = obj["utc_timestamp"]?.toString().orEmpty(),
                            listeningMode = obj["listening_mode"]?.toString() ?: AudioListeningMode.RX_A_ONLY.name,
                            outputDevice = obj["output_device"]?.toString().orEmpty(),
                            receivers = rxMap,
                            category = OperatorEventCategory.fromName(obj["category"]?.toString()),
                            note = obj["note"]?.toString().orEmpty(),
                            annotationPostSeal = false,
                            sessionStatus = st?.status ?: "LIVE",
                            sessionSealPrefix = st?.sealPrefix,
                            observationSource = obj["observation_source"]?.toString() ?: "LIVE_MONOTONIC",
                            persistenceState = LedgerPersistenceState.SAVED,
                            ledgerError = null,
                            sessionMarksSealedOk = st?.marksSealedOk,
                            sessionMarksError = st?.marksError,
                        )
                    }
                    "ANNOTATION" -> {
                        val id = obj["event_id"]?.toString() ?: continue
                        val cur = eventsById[id] ?: continue
                        eventsById[id] = cur.copy(
                            category = OperatorEventCategory.fromName(obj["category"]?.toString()),
                            note = obj["note"]?.toString().orEmpty(),
                            annotationPostSeal = (obj["post_seal"] as? Boolean) ?: cur.annotationPostSeal,
                            persistenceState = LedgerPersistenceState.SAVED,
                            ledgerError = null,
                        )
                    }
                    "SESSION_SEALED" -> {
                        val sid = obj["session_id"]?.toString() ?: continue
                        val status = obj["status"]?.toString() ?: "COMPLETE"
                        val sealPrefix = obj["seal_sha256_prefix"]?.toString()
                        val marksSealedOk = (obj["marks_sealed_ok"] as? Boolean) ?: (sealPrefix != null)
                        val marksError = obj["marks_error"]?.toString()
                        val st = SessionSealState(status, sealPrefix, marksSealedOk, marksError)
                        sessionStatusById[sid] = st
                        for ((id, ev) in eventsById.entries.toList()) {
                            if (ev.sessionId == sid) {
                                eventsById[id] = ev.copy(
                                    sessionStatus = status,
                                    sessionSealPrefix = sealPrefix,
                                    sessionMarksSealedOk = marksSealedOk,
                                    sessionMarksError = marksError,
                                )
                            }
                        }
                    }
                }
            }
            trimLocked()
            version++
        }
    }

    /** Adds an accepted mark in memory marked [LedgerPersistenceState.PENDING] until [persistMarkLine] completes. */
    fun addPendingInMemory(record: OperatorMarkRecord): OperatorMarkRecord = synchronized(stateLock) {
        val st = sessionStatusById[record.sessionId]
        val pending = record.copy(
            sessionStatus = st?.status ?: record.sessionStatus,
            sessionSealPrefix = st?.sealPrefix ?: record.sessionSealPrefix,
            sessionMarksSealedOk = st?.marksSealedOk ?: record.sessionMarksSealedOk,
            sessionMarksError = st?.marksError ?: record.sessionMarksError,
            persistenceState = LedgerPersistenceState.PENDING,
            ledgerError = null,
        )
        eventsById[pending.eventId] = pending
        trimLocked()
        version++
        pending
    }

    /** Appends the mark JSONL line to disk and transitions the record to SAVED or FAILED. */
    fun persistMarkLine(record: OperatorMarkRecord): Result<OperatorMarkRecord> {
        val writeRes = appendLineResult(record.toSessionJsonlMap())
        return synchronized(stateLock) {
            val cur = eventsById[record.eventId] ?: record
            if (writeRes.isSuccess) {
                val saved = cur.copy(persistenceState = LedgerPersistenceState.SAVED, ledgerError = null)
                eventsById[saved.eventId] = saved
                if (eventsById.values.none { it.persistenceState == LedgerPersistenceState.FAILED }) {
                    lastWriteError = null
                }
                version++
                Result.success(saved)
            } else {
                val err = writeRes.exceptionOrNull()!!
                val msg = err.message?.takeIf { it.isNotBlank() } ?: err.toString()
                val failed = cur.copy(persistenceState = LedgerPersistenceState.FAILED, ledgerError = msg)
                eventsById[failed.eventId] = failed
                writeFailures.incrementAndGet()
                lastWriteError = "mark #${cur.seq} save failed: $msg"
                version++
                Result.failure(err)
            }
        }
    }

    /** Synchronous helper: records PENDING in memory, persists + fsyncs, transitions to SAVED or FAILED. */
    fun persistMark(record: OperatorMarkRecord): Result<OperatorMarkRecord> {
        addPendingInMemory(record)
        return persistMarkLine(record)
    }

    /** Updates an event's category/note in memory as [LedgerPersistenceState.PENDING] before disk write. */
    fun beginAnnotateInMemory(
        eventId: String,
        category: OperatorEventCategory,
        note: String,
        postSeal: Boolean,
    ): OperatorMarkRecord? = synchronized(stateLock) {
        val cur = eventsById[eventId] ?: return null
        val pending = cur.copy(
            category = category,
            note = note.trim(),
            annotationPostSeal = postSeal,
            persistenceState = LedgerPersistenceState.PENDING,
            ledgerError = null,
        )
        eventsById[eventId] = pending
        version++
        pending
    }

    /** Persists an annotation JSONL line and transitions the record to SAVED or FAILED. */
    fun persistAnnotationLine(
        eventId: String,
        sessionId: String,
        category: OperatorEventCategory,
        note: String,
        postSeal: Boolean,
        nowUtc: Instant = Instant.now(),
    ): Result<OperatorMarkRecord?> {
        val cleanNote = note.trim()
        val writeRes = appendLineResult(
            linkedMapOf(
                "schema" to OperatorMarkLog.SCHEMA,
                "record_type" to "ANNOTATION",
                "event_id" to eventId,
                "session_id" to sessionId,
                "category" to category.name,
                "note" to cleanNote,
                "updated_utc" to nowUtc.toString(),
                "post_seal" to postSeal,
            ),
        )
        return synchronized(stateLock) {
            val cur = eventsById[eventId]
            if (writeRes.isSuccess) {
                val saved = cur?.copy(
                    category = category,
                    note = cleanNote,
                    annotationPostSeal = postSeal,
                    persistenceState = LedgerPersistenceState.SAVED,
                    ledgerError = null,
                )
                if (saved != null) eventsById[eventId] = saved
                if (eventsById.values.none { it.persistenceState == LedgerPersistenceState.FAILED }) {
                    lastWriteError = null
                }
                version++
                Result.success(saved)
            } else {
                val err = writeRes.exceptionOrNull()!!
                val msg = err.message?.takeIf { it.isNotBlank() } ?: err.toString()
                if (cur != null) {
                    eventsById[eventId] = cur.copy(
                        category = category,
                        note = cleanNote,
                        annotationPostSeal = postSeal,
                        persistenceState = LedgerPersistenceState.FAILED,
                        ledgerError = msg,
                    )
                }
                writeFailures.incrementAndGet()
                lastWriteError = "annotation save failed: $msg"
                version++
                Result.failure(err)
            }
        }
    }

    fun annotate(
        eventId: String,
        category: OperatorEventCategory,
        note: String,
        postSeal: Boolean,
        nowUtc: Instant = Instant.now(),
    ): OperatorMarkRecord? {
        val pending = beginAnnotateInMemory(eventId, category, note, postSeal) ?: return null
        val res = persistAnnotationLine(eventId, pending.sessionId, category, note, postSeal, nowUtc)
        return res.getOrNull() ?: findById(eventId)
    }

    fun markSessionFinalized(
        sessionId: String,
        status: String,
        sealSha256: String?,
        marksSealedOk: Boolean = (sealSha256 != null),
        sessionMarksError: String? = null,
    ): Result<Unit> {
        val prefix = sealSha256?.take(12)
        var hadMarks = false
        val st = SessionSealState(status, prefix, marksSealedOk, sessionMarksError)
        synchronized(stateLock) {
            sessionStatusById[sessionId] = st
            for ((id, ev) in eventsById.entries.toList()) {
                if (ev.sessionId == sessionId) {
                    eventsById[id] = ev.copy(
                        sessionStatus = status,
                        sessionSealPrefix = prefix,
                        sessionMarksSealedOk = marksSealedOk,
                        sessionMarksError = sessionMarksError,
                    )
                    hadMarks = true
                }
            }
            if (hadMarks) version++
        }
        if (!hadMarks) return Result.success(Unit)
        val writeRes = appendLineResult(
            linkedMapOf(
                "schema" to OperatorMarkLog.SCHEMA,
                "record_type" to "SESSION_SEALED",
                "session_id" to sessionId,
                "status" to status,
                "seal_sha256_prefix" to prefix,
                "marks_sealed_ok" to marksSealedOk,
                "marks_error" to sessionMarksError,
                "recorded_utc" to Instant.now().toString(),
            ),
        )
        if (writeRes.isFailure) {
            val err = writeRes.exceptionOrNull()!!
            val msg = err.message?.takeIf { it.isNotBlank() } ?: err.toString()
            synchronized(stateLock) {
                writeFailures.incrementAndGet()
                lastWriteError = "session finalization ledger update failed: $msg"
                version++
            }
        }
        return writeRes
    }

    fun findById(eventId: String): OperatorMarkRecord? = synchronized(stateLock) { eventsById[eventId] }

    fun allEvents(): List<OperatorMarkRecord> = synchronized(stateLock) {
        eventsById.values.toList()
    }

    fun eventsForSession(sessionId: String): List<OperatorMarkRecord> = synchronized(stateLock) {
        eventsById.values.filter { it.sessionId == sessionId }.sortedBy { it.seq }
    }

    fun filteredEvents(
        sessionId: String? = null,
        category: OperatorEventCategory? = null,
    ): List<OperatorMarkRecord> = synchronized(stateLock) {
        eventsById.values
            .filter { (sessionId == null || it.sessionId == sessionId) && (category == null || it.category == category) }
            .sortedWith(compareByDescending<OperatorMarkRecord> { it.sessionId }.thenBy { it.seq })
    }

    fun latestEvent(sessionId: String? = null): OperatorMarkRecord? = synchronized(stateLock) {
        eventsById.values
            .filter { sessionId == null || it.sessionId == sessionId }
            .maxWithOrNull(compareBy<OperatorMarkRecord> { it.sessionId }.thenBy { it.seq })
    }

    fun countForSession(sessionId: String): Int = synchronized(stateLock) {
        eventsById.values.count { it.sessionId == sessionId }
    }

    fun countByState(state: LedgerPersistenceState): Int = synchronized(stateLock) {
        eventsById.values.count { it.persistenceState == state }
    }

    fun pendingCount(): Int = countByState(LedgerPersistenceState.PENDING)
    fun savedCount(): Int = countByState(LedgerPersistenceState.SAVED)
    fun failedCount(): Int = countByState(LedgerPersistenceState.FAILED)

    fun appendLineResult(row: Map<String, Any?>): Result<Unit> = synchronized(ioLock) {
        runCatching {
            val line = (Json.write(row, indent = 0).replace("\n", "") + "\n").toByteArray(Charsets.UTF_8)
            lineWriter(file, line)
        }
    }

    private fun trimLocked() {
        while (eventsById.size > maxInMemoryEvents) {
            val firstKey = eventsById.keys.firstOrNull() ?: break
            eventsById.remove(firstKey)
        }
    }

    companion object {
        private fun defaultAppendAndSync(file: File, bytes: ByteArray) {
            file.parentFile?.mkdirs()
            FileOutputStream(file, true).use { fos ->
                fos.write(bytes)
                fos.flush()
                fos.fd.sync()
            }
        }
    }
}
