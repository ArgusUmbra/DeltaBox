package org.deltabox.android.m2

import org.deltabox.android.ui.shell.KeyValueStore
import org.deltabox.android.ui.shell.StatusTone

/**
 * Phase 4D operator listening modes for live speaker/headphone monitoring.
 *
 * Playback routing affects ONLY live speaker/headphone output. Both receivers continue independent
 * FM demodulation, PCM recording (audio_A.s16le / audio_B.s16le), VAD, RF monitoring, and raw-IQ
 * evidence capture in every listening mode.
 */
enum class AudioListeningMode(
    val shortLabel: String,
    val label: String,
    val subtitle: String,
    val channelSummary: String,
    val badgeLabel: String,
    val isSilent: Boolean,
) {
    RX_A_ONLY(
        shortLabel = "RX-A Only",
        label = "RX-A Only",
        subtitle = "Reference audio (L+R)",
        channelSummary = "L: RX-A  •  R: RX-A",
        badgeLabel = "RX-A ONLY",
        isSilent = false,
    ),
    RX_B_ONLY(
        shortLabel = "RX-B Only",
        label = "RX-B Only",
        subtitle = "Surveillance audio (L+R)",
        channelSummary = "L: RX-B  •  R: RX-B",
        badgeLabel = "RX-B ONLY",
        isSilent = false,
    ),
    COMPARATIVE_STEREO(
        shortLabel = "Stereo L/R",
        label = "Comparative Stereo",
        subtitle = "RX-A Left • RX-B Right",
        channelSummary = "L: RX-A  •  R: RX-B",
        badgeLabel = "STEREO A/B",
        isSilent = false,
    ),
    SILENT(
        shortLabel = "Silent Rec",
        label = "Silent Recording",
        subtitle = "No live speaker playback",
        channelSummary = "LIVE OUTPUT MUTED (recording active)",
        badgeLabel = "SILENT REC",
        isSilent = true,
    );

    companion object {
        fun fromName(raw: String?): AudioListeningMode {
            if (raw.isNullOrBlank()) return RX_A_ONLY
            return runCatching { valueOf(raw.trim()) }.getOrDefault(RX_A_ONLY)
        }
    }
}

/** Persistent operator preference for listening mode (pure JVM, backed by KeyValueStore). */
class AudioRoutingStore(private val store: KeyValueStore) {
    fun get(): AudioListeningMode = AudioListeningMode.fromName(store.getString(KEY_MODE))
    fun set(mode: AudioListeningMode) {
        store.putString(KEY_MODE, mode.name)
    }

    companion object {
        const val PREFS_NAME = "deltabox_audio_routing"
        const val KEY_MODE = "listening_mode"
    }
}

/** Classification of the active Android audio output device for stereo-headphone guidance and telemetry. */
enum class AudioOutputDeviceKind {
    SPEAKER,
    WIRED_HEADSET,
    USB_AUDIO,
    BLUETOOTH,
    OTHER,
    UNKNOWN,
}

data class AudioOutputDeviceInfo(
    val kind: AudioOutputDeviceKind,
    val label: String,
    val isStereoHeadphones: Boolean,
) {
    companion object {
        val UNKNOWN = AudioOutputDeviceInfo(AudioOutputDeviceKind.UNKNOWN, "Default audio output", false)
        val SPEAKER = AudioOutputDeviceInfo(AudioOutputDeviceKind.SPEAKER, "Phone speaker", false)
    }
}

/**
 * Non-blocking stereo float audio output (L0, R0, L1, R1, ...).
 * Implemented on Android by [AndroidStereoAudioSink] over a single streaming stereo AudioTrack so
 * switching modes never tears down or recreates the underlying audio hardware stream.
 */
interface StereoAudioOutput {
    val sampleRate: Int
    var volume: Float

    /**
     * Non-blocking write of [frameCount] stereo frames (`2 * frameCount` interleaved floats: L, R).
     * Returns the number of stereo FRAMES accepted (`0..frameCount`). Must never block or throw.
     */
    fun writeStereo(interleaved: FloatArray, frameCount: Int): Int

    /** Pause & discard queued audio when entering Silent Recording; resume playback when leaving Silent. */
    fun setSilent(silent: Boolean)

    /** Immediately discard hardware-queued samples on mode transitions to prevent stale audio bleed. */
    fun flush()

    fun underruns(): Int = 0
    fun routingChanges(): Int = 0
    fun currentDevice(): AudioOutputDeviceInfo = AudioOutputDeviceInfo.UNKNOWN
    fun close() {}
}

/** Pre-allocated circular float buffer for bounded playback pairing (zero per-chunk heap allocations). */
internal class BoundedFloatRing(val capacity: Int) {
    init { require(capacity > 0) { "capacity must be positive" } }
    private val buf = FloatArray(capacity)
    private var head = 0
    private var tail = 0
    var size: Int = 0
        private set

    fun clear() {
        head = 0
        tail = 0
        size = 0
    }

    /** Appends [count] samples from [src], dropping oldest unread samples on overflow; returns overflow count. */
    fun push(src: FloatArray, count: Int): Int {
        if (count <= 0) return 0
        var off = 0
        var rem = count
        var dropped = 0
        if (rem >= capacity) {
            dropped = size + (rem - capacity)
            off = rem - capacity
            rem = capacity
            clear()
        } else if (size + rem > capacity) {
            val needDrop = (size + rem) - capacity
            head = (head + needDrop) % capacity
            size -= needDrop
            dropped = needDrop
        }
        val first = minOf(rem, capacity - tail)
        System.arraycopy(src, off, buf, tail, first)
        tail = (tail + first) % capacity
        val second = rem - first
        if (second > 0) {
            System.arraycopy(src, off + first, buf, 0, second)
            tail = second
        }
        size += rem
        return dropped
    }

    fun pop(): Float {
        if (size <= 0) return 0f
        val v = buf[head]
        head = (head + 1) % capacity
        size--
        return v
    }
}

/**
 * Thread-safe, non-blocking dual-receiver live playback router supporting all four Phase 4D listening modes:
 *   1. [AudioListeningMode.RX_A_ONLY] — RX-A on both L and R
 *   2. [AudioListeningMode.RX_B_ONLY] — RX-B on both L and R
 *   3. [AudioListeningMode.COMPARATIVE_STEREO] — RX-A strictly Left, RX-B strictly Right
 *   4. [AudioListeningMode.SILENT] — live output paused/flushed; zero frames written to hardware
 *
 * Design guarantees:
 * - Zero interference with recorded audio: [M4AudioRecorder] taps each receiver's [AudioThread] BEFORE this router.
 * - Safe live mode switching during active acquisition: switching clears both playback rings and flushes the
 *   hardware output under a single acyclic lock (`router.lock -> output.trackLock`), eliminating stale audio bleed.
 * - Non-blocking and bounded: slow/stalled playback or independent RTL-SDR clock skew trims oldest playback samples
 *   only, never blocking RF acquisition or recording.
 * - Deterministic channel assignment: RX-A can never be emitted on the Right channel in stereo mode, and RX-B can
 *   never be emitted on the Left channel.
 */
class DualAudioPlaybackRouter(
    val output: StereoAudioOutput?,
    val initialMode: AudioListeningMode = AudioListeningMode.RX_A_ONLY,
    val hasRxBSource: Boolean = true,
    private val elapsedMsProvider: () -> Long = { 0L },
    maxBufferSamples: Int = maxOf(256, (output?.sampleRate ?: 32_000) / 4),
    skewLimitSamples: Int = maxOf(128, (output?.sampleRate ?: 32_000) / 8),
) {
    private val lock = Any()
    private val ringA = BoundedFloatRing(maxBufferSamples)
    private val ringB = BoundedFloatRing(maxBufferSamples)
    private val skewLimit = skewLimitSamples.coerceIn(1, maxBufferSamples)
    private val scratchStereo = FloatArray(SCRATCH_FRAMES * 2)

    @Volatile private var currentMode: AudioListeningMode = initialMode
    @Volatile private var closed: Boolean = false

    val mode: AudioListeningMode get() = currentMode

    data class ModeChangeEvent(val mode: AudioListeningMode, val elapsedMs: Long)

    private val history = ArrayList<ModeChangeEvent>().apply {
        add(ModeChangeEvent(initialMode, 0L))
    }

    var modeSwitches: Int = 0
        private set
    var framesWritten: Long = 0L
        private set
    var framesDropped: Long = 0L
        private set
    var rxARingDropped: Long = 0L
        private set
    var rxBRingDropped: Long = 0L
        private set
    var rxASpeakerDropped: Long = 0L
        private set
    var rxBSpeakerDropped: Long = 0L
        private set
    var silentSuppressedA: Long = 0L
        private set
    var silentSuppressedB: Long = 0L
        private set
    var routedAwayA: Long = 0L
        private set
    var routedAwayB: Long = 0L
        private set

    init {
        if (initialMode.isSilent) {
            runCatching { output?.setSilent(true) }
        }
    }

    val sampleRate: Int get() = output?.sampleRate ?: 32_000

    /** AudioSink adapter consumed by RX-A's [org.deltabox.android.m21.AudioThread]. */
    val rxASink: AudioSink = object : AudioSink {
        override val sampleRate: Int get() = this@DualAudioPlaybackRouter.sampleRate
        override fun write(buf: FloatArray, n: Int): Int = writeFromRxA(buf, n)
        override fun underruns(): Int = this@DualAudioPlaybackRouter.underruns()
        override fun routingChanges(): Int = this@DualAudioPlaybackRouter.routingChanges()
        override fun close() {} // router owns output lifecycle
    }

    /** AudioSink adapter consumed by RX-B's [org.deltabox.android.m21.AudioThread]. */
    val rxBSink: AudioSink = object : AudioSink {
        override val sampleRate: Int get() = this@DualAudioPlaybackRouter.sampleRate
        override fun write(buf: FloatArray, n: Int): Int = writeFromRxB(buf, n)
        override fun underruns(): Int = this@DualAudioPlaybackRouter.underruns()
        override fun routingChanges(): Int = this@DualAudioPlaybackRouter.routingChanges()
        override fun close() {} // router owns output lifecycle
    }

    /**
     * Switches live listening mode safely at any time (idle or mid-acquisition).
     * Immediately clears both playback rings and flushes hardware buffers so no stale audio bleeds across modes.
     */
    fun setMode(next: AudioListeningMode): Boolean = synchronized(lock) {
        if (closed || next == currentMode) return false
        val wasSilent = currentMode.isSilent
        currentMode = next
        ringA.clear()
        ringB.clear()
        modeSwitches++
        if (history.size < MAX_HISTORY_ENTRIES) {
            history += ModeChangeEvent(next, maxOf(0L, elapsedMsProvider()))
        }
        val out = output
        if (out != null) {
            if (next.isSilent) {
                runCatching { out.setSilent(true) }
            } else if (wasSilent) {
                runCatching { out.flush(); out.setSilent(false) }
            } else {
                runCatching { out.flush() }
            }
        }
        true
    }

    /** Called on RX-A's AudioThread AFTER M4AudioRecorder has recorded the segment. Never mutates [buf]. */
    fun writeFromRxA(buf: FloatArray, n: Int): Int {
        if (n <= 0) return 0
        return synchronized(lock) {
            if (closed) return 0
            val m = currentMode
            val out = output
            if (m.isSilent) {
                silentSuppressedA += n
                return n
            }
            if (out == null) return 0
            when (m) {
                AudioListeningMode.RX_A_ONLY -> {
                    val accepted = writeDualMonoLocked(out, buf, n)
                    val dropped = n - accepted
                    framesWritten += accepted
                    if (dropped > 0) {
                        framesDropped += dropped
                        rxASpeakerDropped += dropped
                    }
                    accepted
                }
                AudioListeningMode.RX_B_ONLY -> {
                    routedAwayA += n
                    n
                }
                AudioListeningMode.COMPARATIVE_STEREO -> {
                    if (!hasRxBSource) {
                        val accepted = writeLeftOnlyLocked(out, buf, n)
                        val dropped = n - accepted
                        framesWritten += accepted
                        if (dropped > 0) {
                            framesDropped += dropped
                            rxASpeakerDropped += dropped
                        }
                        accepted
                    } else {
                        val overflow = ringA.push(buf, n)
                        if (overflow > 0) {
                            rxARingDropped += overflow
                            rxASpeakerDropped += overflow
                        }
                        val writeDropped = drainStereoLocked(out)
                        if (writeDropped > 0) rxASpeakerDropped += writeDropped
                        (n - overflow - writeDropped).coerceIn(0, n)
                    }
                }
                AudioListeningMode.SILENT -> {
                    silentSuppressedA += n
                    n
                }
            }
        }
    }

    /** Called on RX-B's AudioThread AFTER M4AudioRecorder has recorded the segment. Never mutates [buf]. */
    fun writeFromRxB(buf: FloatArray, n: Int): Int {
        if (n <= 0) return 0
        return synchronized(lock) {
            if (closed) return 0
            val m = currentMode
            val out = output
            if (m.isSilent) {
                silentSuppressedB += n
                return n
            }
            if (out == null) return 0
            when (m) {
                AudioListeningMode.RX_B_ONLY -> {
                    val accepted = writeDualMonoLocked(out, buf, n)
                    val dropped = n - accepted
                    framesWritten += accepted
                    if (dropped > 0) {
                        framesDropped += dropped
                        rxBSpeakerDropped += dropped
                    }
                    accepted
                }
                AudioListeningMode.RX_A_ONLY -> {
                    routedAwayB += n
                    n
                }
                AudioListeningMode.COMPARATIVE_STEREO -> {
                    val overflow = ringB.push(buf, n)
                    if (overflow > 0) {
                        rxBRingDropped += overflow
                        rxBSpeakerDropped += overflow
                    }
                    val writeDropped = drainStereoLocked(out)
                    if (writeDropped > 0) rxBSpeakerDropped += writeDropped
                    (n - overflow - writeDropped).coerceIn(0, n)
                }
                AudioListeningMode.SILENT -> {
                    silentSuppressedB += n
                    n
                }
            }
        }
    }

    private fun writeDualMonoLocked(out: StereoAudioOutput, buf: FloatArray, n: Int): Int {
        var off = 0
        var totalAccepted = 0
        while (off < n) {
            val chunk = minOf(SCRATCH_FRAMES, n - off)
            for (i in 0 until chunk) {
                val s = buf[off + i]
                scratchStereo[2 * i] = s
                scratchStereo[2 * i + 1] = s
            }
            val w = runCatching { out.writeStereo(scratchStereo, chunk) }.getOrDefault(0).coerceIn(0, chunk)
            totalAccepted += w
            off += chunk
            if (w < chunk) break
        }
        return totalAccepted
    }

    private fun writeLeftOnlyLocked(out: StereoAudioOutput, buf: FloatArray, n: Int): Int {
        var off = 0
        var totalAccepted = 0
        while (off < n) {
            val chunk = minOf(SCRATCH_FRAMES, n - off)
            for (i in 0 until chunk) {
                scratchStereo[2 * i] = buf[off + i]
                scratchStereo[2 * i + 1] = 0f
            }
            val w = runCatching { out.writeStereo(scratchStereo, chunk) }.getOrDefault(0).coerceIn(0, chunk)
            totalAccepted += w
            off += chunk
            if (w < chunk) break
        }
        return totalAccepted
    }

    /**
     * Emits paired stereo frames (L = RX-A, R = RX-B) whenever both rings hold samples, and bounds
     * inter-receiver arrival skew so one stalled/slower receiver never causes unbounded playback lag.
     * Returns hardware write-drop count for this drain step.
     */
    private fun drainStereoLocked(out: StereoAudioOutput): Int {
        var totalWriteDropped = 0
        while (true) {
            val paired = minOf(ringA.size, ringB.size)
            if (paired > 0) {
                val chunk = minOf(SCRATCH_FRAMES, paired)
                for (i in 0 until chunk) {
                    scratchStereo[2 * i] = ringA.pop()       // Left = RX-A strictly
                    scratchStereo[2 * i + 1] = ringB.pop()   // Right = RX-B strictly
                }
                val w = runCatching { out.writeStereo(scratchStereo, chunk) }.getOrDefault(0).coerceIn(0, chunk)
                framesWritten += w
                val dropped = chunk - w
                if (dropped > 0) {
                    framesDropped += dropped
                    totalWriteDropped += dropped
                }
                if (w < chunk) break
                continue
            }
            // Skew guard: if one receiver leads by more than skewLimit while the other is empty,
            // emit excess from the leading channel with silence on the missing channel.
            if (ringA.size > skewLimit && ringB.size == 0) {
                val excess = minOf(SCRATCH_FRAMES, ringA.size - skewLimit)
                for (i in 0 until excess) {
                    scratchStereo[2 * i] = ringA.pop()
                    scratchStereo[2 * i + 1] = 0f
                }
                val w = runCatching { out.writeStereo(scratchStereo, excess) }.getOrDefault(0).coerceIn(0, excess)
                framesWritten += w
                val dropped = excess - w
                if (dropped > 0) {
                    framesDropped += dropped
                    totalWriteDropped += dropped
                }
                if (w < excess) break
                continue
            }
            if (ringB.size > skewLimit && ringA.size == 0) {
                val excess = minOf(SCRATCH_FRAMES, ringB.size - skewLimit)
                for (i in 0 until excess) {
                    scratchStereo[2 * i] = 0f
                    scratchStereo[2 * i + 1] = ringB.pop()
                }
                val w = runCatching { out.writeStereo(scratchStereo, excess) }.getOrDefault(0).coerceIn(0, excess)
                framesWritten += w
                val dropped = excess - w
                if (dropped > 0) {
                    framesDropped += dropped
                    totalWriteDropped += dropped
                }
                if (w < excess) break
                continue
            }
            break
        }
        return totalWriteDropped
    }

    fun underruns(): Int = runCatching { output?.underruns() ?: 0 }.getOrDefault(0)
    fun routingChanges(): Int = runCatching { output?.routingChanges() ?: 0 }.getOrDefault(0)
    fun currentDevice(): AudioOutputDeviceInfo = runCatching { output?.currentDevice() ?: AudioOutputDeviceInfo.UNKNOWN }
        .getOrDefault(AudioOutputDeviceInfo.UNKNOWN)

    fun totalPlaybackDrops(): Long = synchronized(lock) { framesDropped + rxARingDropped + rxBRingDropped }

    fun bufferedSamples(): Pair<Int, Int> = synchronized(lock) { ringA.size to ringB.size }

    fun modeHistory(): List<ModeChangeEvent> = synchronized(lock) { history.toList() }

    /** Additive manifest metadata (`deltabox.audio_monitoring/1`) preserving full compatibility with `deltabox.dual_audio/1`. */
    fun toManifestMap(): Map<String, Any?> = synchronized(lock) {
        linkedMapOf(
            "schema" to SCHEMA,
            "initial_mode" to initialMode.name,
            "final_mode" to currentMode.name,
            "channel_assignment" to currentMode.channelSummary,
            "has_rx_b_source" to hasRxBSource,
            "mode_switches" to modeSwitches,
            "mode_history" to history.map { mapOf("mode" to it.mode.name, "elapsed_ms" to it.elapsedMs) },
            "recorded_audio_unaffected" to true,
            "playback_frames_written" to framesWritten,
            "playback_frames_dropped" to framesDropped,
            "rx_a_ring_dropped" to rxARingDropped,
            "rx_b_ring_dropped" to rxBRingDropped,
            "silent_samples_suppressed_rx_a" to silentSuppressedA,
            "silent_samples_suppressed_rx_b" to silentSuppressedB,
            "output_underruns" to underruns(),
            "output_routing_changes" to routingChanges(),
            "output_device" to currentDevice().label,
            "output_device_kind" to currentDevice().kind.name,
            "legacy_field_note" to "dual_audio.speaker_output_receiver remains 'RX-A' for deltabox.dual_audio/1 verifier compatibility; authoritative Phase 4D live playback routing is recorded here.",
        )
    }

    fun close() {
        synchronized(lock) {
            if (closed) return
            closed = true
            ringA.clear()
            ringB.clear()
            runCatching { output?.close() }
        }
    }

    companion object {
        const val SCHEMA = "deltabox.audio_monitoring/1"
        private const val SCRATCH_FRAMES = 2048
        private const val MAX_HISTORY_ENTRIES = 64
    }
}

/** Pure-JVM UI presentation model for the Phase 4D Audio Monitoring card and Live status summary. */
data class AudioMonitoringUiState(
    val mode: AudioListeningMode,
    val badgeText: String,
    val badgeTone: StatusTone,
    val modeSummaryLine: String,
    val channelMapLine: String,
    val outputDeviceLine: String,
    val stereoTipLine: String?,
    val volumeLabel: String,
    val volumeEnabled: Boolean,
    val compactLiveLine: String,
    val advancedTelemetryLine: String,
)

object AudioMonitoringUiMapper {
    fun map(
        mode: AudioListeningMode,
        device: AudioOutputDeviceInfo,
        volumePercent: Int,
        hasRxBSource: Boolean = true,
        isSessionActive: Boolean = false,
        modeSwitches: Int = 0,
        routingChanges: Int = 0,
        playbackDrops: Long = 0L,
    ): AudioMonitoringUiState {
        val badgeTone = when (mode) {
            AudioListeningMode.RX_A_ONLY -> StatusTone.BRAND
            AudioListeningMode.RX_B_ONLY -> StatusTone.BRAND
            AudioListeningMode.COMPARATIVE_STEREO -> StatusTone.OK
            AudioListeningMode.SILENT -> StatusTone.WARN
        }
        val rxBUnavailableNote = isSessionActive && !hasRxBSource &&
            (mode == AudioListeningMode.RX_B_ONLY || mode == AudioListeningMode.COMPARATIVE_STEREO)
        val channelMap = when {
            rxBUnavailableNote && mode == AudioListeningMode.RX_B_ONLY ->
                "L: muted  •  R: muted (RX-B FM unavailable in this mode)"
            rxBUnavailableNote && mode == AudioListeningMode.COMPARATIVE_STEREO ->
                "L: RX-A  •  R: muted (RX-B FM unavailable in this mode)"
            else -> mode.channelSummary
        }
        val outputLine = if (mode.isSilent) {
            "Output: Muted (${device.label}) • RX-A & RX-B recording active"
        } else {
            "Output: ${device.label}"
        }
        val stereoTip = when {
            rxBUnavailableNote -> "Active session mode does not run RX-B FM demodulation; switch to SB-DS1, BES, or VPR for full dual-RX audio."
            mode == AudioListeningMode.COMPARATIVE_STEREO && !device.isStereoHeadphones ->
                "Tip: Connect headphones for clear L (RX-A) / R (RX-B) stereo separation."
            else -> null
        }
        val volLabel = if (mode.isSilent) {
            "Monitoring Volume: Muted (Silent Recording)"
        } else {
            "Monitoring Volume: ${volumePercent.coerceIn(0, 100)}%"
        }
        val compact = if (mode.isSilent) {
            "Audio: ${mode.label} (muted; RX-A & RX-B recording)"
        } else {
            "Audio: ${mode.label} (${device.label})"
        }
        val advTelemetry = buildString {
            append("Mode: ${mode.label} | $channelMap\n")
            append("Device: ${device.label} (${device.kind.name}) | routeChg=$routingChanges | switches=$modeSwitches | playDrop=$playbackDrops\n")
            append("Recorded audio: independent RX-A & RX-B PCM/VAD (unaffected by playback routing)")
        }
        return AudioMonitoringUiState(
            mode = mode,
            badgeText = mode.badgeLabel,
            badgeTone = badgeTone,
            modeSummaryLine = "Listening: ${mode.label} — ${mode.subtitle}",
            channelMapLine = channelMap,
            outputDeviceLine = outputLine,
            stereoTipLine = stereoTip,
            volumeLabel = volLabel,
            volumeEnabled = !mode.isSilent,
            compactLiveLine = compact,
            advancedTelemetryLine = advTelemetry,
        )
    }
}
