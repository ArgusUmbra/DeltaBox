package org.deltabox.android.sb

import org.deltabox.android.m2.Attribution
import org.deltabox.android.m2.SweepPlan
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.TunerRange
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.Bes
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.Vad
import org.deltabox.android.m5.Envelope
import org.deltabox.android.m5.FrequencySpec
import org.deltabox.android.m5.Measured
import org.deltabox.android.m5.ScanOrder
import org.deltabox.android.m5.Scheduler
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * Sweep traversal direction for the configurable spirit-box engine (SB-DS1).
 * Reuses [ScanOrder] and [Scheduler.order] from m5 so ordering semantics remain consistent across planner and live engine.
 */
enum class SweepDirection(val label: String, val scanOrder: ScanOrder) {
    ASCENDING("Ascending", ScanOrder.ASCENDING),
    DESCENDING("Descending", ScanOrder.DESCENDING),
    RANDOMIZED("Randomized (seeded)", ScanOrder.SHUFFLED),
}

/**
 * Built-in spirit-box presets.  Only [LEGACY_FM] matches the hardware-validated M3/M4 acquisition envelope;
 * every other preset is explicitly labeled PROVISIONAL (not hardware-validated).
 */
enum class SweepPreset(val id: String, val label: String, val hardwareValidated: Boolean) {
    LEGACY_FM("legacy_fm", "Legacy FM (88.1–107.9 MHz, 200 kHz, 200 ms, Asc)", true),
    FM_REVERSE("fm_reverse", "FM Reverse (88.1–107.9 MHz, 200 kHz, 200 ms, Desc)", false),
    FM_RANDOM("fm_random", "FM Random (88.1–107.9 MHz, 200 kHz, 200 ms, Seeded)", false),
    FAST_PROVISIONAL("fast_provisional", "Fast Provisional (88.1–107.9 MHz, 200 kHz, 150 ms, Asc)", false),
    CUSTOM("custom", "Custom", false);

    companion object {
        fun fromId(id: String?): SweepPreset = entries.firstOrNull { it.id == id } ?: LEGACY_FM
    }
}

/**
 * Hardware-derived safety and timing envelope for standalone configurable dual-receiver sweeping (SB-DS1).
 *
 * Dwell justification:
 * - Measured Pixel 8 Pro + 2x RTL-SDR Blog V3 retune ack latency is 30.0 ms p50 / 38.3 ms p99;
 *   total excluded time after request (ack + 2 x 32 KiB USB transfers + 10 ms settle) is 74.0 ms p50 / 90.0 ms max.
 * - Dual-receiver overlap requires >= 50.0 ms shared valid overlap, 16.0 ms block-time guard (1 USB transfer),
 *   and >= 3 complete 10 ms measurement blocks per receiver.
 * - Therefore dwell < 150 ms is rejected: at 150 ms, worst-case exclusion (90 ms) still leaves ~60 ms (>= 50 ms overlap
 *   and >= 3 blocks), and median exclusion (74 ms) leaves ~76 ms (~5-6 blocks).
 * - Only 200 ms has been hardware-validated on live sessions; 150..199 ms and > 200 ms are accepted as PROVISIONAL.
 * - FM audio rate is 32 000 Hz; DBX_VAD_MAX_N = 16 384 samples = 512 ms.  Dwells > 512 ms explicitly enable chunked
 *   16 384-sample VAD windows so audio analysis is never silently truncated.
 */
object SpiritBoxLimits {
    /** Exact Osmocom librtlsdr r82xx_gains[] table (tenths of dB) for R820T / R820T2 tuners. */
    val SUPPORTED_GAINS_TENTH_DB: List<Int> = listOf(
        0, 9, 14, 27, 37, 77, 87, 125, 144, 157,
        166, 197, 207, 229, 254, 280, 297, 328, 338, 364,
        372, 386, 402, 421, 434, 439, 445, 480, 496,
    )
    const val DEFAULT_GAIN_TENTH_DB = 37
    const val DEFAULT_SAMPLE_RATE = 1_024_000
    const val DEFAULT_SETTLE_MS = 10
    const val DEFAULT_USB_BUF_LEN = 32_768
    const val DEFAULT_BLOCK_SAMPLES = 10_240
    const val DEFAULT_FFT_SIZE = 1024

    const val MIN_STEP_HZ = 10_000
    const val MAX_STEP_HZ = 1_000_000
    const val MIN_DWELL_MS = 150
    const val VALIDATED_DWELL_MS = Envelope.VALIDATED_DWELL_MS           // 200 ms
    const val MAX_DWELL_MS = 30_000
    const val MIN_DURATION_SEC = 5
    const val MAX_DURATION_SEC = 3_600
    const val MIN_ACTIVE_CHANNELS = 2
    const val MAX_ACTIVE_CHANNELS = 2_000
    const val MAX_PLANNED_SLOTS = 24_000

    /** 32 kHz FM audio output rate at 1.024 MS/s (d1=4, d2=8); DBX_VAD_MAX_N = 16 384 samples = 512 ms. */
    const val AUDIO_RATE_HZ = 32_000
    const val VAD_MAX_SAMPLES = M4AudioRecorder.VAD_MAX_SAMPLES          // 16 384
    const val SINGLE_VAD_WINDOW_MS = (VAD_MAX_SAMPLES * 1_000L / AUDIO_RATE_HZ).toInt() // 512 ms

    const val IQ_WINDOW_START_SEC = 10
    const val IQ_WINDOW_LENGTH_SEC = 20
    const val IQ_FULL_WINDOW_MIN_STREAM_SEC = 32

    fun isSupportedGain(gainTenthDb: Int): Boolean = gainTenthDb in SUPPORTED_GAINS_TENTH_DB
    fun formatGain(gainTenthDb: Int): String = "%.1f dB".format(gainTenthDb / 10.0)
}

/**
 * Configuration validity separated explicitly from live hardware validation status.
 */
data class SpiritBoxValidation(
    val errors: List<String>,
    val warnings: List<String>,
    val hardwareValidationStatus: String,
    val activeChannelsHz: List<Int>,
    val orderedSequenceHz: List<Int>,
    val slots: Int,
    val expectedUsableMsPerSlot: Double,
    val worstCaseUsableMsPerSlot: Double,
    val exceedsSingleVadWindow: Boolean,
    val vadWindowsPerSlotEstimate: Int,
) {
    val ok: Boolean get() = errors.isEmpty()

    companion object {
        const val STATUS_VALIDATED_LEGACY = "VALIDATED_LEGACY_ENVELOPE"
        const val STATUS_PROVISIONAL = "PROVISIONAL_NOT_HARDWARE_VALIDATED"
        const val STATUS_REJECTED = "REJECTED"
    }
}

/**
 * Operator configuration for a standalone configurable dual-receiver spirit-box sweep (protocol SB-DS1).
 *
 * Standalone spirit-box sweeps do NOT require a BES baseline and never alter the baseline registry.
 * Preserves [LEGACY_FM] (88.1-107.9 MHz, 200 kHz step, 200 ms dwell, ascending, 60 s, 3.7 dB gain) as the
 * validated reference preset.
 */
data class SpiritBoxConfig(
    val preset: SweepPreset = SweepPreset.LEGACY_FM,
    val startHz: Int = 88_100_000,
    val stopHz: Int = 107_900_000,
    val stepHz: Int = 200_000,
    val dwellMs: Int = SpiritBoxLimits.VALIDATED_DWELL_MS,
    val direction: SweepDirection = SweepDirection.ASCENDING,
    val durationSec: Int = 60,
    val gainTenthDbA: Int = SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB,
    val gainTenthDbB: Int = SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB,
    val exclusionsHz: List<Int> = emptyList(),
    val seed: Long = 1L,
    val sampleRate: Int = SpiritBoxLimits.DEFAULT_SAMPLE_RATE,
    val settleMs: Int = SpiritBoxLimits.DEFAULT_SETTLE_MS,
    val setupLabel: String = "",
    val recordAudio: Boolean = true,
) {
    val streamMs: Long get() = durationSec.toLong() * 1_000L

    /** Canonically sorted unique exclusions. */
    val normalizedExclusionsHz: List<Int> get() = exclusionsHz.distinct().sorted()

    /**
     * Validates all frequency, step, exclusion, dwell, duration, gain and timing safety constraints.
     * Never silently accepts configurations that invalidate RF measurements or dual-receiver overlap.
     */
    fun validate(): SpiritBoxValidation {
        val errors = ArrayList<String>()
        val warnings = ArrayList<String>()

        if (sampleRate != SpiritBoxLimits.DEFAULT_SAMPLE_RATE) {
            errors += "sample rate $sampleRate Hz unsupported (only ${SpiritBoxLimits.DEFAULT_SAMPLE_RATE} Hz is supported)"
        }
        if (settleMs < SpiritBoxLimits.DEFAULT_SETTLE_MS || settleMs > 200) {
            errors += "settle time $settleMs ms must be within ${SpiritBoxLimits.DEFAULT_SETTLE_MS}..200 ms"
        }
        TunerRange.check(startHz)?.let { errors += "start frequency: $it" }
        TunerRange.check(stopHz)?.let { errors += "stop frequency: $it" }
        if (stopHz < startHz) errors += "stop frequency ($stopHz Hz) must be >= start frequency ($startHz Hz)"
        if (stepHz !in SpiritBoxLimits.MIN_STEP_HZ..SpiritBoxLimits.MAX_STEP_HZ) {
            errors += "frequency step $stepHz Hz must be within ${SpiritBoxLimits.MIN_STEP_HZ}..${SpiritBoxLimits.MAX_STEP_HZ} Hz"
        } else if (stopHz >= startHz && (stopHz - startHz) % stepHz != 0) {
            errors += "frequency span (${stopHz - startHz} Hz) must be a whole multiple of step ($stepHz Hz)"
        }

        if (!SpiritBoxLimits.isSupportedGain(gainTenthDbA)) {
            errors += "RX-A gain ${SpiritBoxLimits.formatGain(gainTenthDbA)} ($gainTenthDbA tenth-dB) is not a supported R820T gain"
        }
        if (!SpiritBoxLimits.isSupportedGain(gainTenthDbB)) {
            errors += "RX-B gain ${SpiritBoxLimits.formatGain(gainTenthDbB)} ($gainTenthDbB tenth-dB) is not a supported R820T gain"
        }

        val normExcl = normalizedExclusionsHz
        normExcl.firstOrNull { TunerRange.check(it) != null }?.let {
            errors += "excluded frequency $it Hz is outside R820T tuning range"
        }

        val baseChannels = if (stopHz >= startHz && stepHz in SpiritBoxLimits.MIN_STEP_HZ..SpiritBoxLimits.MAX_STEP_HZ &&
            (stopHz - startHz) % stepHz == 0) {
            val countLong = (stopHz.toLong() - startHz.toLong()) / stepHz.toLong() + 1L
            if (countLong > SpiritBoxLimits.MAX_ACTIVE_CHANNELS) {
                errors += "channel count $countLong exceeds maximum ${SpiritBoxLimits.MAX_ACTIVE_CHANNELS}"
                emptyList()
            } else {
                (0 until countLong.toInt()).map { startHz + it * stepHz }
            }
        } else emptyList()

        val exclSet = normExcl.toSet()
        val offRaster = normExcl.filter { it !in baseChannels }
        if (baseChannels.isNotEmpty() && offRaster.isNotEmpty()) {
            warnings += "${offRaster.size} exclusion(s) do not fall on the active sweep raster: " +
                offRaster.take(5).joinToString { "%.3f MHz".format(it / 1e6) }
        }
        val activeChannels = baseChannels.filter { it !in exclSet }
        if (baseChannels.isNotEmpty() && activeChannels.size < SpiritBoxLimits.MIN_ACTIVE_CHANNELS) {
            errors += "only ${activeChannels.size} active channel(s) remain after exclusions (minimum ${SpiritBoxLimits.MIN_ACTIVE_CHANNELS})"
        }

        // Dwell timing constraints derived from measured Pixel 8 Pro + D1/D3 retune & USB overhead
        val extraSettleMs = maxOf(0, settleMs - SpiritBoxLimits.DEFAULT_SETTLE_MS)
        val expectedExcludedMs = Measured.EXCLUDED_AFTER_REQUEST_MS_P50 + extraSettleMs
        val worstExcludedMs = Measured.EXCLUDED_AFTER_REQUEST_MS_MAX + extraSettleMs
        val minRequiredDwellMs = maxOf(SpiritBoxLimits.MIN_DWELL_MS, (worstExcludedMs + 60.0).toInt())
        if (dwellMs < minRequiredDwellMs) {
            errors += "dwell $dwellMs ms is below safe minimum $minRequiredDwellMs ms " +
                "(measured worst-case retune+exclusion ${"%.0f".format(worstExcludedMs)} ms + 50 ms overlap / 16 ms guard / 3x10 ms blocks)"
        } else if (dwellMs > SpiritBoxLimits.MAX_DWELL_MS) {
            errors += "dwell $dwellMs ms exceeds maximum ${SpiritBoxLimits.MAX_DWELL_MS} ms"
        }

        if (durationSec !in SpiritBoxLimits.MIN_DURATION_SEC..SpiritBoxLimits.MAX_DURATION_SEC) {
            errors += "session duration $durationSec s must be within ${SpiritBoxLimits.MIN_DURATION_SEC}..${SpiritBoxLimits.MAX_DURATION_SEC} s"
        } else if (dwellMs > 0 && streamMs < 2L * dwellMs) {
            errors += "session duration ${streamMs} ms must cover at least 2 dwells (${2L * dwellMs} ms)"
        }

        val slotsLong = if (dwellMs > 0 && durationSec > 0) streamMs / dwellMs else 0L
        if (slotsLong > SpiritBoxLimits.MAX_PLANNED_SLOTS) {
            errors += "planned slot count $slotsLong exceeds maximum ${SpiritBoxLimits.MAX_PLANNED_SLOTS}"
        }
        val slots = slotsLong.coerceIn(0L, Int.MAX_VALUE.toLong()).toInt()
        val expectedUsable = maxOf(0.0, dwellMs - expectedExcludedMs)
        val worstUsable = maxOf(0.0, dwellMs - worstExcludedMs)
        val exceedsSingleVad = dwellMs > SpiritBoxLimits.SINGLE_VAD_WINDOW_MS
        val vadWindowsEst = if (dwellMs <= 0) 0 else maxOf(1, Math.ceil(expectedUsable / SpiritBoxLimits.SINGLE_VAD_WINDOW_MS).toInt())

        // Order active channels using m5 Scheduler (deterministic for ASCENDING, DESCENDING, SHUFFLED/seed)
        val ordered = if (activeChannels.size >= SpiritBoxLimits.MIN_ACTIVE_CHANNELS) {
            Scheduler.order(activeChannels, direction.scanOrder, seed)
        } else emptyList()

        // Engineering notices distinguishing valid configuration from live hardware validation
        val matchesValidatedEnvelope = errors.isEmpty() &&
            startHz == 88_100_000 && stopHz == 107_900_000 && stepHz == 200_000 &&
            dwellMs == SpiritBoxLimits.VALIDATED_DWELL_MS &&
            direction == SweepDirection.ASCENDING &&
            normExcl.isEmpty() &&
            gainTenthDbA == SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB &&
            gainTenthDbB == SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB &&
            settleMs == SpiritBoxLimits.DEFAULT_SETTLE_MS &&
            streamMs in Envelope.VALIDATED_STREAM_MS

        if (errors.isEmpty()) {
            if (dwellMs != SpiritBoxLimits.VALIDATED_DWELL_MS) {
                warnings += "dwell $dwellMs ms is PROVISIONAL (not hardware-validated; validated dwell is ${SpiritBoxLimits.VALIDATED_DWELL_MS} ms)"
            }
            if (direction != SweepDirection.ASCENDING) {
                warnings += "direction ${direction.name} is PROVISIONAL (not hardware-validated on full band)"
            }
            if (activeChannels.any { it !in Envelope.BAND }) {
                warnings += "frequencies outside the hardware-validated 88.1–107.9 MHz / 200 kHz FM raster (PROVISIONAL)"
            }
            if (gainTenthDbA != SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB || gainTenthDbB != SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB) {
                warnings += "gains RX-A ${SpiritBoxLimits.formatGain(gainTenthDbA)} / RX-B ${SpiritBoxLimits.formatGain(gainTenthDbB)} " +
                    "differ from validated 3.7/3.7 dB (PROVISIONAL)"
            }
            if (streamMs !in Envelope.VALIDATED_STREAM_MS) {
                warnings += "duration $durationSec s is outside hardware-validated 60–180 s envelope (PROVISIONAL)"
            }
            if (normExcl.isNotEmpty()) {
                warnings += "${normExcl.size} frequency exclusion(s) active (PROVISIONAL)"
            }
            if (exceedsSingleVad) {
                warnings += "dwell $dwellMs ms exceeds single ${SpiritBoxLimits.VAD_MAX_SAMPLES}-sample (${SpiritBoxLimits.SINGLE_VAD_WINDOW_MS} ms) " +
                    "VAD buffer: chunked VAD windowing (~$vadWindowsEst windows/slot) enabled to prevent silent truncation"
            }
            val unusedMs = streamMs - slotsLong * dwellMs
            if (unusedMs > 0) {
                warnings += "$unusedMs ms trailing duration is shorter than one dwell and will not issue a new slot"
            }
            if (activeChannels.isNotEmpty() && slots < activeChannels.size) {
                warnings += "duration $durationSec s issues $slots slots (< ${activeChannels.size} active channels): not every channel is visited"
            }
        }

        val hwStatus = when {
            errors.isNotEmpty() -> SpiritBoxValidation.STATUS_REJECTED
            matchesValidatedEnvelope -> SpiritBoxValidation.STATUS_VALIDATED_LEGACY
            else -> SpiritBoxValidation.STATUS_PROVISIONAL
        }
        return SpiritBoxValidation(
            errors = errors,
            warnings = warnings,
            hardwareValidationStatus = hwStatus,
            activeChannelsHz = activeChannels,
            orderedSequenceHz = ordered,
            slots = slots,
            expectedUsableMsPerSlot = expectedUsable,
            worstCaseUsableMsPerSlot = worstUsable,
            exceedsSingleVadWindow = exceedsSingleVad,
            vadWindowsPerSlotEstimate = vadWindowsEst,
        )
    }

    /**
     * Raw IQ recording window bytes (start, length) sized safely for [durationSec]:
     * - For sessions >= 32 s, retains the exact validated 20 s window [10 s, 30 s].
     * - For shorter standalone test sessions (5..31 s), fits inside [1 s, duration - 1 s] (capped at 20 s)
     *   so raw IQ capture completes without truncating against session end.
     */
    fun iqWindowBytes(): Pair<Long, Long> {
        val bytesPerSec = 2L * sampleRate
        return if (durationSec >= SpiritBoxLimits.IQ_FULL_WINDOW_MIN_STREAM_SEC) {
            bytesPerSec * SpiritBoxLimits.IQ_WINDOW_START_SEC to bytesPerSec * SpiritBoxLimits.IQ_WINDOW_LENGTH_SEC
        } else {
            val startSec = 1L
            val lenSec = maxOf(1L, minOf(SpiritBoxLimits.IQ_WINDOW_LENGTH_SEC.toLong(), durationSec.toLong() - 2L))
            bytesPerSec * startSec to bytesPerSec * lenSec
        }
    }

    /**
     * Converts a validated [SpiritBoxConfig] into a [DualConfig] for [org.deltabox.android.m3.DualSweepSession].
     * Preserves legacy `sequenceHz == null` when running an ascending sweep with no exclusions so legacy presets
     * produce the exact same [org.deltabox.android.m3.DualPlan] hash as M3-DS1.
     */
    fun toDualConfig(): DualConfig {
        val v = validate()
        require(v.ok) { "invalid spirit-box configuration: ${v.errors.joinToString("; ")}" }
        val (recStart, recBytes) = iqWindowBytes()
        val sweep = SweepPlan(startHz = startHz, stopHz = stopHz, stepHz = stepHz, dwellMs = dwellMs, settleMs = settleMs)
        val explicitSeq = if (direction == SweepDirection.ASCENDING && normalizedExclusionsHz.isEmpty()) null else v.orderedSequenceHz
        val base = M21Config(
            sweep = sweep,
            rate = sampleRate,
            gainTenthDbA = gainTenthDbA,
            gainTenthDbB = gainTenthDbB,
            streamMs = streamMs,
            recordStartBytes = recStart,
            recordBytes = recBytes,
            bufLen = SpiritBoxLimits.DEFAULT_USB_BUF_LEN,
            fftSize = SpiritBoxLimits.DEFAULT_FFT_SIZE,
        )
        return DualConfig(base = base, blockSamples = SpiritBoxLimits.DEFAULT_BLOCK_SAMPLES, sequenceHz = explicitSeq)
    }

    /**
     * Full measurement-relevant configuration fingerprint covering frequency list and ordering, step, dwell,
     * independent receiver gains, sample rate, settling & exclusion parameters, receiver roles, setup identity,
     * and estimator/detector versions.
     */
    fun fingerprint(readback: Map<String, Any?> = emptyMap(), appVersion: String? = null): Map<String, Any?> {
        val v = validate()
        fun tuner(role: String) = (readback[role] as? Map<*, *>)?.get("tuner_type")
        val exclBytes = Attribution.exclusionBytes(SpiritBoxLimits.DEFAULT_USB_BUF_LEN, sampleRate, settleMs)
        val activeHash = sha256Of(v.activeChannelsHz)
        val seqHash = sha256Of(v.orderedSequenceHz)
        val core = linkedMapOf<String, Any?>(
            "schema" to FINGERPRINT_SCHEMA,
            "protocol" to SpiritBoxProtocol.ID,
            "preset" to preset.id,
            "start_hz" to startHz,
            "stop_hz" to stopHz,
            "step_hz" to stepHz,
            "exclusions_hz" to normalizedExclusionsHz,
            "channel_count" to v.activeChannelsHz.size,
            "active_channels_sha256" to activeHash,
            "frequency_sequence_sha256" to seqHash,
            "direction" to direction.name,
            "random_seed" to if (direction == SweepDirection.RANDOMIZED) seed else null,
            "dwell_ms" to dwellMs,
            "settle_ms" to settleMs,
            "sample_rate" to sampleRate,
            "gain_tenth_db_rx_a" to gainTenthDbA,
            "gain_tenth_db_rx_b" to gainTenthDbB,
            "agc" to false,
            "usb_buf_len" to SpiritBoxLimits.DEFAULT_USB_BUF_LEN,
            "exclusion_bytes" to exclBytes,
            "block_samples" to SpiritBoxLimits.DEFAULT_BLOCK_SAMPLES,
            "fft_size" to SpiritBoxLimits.DEFAULT_FFT_SIZE,
            "receiver_roles" to listOf("RX-A", "RX-B"),
            "tuner_type_rx_a" to tuner("RX-A"),
            "tuner_type_rx_b" to tuner("RX-B"),
            "setup_label" to setupLabel.trim(),
            "estimator_versions" to linkedMapOf(
                "bes_floor_supported" to listOf(Bes.RULES_VERSION, Bes.RULES_V2_VERSION),
                "vad_rules" to Vad.RULES_VERSION,
                "vad_max_samples_per_window" to SpiritBoxLimits.VAD_MAX_SAMPLES,
                "vad_chunk_long_slots" to true,
                "r1_rules" to "receiver_health_rules/1 (shadow_only, enforcement_disabled)",
            ),
            "detector_versions" to linkedMapOf(
                "operating_mode" to "STANDALONE_SPIRIT_BOX_NO_BASELINE",
                "vpr" to "DISABLED_IN_STANDALONE",
                "delta_index" to "DISABLED",
            ),
            "app_version" to appVersion,
        )
        return core
    }

    /** SHA-256 of the canonical fingerprint excluding volatile [app_version]. */
    fun fingerprintSha256(readback: Map<String, Any?> = emptyMap()): String {
        val fp = fingerprint(readback, appVersion = null).filterKeys { it != "app_version" }
        return sha256Of(fp)
    }

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "schema" to SCHEMA,
        "preset" to preset.id,
        "start_hz" to startHz,
        "stop_hz" to stopHz,
        "step_hz" to stepHz,
        "dwell_ms" to dwellMs,
        "direction" to direction.name,
        "duration_sec" to durationSec,
        "stream_ms" to streamMs,
        "gain_tenth_db_rx_a" to gainTenthDbA,
        "gain_tenth_db_rx_b" to gainTenthDbB,
        "exclusions_hz" to normalizedExclusionsHz,
        "random_seed" to if (direction == SweepDirection.RANDOMIZED) seed else null,
        "seed_configured" to seed,
        "sample_rate" to sampleRate,
        "settle_ms" to settleMs,
        "setup_label" to setupLabel.trim(),
        "record_audio" to recordAudio,
    )

    companion object {
        const val SCHEMA = "deltabox.sb_config/1"
        const val FINGERPRINT_SCHEMA = "deltabox.sb_config_fingerprint/1"

        val LEGACY_FM = SpiritBoxConfig(
            preset = SweepPreset.LEGACY_FM,
            startHz = 88_100_000,
            stopHz = 107_900_000,
            stepHz = 200_000,
            dwellMs = 200,
            direction = SweepDirection.ASCENDING,
            durationSec = 60,
            gainTenthDbA = 37,
            gainTenthDbB = 37,
            exclusionsHz = emptyList(),
            seed = 1L,
        )

        fun forPreset(preset: SweepPreset, seed: Long = 1L, durationSec: Int = 60,
                      gainA: Int = 37, gainB: Int = 37, exclusionsHz: List<Int> = emptyList(),
                      setupLabel: String = ""): SpiritBoxConfig = when (preset) {
            SweepPreset.LEGACY_FM -> LEGACY_FM.copy(setupLabel = setupLabel)
            SweepPreset.FM_REVERSE -> LEGACY_FM.copy(
                preset = SweepPreset.FM_REVERSE, direction = SweepDirection.DESCENDING,
                durationSec = durationSec, gainTenthDbA = gainA, gainTenthDbB = gainB,
                exclusionsHz = exclusionsHz, setupLabel = setupLabel)
            SweepPreset.FM_RANDOM -> LEGACY_FM.copy(
                preset = SweepPreset.FM_RANDOM, direction = SweepDirection.RANDOMIZED, seed = seed,
                durationSec = durationSec, gainTenthDbA = gainA, gainTenthDbB = gainB,
                exclusionsHz = exclusionsHz, setupLabel = setupLabel)
            SweepPreset.FAST_PROVISIONAL -> LEGACY_FM.copy(
                preset = SweepPreset.FAST_PROVISIONAL, dwellMs = SpiritBoxLimits.MIN_DWELL_MS,
                durationSec = durationSec, gainTenthDbA = gainA, gainTenthDbB = gainB,
                exclusionsHz = exclusionsHz, setupLabel = setupLabel)
            SweepPreset.CUSTOM -> LEGACY_FM.copy(
                preset = SweepPreset.CUSTOM, durationSec = durationSec,
                gainTenthDbA = gainA, gainTenthDbB = gainB, exclusionsHz = exclusionsHz,
                seed = seed, setupLabel = setupLabel)
        }

        /** Parse comma/semicolon-separated exclusion MHz list or ranges using [FrequencySpec.parse]. */
        fun parseExclusionsMhz(text: String): Pair<List<Int>, String?> {
            val trimmed = text.trim()
            if (trimmed.isEmpty()) return emptyList<Int>() to null
            return runCatching { FrequencySpec.parse(trimmed).distinct().sorted() to null }
                .getOrElse { emptyList<Int>() to "invalid exclusions: ${it.message ?: it.javaClass.simpleName}" }
        }

        fun formatExclusionsMhz(hz: List<Int>): String =
            hz.distinct().sorted().joinToString(", ") {
                val mhz = it / 1e6
                if (it % 100_000 == 0) "%.1f".format(mhz) else "%.3f".format(mhz)
            }

        @Suppress("UNCHECKED_CAST")
        fun fromMap(m: Map<String, Any?>): SpiritBoxConfig {
            fun intOf(k: String, d: Int) = (m[k] as? Number)?.toInt() ?: d
            fun longOf(k: String, d: Long) = (m[k] as? Number)?.toLong() ?: d
            val dir = runCatching { SweepDirection.valueOf(m["direction"]?.toString() ?: "ASCENDING") }
                .getOrDefault(SweepDirection.ASCENDING)
            val excl = (m["exclusions_hz"] as? List<*>)?.mapNotNull { (it as? Number)?.toInt() } ?: emptyList()
            return SpiritBoxConfig(
                preset = SweepPreset.fromId(m["preset"]?.toString()),
                startHz = intOf("start_hz", 88_100_000),
                stopHz = intOf("stop_hz", 107_900_000),
                stepHz = intOf("step_hz", 200_000),
                dwellMs = intOf("dwell_ms", 200),
                direction = dir,
                durationSec = intOf("duration_sec", 60),
                gainTenthDbA = intOf("gain_tenth_db_rx_a", 37),
                gainTenthDbB = intOf("gain_tenth_db_rx_b", 37),
                exclusionsHz = excl,
                seed = longOf("seed_configured", longOf("random_seed", 1L)),
                sampleRate = intOf("sample_rate", SpiritBoxLimits.DEFAULT_SAMPLE_RATE),
                settleMs = intOf("settle_ms", SpiritBoxLimits.DEFAULT_SETTLE_MS),
                setupLabel = m["setup_label"]?.toString().orEmpty(),
                recordAudio = (m["record_audio"] as? Boolean) ?: true,
            )
        }

        internal fun sha256Of(value: Any?): String =
            hex(MessageDigest.getInstance("SHA-256").digest(Json.write(value).toByteArray()))
    }
}
