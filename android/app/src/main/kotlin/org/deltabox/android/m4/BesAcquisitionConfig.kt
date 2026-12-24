package org.deltabox.android.m4

import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualProtocol
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.hex
import org.deltabox.android.ui.shell.KeyValueStore
import java.security.MessageDigest
import kotlin.math.ceil

/**
 * Duration mode for Phase 4F.3 Extended BES acquisition.
 * - [TIMED]: runs for an operator-configured finite duration (default 00:03:00 for legacy compatibility).
 * - [CONTINUOUS]: runs until explicit operator stop or a protective resource/duration limit is reached.
 */
enum class BesDurationMode(val label: String) {
    TIMED("Timed"),
    CONTINUOUS("Continuous");

    companion object {
        fun fromName(raw: String?): BesDurationMode =
            entries.firstOrNull { it.name.equals(raw?.trim(), ignoreCase = true) } ?: TIMED
    }
}

/**
 * Explicit, versioned termination semantics (`deltabox.bes_termination/1`) separating intentional
 * completion/continuous stop from early timed interruption, resource-limit cutoffs, and failures.
 */
enum class BesTerminationKind(val label: String, val isIntentionalCompletion: Boolean) {
    TIMED_COMPLETE("Timed completion", true),
    CONTINUOUS_OPERATOR_STOP("Operator stop (continuous)", true),
    TIMED_EARLY_STOP("Early operator stop (timed)", false),
    RESOURCE_LIMIT_STOP("Protective resource limit", false),
    UNEXPECTED_FAILURE("Unexpected failure / abort", false);

    companion object {
        const val SCHEMA = "deltabox.bes_termination/1"
    }
}

enum class BesCoverageExpectation(val label: String) {
    FULL_EXPECTED("Full coverage expected (>= 5 visits/ch)"),
    INSUFFICIENT_WARNING("Insufficient (< 5 visits/ch — will fail Gate/4)"),
    CONTINUOUS_UNTIL_STOP("Continuous (run >= min time for full coverage)"),
}

/**
 * Hardware-derived engineering bounds and measured recording growth rates for Phase 4F.3 Extended BES.
 *
 * Dwell bounds rationale (100-channel 88.1–107.9 MHz FM grid):
 * - Minimum 200 ms: hardware-validated minimum BES dwell (retune ack p99 ~38 ms + 42 ms exclusion = ~80 ms;
 *   leaves ~120 ms valid overlap / ~11–12 blocks per receiver).
 * - Maximum 5,000 ms (5 s): at 5 s dwell across 100 channels, one sweep cycle takes 500 s (8m 20s) and the
 *   5-visit BES eligibility floor requires 41m 45s (within the 60 min timed / 120 min continuous protective caps).
 *   Longer dwells (up to 30 s) require >= 4.2 hours for 5 sweeps across 100 channels and are deferred to Phase 4F.4
 *   cumulative multi-session baselines or narrower channel subsets.
 * - VAD window bound: DBX_VAD_MAX_N = 16,384 samples = 512 ms at 32 kHz. Any dwell > 512 ms enables
 *   `chunkLongVadSlots = true` so audio is split into consecutive 512 ms VAD windows without silent truncation.
 * - VPR compatibility: BES averages all 10 ms blocks inside each slot, so longer-dwell slots have systematically
 *   narrower per-slot variance than 200 ms VPR slots. Any BES with `dwellMs != 200` fails closed against 200 ms VPR.
 */
object BesLimits {
    const val CHANNEL_COUNT = 100
    const val SAMPLE_RATE_HZ = 1_024_000
    const val AUDIO_RATE_HZ = 32_000
    const val SETTLE_MS = 10
    const val GAIN_TENTH_DB = 37

    const val LEGACY_DURATION_SEC = 180
    const val LEGACY_DWELL_MS = 200

    /** Minimum timed duration (60 s guarantees full 10..30 s bounded raw-IQ capture window with 30 s margin). */
    const val MIN_TIMED_DURATION_SEC = 60
    /** Maximum timed duration (60 min = 3,600 s; ~1.09 GB storage, <= 18,000 slots at 200 ms). */
    const val MAX_TIMED_DURATION_SEC = 3_600
    /** Protective hard ceiling for continuous scans (120 min = 7,200 s; ~2.09 GB storage, <= 36,000 slots at 200 ms). */
    const val DEFAULT_CONTINUOUS_MAX_DURATION_SEC = 7_200

    const val MIN_DWELL_MS = 200
    const val MAX_DWELL_MS = 5_000
    const val DWELL_STEP_MS = 50
    const val SINGLE_VAD_WINDOW_MS = (M4AudioRecorder.VAD_MAX_SAMPLES * 1_000L / AUDIO_RATE_HZ).toInt() // 512 ms

    /** BES v2 / Gate/4 eligibility requires >= 5 valid visits per receiver and >= 3 shared visits per channel. */
    const val MIN_VISITS_FOR_ELIGIBILITY = 5
    const val RECOMMENDED_VISITS_FOR_FULL = 6

    val DURATION_PRESETS_MIN: List<Int> = listOf(3, 5, 10, 15, 30, 60)
    val DWELL_PRESETS_MS: List<Int> = listOf(200, 500, 1_000, 2_000, 5_000)

    // Measured byte growth from hardware Phase 4F F4.1 (180 s BES = 140.52 MB) & F4.2 (60 s VPR = 108.46 MB):
    const val FIXED_PREFLIGHT_BYTES = 8_388_608L             // preflight.bin (8 MiB)
    const val FIXED_IQ_BYTES_BOTH_RX = 2L * 40_960_000L      // rx_A.iq.u8 + rx_B.iq.u8 (bounded 20 s window preserved)
    const val FIXED_METADATA_BYTES = 600_000L                // session_open, plans, manifest, bes_baseline, seal
    const val DUAL_PCM_BYTES_PER_SEC = 2L * AUDIO_RATE_HZ * 2L // 128,000 B/s (RX-A + RX-B 16-bit 32 kHz mono)
    const val DUAL_BLOCKS_BYTES_PER_SEC = 108_000L           // ~54 KB/s/RX (100 blocks/s * ~540 B JSON)
    const val DUAL_AUDIO_INDEX_BYTES_PER_SEC = 30_000L       // ~15 KB/s/RX
    const val PER_SLOT_TIMELINE_DUAL_VAD_BYTES = 1_450L      // timeline_A + timeline_B + dual_slots + vad_slots A/B

    /** Minimum preflight storage reservation for continuous mode (covers fixed + 30 min growth + policy margin). */
    const val CONTINUOUS_PREFLIGHT_HORIZON_SEC = 1_800
    /** Runtime storage floor reserve below which continuous/extended BES performs controlled stop. */
    const val RUNTIME_STORAGE_RESERVE_BYTES = 384L shl 20    // 384 MiB
}

/**
 * Operator-configurable Phase 4F.3 BES settings.
 * Defaults preserve 180 s / 200 ms timed BES with silent monitoring enabled by default.
 */
data class BesAcquisitionConfig(
    val durationMode: BesDurationMode = BesDurationMode.TIMED,
    val durationSec: Int = BesLimits.LEGACY_DURATION_SEC,
    val dwellMs: Int = BesLimits.LEGACY_DWELL_MS,
    val silentMonitoring: Boolean = true,
    val continuousMaxDurationSec: Int = BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC,
) {
    /** True iff this matches the hardware-validated legacy M4-DS1 180 s / 200 ms timed BES envelope. */
    val isLegacyEnvelope: Boolean
        get() = durationMode == BesDurationMode.TIMED &&
            durationSec == BesLimits.LEGACY_DURATION_SEC &&
            dwellMs == BesLimits.LEGACY_DWELL_MS

    /** True iff dwell exceeds a single 512 ms (16,384-sample) VAD window and requires chunked VAD windows. */
    val chunkLongVadSlots: Boolean
        get() = dwellMs > BesLimits.SINGLE_VAD_WINDOW_MS

    /** True iff a BES acquired with this dwell is configuration-compatible with legacy 200 ms VPR investigations. */
    val compatibleWith200msVpr: Boolean
        get() = dwellMs == BesLimits.LEGACY_DWELL_MS

    /** Protocol used for acquisition: legacy frozen M4-DS1 when exact legacy envelope, else versioned M4-BES2. */
    val protocol: DualProtocol
        get() = if (isLegacyEnvelope) M4Protocol else M4BesExtendedProtocol

    /** Effective maximum stream duration in milliseconds (timed duration or protective continuous cap). */
    val effectiveStreamMs: Long
        get() = (if (durationMode == BesDurationMode.CONTINUOUS) continuousMaxDurationSec else durationSec).toLong() * 1_000L

    /** Planned finite duration in ms, or null for continuous mode. */
    val plannedDurationMs: Long?
        get() = if (durationMode == BesDurationMode.TIMED) durationSec.toLong() * 1_000L else null

    /** Converts to a [DualConfig] preserving all validated RF, gain, sample-rate, and bounded IQ parameters. */
    fun toDualConfig(): DualConfig = DualConfig(
        base = M21Config(
            sweep = SweepPlan(dwellMs = dwellMs, settleMs = BesLimits.SETTLE_MS),
            rate = BesLimits.SAMPLE_RATE_HZ,
            gainTenthDbA = BesLimits.GAIN_TENTH_DB,
            gainTenthDbB = BesLimits.GAIN_TENTH_DB,
            streamMs = effectiveStreamMs,
        ),
        compactPlan = !isLegacyEnvelope,
    )

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "schema" to SCHEMA,
        "duration_mode" to durationMode.name,
        "duration_sec" to if (durationMode == BesDurationMode.TIMED) durationSec else null,
        "preferred_timed_duration_sec" to durationSec,
        "planned_duration_ms" to plannedDurationMs,
        "continuous_max_duration_sec" to continuousMaxDurationSec,
        "continuous_max_duration_ms" to if (durationMode == BesDurationMode.CONTINUOUS) continuousMaxDurationSec.toLong() * 1_000L else null,
        "dwell_ms" to dwellMs,
        "settle_ms" to BesLimits.SETTLE_MS,
        "sample_rate" to BesLimits.SAMPLE_RATE_HZ,
        "gain_tenth_db_rx_a" to BesLimits.GAIN_TENTH_DB,
        "gain_tenth_db_rx_b" to BesLimits.GAIN_TENTH_DB,
        "silent_monitoring_requested" to silentMonitoring,
        "chunk_long_vad_slots" to chunkLongVadSlots,
        "legacy_envelope" to isLegacyEnvelope,
        "compatible_with_200ms_vpr" to compatibleWith200msVpr,
        "protocol_id" to protocol.ID,
    )

    fun toJson(): String = Json.write(toMap())

    companion object {
        const val SCHEMA = "deltabox.bes_acquisition_config/1"
        val LEGACY_DEFAULT = BesAcquisitionConfig()

        fun formatHms(totalSec: Int): String {
            val s = totalSec.coerceAtLeast(0)
            val h = s / 3600
            val m = (s % 3600) / 60
            val sec = s % 60
            return "%02d:%02d:%02d".format(h, m, sec)
        }

        fun formatDwell(dwellMs: Int): String = when {
            dwellMs >= 1_000 && dwellMs % 1_000 == 0 -> "${dwellMs / 1_000} s"
            dwellMs >= 1_000 -> "%.2f s".format(dwellMs / 1_000.0)
            else -> "$dwellMs ms"
        }

        fun fromJson(raw: String?): BesAcquisitionConfig {
            if (raw.isNullOrBlank()) return LEGACY_DEFAULT
            val m = runCatching { JsonRead.parse(raw) as? Map<*, *> }.getOrNull() ?: return LEGACY_DEFAULT
            val mode = BesDurationMode.fromName(m["duration_mode"]?.toString())
            val dur = (m["duration_sec"] as? Number)?.toInt()
                ?: (m["preferred_timed_duration_sec"] as? Number)?.toInt()
                ?: BesLimits.LEGACY_DURATION_SEC
            val dwell = (m["dwell_ms"] as? Number)?.toInt() ?: BesLimits.LEGACY_DWELL_MS
            val silent = (m["silent_monitoring_requested"] as? Boolean) ?: true
            val cap = (m["continuous_max_duration_sec"] as? Number)?.toInt() ?: BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC
            return BesAcquisitionConfig(
                durationMode = mode,
                durationSec = dur,
                dwellMs = dwell,
                silentMonitoring = silent,
                continuousMaxDurationSec = cap,
            )
        }
    }
}

data class BesStorageEstimate(
    val fixedBytes: Long,
    val growingBytesPerMin: Long,
    val estimatedTotalBytes: Long,
    val preflightRequiredBytes: Long,
    val horizonLabel: String,
    val boundedIqBytesBothRx: Long = BesLimits.FIXED_IQ_BYTES_BOTH_RX,
)

data class BesAcquisitionPlan(
    val config: BesAcquisitionConfig,
    val errors: List<String>,
    val warnings: List<String>,
    val validationLabel: String,
    val channelCount: Int,
    val sweepCycleMs: Long,
    val estimatedCompleteSweeps: Double?,
    val estimatedVisitsPerChannelMin: Int?,
    val estimatedVisitsPerChannelMax: Int?,
    val minDurationForSufficientMs: Long,
    val minDurationForSufficientSec: Int,
    val minDurationForFullMs: Long,
    val minDurationForFullSec: Int,
    val coverageExpectation: BesCoverageExpectation,
    val vpr200msCompatible: Boolean,
    val vadChunkingEnabled: Boolean,
    val vadWindowsPerSlotEstimate: Int,
    val storage: BesStorageEstimate,
) {
    val ok: Boolean get() = errors.isEmpty()
    val hasInsufficientCoverageWarning: Boolean
        get() = coverageExpectation == BesCoverageExpectation.INSUFFICIENT_WARNING
}

object BesAcquisitionPlanner {
    fun estimateStorage(cfg: BesAcquisitionConfig): BesStorageEstimate {
        val fixed = BesLimits.FIXED_PREFLIGHT_BYTES + BesLimits.FIXED_IQ_BYTES_BOTH_RX + BesLimits.FIXED_METADATA_BYTES
        val slotsPerSec = 1_000.0 / cfg.dwellMs.coerceAtLeast(1)
        val vadMultiplier = if (cfg.chunkLongVadSlots) ceil(cfg.dwellMs.toDouble() / BesLimits.SINGLE_VAD_WINDOW_MS).toLong() else 1L
        val slotMetaPerSec = (slotsPerSec * (BesLimits.PER_SLOT_TIMELINE_DUAL_VAD_BYTES + (vadMultiplier - 1L) * 420L)).toLong()
        val growingPerSec = BesLimits.DUAL_PCM_BYTES_PER_SEC + BesLimits.DUAL_BLOCKS_BYTES_PER_SEC +
            BesLimits.DUAL_AUDIO_INDEX_BYTES_PER_SEC + slotMetaPerSec
        val growingPerMin = growingPerSec * 60L
        val estimateSec = if (cfg.durationMode == BesDurationMode.CONTINUOUS) {
            cfg.continuousMaxDurationSec.coerceAtMost(BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC)
        } else {
            cfg.durationSec.coerceAtLeast(1)
        }
        val preflightSec = if (cfg.durationMode == BesDurationMode.CONTINUOUS) {
            minOf(cfg.continuousMaxDurationSec, BesLimits.CONTINUOUS_PREFLIGHT_HORIZON_SEC)
        } else {
            cfg.durationSec.coerceAtLeast(1)
        }
        val totalBytes = fixed + growingPerSec * estimateSec.toLong()
        val preflightPlannedBytes = fixed + growingPerSec * preflightSec.toLong()
        val horizon = if (cfg.durationMode == BesDurationMode.CONTINUOUS) {
            "protective cap ${BesAcquisitionConfig.formatHms(estimateSec)} (preflight reserves ${preflightSec / 60} min)"
        } else {
            "timed ${BesAcquisitionConfig.formatHms(estimateSec)}"
        }
        return BesStorageEstimate(
            fixedBytes = fixed,
            growingBytesPerMin = growingPerMin,
            estimatedTotalBytes = totalBytes,
            preflightRequiredBytes = preflightPlannedBytes,
            horizonLabel = horizon,
        )
    }

    fun plan(cfg: BesAcquisitionConfig, channelCount: Int = BesLimits.CHANNEL_COUNT): BesAcquisitionPlan {
        val errors = ArrayList<String>()
        val warnings = ArrayList<String>()

        if (cfg.dwellMs < BesLimits.MIN_DWELL_MS || cfg.dwellMs > BesLimits.MAX_DWELL_MS) {
            errors += "dwell ${cfg.dwellMs} ms outside supported range ${BesLimits.MIN_DWELL_MS}..${BesLimits.MAX_DWELL_MS} ms"
        } else if (cfg.dwellMs % BesLimits.DWELL_STEP_MS != 0) {
            errors += "dwell ${cfg.dwellMs} ms must be a multiple of ${BesLimits.DWELL_STEP_MS} ms"
        }

        if (cfg.durationMode == BesDurationMode.TIMED) {
            if (cfg.durationSec < BesLimits.MIN_TIMED_DURATION_SEC || cfg.durationSec > BesLimits.MAX_TIMED_DURATION_SEC) {
                errors += "timed duration ${BesAcquisitionConfig.formatHms(cfg.durationSec)} outside supported range " +
                    "${BesAcquisitionConfig.formatHms(BesLimits.MIN_TIMED_DURATION_SEC)}..${BesAcquisitionConfig.formatHms(BesLimits.MAX_TIMED_DURATION_SEC)}"
            }
        } else {
            if (cfg.continuousMaxDurationSec < BesLimits.MIN_TIMED_DURATION_SEC ||
                cfg.continuousMaxDurationSec > BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC
            ) {
                errors += "continuous protective cap ${cfg.continuousMaxDurationSec} s outside ${BesLimits.MIN_TIMED_DURATION_SEC}..${BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC} s"
            }
        }

        val safeDwell = cfg.dwellMs.coerceIn(BesLimits.MIN_DWELL_MS, BesLimits.MAX_DWELL_MS)
        val sweepCycleMs = channelCount.toLong() * safeDwell.toLong()
        // Slot 0 is the initial tune and is excluded from scored BES slots; scored slots are 1..(N-1).
        val minSuffSlots = BesLimits.MIN_VISITS_FOR_ELIGIBILITY.toLong() * channelCount + 1L
        val minFullSlots = BesLimits.RECOMMENDED_VISITS_FOR_FULL.toLong() * channelCount + 1L
        val minSuffMs = minSuffSlots * safeDwell.toLong()
        val minFullMs = minFullSlots * safeDwell.toLong()
        val minSuffSec = ceil(minSuffMs / 1_000.0).toInt()
        val minFullSec = ceil(minFullMs / 1_000.0).toInt()

        val estSweeps: Double?
        val visitsMin: Int?
        val visitsMax: Int?
        val covExp: BesCoverageExpectation
        if (cfg.durationMode == BesDurationMode.TIMED) {
            val totalSlots = ((cfg.durationSec.toLong() * 1_000L) / safeDwell).toInt()
            val scoredSlots = maxOf(0, totalSlots - 1)
            estSweeps = scoredSlots.toDouble() / channelCount.toDouble()
            visitsMin = scoredSlots / channelCount
            visitsMax = visitsMin + if (scoredSlots % channelCount > 0) 1 else 0
            covExp = if (visitsMin >= BesLimits.MIN_VISITS_FOR_ELIGIBILITY) {
                BesCoverageExpectation.FULL_EXPECTED
            } else {
                BesCoverageExpectation.INSUFFICIENT_WARNING
            }
            if (visitsMin < BesLimits.MIN_VISITS_FOR_ELIGIBILITY) {
                warnings += "Insufficient planned coverage: ~${"%.1f".format(estSweeps)} sweeps ($visitsMin–$visitsMax visits/ch < ${BesLimits.MIN_VISITS_FOR_ELIGIBILITY} required by Gate/4). Increase duration to >= ${BesAcquisitionConfig.formatHms(minSuffSec)} or use Continuous mode."
            }
        } else {
            estSweeps = null
            visitsMin = null
            visitsMax = null
            covExp = BesCoverageExpectation.CONTINUOUS_UNTIL_STOP
            warnings += "Continuous mode: run at least ${BesAcquisitionConfig.formatHms(minSuffSec)} for >= ${BesLimits.MIN_VISITS_FOR_ELIGIBILITY} visits/ch across all $channelCount channels (protective auto-stop at ${BesAcquisitionConfig.formatHms(cfg.continuousMaxDurationSec)})."
        }

        if (!cfg.isLegacyEnvelope) {
            warnings += "Provisional extended BES configuration (60 min timed / 120 min continuous caps and >200 ms dwells are provisional hardware limits; only 00:03:00 / 200 ms is hardware-validated)."
        }
        if (!cfg.compatibleWith200msVpr) {
            warnings += "Dwell ${BesAcquisitionConfig.formatDwell(cfg.dwellMs)} != 200 ms: valid for environmental baseline inspection, but INCOMPATIBLE with 200 ms VPR investigations (fail-closed; longer-dwell averaging narrows per-slot variance; future matched-dwell VPR is separate from Phase 4F.4 cumulative multi-session baselines)."
        }
        if (cfg.chunkLongVadSlots) {
            val w = ceil(safeDwell.toDouble() / BesLimits.SINGLE_VAD_WINDOW_MS).toInt()
            warnings += "Dwell exceeds ${BesLimits.SINGLE_VAD_WINDOW_MS} ms single VAD window: chunked VAD enabled (~$w windows/slot, no truncation; per-slot collapse treats any VOICE_LIKE chunk as a VOICE_LIKE visit; theoretical 1-(1-p)^W shift assumes independent chunk classifications)."
        }

        val valLabel = when {
            errors.isNotEmpty() -> "INVALID CONFIGURATION"
            cfg.isLegacyEnvelope -> "VALIDATED LEGACY (00:03:00 • 200 ms)"
            covExp == BesCoverageExpectation.INSUFFICIENT_WARNING -> "PROVISIONAL • INSUFFICIENT COVERAGE"
            else -> "PROVISIONAL EXTENDED BES"
        }

        val vadWins = if (cfg.chunkLongVadSlots) ceil(safeDwell.toDouble() / BesLimits.SINGLE_VAD_WINDOW_MS).toInt() else 1
        return BesAcquisitionPlan(
            config = cfg,
            errors = errors,
            warnings = warnings,
            validationLabel = valLabel,
            channelCount = channelCount,
            sweepCycleMs = sweepCycleMs,
            estimatedCompleteSweeps = estSweeps,
            estimatedVisitsPerChannelMin = visitsMin,
            estimatedVisitsPerChannelMax = visitsMax,
            minDurationForSufficientMs = minSuffMs,
            minDurationForSufficientSec = minSuffSec,
            minDurationForFullMs = minFullMs,
            minDurationForFullSec = minFullSec,
            coverageExpectation = covExp,
            vpr200msCompatible = cfg.compatibleWith200msVpr,
            vadChunkingEnabled = cfg.chunkLongVadSlots,
            vadWindowsPerSlotEstimate = vadWins,
            storage = estimateStorage(cfg),
        )
    }
}

/** Pure-JVM persistent store for operator BES duration, dwell, and silent-monitoring preferences. */
class BesConfigStore(private val store: KeyValueStore) {
    fun load(): BesAcquisitionConfig {
        val raw = store.getString(KEY_CONFIG) ?: return BesAcquisitionConfig.LEGACY_DEFAULT
        return BesAcquisitionConfig.fromJson(raw)
    }

    fun save(cfg: BesAcquisitionConfig) {
        store.putString(KEY_CONFIG, cfg.toJson())
    }

    companion object {
        const val PREFS_NAME = "deltabox_bes_config"
        const val KEY_CONFIG = "bes_acquisition_config_json"
    }
}

/**
 * Versioned Extended BES protocol (`M4-BES2`) for configurable timed durations, extended dwell (200..5000 ms),
 * and continuous BES acquisitions with explicit termination semantics (`deltabox.bes_termination/1`).
 *
 * The frozen legacy protocol [M4Protocol] (`M4-DS1`, SHA `b386b888...`) remains 100% unchanged for all
 * legacy 180 s / 200 ms BES and 60 s / 200 ms VPR sessions.
 */
object M4BesExtendedProtocol : DualProtocol {
    override val ID = "M4-BES2"
    override val SESSION_SCHEMA = M3Protocol.SESSION_SCHEMA

    override val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1",
        "protocol" to ID,
        "status" to "PROPOSED (Phase 4F.3 extended BES; requires hardware validation)",
        "session_schema" to SESSION_SCHEMA,
        "acquisition" to "identical RF/USB/overlap/skew acceptance criteria to M3-DS1 (definition ${M3Protocol.sha256}) with configurable duration, dwell, and continuous mode",
        "acquisition_definition_sha256" to M3Protocol.sha256,
        "duration_modes" to listOf("TIMED", "CONTINUOUS"),
        "timed_duration_ms_bounds" to listOf(BesLimits.MIN_TIMED_DURATION_SEC * 1_000L, BesLimits.MAX_TIMED_DURATION_SEC * 1_000L),
        "continuous_max_duration_ms" to BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC * 1_000L,
        "dwell_ms_bounds" to listOf(BesLimits.MIN_DWELL_MS, BesLimits.MAX_DWELL_MS),
        "termination_semantics" to BesTerminationKind.SCHEMA,
        "criteria" to M3Protocol.definition["criteria"],
        "overlap_rule" to M3Protocol.definition["overlap_rule"],
        "diagnostics" to M3Protocol.definition["diagnostics"],
        "analysis" to linkedMapOf(
            "bes_rules" to Bes.RULES_V2,
            "vad_rules" to Vad.RULES,
            "vad_long_dwell" to "dwell > ${BesLimits.SINGLE_VAD_WINDOW_MS} ms splits valid slot audio into consecutive ${M4AudioRecorder.VAD_MAX_SAMPLES}-sample (${BesLimits.SINGLE_VAD_WINDOW_MS} ms) VAD windows without silent truncation",
            "vpr_compatibility" to "dwell_ms must match exactly; non-200 ms BES models fail closed against 200 ms VPR investigations",
            "audio_evidence" to "independent RX-A and RX-B 16-bit LE mono PCM recorded continuously regardless of silent live monitoring",
            "analysis_after_acquisition" to "BES runs after both streams have stopped, on the session's own evidence; never touches acquisition",
        ),
        "limitations" to (M4Protocol.definition["limitations"] as List<*>) + listOf(
            "raw IQ remains bounded to the 20 s capture window (10..30 s); extended durations record full continuous dual PCM, 10 ms RF blocks, timelines, and VAD",
            "longer dwell averages more 10 ms blocks per slot and is not statistically interchangeable with 200 ms VPR slots",
        ),
        "applies_to" to M3Protocol.definition["applies_to"],
    )
    override val canonical: String = Json.write(definition)
    override val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))
}

/** Pure-JVM formatter for Live BES progress UI (Simple & Advanced) and persistent foreground notification. */
object BesLiveProgressFormatter {
    data class LiveSummary(
        val headline: String,
        val simpleLines: String,
        val advancedLines: String,
        val notificationTitle: String,
        val notificationText: String,
    )

    fun format(live: Map<String, Any?>, freeBytes: Long?): LiveSummary {
        val elapsedMs = (live["elapsed_ms"] as? Number)?.toLong() ?: 0L
        val elapsedSec = (elapsedMs / 1_000L).toInt()
        val durMode = BesDurationMode.fromName(live["duration_mode"]?.toString())
        val plannedMs = (live["planned_duration_ms"] as? Number)?.toLong()
        val capMs = (live["continuous_max_duration_ms"] as? Number)?.toLong()
            ?: (BesLimits.DEFAULT_CONTINUOUS_MAX_DURATION_SEC * 1_000L)
        val dwellMs = (live["dwell_ms"] as? Number)?.toInt() ?: BesLimits.LEGACY_DWELL_MS
        val sweepNum = (live["current_sweep"] as? Number)?.toInt() ?: 1
        val channelsVisited = (live["channels_visited"] as? Number)?.toInt() ?: 0
        val totalChannels = (live["total_channels"] as? Number)?.toInt() ?: BesLimits.CHANNEL_COUNT
        val validEst = (live["valid_slots_est"] as? Number)?.toInt() ?: 0
        val exclEst = (live["excluded_slots_est"] as? Number)?.toInt() ?: 0
        val estCovPct = (live["estimated_coverage_pct"] as? Number)?.toInt() ?: 0
        val silent = (live["listening_mode"]?.toString() == "SILENT") || (live["silent_monitoring"] == true)
        val rxMap = live["receivers"] as? Map<*, *>
        val rxA = rxMap?.get("RX-A") as? Map<*, *>
        val rxB = rxMap?.get("RX-B") as? Map<*, *>
        fun rxHealth(r: Map<*, *>?): String {
            if (r == null) return "WAIT"
            val drops = ((r["ring_drops"] as? Number)?.toLong() ?: 0L) + ((r["usb_lost"] as? Number)?.toLong() ?: 0L)
            val fails = (r["retune_failures"] as? Number)?.toLong() ?: 0L
            return when {
                drops > 0L -> "DROPS($drops)"
                fails > 0L -> "RETUNE_ERR($fails)"
                r["monitor_active"] == true -> "HEALTHY"
                else -> "STARTING"
            }
        }
        val aHealth = rxHealth(rxA)
        val bHealth = rxHealth(rxB)
        val timeText = if (durMode == BesDurationMode.CONTINUOUS) {
            "Elapsed ${BesAcquisitionConfig.formatHms(elapsedSec)} • Continuous (cap ${BesAcquisitionConfig.formatHms((capMs / 1000L).toInt())})"
        } else {
            val remSec = maxOf(0, (((plannedMs ?: 180_000L) - elapsedMs) / 1_000L).toInt())
            "Elapsed ${BesAcquisitionConfig.formatHms(elapsedSec)} • Rem ${BesAcquisitionConfig.formatHms(remSec)}"
        }
        val silentBadge = if (silent) "SILENT MON (recording active)" else "LIVE AUDIO (${live["listening_mode"] ?: "ON"})"
        val freeText = freeBytes?.let { "%.2f GiB free".format(it / (1024.0 * 1024.0 * 1024.0)) } ?: "storage checked"
        val resWarn = live["resource_warning"]?.toString()
        val heapMb = (live["heap_used_mb"] as? Number)?.toInt()
        val heapMaxMb = (live["heap_max_mb"] as? Number)?.toInt()
        val thermal = (live["thermal_status"] as? Number)?.toInt()
        val batPct = (live["battery_pct"] as? Number)?.toInt()

        val simple = buildString {
            appendLine(timeText)
            appendLine("Sweep #$sweepNum  •  Channels $channelsVisited/$totalChannels  •  Est. coverage $estCovPct%")
            appendLine("RX-A $aHealth  •  RX-B $bHealth  •  $freeText")
            append(silentBadge)
            if (!resWarn.isNullOrBlank()) append("\n⚠ $resWarn")
        }
        val adv = buildString {
            appendLine("Dwell ${BesAcquisitionConfig.formatDwell(dwellMs)}  •  Valid obs ~$validEst  •  Excluded/missed ~$exclEst")
            val sysParts = ArrayList<String>()
            if (heapMb != null && heapMaxMb != null) sysParts += "Heap ${heapMb}/${heapMaxMb} MB"
            if (thermal != null) sysParts += "Thermal $thermal"
            if (batPct != null && batPct >= 0) sysParts += "Battery $batPct%"
            if (sysParts.isNotEmpty()) append(sysParts.joinToString("  •  "))
        }
        val notifTitle = "DeltaBox BES — ${if (silent) "Silent" else "Live"} • Sweep #$sweepNum"
        val notifText = "${if (durMode == BesDurationMode.CONTINUOUS) "Continuous" else "Timed"} ${BesAcquisitionConfig.formatHms(elapsedSec)} • Ch $channelsVisited/$totalChannels ($estCovPct%) • A:$aHealth B:$bHealth"
        return LiveSummary(
            headline = if (durMode == BesDurationMode.CONTINUOUS) "BES CONTINUOUS • SWEEP #$sweepNum" else "BES TIMED • SWEEP #$sweepNum",
            simpleLines = simple,
            advancedLines = adv,
            notificationTitle = notifTitle,
            notificationText = notifText,
        )
    }
}
