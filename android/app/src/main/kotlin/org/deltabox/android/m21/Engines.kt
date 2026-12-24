package org.deltabox.android.m21

import org.deltabox.android.m2.FmDemod
import org.deltabox.android.m2.Observation
import org.deltabox.android.m2.PowerMonitor

/**
 * The two M2.1 DSP hot paths behind one interface each, so the session runs the native engines on the device and the
 * Kotlin references (m2.PowerMonitor, m2.FmDemod, unchanged) in JVM tests.  Each engine is used by exactly one thread
 * and closed only after that thread has finished.
 */
interface MonitorEngine {
    val name: String
    val observations: Long
    val incompleteWindows: Long
    /** [len] bytes starting at accepted position [pos]; finished windows go to [emit] in order */
    fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit)
    fun close() {}
}

interface FmEngine {
    val name: String
    val audioRate: Int
    val outputs: Long
    val mutedOutputs: Long
    fun process(iq: ByteArray, off: Int, len: Int, out: FloatArray, outOff: Int): Int
    fun silence(bytes: Long, out: FloatArray, outOff: Int, maxOut: Int): Int
    fun reset()
    fun close() {}
}

const val T_BASIS = "phone CLOCK_BOOTTIME, from the nearest callback anchor ±1 USB transfer"

class KotlinMonitorEngine(rate: Int, windowSamples: Int, fftSize: Int) : MonitorEngine {
    private val m = PowerMonitor(rate, windowSamples, fftSize)
    override val name = "kotlin-reference m2.PowerMonitor"
    override val observations get() = m.observations
    override val incompleteWindows get() = m.incompleteWindows
    override fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit) =
        m.feed(iq, off, len, pos, timeOf, emit)
}

class KotlinFmEngine(inRate: Int, deemphasisUs: Double) : FmEngine {
    private val d = FmDemod(inRate = inRate, deemphasisUs = deemphasisUs)
    override val name = "kotlin-reference m2.FmDemod"
    override val audioRate get() = d.audioRate
    override val outputs get() = d.outputs
    override val mutedOutputs get() = d.mutedOutputs
    override fun process(iq: ByteArray, off: Int, len: Int, out: FloatArray, outOff: Int) = d.process(iq, off, len, out, outOff)
    override fun silence(bytes: Long, out: FloatArray, outOff: Int, maxOut: Int) = d.silence(bytes, out, outOff, maxOut)
    override fun reset() = d.reset()
}

/** dbx_dsp.c through JNI: the same definitions, fixed native buffers, no allocation per call except emitted windows */
class NativeMonitorEngine(rate: Int, windowSamples: Int, fftSize: Int) : MonitorEngine {
    private val h = NativeDsp.nativeMonNew(rate, windowSamples, fftSize).also { require(it != 0L) { "native monitor: unsupported geometry" } }
    private val out = DoubleArray(32 * 14)                                        // MON_MAX_OUT windows x 14 fields
    private val counters = LongArray(2)
    override val name = "native ${NativeDsp.nativeVersion()} monitor"
    override val observations get() = NativeDsp.nativeMonCounters(h, counters).let { counters[0] }
    override val incompleteWindows get() = NativeDsp.nativeMonCounters(h, counters).let { counters[1] }

    override fun feed(iq: ByteArray, off: Int, len: Int, pos: Long, timeOf: (Long) -> Long, emit: (Observation) -> Unit) {
        val n = NativeDsp.nativeMonFeed(h, iq, off, len, pos, out)
        check(n >= 0) { "native monitor feed failed ($n)" }
        for (i in 0 until n) {
            val b = 14 * i
            val to = out[b + 2].toLong()
            emit(Observation(out[b].toLong(), out[b + 1].toLong(), to, timeOf(to), T_BASIS, out[b + 3], out[b + 4], out[b + 5],
                out[b + 6], out[b + 7], out[b + 8], out[b + 9] != 0.0, out[b + 10], out[b + 11], out[b + 12], out[b + 13]))
        }
    }

    override fun close() = NativeDsp.nativeMonFree(h)
}

class NativeFmEngine(inRate: Int, deemphasisUs: Double) : FmEngine {
    private val ref = FmDemod(inRate = inRate, deemphasisUs = deemphasisUs)        // parameters only (never run)
    private val h = NativeDsp.nativeFmNew(inRate, ref.d1, ref.d2, ref.channelHz, ref.deviationHz, ref.deemphasisUs, ref.audioHz)
        .also { require(it != 0L) { "native FM demodulator: unsupported parameters" } }
    private val counters = LongArray(5)
    override val name = "native ${NativeDsp.nativeVersion()} fm"
    override val audioRate: Int = NativeDsp.nativeFmCounters(h, counters).let { counters[2].toInt() }
    override val outputs get() = NativeDsp.nativeFmCounters(h, counters).let { counters[0] }
    override val mutedOutputs get() = NativeDsp.nativeFmCounters(h, counters).let { counters[1] }

    override fun process(iq: ByteArray, off: Int, len: Int, out: FloatArray, outOff: Int): Int =
        NativeDsp.nativeFmProcess(h, iq, off, len, out, outOff).also { check(it >= 0) { "native FM process failed ($it)" } }
    override fun silence(bytes: Long, out: FloatArray, outOff: Int, maxOut: Int) = NativeDsp.nativeFmSilence(h, bytes, out, outOff, maxOut)
    override fun reset() = NativeDsp.nativeFmReset(h)
    override fun close() = NativeDsp.nativeFmFree(h)
}

/** How a session gets its engines (native on the device, references in JVM tests). */
data class DspEngines(val monitor: (rate: Int, windowSamples: Int, fftSize: Int) -> MonitorEngine,
                      val fm: (inRate: Int, deemphasisUs: Double) -> FmEngine) {
    companion object {
        val KOTLIN = DspEngines(::KotlinMonitorEngine, ::KotlinFmEngine)
        val NATIVE = DspEngines(::NativeMonitorEngine, ::NativeFmEngine)
    }
}

/**
 * Device-side DSP throughput preflight: the RX-B monitor and the RX-A FM demodulator measured CONCURRENTLY on the
 * device (native benchmark, bounded input and wall time), compared with the required real-time factor.  A session
 * refuses to acquire when this did not pass.
 */
data class DspPreflight(val engine: String, val monitorFactor: Double, val fmFactor: Double, val monitorWallMs: Double,
                        val fmWallMs: Double, val bothCompleted: Boolean, val inputSeconds: Double, val requiredFactor: Double,
                        val rc: Int, val monitors: Int = 1, val fmDemods: Int = 1,
                        val fmFactors: List<Double> = emptyList(), val fmWallMsList: List<Double> = emptyList()) {
    val passed: Boolean get() = rc == 0 && bothCompleted && monitorFactor >= requiredFactor && fmFactor >= requiredFactor
    val reason: String get() = when {
        rc != 0 -> "benchmark failed (rc $rc)"
        !bothCompleted -> "benchmark did not finish within its time cap"
        monitorFactor < requiredFactor -> (if (monitors > 1) "monitor (slowest of $monitors)" else "RX-B monitor") +
            " %.2f x real time < required %.1f".format(monitorFactor, requiredFactor)
        fmFactor < requiredFactor -> (if (fmDemods > 1) "FM (slowest of $fmDemods)" else "RX-A FM") +
            " %.2f x real time < required %.1f".format(fmFactor, requiredFactor)
        else -> "passed"
    }

    fun toMap(): Map<String, Any?> = linkedMapOf<String, Any?>("engine" to engine, "monitor_x_realtime" to monitorFactor,
        "fm_x_realtime" to fmFactor, "monitor_wall_ms" to monitorWallMs, "fm_wall_ms" to fmWallMs, "both_completed" to bothCompleted,
        "input_seconds" to inputSeconds, "concurrent" to true, "required_x_realtime" to requiredFactor, "rc" to rc,
        "passed" to passed, "reason" to reason) +
        (if (fmDemods > 1) linkedMapOf("monitors" to monitors, "fm_demods" to fmDemods,
            "fm_x_realtime_per_engine" to fmFactors, "fm_wall_ms_per_engine" to fmWallMsList) else emptyMap())

    companion object {
        /** bounded: [seconds] of signal per engine (<= 10), stopped at [capMs]; memory: one 512 KiB signal buffer */
        fun measureNative(rate: Int, requiredFactor: Double, seconds: Double = 1.0, chunk: Int = 32_768, capMs: Int = 3_000): DspPreflight {
            val o = DoubleArray(7)
            val rc = NativeDsp.nativeBenchmark(rate, seconds, chunk, capMs, o)
            return DspPreflight("native ${NativeDsp.nativeVersion()}", o[0], o[1], o[2], o[3], o[4] != 0.0 && o[5] != 0.0, o[6],
                requiredFactor, rc)
        }

        /** M3 / Phase 3: [monitors] monitors plus [fmDemods] FM demodulators, all concurrently; [monitorFactor] is the
         *  slowest monitor and [fmFactor] is the slowest FM demodulator. */
        fun measureNativeDual(rate: Int, requiredFactor: Double, window: Int, monitors: Int = 2, seconds: Double = 1.0,
                              chunk: Int = 32_768, capMs: Int = 3_000, fmDemods: Int = 1): DspPreflight {
            val o = DoubleArray(10)
            val rc = if (fmDemods == 1) NativeDsp.nativeBenchmarkN(rate, seconds, chunk, capMs, monitors, window, o)
                     else NativeDsp.nativeBenchmarkNM(rate, seconds, chunk, capMs, monitors, fmDemods, window, o)
            val slowestMon = (0 until monitors).minByOrNull { o[it] } ?: 0
            val fmRange = monitors until (monitors + fmDemods)
            val slowestFm = fmRange.minByOrNull { o[it] } ?: monitors
            val fmFacts = fmRange.map { o[it] }
            val fmWalls = fmRange.map { o[4 + it] }
            val fmLabel = if (fmDemods == 1) "FM" else "$fmDemods FM"
            return DspPreflight("native ${NativeDsp.nativeVersion()}: $monitors monitors ($window-sample windows) + $fmLabel, concurrent",
                o[slowestMon], o[slowestFm], o[4 + slowestMon], o[4 + slowestFm], o[8] != 0.0, o[9], requiredFactor, rc,
                monitors = monitors, fmDemods = fmDemods, fmFactors = fmFacts, fmWallMsList = fmWalls)
        }
    }
}
