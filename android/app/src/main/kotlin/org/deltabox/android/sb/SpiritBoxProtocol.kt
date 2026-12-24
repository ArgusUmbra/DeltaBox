package org.deltabox.android.sb

import org.deltabox.android.m3.DualProtocol
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.m4.Vad
import org.deltabox.android.record.Json
import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * SB-DS1: Versioned standalone configurable dual-receiver spirit-box sweep protocol.
 *
 * Runs on the validated [org.deltabox.android.m3.DualSweepSession] acquisition engine (single phone clock,
 * independent retune workers, byte-attributed timelines, 10 ms native monitor blocks with legacy + robust p15 floor,
 * raw IQ window, sealed SHA-256 evidence, and RX-A audio + chunked-window VAD attribution).
 *
 * Strictly separated from M4 BES/VPR:
 * - Does NOT require a BES baseline and never writes to [org.deltabox.android.m4.BaselineRegistry].
 * - Never runs VPR against an incompatible baseline.
 * - Keeps R1 enforcement disabled (if R1 shadow mode is toggled on, it records NOT_APPLICABLE for non-legacy scans).
 */
object SpiritBoxProtocol : DualProtocol {
    override val ID = "SB-DS1"
    override val SESSION_SCHEMA = "deltabox.android.sb_dual_sweep/1"

    override val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1",
        "protocol" to ID,
        "status" to "STANDALONE_CONFIGURABLE (validated only inside Legacy FM 200 ms envelope; other settings are PROVISIONAL until hardware-tested)",
        "session_schema" to SESSION_SCHEMA,
        "architecture" to "configurable synchronised dual sweep on the M3-DS1 acquisition core: both receivers follow one immutable " +
            "ordered or seeded-random frequency plan with independent supported manual gains, RX-A audio + chunked VAD attribution, " +
            "and sealed SHA-256 evidence; standalone without BES baseline dependency",
        "acquisition_envelope" to linkedMapOf(
            "sample_rate" to SpiritBoxLimits.DEFAULT_SAMPLE_RATE,
            "supported_gains_tenth_db" to SpiritBoxLimits.SUPPORTED_GAINS_TENTH_DB,
            "validated_gain_tenth_db" to SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB,
            "agc" to false,
            "usb_buf_num" to 32,
            "usb_buf_len" to SpiritBoxLimits.DEFAULT_USB_BUF_LEN,
            "dwell_ms_range" to listOf(SpiritBoxLimits.MIN_DWELL_MS, SpiritBoxLimits.MAX_DWELL_MS),
            "validated_dwell_ms" to SpiritBoxLimits.VALIDATED_DWELL_MS,
            "duration_sec_range" to listOf(SpiritBoxLimits.MIN_DURATION_SEC, SpiritBoxLimits.MAX_DURATION_SEC),
            "step_hz_range" to listOf(SpiritBoxLimits.MIN_STEP_HZ, SpiritBoxLimits.MAX_STEP_HZ),
            "directions" to SweepDirection.entries.map { it.name },
            "settle_ms_default" to SpiritBoxLimits.DEFAULT_SETTLE_MS,
            "block_samples" to SpiritBoxLimits.DEFAULT_BLOCK_SAMPLES,
            "fft_size" to SpiritBoxLimits.DEFAULT_FFT_SIZE,
            "audio_source" to "RX-A (16-bit LE mono at 32 kHz with audio_index.jsonl and chunked <=16384-sample VAD windows)",
            "baseline_required" to false,
            "r1_enforcement" to "DISABLED",
        ),
        "overlap_rule" to M3Protocol.definition["overlap_rule"],
        "limitations" to (M3Protocol.definition["limitations"] as List<*>) + listOf(
            "only the Legacy FM 88.1-107.9 MHz / 200 kHz / 200 ms / 60-180 s / 3.7 dB ascending envelope has live hardware validation; all other configurations are PROVISIONAL",
            "raw IQ recording covers at most a 20-second window (10-30 s for sessions >= 32 s; bounded inside shorter sessions)",
            "audio playback/recording currently covers RX-A only; continuous dual-receiver audio recording is scheduled for a subsequent phase",
            "live UI frequency display reports tuned tuner frequency, not acoustic playback-latency-compensated frequency",
            "scientific detector sensitivity (SCID/SIAD/CFCD/RFG/PSM/ToAD/DCE) is not established in this protocol",
        ),
        "applies_to" to M3Protocol.definition["applies_to"],
    )

    override val canonical: String = Json.write(definition)
    override val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))

    /**
     * Additive manifest section for every SB-DS1 session, exposing configuration, fingerprint, sequence,
     * interval semantics and clean data-access pointers for future detectors and synchronized playback.
     */
    fun sessionMetadata(cfg: SpiritBoxConfig, readback: Map<String, Any?> = emptyMap(),
                        appVersion: String? = null): Map<String, Any?> {
        val v = cfg.validate()
        val fp = cfg.fingerprint(readback, appVersion)
        val fpSha = cfg.fingerprintSha256(readback)
        return linkedMapOf(
            "spirit_box" to linkedMapOf(
                "schema" to "deltabox.sb_session_meta/1",
                "protocol" to ID,
                "protocol_sha256" to sha256,
                "baseline_mode" to "STANDALONE_NO_BASELINE",
                "hardware_validation_status" to v.hardwareValidationStatus,
                "validation_warnings" to v.warnings,
                "requested_config" to cfg.toMap(),
                "executed_sequence_hz" to v.orderedSequenceHz,
                "active_channel_count" to v.activeChannelsHz.size,
                "planned_slots" to v.slots,
                "random_seed" to if (cfg.direction == SweepDirection.RANDOMIZED) cfg.seed else null,
                "configuration_fingerprint" to fp,
                "configuration_fingerprint_sha256" to fpSha,
                "vad_windowing" to linkedMapOf(
                    "rules" to Vad.RULES_VERSION,
                    "max_samples_per_window" to SpiritBoxLimits.VAD_MAX_SAMPLES,
                    "single_window_ms" to SpiritBoxLimits.SINGLE_VAD_WINDOW_MS,
                    "chunk_long_slots" to true,
                    "exceeds_single_window" to v.exceedsSingleVadWindow,
                    "estimated_windows_per_slot" to v.vadWindowsPerSlotEstimate,
                ),
                "interval_semantics" to linkedMapOf(
                    "excluded_intervals" to "timeline_A.jsonl / timeline_B.jsonl: [accepted_at_request, valid_from_accepted) per executed slot (retune + 2 USB transfers + settle)",
                    "valid_intervals" to "timeline_A.jsonl / timeline_B.jsonl: [valid_from_accepted, next accepted_at_request); dual_slots.jsonl: a_valid_start_ns..a_valid_end_ns, b_valid_start_ns..b_valid_end_ns, overlap_start_ns..overlap_end_ns",
                    "audio_attribution" to if (cfg.recordAudio) linkedMapOf(
                        "audio_file" to M4AudioRecorder.AUDIO_FILE,
                        "index_file" to M4AudioRecorder.AUDIO_INDEX_FILE,
                        "vad_file" to M4AudioRecorder.VAD_FILE,
                        "source" to "RX-A",
                        "sample_rate_hz" to SpiritBoxLimits.AUDIO_RATE_HZ,
                    ) else mapOf("recorded" to false),
                    "measurement_blocks" to listOf("blocks_A.jsonl", "blocks_B.jsonl"),
                ),
                "future_detector_compatibility" to linkedMapOf(
                    "evidence_inputs" to listOf("dual_sweep_plan.json", "timeline_A.jsonl", "timeline_B.jsonl",
                        "blocks_A.jsonl", "blocks_B.jsonl", "dual_slots.jsonl", "rx_A.iq.u8", "rx_B.iq.u8",
                        M4AudioRecorder.AUDIO_FILE, M4AudioRecorder.AUDIO_INDEX_FILE, M4AudioRecorder.VAD_FILE),
                    "clock_domain" to "CLOCK_BOOTTIME",
                    "prepared_for" to listOf("dual_audio_recording", "SCID", "SIAD", "CFCD", "RFG", "PSM", "ToAD", "DCE", "synchronized_playback"),
                ),
            ),
        )
    }

    fun toJson(cfg: SpiritBoxConfig): String = Json.write(cfg.toMap(), indent = 0)

    @Suppress("UNCHECKED_CAST")
    fun fromJson(json: String): SpiritBoxConfig? = runCatching {
        SpiritBoxConfig.fromMap(JsonRead.parse(json) as Map<String, Any?>)
    }.getOrNull()
}

/** Minimal key-value store interface for JVM-testable persistence (mirrors m5.FlagStore). */
interface StringStore {
    fun getString(key: String): String?
    fun putString(key: String, value: String)
}

/** Android SharedPreferences implementation of [StringStore]. */
class SharedPrefsStringStore(context: android.content.Context, name: String) : StringStore {
    private val prefs = context.applicationContext.getSharedPreferences(name, android.content.Context.MODE_PRIVATE)
    override fun getString(key: String): String? = prefs.getString(key, null)
    override fun putString(key: String, value: String) { prefs.edit().putString(key, value).apply() }
}

/** Persisted operator configuration for the configurable spirit-box sweep across app restarts. */
class SpiritBoxPrefs(private val store: StringStore) {
    fun load(): SpiritBoxConfig {
        val raw = store.getString(KEY_CONFIG_JSON) ?: return SpiritBoxConfig.LEGACY_FM
        return SpiritBoxProtocol.fromJson(raw) ?: SpiritBoxConfig.LEGACY_FM
    }

    fun save(cfg: SpiritBoxConfig) {
        store.putString(KEY_CONFIG_JSON, SpiritBoxProtocol.toJson(cfg))
    }

    companion object {
        const val FILE = "deltabox_spiritbox_prefs"
        const val KEY_CONFIG_JSON = "config_json_v1"
    }
}
