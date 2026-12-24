package org.deltabox.android.m22

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m21.ProtocolDeclaration
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import java.security.MessageDigest

/**
 * The M2.2 protocol: M2.1 acquisition, unchanged, with ONE prospective change -- retune p99 <= 45 ms instead of 30 ms
 * -- declared for one hardware configuration only (Pixel 8 Pro, powered USB hub, 2 x RTL-SDR Blog V3).
 *
 * The definition below is fixed in the app.  Its canonical JSON and SHA-256 are written to session_open.json before
 * acquisition and to the sealed manifest.  The Windows verifier (verify_android_m2_session_v3.py) holds its own copy
 * of every known protocol definition: it accepts a session's criteria only when the recorded definition equals a
 * registered one byte for byte, and it applies the REGISTERED thresholds -- never a value read from the session.
 */
object M22Protocol {
    const val ID = "M2.2"
    const val SESSION_SCHEMA = "deltabox.android.m22_session/1"
    const val RETUNE_OUTLIER_MS = 45.0

    val definition: Map<String, Any?> = linkedMapOf(
        "schema" to "deltabox.android.protocol/1",
        "protocol" to ID,
        "session_schema" to SESSION_SCHEMA,
        "acquisition" to linkedMapOf(
            "sample_rate" to 1_024_000, "gain_tenth_db" to 37, "agc" to false, "usb_buf_num" to 32, "usb_buf_len" to 32_768,
            "stream_ms" to 60_000, "record_start_bytes" to 20_480_000, "record_bytes" to 40_960_000,
            "rx_a_sweep" to linkedMapOf("start_hz" to 88_100_000, "stop_hz" to 107_900_000, "step_hz" to 200_000, "dwell_ms" to 200,
                                        "settle_ms" to 10, "order" to "ascending, cyclic"),
            "rx_b_center_hz" to 99_000_000, "monitor_window_samples" to 102_400, "fft_size" to 1024, "deemphasis_us" to 75.0),
        "criteria" to linkedMapOf(
            "min_delivered_ratio" to 0.999, "max_callback_gap_ms" to 30.0, "min_slot_fraction" to 0.95,
            "max_retune_ms_p99" to 45.0, "max_lateness_ms_p99" to 20.0, "min_valid_fraction" to 0.3,
            "min_obs_fraction" to 0.98, "min_audio_written_fraction" to 0.9, "dsp_required_x_realtime" to 3.0),
        "warnings" to linkedMapOf("retune_outlier_ms" to RETUNE_OUTLIER_MS),
        "applies_to" to linkedMapOf(
            "phone_model" to "Pixel 8 Pro",
            "receivers" to "2 x RTL-SDR Blog V3 (RTL2832U + R820T, USB product RTL2838UHIDIR, tuner type 5)",
            "usb" to "powered USB hub between phone and receivers (operator-declared; not verifiable from the app)",
            "not_claimed" to "no claim for other phones, hubs, USB paths or receivers"),
        "basis" to "measured on this configuration: M2 20261109_000003 (600 retunes, p99 36.65 ms, max 40.03 ms) and " +
            "M2.1 20261109_000005 (300 retunes, p99 35.75 ms, max 37.60 ms); a retune is about 11 USB control transfers " +
            "of about 2.7 ms each",
        "change_from_m21" to "retune p99 limit 30 ms -> 45 ms, prospective; every other criterion unchanged; " +
            "retunes above 45 ms reported individually",
    )

    val canonical: String = Json.write(definition)
    val sha256: String = hex(MessageDigest.getInstance("SHA-256").digest(canonical.toByteArray()))
    val declaration: ProtocolDeclaration by lazy { ProtocolDeclaration(ID, SESSION_SCHEMA, definition, sha256, RETUNE_OUTLIER_MS, ::mismatches) }

    /** the acquisition settings of [definition] as an M2.1 configuration (the session refuses any other) */
    fun config(): M21Config = M21Config()

    /** differences between [cfg] and the declared acquisition; empty when the configuration is the protocol's */
    fun mismatches(cfg: M21Config): List<String> {
        @Suppress("UNCHECKED_CAST") val a = definition["acquisition"] as Map<String, Any?>
        @Suppress("UNCHECKED_CAST") val s = a["rx_a_sweep"] as Map<String, Any?>
        val c = definition["criteria"] as Map<*, *>
        val pairs = listOf(
            "sample_rate" to (cfg.rate to a["sample_rate"]), "gain_a" to (cfg.gainTenthDbA to a["gain_tenth_db"]),
            "gain_b" to (cfg.gainTenthDbB to a["gain_tenth_db"]), "usb_buf_num" to (cfg.bufNum to a["usb_buf_num"]),
            "usb_buf_len" to (cfg.bufLen to a["usb_buf_len"]), "stream_ms" to (cfg.streamMs.toInt() to a["stream_ms"]),
            "record_start_bytes" to (cfg.recordStartBytes.toInt() to a["record_start_bytes"]),
            "record_bytes" to (cfg.recordBytes.toInt() to a["record_bytes"]),
            "start_hz" to (cfg.sweep.startHz to s["start_hz"]), "stop_hz" to (cfg.sweep.stopHz to s["stop_hz"]),
            "step_hz" to (cfg.sweep.stepHz to s["step_hz"]), "dwell_ms" to (cfg.sweep.dwellMs to s["dwell_ms"]),
            "settle_ms" to (cfg.sweep.settleMs to s["settle_ms"]), "rx_b_center_hz" to (cfg.rxbCenterHz to a["rx_b_center_hz"]),
            "monitor_window_samples" to (cfg.monitorWindowSamples to a["monitor_window_samples"]),
            "fft_size" to (cfg.fftSize to a["fft_size"]), "deemphasis_us" to (cfg.deemphasisUs to a["deemphasis_us"]),
            "dsp_required_x_realtime" to (cfg.dspRequiredFactor to c["dsp_required_x_realtime"]))
        return pairs.filter { (_, v) -> v.first != v.second }.map { (k, v) -> "$k ${v.first} != declared ${v.second}" }
    }
}
