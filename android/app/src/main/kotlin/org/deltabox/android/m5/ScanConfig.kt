package org.deltabox.android.m5

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.M4Protocol
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * scan_config/1 (011A-M1.5): versioned configuration of a BES scan and its offline schedule and coverage preview.
 * A port of scripts/bes_planner.py (bes_plan/1, commit 70ec0a9); the same scenarios are tested on both sides.
 *
 * NOT CONNECTED TO ACQUISITION.  Nothing here starts, tunes or configures a receiver.  QUICK_SURVEY is the locked
 * reference preset: it is exactly the validated M4 BES ([legacyDualConfig] equals the configuration the BES button
 * uses), so its preview can be checked against recorded sessions.  The other modes are previewed only, until the
 * operator approves connecting them to a separately versioned acquisition protocol.
 *
 * Counting rule (as bes_plan/1): a visit is one dwell; visits of one channel less than [Envelope.SEPARATION_GAP_MS]
 * apart (end to next start) are one contiguous observation, and the rest are "separated visits".  This 1 s rule is a
 * PROVISIONAL SCHEDULING HEURISTIC only: separated visits are not statistically independent by definition (fading,
 * programme and interference are autocorrelated over seconds to minutes).  Baseline eligibility counts separated visits
 * as a scheduling floor; confidence calculations must use an effective sample size from the measured autocorrelation
 * (design: phase9_task011a_m1_6).  Usable samples and 10 ms blocks are depth, never observations.
 */
enum class ScanMode { QUICK_SURVEY, DEEP, HYBRID, MANUAL }
enum class ScanOrder { ASCENDING, DESCENDING, INTERLEAVED, SHUFFLED, AS_GIVEN }
enum class Revisit { COVERAGE_FIRST, DEPTH_FIRST }
enum class Grade { VALIDATED, PROVISIONAL, BLOCKED }
enum class Basis { MEASURED, ESTIMATE, NOT_MEASURED }

/** measured on the D1+D3 sessions (VPR 20261112_000006, BES 20261112_000005, DIAG-W1 20261112_000004) */
object Measured {
    const val RETUNE_ACK_MS_P50 = 30.0
    const val RETUNE_ACK_MS_P99 = 38.3
    const val EXCLUDED_AFTER_REQUEST_MS_P50 = 74.0
    const val EXCLUDED_AFTER_REQUEST_MS_MAX = 90.0
    const val MONITOR_X_REALTIME_MIN = 15.0
    const val FM_X_REALTIME_MIN = 16.8
    const val REQUIRED_X_REALTIME = 3.0
    const val BLOCKS_MB_PER_MIN_PER_RX = 2.55
    const val AUDIO_MB_PER_MIN_PER_RX = 3.84
    const val AUDIO_INDEX_MB_PER_MIN = 0.5
    const val TIMELINE_MB_PER_1000_RETUNES_PER_RX = 1.61
    const val IQ_WINDOW_MB_PER_RX = 40.96
    const val PREFLIGHT_MB = 8.39
    const val RING_MB_PER_RX = 16.0
    const val USB_BUFFERS_MB_PER_RX = 1.0
}

/** not measured on this hardware: shown as estimates */
object Estimated {
    const val RECEIVER_POWER_W_EACH = 1.4      // RTL-SDR V3 typical published draw, about 0.25-0.3 A at 5 V
}

object Envelope {
    val BAND: List<Int> = (0 until 100).map { 88_100_000 + 200_000 * it }
    const val VALIDATED_DWELL_MS = 200
    val VALIDATED_STREAM_MS = 60_000L..180_000L
    const val MIN_BLOCKS_MS = 30                // bes_rules/1 min_blocks_per_slot 3 x 10 ms
    const val MIN_VISITS_BASELINE = 5           // bes_rules/1 min_slots_per_receiver
    const val SEPARATION_GAP_MS = 1_000L
    const val STORAGE_MARGIN = 2.0
    const val MAX_PREVIEW_SLOTS = 1_000_000     // preview memory bound, not a scan limit: larger plans are BLOCKED here
    val TUNER_RANGE_HZ = 24_000_000..1_766_000_000
}

data class PlannedSlot(val k: Int, val hz: Int, val startMs: Long, val dwellMs: Int, val phase: String)

data class ScanConfig(
    val mode: ScanMode,
    val channelsHz: List<Int> = emptyList(),
    val dwellMs: Int = 0,
    val streamMs: Long = 0,
    val repeats: Int = 1,
    val order: ScanOrder = if (mode == ScanMode.DEEP) ScanOrder.AS_GIVEN else ScanOrder.ASCENDING,
    val seed: Long = 0,
    val revisit: Revisit = Revisit.COVERAGE_FIRST,
    /** HYBRID only: the survey phase */
    val surveyChannelsHz: List<Int> = Envelope.BAND,
    val surveyDwellMs: Int = 200,
    val surveyMs: Long = 0,
) {
    companion object {
        const val VERSION = "scan_config/1"
        val QUICK_SURVEY = ScanConfig(ScanMode.QUICK_SURVEY)
    }

    /** the validated M4 BES configuration, unchanged; only QUICK_SURVEY has one */
    fun legacyDualConfig(): DualConfig {
        require(this == QUICK_SURVEY) { "only the locked QUICK_SURVEY preset maps to the legacy acquisition" }
        return DualConfig(base = M21Config(streamMs = M4Protocol.BASELINE_STREAM_MS))
    }

    fun problems(): List<String> {
        val p = mutableListOf<String>()
        when (mode) {
            ScanMode.QUICK_SURVEY -> if (this != QUICK_SURVEY) p += "QUICK_SURVEY is the locked legacy preset: it takes no settings"
            ScanMode.DEEP -> {
                if (channelsHz.isEmpty()) p += "no channels"
                if (dwellMs <= 0) p += "dwell must be > 0"
                if (repeats < 1) p += "repeats must be >= 1"
            }
            ScanMode.MANUAL -> {
                if (channelsHz.isEmpty()) p += "no channels"
                if (dwellMs <= 0) p += "dwell must be > 0"
                if (streamMs < dwellMs) p += "duration shorter than one dwell"
            }
            ScanMode.HYBRID -> {
                if (surveyChannelsHz.isEmpty()) p += "no survey channels"
                if (surveyDwellMs <= 0 || surveyMs < surveyDwellMs) p += "survey duration shorter than one survey dwell"
                if (channelsHz.isEmpty()) p += "no deep channels"
                if (dwellMs <= 0) p += "deep dwell must be > 0"
                if (repeats < 1) p += "repeats must be >= 1"
            }
        }
        (channelsHz + if (mode == ScanMode.HYBRID) surveyChannelsHz else emptyList()).filter { it !in Envelope.TUNER_RANGE_HZ }
            .takeIf { it.isNotEmpty() }?.let { p += "outside the R820T tuning range: ${it.take(5)}" }
        if (channelsHz.size != channelsHz.toSet().size) p += "duplicate channels"
        return p
    }

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "schema" to VERSION, "mode" to mode.name, "channels_hz" to channelsHz, "dwell_ms" to dwellMs, "stream_ms" to streamMs,
        "repeats" to repeats, "order" to order.name, "seed" to seed, "revisit" to revisit.name,
        "survey_channels_hz" to if (mode == ScanMode.HYBRID) surveyChannelsHz else null,
        "survey_dwell_ms" to if (mode == ScanMode.HYBRID) surveyDwellMs else null,
        "survey_ms" to if (mode == ScanMode.HYBRID) surveyMs else null)

    val sha256: String by lazy { hex(MessageDigest.getInstance("SHA-256").digest(Json.write(toMap()).toByteArray())) }
}

/** "88.1-107.9/0.2, 99.1, 104.7" (MHz; a range with an optional step, default 0.2) -> Hz, in the order written */
object FrequencySpec {
    fun parse(text: String): List<Int> {
        val out = mutableListOf<Int>()
        for (raw in text.split(',', ';', '\n').map { it.trim() }.filter { it.isNotEmpty() }) {
            val (range, step) = raw.split('/').let { it[0].trim() to (it.getOrNull(1)?.trim()?.toDouble() ?: 0.2) }
            require(step > 0) { "step must be > 0: $raw" }
            val ends = range.split('-').map { it.trim() }.filter { it.isNotEmpty() }
            when (ends.size) {
                1 -> out += mhz(ends[0])
                2 -> {
                    val a = mhz(ends[0]); val b = mhz(ends[1]); val s = Math.round(step * 1e6).toInt()
                    require(b >= a && (b - a) % s == 0) { "range must run upwards in whole steps: $raw" }
                    out += (a..b step s).toList()
                }
                else -> throw IllegalArgumentException("not a frequency or range: $raw")
            }
        }
        return out
    }

    private fun mhz(s: String): Int = Math.round(s.toDouble() * 1e6).toInt()
}

object Scheduler {
    fun order(ch: List<Int>, o: ScanOrder, seed: Long): List<Int> = when (o) {
        ScanOrder.ASCENDING -> ch.sorted()
        ScanOrder.DESCENDING -> ch.sortedDescending()
        ScanOrder.INTERLEAVED -> {                        // alternate halves: neighbours are never visited back to back
            val s = ch.sorted(); val h = (s.size + 1) / 2
            (0 until h).flatMap { i -> listOfNotNull(s[i], s.getOrNull(h + i)) }
        }
        ScanOrder.SHUFFLED -> ch.shuffled(java.util.Random(seed))     // deterministic per seed (not Python's sequence)
        ScanOrder.AS_GIVEN -> ch
    }

    /** the slot schedule; null when it would exceed the preview bound */
    fun schedule(c: ScanConfig): List<PlannedSlot>? = when (c.mode) {
        ScanMode.QUICK_SURVEY -> {
            val plan = c.legacyDualConfig().plan
            (0 until plan.slots).map { k -> PlannedSlot(k, plan.frequencyOfSlot(k.toLong()), plan.startOffsetNs(k.toLong()) / 1_000_000,
                plan.sweep.dwellMs, "survey") }
        }
        ScanMode.DEEP -> deep(c.channelsHz, c.dwellMs, c.repeats, c.order, c.seed, c.revisit, 0, 0L, "deep")
        ScanMode.MANUAL -> {
            val ch = order(c.channelsHz, c.order, c.seed)
            val n = c.streamMs / c.dwellMs
            if (n > Envelope.MAX_PREVIEW_SLOTS) null else {
                val seq = if (c.revisit == Revisit.COVERAGE_FIRST) (0 until n.toInt()).map { ch[it % ch.size] }
                else { val per = maxOf(1, n.toInt() / ch.size); ch.flatMap { h -> List(per) { h } }.take(n.toInt()) }
                seq.mapIndexed { k, hz -> PlannedSlot(k, hz, k.toLong() * c.dwellMs, c.dwellMs, "manual") }
            }
        }
        ScanMode.HYBRID -> {
            val sv = schedule(ScanConfig(ScanMode.MANUAL, c.surveyChannelsHz, c.surveyDwellMs, c.surveyMs))
            val t0 = sv?.lastOrNull()?.let { it.startMs + it.dwellMs } ?: 0L
            val dp = deep(c.channelsHz, c.dwellMs, c.repeats, c.order, c.seed, c.revisit, sv?.size ?: 0, t0, "deep")
            if (sv == null || dp == null) null else sv.map { it.copy(phase = "survey") } + dp
        }
    }

    private fun deep(ch0: List<Int>, d: Int, reps: Int, o: ScanOrder, seed: Long, rv: Revisit, k0: Int, t0: Long, phase: String): List<PlannedSlot>? {
        val ch = order(ch0, o, seed)
        if (ch.size.toLong() * reps > Envelope.MAX_PREVIEW_SLOTS) return null
        val seq = if (rv == Revisit.COVERAGE_FIRST) (0 until reps).flatMap { ch } else ch.flatMap { h -> List(reps) { h } }
        return seq.mapIndexed { i, hz -> PlannedSlot(k0 + i, hz, t0 + i.toLong() * d, d, phase) }
    }

    fun requestedStreamMs(c: ScanConfig, s: List<PlannedSlot>): Long = when (c.mode) {
        ScanMode.MANUAL -> c.streamMs
        ScanMode.QUICK_SURVEY -> M4Protocol.BASELINE_STREAM_MS
        else -> s.lastOrNull()?.let { it.startMs + it.dwellMs } ?: 0L
    }
}
