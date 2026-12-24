package org.deltabox.android.m2

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRouting
import android.media.AudioTrack
import android.os.Build
import android.os.Handler
import android.os.Looper
import java.util.concurrent.atomic.AtomicInteger

/**
 * Mono float audio through AudioTrack (stream mode).  Writes never block: what the track cannot take now is dropped and
 * counted by the caller, so audio can never back-pressure RF acquisition.  Output-device changes (headphones, speaker,
 * Bluetooth) are followed by Android's routing; each change is counted.
 */
class AndroidAudioSink(override val sampleRate: Int) : AudioSink {
    private val minBuf = AudioTrack.getMinBufferSize(sampleRate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_FLOAT)
    private val track = AudioTrack.Builder()
        .setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA).setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
        .setAudioFormat(AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_FLOAT).setSampleRate(sampleRate)
            .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
        .setBufferSizeInBytes(maxOf(minBuf * 4, sampleRate / 2 * 4))          // about 0.5 s
        .setTransferMode(AudioTrack.MODE_STREAM).build()
    private val routing = AtomicInteger()
    private val listener = AudioRouting.OnRoutingChangedListener { routing.incrementAndGet() }

    init {
        track.addOnRoutingChangedListener(listener, null)
        track.play()
    }

    @Volatile var volume: Float = 0.5f
        set(v) { field = v.coerceIn(0f, 1f); track.setVolume(field) }

    override fun write(buf: FloatArray, n: Int): Int {
        val w = track.write(buf, 0, n, AudioTrack.WRITE_NON_BLOCKING)
        return if (w < 0) 0 else w
    }

    override fun underruns(): Int = runCatching { track.underrunCount }.getOrDefault(-1)
    override fun routingChanges(): Int = routing.get()

    override fun close() {
        runCatching { track.removeOnRoutingChangedListener(listener) }
        runCatching { track.pause(); track.flush(); track.stop() }
        track.release()
    }
}

/** Classifies an Android [AudioDeviceInfo] into a clean operator-facing [AudioOutputDeviceInfo]. */
object AndroidAudioDeviceProbe {
    fun classify(device: AudioDeviceInfo?): AudioOutputDeviceInfo {
        if (device == null) return AudioOutputDeviceInfo.UNKNOWN
        val name = runCatching { device.productName?.toString()?.trim().orEmpty() }.getOrDefault("")
        val suffix = if (name.isNotBlank() && !name.equals(Build.MODEL, ignoreCase = true)) " ($name)" else ""
        return when (device.type) {
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.WIRED_HEADSET, "Wired headphones (stereo)", true)
            AudioDeviceInfo.TYPE_WIRED_HEADSET ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.WIRED_HEADSET, "Wired headset (stereo)", true)
            AudioDeviceInfo.TYPE_USB_HEADSET ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.USB_AUDIO, "USB headphones$suffix", true)
            AudioDeviceInfo.TYPE_USB_DEVICE ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.USB_AUDIO, "USB audio$suffix", true)
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.BLUETOOTH, "Bluetooth audio$suffix", true)
            AudioDeviceInfo.TYPE_HEARING_AID ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.BLUETOOTH, "Hearing aid$suffix", true)
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.BLUETOOTH, "Bluetooth voice$suffix", false)
            AudioDeviceInfo.TYPE_BUILTIN_SPEAKER ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.SPEAKER, "Phone speaker", false)
            AudioDeviceInfo.TYPE_BUILTIN_EARPIECE ->
                AudioOutputDeviceInfo(AudioOutputDeviceKind.SPEAKER, "Earpiece", false)
            else -> {
                val isBleHeadset = Build.VERSION.SDK_INT >= 31 && device.type == AudioDeviceInfo.TYPE_BLE_HEADSET
                val isBleSpeaker = Build.VERSION.SDK_INT >= 31 && device.type == AudioDeviceInfo.TYPE_BLE_SPEAKER
                when {
                    isBleHeadset -> AudioOutputDeviceInfo(AudioOutputDeviceKind.BLUETOOTH, "BLE headphones$suffix", true)
                    isBleSpeaker -> AudioOutputDeviceInfo(AudioOutputDeviceKind.BLUETOOTH, "BLE speaker$suffix", false)
                    else -> AudioOutputDeviceInfo(AudioOutputDeviceKind.OTHER, if (name.isNotBlank()) name else "External audio", false)
                }
            }
        }
    }

    /** Probes currently attached Android output devices (safe when idle; prioritizes headphones/USB/BT over speaker). */
    fun currentOutputDevice(ctx: Context): AudioOutputDeviceInfo = runCatching {
        val am = ctx.getSystemService(AudioManager::class.java) ?: return AudioOutputDeviceInfo.UNKNOWN
        selectPrimaryOutput(am.getDevices(AudioManager.GET_DEVICES_OUTPUTS))
    }.getOrDefault(AudioOutputDeviceInfo.UNKNOWN)

    fun selectPrimaryOutput(devices: Array<AudioDeviceInfo>): AudioOutputDeviceInfo {
        if (devices.isEmpty()) return AudioOutputDeviceInfo.UNKNOWN
        fun priority(d: AudioDeviceInfo): Int = when (d.type) {
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES, AudioDeviceInfo.TYPE_WIRED_HEADSET -> 1
            AudioDeviceInfo.TYPE_USB_HEADSET, AudioDeviceInfo.TYPE_USB_DEVICE -> 2
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, AudioDeviceInfo.TYPE_HEARING_AID -> 3
            else -> {
                if (Build.VERSION.SDK_INT >= 31 && d.type == AudioDeviceInfo.TYPE_BLE_HEADSET) 3
                else if (d.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER) 4
                else 5
            }
        }
        val best = devices.minByOrNull { priority(it) } ?: return AudioOutputDeviceInfo.UNKNOWN
        return classify(best)
    }

    /** Registers a non-blocking AudioDeviceCallback for live headphone/Bluetooth/USB output detection. */
    fun registerCallback(
        ctx: Context,
        onChanged: (AudioOutputDeviceInfo) -> Unit,
    ): Pair<AudioManager, AudioDeviceCallback>? = runCatching {
        val am = ctx.getSystemService(AudioManager::class.java) ?: return null
        val cb = object : AudioDeviceCallback() {
            override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>?) {
                onChanged(selectPrimaryOutput(am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)))
            }
            override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>?) {
                onChanged(selectPrimaryOutput(am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)))
            }
        }
        am.registerAudioDeviceCallback(cb, Handler(Looper.getMainLooper()))
        onChanged(selectPrimaryOutput(am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)))
        am to cb
    }.getOrNull()
}

/**
 * Phase 4D stereo float streaming [AudioTrack] implementing [StereoAudioOutput].
 *
 * Uses a single stereo output stream for all four listening modes so live mode switches never
 * tear down or recreate the audio track. Flushing properly pauses before calling [AudioTrack.flush]
 * (Android treats flush on a playing AudioTrack as a no-op). Handles output-device routing changes
 * and bounded dead-object recovery without ever blocking or crashing acquisition threads.
 */
class AndroidStereoAudioSink(
    override val sampleRate: Int,
    initialSilent: Boolean = false,
    private val onDeviceChanged: ((AudioOutputDeviceInfo) -> Unit)? = null,
) : StereoAudioOutput {
    private val trackLock = Any()
    private val routing = AtomicInteger()
    @Volatile private var silent: Boolean = initialSilent
    @Volatile private var closed: Boolean = false
    @Volatile private var deviceInfo: AudioOutputDeviceInfo = AudioOutputDeviceInfo.UNKNOWN
    private var lastRebuildMs: Long = 0L
    private var rebuildAttempts: Int = 0
    private var track: AudioTrack

    private val listener = AudioRouting.OnRoutingChangedListener { r ->
        routing.incrementAndGet()
        val dev = runCatching { AndroidAudioDeviceProbe.classify(r?.routedDevice) }
            .getOrDefault(AudioOutputDeviceInfo.UNKNOWN)
        if (dev != AudioOutputDeviceInfo.UNKNOWN) {
            deviceInfo = dev
            runCatching { onDeviceChanged?.invoke(dev) }
        }
    }

    init {
        track = buildTrack()
        attachListener(track)
        if (!silent) {
            runCatching { track.play() }
        }
        val initialDev = runCatching { AndroidAudioDeviceProbe.classify(track.routedDevice) }
            .getOrDefault(AudioOutputDeviceInfo.UNKNOWN)
        if (initialDev != AudioOutputDeviceInfo.UNKNOWN) {
            deviceInfo = initialDev
        }
    }

    private fun buildTrack(): AudioTrack {
        val minBuf = AudioTrack.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_OUT_STEREO,
            AudioFormat.ENCODING_PCM_FLOAT,
        ).coerceAtLeast(4096)
        // ~333 ms stereo float buffer: smooth playback with fast flush on mode switches
        val bufBytes = maxOf(minBuf * 3, (sampleRate / 3) * 2 * 4)
        return AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build(),
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_FLOAT)
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                    .build(),
            )
            .setBufferSizeInBytes(bufBytes)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
    }

    private fun attachListener(t: AudioTrack) {
        runCatching { t.addOnRoutingChangedListener(listener, null) }
    }

    @Volatile override var volume: Float = 0.5f
        set(v) {
            val clamped = v.coerceIn(0f, 1f)
            field = clamped
            synchronized(trackLock) {
                if (!closed) runCatching { track.setVolume(clamped) }
            }
        }

    override fun writeStereo(interleaved: FloatArray, frameCount: Int): Int {
        if (frameCount <= 0 || closed || silent) return 0
        return synchronized(trackLock) {
            if (closed || silent) return 0
            val floatsToWrite = minOf(frameCount * 2, interleaved.size and 1.inv())
            if (floatsToWrite <= 0) return 0
            val w = runCatching { track.write(interleaved, 0, floatsToWrite, AudioTrack.WRITE_NON_BLOCKING) }
                .getOrDefault(AudioTrack.ERROR_INVALID_OPERATION)
            if (w == AudioTrack.ERROR_DEAD_OBJECT) {
                tryRecoverTrackLocked()
                0
            } else if (w <= 0) {
                0
            } else {
                w / 2
            }
        }
    }

    private fun tryRecoverTrackLocked() {
        val now = System.currentTimeMillis()
        if (closed || rebuildAttempts >= MAX_REBUILD_ATTEMPTS || now - lastRebuildMs < REBUILD_COOLDOWN_MS) return
        lastRebuildMs = now
        rebuildAttempts++
        val old = track
        runCatching { old.removeOnRoutingChangedListener(listener) }
        runCatching { old.pause(); old.flush(); old.stop(); old.release() }
        val rebuilt = runCatching { buildTrack() }.getOrNull() ?: return
        track = rebuilt
        attachListener(rebuilt)
        runCatching { rebuilt.setVolume(volume) }
        if (!silent) runCatching { rebuilt.play() }
        routing.incrementAndGet()
    }

    override fun setSilent(silent: Boolean) {
        synchronized(trackLock) {
            this.silent = silent
            if (closed) return
            if (silent) {
                runCatching { track.pause(); track.flush() }
            } else {
                runCatching { track.setVolume(volume); track.play() }
            }
        }
    }

    override fun flush() {
        synchronized(trackLock) {
            if (closed) return
            // Android AudioTrack.flush() is a no-op unless paused/stopped; pause -> flush -> play clears stale buffers.
            runCatching {
                track.pause()
                track.flush()
                if (!silent) {
                    track.setVolume(volume)
                    track.play()
                }
            }
        }
    }

    override fun underruns(): Int = synchronized(trackLock) {
        if (closed) 0 else runCatching { track.underrunCount }.getOrDefault(-1)
    }

    override fun routingChanges(): Int = routing.get()
    override fun currentDevice(): AudioOutputDeviceInfo = deviceInfo

    override fun close() {
        synchronized(trackLock) {
            if (closed) return
            closed = true
            runCatching { track.removeOnRoutingChangedListener(listener) }
            runCatching { track.pause(); track.flush(); track.stop() }
            runCatching { track.release() }
        }
    }

    companion object {
        private const val MAX_REBUILD_ATTEMPTS = 5
        private const val REBUILD_COOLDOWN_MS = 1_000L
    }
}
