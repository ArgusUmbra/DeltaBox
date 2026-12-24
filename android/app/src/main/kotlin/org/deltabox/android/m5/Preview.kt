package org.deltabox.android.m5

/**
 * Coverage and resource preview of a [ScanConfig] (port of bes_plan/1 expected() and truncate()).  Every resource
 * value carries its basis: MEASURED (rates measured on the D1+D3 sessions), ESTIMATE, or NOT_MEASURED.
 */
data class Gap(val minMs: Long, val medianMs: Long, val maxMs: Long)

data class ChannelPreview(val hz: Int, val visits: Int, val separatedVisits: Int, val dwellMsTotal: Long,
                          val usableMsExpected: Double, val usableMsWorst: Double, val revisitGap: Gap?)

data class Valued(val value: Double?, val basis: Basis, val unit: String)

data class Preview(
    val configSha256: String, val grade: Grade, val warnings: List<String>, val problems: List<String>,
    val slots: Int, val streamMs: Long, val requestedStreamMs: Long, val unusedMs: Long, val retuneExcludedMs: Double,
    val requested: Int, val covered: Int, val baselineEligible: Int, val perChannel: Map<Int, ChannelPreview>,
    val storageMb: Valued, val dspLoadOneCore: Valued, val nativeMemoryMb: Valued, val receiverPowerW: Valued, val thermal: Valued,
) {
    val usableFraction: Double get() = if (streamMs > 0) (streamMs - retuneExcludedMs) / streamMs else 0.0
    val coverageFraction: Double get() = covered.toDouble() / maxOf(requested, 1)
}

data class PartialReport(val status: String, val stopMs: Long, val completedSlots: Int, val plannedSlots: Int,
                         val cutSlot: PlannedSlot?, val cutRanMs: Long?, val neverVisited: List<Int>, val baselineEligible: Int,
                         val baselineUse: String = "never: a partial session is not baseline-eligible")

object Coverage {
    fun separatedVisits(v: List<Pair<Long, Int>>): Int {
        var n = 0; var end: Long? = null
        for ((s, d) in v.sortedBy { it.first }) {
            if (end == null || s - end >= Envelope.SEPARATION_GAP_MS) n++
            end = s + d
        }
        return n
    }

    fun perChannel(slots: List<PlannedSlot>, req: List<Int>): Map<Int, ChannelPreview> {
        val by = slots.groupBy({ it.hz }, { it.startMs to it.dwellMs })
        return req.associateWith { hz ->
            val v = (by[hz] ?: emptyList()).sortedBy { it.first }
            val gaps = v.zipWithNext { a, b -> b.first - a.first }
            ChannelPreview(hz, v.size, separatedVisits(v), v.sumOf { it.second.toLong() },
                v.sumOf { maxOf(0.0, it.second - Measured.EXCLUDED_AFTER_REQUEST_MS_P50) },
                v.sumOf { maxOf(0.0, it.second - Measured.EXCLUDED_AFTER_REQUEST_MS_MAX) },
                if (gaps.isEmpty()) null else gaps.sorted().let { Gap(it.first(), it[it.size / 2], it.last()) })
        }
    }

    fun storageMb(streamMs: Long, retunes: Int, rxBAudio: Boolean): Double {
        val min = streamMs / 60_000.0; val audio = if (rxBAudio) 2 else 1
        return 2 * Measured.IQ_WINDOW_MB_PER_RX + Measured.PREFLIGHT_MB +
            min * (2 * Measured.BLOCKS_MB_PER_MIN_PER_RX + Measured.AUDIO_MB_PER_MIN_PER_RX * audio + Measured.AUDIO_INDEX_MB_PER_MIN * audio) +
            2 * Measured.TIMELINE_MB_PER_1000_RETUNES_PER_RX * retunes / 1000.0
    }

    fun preview(c: ScanConfig, requested: List<Int>? = null, rxBAudio: Boolean = false, freeMb: Double? = null): Preview {
        val problems = c.problems()
        val slots = if (problems.isEmpty()) Scheduler.schedule(c) else emptyList()
        val warnings = mutableListOf<String>()
        var grade = Grade.VALIDATED
        fun worse(g: Grade) { if (g.ordinal > grade.ordinal) grade = g }
        if (problems.isNotEmpty()) { worse(Grade.BLOCKED); warnings += problems }
        if (slots == null) { worse(Grade.BLOCKED); warnings += "plan exceeds ${Envelope.MAX_PREVIEW_SLOTS} slots: too large to preview" }
        val s = slots ?: emptyList()
        val req = requested ?: s.map { it.hz }.distinct().sorted()
        val per = perChannel(s, req)
        val streamMs = s.lastOrNull()?.let { it.startMs + it.dwellMs } ?: 0L
        val requestedMs = if (problems.isEmpty() && slots != null) Scheduler.requestedStreamMs(c, s) else streamMs
        val st = storageMb(streamMs, s.size, rxBAudio)
        val dsp = 2 / Measured.MONITOR_X_REALTIME_MIN + (if (rxBAudio) 2 else 1) / Measured.FM_X_REALTIME_MIN
        val missing = req.count { per.getValue(it).visits == 0 }
        if (missing > 0) warnings += "$missing of ${req.size} requested channels get no dwell: duration ${streamMs / 1000} s holds " +
            "${s.size} slots at the chosen dwell(s); need >= ${req.size} slots for one visit each"
        val unused = requestedMs - streamMs
        if (unused > 0) warnings += "$unused ms of the requested duration is unused (not a whole number of dwells)"
        val contiguous = req.filter { per.getValue(it).visits > per.getValue(it).separatedVisits }
        if (contiguous.isNotEmpty()) warnings += "${contiguous.size} channels have back-to-back dwells: their visits count as " +
            "${contiguous.sumOf { per.getValue(it).separatedVisits }} separated observations (provisional 1 s heuristic), not ${contiguous.sumOf { per.getValue(it).visits }}"
        val thin = req.count { per.getValue(it).separatedVisits in 1 until Envelope.MIN_VISITS_BASELINE }
        if (thin > 0) warnings += "$thin channels have fewer than ${Envelope.MIN_VISITS_BASELINE} separated visits (provisional 1 s heuristic): valid for " +
            "observation, not as a baseline under bes_rules/1"
        for (d in s.map { it.dwellMs }.distinct().sorted()) {
            if (d - Measured.EXCLUDED_AFTER_REQUEST_MS_MAX < Envelope.MIN_BLOCKS_MS) {
                worse(Grade.BLOCKED); warnings += "dwell $d ms: after the worst measured retune exclusion (90 ms) fewer than 30 ms (3 blocks) remain"
            } else if (d != Envelope.VALIDATED_DWELL_MS) {
                worse(Grade.PROVISIONAL); warnings += "dwell $d ms is outside the hardware-validated dwell (200 ms): needs a validation session"
            }
        }
        if (s.isNotEmpty() && streamMs !in Envelope.VALIDATED_STREAM_MS) {
            worse(Grade.PROVISIONAL)
            warnings += "duration ${streamMs / 1000} s is outside the hardware-validated 60-180 s: needs a validation session"
        }
        if (req.any { it !in Envelope.BAND }) { worse(Grade.PROVISIONAL); warnings += "channels off the validated 88.1-107.9 MHz raster" }
        if (dsp > 1 / Measured.REQUIRED_X_REALTIME) { worse(Grade.BLOCKED); warnings += "DSP load exceeds the 1/3 core budget" }
        if (freeMb != null && st * Envelope.STORAGE_MARGIN > freeMb) {
            worse(Grade.BLOCKED)
            warnings += "expected session size ${"%.0f".format(st)} MB needs ${"%.0f".format(st * Envelope.STORAGE_MARGIN)} MB free " +
                "(2 x margin); ${"%.0f".format(freeMb)} MB available"
        }
        return Preview(c.sha256, grade, warnings, problems, s.size, streamMs, requestedMs, maxOf(unused, 0L),
            s.size * Measured.EXCLUDED_AFTER_REQUEST_MS_P50, req.size, req.size - missing,
            req.count { per.getValue(it).separatedVisits >= Envelope.MIN_VISITS_BASELINE }, per,
            Valued(st, Basis.MEASURED, "MB"), Valued(dsp, Basis.MEASURED, "core"),
            Valued(2 * (Measured.RING_MB_PER_RX + Measured.USB_BUFFERS_MB_PER_RX), Basis.MEASURED, "MB"),
            Valued(2 * Estimated.RECEIVER_POWER_W_EACH, Basis.ESTIMATE, "W"),
            Valued(null, Basis.NOT_MEASURED, "thermal status beyond 180 s"))
    }

    fun truncate(c: ScanConfig, stopMs: Long, requested: List<Int>? = null): PartialReport {
        val s = Scheduler.schedule(c) ?: emptyList()
        val done = s.filter { it.startMs + it.dwellMs <= stopMs }
        val cut = s.firstOrNull { it.startMs < stopMs && stopMs < it.startMs + it.dwellMs }
        val req = requested ?: s.map { it.hz }.distinct().sorted()
        val per = perChannel(done, req)
        return PartialReport(if (done.size == s.size) "COMPLETE" else "PARTIAL", stopMs, done.size, s.size, cut,
            cut?.let { stopMs - it.startMs }, req.filter { per.getValue(it).visits == 0 },
            req.count { per.getValue(it).separatedVisits >= Envelope.MIN_VISITS_BASELINE })
    }
}
