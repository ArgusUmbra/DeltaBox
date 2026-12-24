package org.deltabox.android.m4

import org.deltabox.android.m3.DualProtocol
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.record.Json
import org.deltabox.android.record.RecordingSink
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.hex
import org.deltabox.android.m21.AudioTap
import org.deltabox.android.m21.SessionFiles
import java.security.MessageDigest
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

enum class Purpose { BASELINE, INVESTIGATION }

/**
 * M4-DS1: the M3-DS1 synchronised dual-sweep acquisition, unchanged (same plan, rate, gain, USB, exclusion, overlap
 * rule and acceptance criteria), plus the BES/VPR analysis layer.  Durations by purpose: a baseline scan sweeps 9
 * cycles (180 s) so each frequency has 9 repeated slots per receiver; an investigation sweeps 3 cycles (60 s).
 */
object M4Protocol : DualProtocol {
    override val ID = "M4-DS1"
    override val SESSION_SCHEMA = M3Protocol.SESSION_SCHEMA
    const val BASELINE_STREAM_MS = 180_000L
    const val INVESTIGATION_STREAM_MS = 60_000L

    override val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1", "protocol" to ID,
        "status" to "PROPOSED (operator approval required before any verdict is final)",
        "session_schema" to SESSION_SCHEMA,
        "acquisition" to "identical to M3-DS1 (definition ${M3Protocol.sha256}) except stream_ms by purpose",
        "acquisition_definition_sha256" to M3Protocol.sha256,
        "stream_ms_by_purpose" to linkedMapOf("BASELINE" to BASELINE_STREAM_MS, "INVESTIGATION" to INVESTIGATION_STREAM_MS),
        "criteria" to M3Protocol.definition["criteria"], "overlap_rule" to M3Protocol.definition["overlap_rule"],
        "diagnostics" to M3Protocol.definition["diagnostics"],
        "analysis" to linkedMapOf("bes_rules" to Bes.RULES, "vad_rules" to Vad.RULES, "vpr_rules" to Vpr.RULES,
            "dce" to DeltaCorrelationEngine.VERSION, "delta_index" to "DISABLED (no calibrated scoring)",
            "audio_evidence" to "RX-A demodulated audio, 16-bit LE mono at the audio rate, every sample in stream order; audio_index.jsonl maps it to RX-A bytes and slots",
            "analysis_after_acquisition" to "BES and VPR run after both streams have stopped, on the session's own evidence; they never touch acquisition"),
        "limitations" to (M3Protocol.definition["limitations"] as List<*>) + listOf(
            "voice-activity classes are rule-based features of short (about 130 ms) FM fragments; VOICE_LIKE is not speech recognition",
            "a baseline describes the scans it came from; quiet channels can change later"),
        "applies_to" to M3Protocol.definition["applies_to"])
    override val canonical: String = Json.write(definition)
    override val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))
}

/** What an M4 session needs for its analysis layer. */
data class M4Analysis(
    val purpose: Purpose,
    /** operator-declared setup (antenna, placement, cables): part of the baseline fingerprint */
    val setupLabel: String,
    /** INVESTIGATION: the baseline model and its SHA-256 (canonical JSON) */
    val baseline: Map<String, Any?>? = null,
    val baselineSha256: String? = null,
    val vad: VadEngine = VadEngines.NATIVE,
    /** wall-clock now in ms, for the baseline age (the baseline records its own creation time) */
    val nowMs: () -> Long = System::currentTimeMillis,
    /**
     * INVESTIGATION (010U): the baseline session's VAD classes (slot, class), read from its sealed vad_slots.jsonl and
     * accepted only when its SHA-256 equals the model's source_files entry; null when unavailable (see [historyNote])
     */
    val baselineVadRows: List<Pair<Long, String>>? = null,
    val historyNote: String? = null,
    /** BASELINE: which BES ruleset to emit; defaults to v1 for backward compatibility, live sessions opt into v2 */
    val besRulesVersion: String = Bes.RULES_VERSION,
) {
    /**
     * BASELINE: the derived model and its SHA-256.  It is only a candidate: the app promotes it through
     * [BaselineRegistry.consider] after the session is sealed, never from inside the analysis (010N).
     */
    @Volatile var produced: Pair<Map<String, Any?>, String>? = null
    /** INVESTIGATION: calibrated slot records kept in memory for optional post-acquisition R1 shadow logging */
    @Volatile var lastCalibratedSlots: List<Map<String, Any?>>? = null
}

/**
 * Receiver-specific audio evidence and per-slot voice activity, on that receiver's audio thread: every span is
 * quantised to 16 bits and written in stream order (`audio_A.s16le` or `audio_B.s16le`) with its byte range, slot and
 * validity (`audio_index.jsonl` or `audio_index_B.jsonl`); valid spans of one slot are collected (bounded) and handed
 * to an independent VAD worker through a bounded queue -- a full queue drops that slot's VAD (counted, NOT_ANALYSED),
 * never audio or IQ.
 */
class M4AudioRecorder(
    dir: SessionDir,
    private val rate: Int,
    private val vad: VadEngine,
    val chunkLongSlots: Boolean = false,
    val maxVadSamples: Int = VAD_MAX_SAMPLES,
    val role: String = "RX-A",
    val audioFileName: String = AUDIO_FILE,
    val indexFileName: String = AUDIO_INDEX_FILE,
    val vadFileName: String = VAD_FILE,
    private val planFreqHz: ((Long) -> Int)? = null,
    val includeReceiverMetadata: Boolean = false,
    /** Phase 4F.3 (0.12.4-p4f3): BES mode needs only bounded counters (full VAD rows stream to disk); VPR keeps per-slot maps. */
    val retainPerSlotMaps: Boolean = true,
) : AudioTap {
    init { require(maxVadSamples in 1..VAD_MAX_SAMPLES) { "maxVadSamples $maxVadSamples outside 1..$VAD_MAX_SAMPLES" } }
    val audio = RecordingSink(dir, audioFileName)
    val index = RecordingSink(dir, indexFileName)
    val vadSink = RecordingSink(dir, vadFileName)
    private var samples = 0L
    private val pcm = ByteArray(2 * 65_536)
    private var curSlot = -1L
    private val buf = FloatArray(maxVadSamples); private var bufN = 0
    private var curSlotTotalSamples = 0L
    private var curSlotTruncated = false
    private var curWindowIndex = 0
    private var curWindowSampleOffset = 0L
    val truncatedSlots = AtomicLong(); val droppedSlots = AtomicLong()
    val windowsAnalyzed = AtomicLong()
    val slotsAnalyzed = AtomicLong()
    val validSamples = AtomicLong(); val mutedSamples = AtomicLong()
    val validSpans = AtomicLong(); val mutedSpans = AtomicLong()
    val results = ConcurrentHashMap<Long, VadSlot>()
    val windowClasses = ConcurrentHashMap<VadClass, AtomicLong>()
    val slotClasses = ConcurrentHashMap<VadClass, AtomicLong>()
    val sampleRanges = ConcurrentHashMap<Long, LongArray>()             // slot -> [first, last + 1) of its valid samples
    private var lastWorkerSlot = -1L
    private var lastWorkerSlotClass: VadClass? = null
    private var lastDroppedSlot = -1L
    private data class VadJob(
        val slot: Long,
        val data: FloatArray,
        val windowIndex: Int,
        val sampleOffset: Long,
        val totalSlotSamples: Long,
        val truncated: Boolean,
    )
    private val queue = ArrayBlockingQueue<VadJob>(16)
    internal val vadDepth get() = queue.size
    private val end = VadJob(-1L, FloatArray(0), 0, 0L, 0L, false)
    var error: Throwable? = null

    private val worker = Thread({
        try {
            while (true) {
                val job = queue.poll(200, TimeUnit.MILLISECONDS) ?: continue
                if (job.slot == end.slot) break
                val x = job.data
                var lead = 0
                while (lead < x.size && x[lead] == 0f) lead++                // FM warm-up outputs after a reset are exact zeros
                val n = x.size - lead
                val f = vad.features(x.copyOfRange(lead, x.size), n, rate)
                val v = VadSlot(job.slot, f, Vad.classify(f, rate), lead)
                if (retainPerSlotMaps) {
                    if (chunkLongSlots) {
                        results.merge(job.slot, v) { prev, cur ->
                            if (vadPrecedence(cur.cls) > vadPrecedence(prev.cls)) cur else prev
                        }
                    } else {
                        results[job.slot] = v
                    }
                }
                if (job.slot != lastWorkerSlot) {
                    slotsAnalyzed.incrementAndGet()
                    slotClasses.computeIfAbsent(v.cls) { AtomicLong() }.incrementAndGet()
                    lastWorkerSlot = job.slot
                    lastWorkerSlotClass = v.cls
                } else {
                    val prevCls = lastWorkerSlotClass
                    if (prevCls != null && (!chunkLongSlots || vadPrecedence(v.cls) > vadPrecedence(prevCls))) {
                        slotClasses.computeIfAbsent(prevCls) { AtomicLong() }.decrementAndGet()
                        slotClasses.computeIfAbsent(v.cls) { AtomicLong() }.incrementAndGet()
                        lastWorkerSlotClass = v.cls
                    }
                }
                windowsAnalyzed.incrementAndGet()
                windowClasses.computeIfAbsent(v.cls) { AtomicLong() }.incrementAndGet()
                val row = linkedMapOf<String, Any?>()
                if (includeReceiverMetadata) {
                    row["receiver"] = role
                    planFreqHz?.invoke(job.slot)?.let { row["frequency_hz"] = it }
                }
                row["slot"] = job.slot
                row["class"] = v.cls
                row["leading_zeros_stripped"] = lead
                row["samples"] = x.size
                row["features"] = f.toMap()
                if (chunkLongSlots || job.truncated) {
                    row["window_index"] = job.windowIndex
                    row["sample_offset"] = job.sampleOffset
                    row["vad_max_samples"] = maxVadSamples
                    row["truncated"] = job.truncated
                    if (job.truncated) row["total_valid_samples"] = job.totalSlotSamples
                }
                SessionFiles.writeLine(vadSink, row)
            }
        } catch (t: Throwable) { error = t }
    }, "dbx-m4-vad-$role").apply { start() }

    override fun onSegment(slot: Long, valid: Boolean, fromByte: Long, toByte: Long, out: FloatArray, n: Int, historyExpired: Boolean) {
        for (i in 0 until n) {
            val q = quantise16(out[i]); out[i] = q
            val s = Math.round(q * 32767f)
            pcm[2 * i] = (s and 0xff).toByte(); pcm[2 * i + 1] = ((s shr 8) and 0xff).toByte()
        }
        if (n > 0) audio.write(pcm, 0, 2 * n)
        val idxRow = linkedMapOf<String, Any?>()
        if (includeReceiverMetadata) {
            idxRow["receiver"] = role
            if (valid) planFreqHz?.invoke(slot)?.let { idxRow["frequency_hz"] = it }
        }
        idxRow["slot"] = slot
        idxRow["valid"] = valid
        if (historyExpired) {
            idxRow["interval_kind"] = "muted_history_expired"
        } else if (includeReceiverMetadata) {
            idxRow["interval_kind"] = if (valid) "valid" else "muted_retune_or_exclusion"
        }
        idxRow["from_accepted"] = fromByte
        idxRow["to_accepted"] = toByte
        idxRow["sample_from"] = samples
        idxRow["sample_to"] = samples + n
        SessionFiles.writeLine(index, idxRow)
        if (valid) {
            validSamples.addAndGet(n.toLong())
            validSpans.incrementAndGet()
        } else {
            mutedSamples.addAndGet(n.toLong())
            mutedSpans.incrementAndGet()
        }
        if (valid && n > 0) {
            if (slot != curSlot) {
                flush()
                curSlot = slot
                curSlotTotalSamples = 0L
                curSlotTruncated = false
                curWindowIndex = 0
                curWindowSampleOffset = 0L
            }
            curSlotTotalSamples += n
            if (chunkLongSlots) {
                var off = 0
                while (off < n) {
                    val take = minOf(n - off, buf.size - bufN)
                    System.arraycopy(out, off, buf, bufN, take)
                    bufN += take
                    off += take
                    if (bufN == buf.size) {
                        enqueueWindow(curSlot, buf.copyOf(bufN), curWindowIndex, curWindowSampleOffset, curSlotTotalSamples, false)
                        curWindowIndex++
                        curWindowSampleOffset += bufN
                        bufN = 0
                    }
                }
            } else {
                val take = minOf(n, buf.size - bufN)
                if (take < n && !curSlotTruncated) {
                    curSlotTruncated = true
                    truncatedSlots.incrementAndGet()
                }
                if (take > 0) {
                    System.arraycopy(out, 0, buf, bufN, take)
                    bufN += take
                }
            }
            if (retainPerSlotMaps) {
                sampleRanges.compute(slot) { _, r -> if (r == null) longArrayOf(samples, samples + n) else longArrayOf(r[0], samples + n) }
            }
        }
        samples += n
    }

    private fun enqueueWindow(slot: Long, data: FloatArray, windowIndex: Int, sampleOffset: Long,
                              totalSlotSamples: Long, truncated: Boolean) {
        if (!queue.offer(VadJob(slot, data, windowIndex, sampleOffset, totalSlotSamples, truncated))) {
            droppedSlots.incrementAndGet()
            if (retainPerSlotMaps) {
                results[slot] = VadSlot(slot, null, VadClass.NOT_ANALYSED, 0)
            }
            if (slot != lastDroppedSlot) {
                lastDroppedSlot = slot
                slotsAnalyzed.incrementAndGet()
                slotClasses.computeIfAbsent(VadClass.NOT_ANALYSED) { AtomicLong() }.incrementAndGet()
            }
        }
    }

    private fun flush() {
        if (curSlot >= 0 && bufN > 0) {
            enqueueWindow(curSlot, buf.copyOf(bufN), curWindowIndex, curWindowSampleOffset, curSlotTotalSamples, curSlotTruncated)
        }
        bufN = 0
    }

    /** after the audio thread has finished: the last slot, then the worker */
    fun finish(): Boolean {
        flush(); curSlot = -1
        while (!queue.offer(end, 200, TimeUnit.MILLISECONDS) && worker.isAlive) Unit
        worker.join(10_000)
        return !worker.isAlive
    }

    val totalSamples: Long get() = samples

    fun slotClassCounts(): Map<String, Long> =
        if (retainPerSlotMaps && !chunkLongSlots) {
            results.values.groupingBy { it.cls.name }.eachCount().mapValues { it.value.toLong() }.toSortedMap()
        } else {
            slotClasses.entries.filter { it.value.get() > 0L }.associate { it.key.name to it.value.get() }.toSortedMap()
        }

    fun slotCount(): Int = if (retainPerSlotMaps) results.size else slotsAnalyzed.get().toInt()

    fun vadSummary(): Map<String, Any?> = linkedMapOf(
        "receiver" to role,
        "rules" to Vad.RULES_VERSION,
        "max_samples_per_window" to maxVadSamples,
        "chunk_long_slots" to chunkLongSlots,
        "slots" to slotCount(),
        "windows_analyzed" to windowsAnalyzed.get(),
        "dropped_slots" to droppedSlots.get(),
        "truncated_slots" to truncatedSlots.get(),
        "classes" to (if (chunkLongSlots) windowClasses.entries.filter { it.value.get() > 0L }.associate { it.key.name to it.value.get() }.toSortedMap()
                      else slotClassCounts()),
        "audio_samples" to totalSamples,
    )

    companion object {
        const val VAD_MAX_SAMPLES = 16_384                              // DBX_VAD_MAX_N in dbx_dsp.h (512 ms at 32 kHz)
        fun vadPrecedence(cls: VadClass): Int = when (cls) {
            VadClass.VOICE_LIKE -> 4
            VadClass.UNCERTAIN -> 3
            VadClass.NOT_VOICE_LIKE -> 2
            VadClass.SILENT -> 1
            VadClass.TOO_SHORT -> 0
            VadClass.NOT_ANALYSED -> -1
        }
        const val AUDIO_FILE = "audio_A.s16le"
        const val AUDIO_INDEX_FILE = "audio_index.jsonl"
        const val VAD_FILE = "vad_slots.jsonl"
        const val AUDIO_B_FILE = "audio_B.s16le"
        const val AUDIO_INDEX_B_FILE = "audio_index_B.jsonl"
        const val VAD_B_FILE = "vad_slots_B.jsonl"
        const val DUAL_AUDIO_SCHEMA = "deltabox.dual_audio/1"
        val DUAL_AUDIO_FILES = listOf(AUDIO_B_FILE, AUDIO_INDEX_B_FILE, VAD_B_FILE)
        const val BASELINE_FILE = "bes_baseline.json"
        const val VPR_FILE = "vpr_results.jsonl"
        const val EVENTS_FILE = "dce_events.jsonl"
        const val CANDIDATES_FILE = "delta_candidates.jsonl"
        val ANALYSIS_FILES = listOf(AUDIO_FILE, AUDIO_INDEX_FILE, VAD_FILE, AUDIO_B_FILE, AUDIO_INDEX_B_FILE, VAD_B_FILE,
            BASELINE_FILE, VPR_FILE, EVENTS_FILE, CANDIDATES_FILE, VprCalibration.FILE, VprCalibration.GROUPS_FILE)
    }
}
