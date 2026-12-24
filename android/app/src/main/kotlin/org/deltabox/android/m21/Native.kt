package org.deltabox.android.m21

import org.deltabox.android.stream.NativeReceiverDriver
import org.deltabox.android.stream.NativeRtlSdr
import org.deltabox.android.stream.ReceiverDriver
import org.deltabox.android.stream.RetuneResult

/**
 * Summary of the USB control transfers librtlsdr made during one retune (native probe in rtlsdr_sysdev.c), on the same
 * clock as the retune timestamps.  [hist] buckets: <=0.25, <=0.5, <=1, <=2, <=4, <=8, >8 ms.
 */
data class CtrlSummary(val count: Long, val errors: Long, val sumNs: Long, val minNs: Long, val maxNs: Long, val hist: List<Long>,
                       val pll: PllObservation = PllObservation.UNOBSERVED,
                       val tuner: TunerStateObservation = TunerStateObservation.UNOBSERVED) {
    fun toMap(): Map<String, Any?> = mapOf("ctrl_transfers" to count, "ctrl_errors" to errors, "ctrl_sum_ms" to sumNs / 1e6,
        "ctrl_min_ms" to (if (minNs < 0) null else minNs / 1e6), "ctrl_max_ms" to maxNs / 1e6, "ctrl_hist" to hist, "pll" to pll.toMap(),
        "tuner_state" to tuner.toMap())

    companion object {
        val EDGES_MS = listOf(0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
        val NONE = CtrlSummary(0, 0, 0, -1, 0, List(EDGES_MS.size + 1) { 0L })
    }
}

/**
 * 010V: the R82xx PLL lock checks of one retune, decoded by the native probe from the bytes the tuner returned to
 * librtlsdr's own lock-check reads (tuner_r82xx.c r82xx_set_pll: read register 0x00, 3 bytes; lock = bit 6 of byte 2
 * after librtlsdr's bit reversal; one retry with a higher VCO current when the first check fails).  Delta Box only
 * observes: the tuning algorithm, the retry and the return code are librtlsdr's, unchanged.
 *  - [checks] lock-check reads seen (0, 1, or 2 with the retry); [firstLocked]/[finalLocked] null when none was seen;
 *  - [rawFirst]/[rawFinal] byte 2 as returned on the wire (before bit reversal), null when none;
 *  - [readErrors] lock-check reads that did not return 3 bytes (no lock result is taken from them).
 * The indicator is the tuner's lock bit at the instant of each read, not a continuous lock state.  When the final
 * check is not locked, librtlsdr prints "[R82XX] PLL not locked!" to stderr (not captured on Android) and still returns
 * 0 from rtlsdr_set_center_freq, so the retune status alone cannot show it.
 */
data class PllObservation(val checks: Long, val firstLocked: Boolean?, val finalLocked: Boolean?, val rawFirst: Int?, val rawFinal: Int?,
                          val readErrors: Long) {
    /** LOCKED, LOCKED_AFTER_RETRY, NOT_LOCKED (observed), or UNOBSERVED (no lock-check read seen: unknown, never assumed) */
    val status: String get() = when {
        checks == 0L || finalLocked == null -> UNOBSERVED_STATUS
        finalLocked && firstLocked == true -> "LOCKED"
        finalLocked -> "LOCKED_AFTER_RETRY"
        else -> "NOT_LOCKED"
    }
    val retried: Boolean get() = checks > 1

    fun toMap(): Map<String, Any?> = linkedMapOf("status" to status, "lock_checks" to checks, "first_check_locked" to firstLocked,
        "final_check_locked" to finalLocked, "retry" to retried, "status_byte_raw_first" to rawFirst, "status_byte_raw_final" to rawFinal,
        "lock_read_errors" to readErrors)

    companion object {
        const val UNOBSERVED_STATUS = "UNOBSERVED"
        val UNOBSERVED = PllObservation(0, null, null, null, null, 0)
        const val NATIVE_FIELDS = 6

        /** from the native layout: checks, first, final (-1 none, 0, 1), raw first, raw final (-1 none), read errors */
        fun fromNative(o: LongArray, k: Int): PllObservation {
            fun b(v: Long) = when (v) { 1L -> true; 0L -> false; else -> null }
            fun r(v: Long) = if (v < 0) null else v.toInt()
            return PllObservation(o[k], b(o[k + 1]), b(o[k + 2]), r(o[k + 3]), r(o[k + 4]), o[k + 5])
        }

        const val METHOD = "R82xx PLL lock checks decoded from the bytes the tuner returned to librtlsdr's own lock-check reads " +
            "(tuner_r82xx.c r82xx_set_pll: register 0x00, 3 bytes, lock bit 6 of byte 2 after bit reversal), observed in the " +
            "instrumented retune's control transfers (rtlsdr_sysdev.c); librtlsdr unmodified, nothing sent or retried by Delta Box"
        val LIMITS = listOf(
            "the lock bit is sampled only at librtlsdr's checks during the retune; lock is not monitored during the dwell",
            "librtlsdr's stderr text ([R82XX] PLL not locked!) is not captured on Android; NOT_LOCKED is the same condition, observed directly",
            "rtlsdr_set_center_freq returns 0 even when the PLL did not lock: the retune status does not show it",
            "tuner gain, LNA, mixer and power-down registers are not read back (librtlsdr writes gains only during configuration)",
            "UNOBSERVED means no lock-check read was seen (another tuner type, an I2C read error, or an uninstrumented tune): unknown, not locked or unlocked")

        /** per-receiver summary of the retunes' observations, with the affected slots (bounded) */
        fun summary(rows: List<Triple<Long, Int, PllObservation>>, maxSlots: Int = 100): Map<String, Any?> {
            val by = rows.groupingBy { it.third.status }.eachCount()
            fun slots(f: (PllObservation) -> Boolean) = rows.filter { f(it.third) }.let { l ->
                mapOf("count" to l.size, "slots" to l.take(maxSlots).map { mapOf("slot" to it.first, "hz" to it.second) }, "truncated" to (l.size > maxSlots)) }
            return linkedMapOf("method" to METHOD, "retunes" to rows.size,
                "observed" to rows.count { it.third.status != UNOBSERVED_STATUS }, "unobserved" to (by[UNOBSERVED_STATUS] ?: 0),
                "locked_first_check" to (by["LOCKED"] ?: 0), "locked_after_retry" to (by["LOCKED_AFTER_RETRY"] ?: 0),
                "not_locked" to (by["NOT_LOCKED"] ?: 0), "lock_read_errors" to rows.sumOf { it.third.readErrors },
                "retry_slots" to slots { it.retried }, "not_locked_slots" to slots { it.status == "NOT_LOCKED" },
                "retries_by_frequency_hz" to rows.filter { it.third.retried }.groupingBy { it.second }.eachCount().toSortedMap(),
                "limits" to LIMITS)
        }
    }
}

/**
 * 010W: further R82xx tuner state of one retune, copied raw by the native probe from transfers librtlsdr already makes
 * in r82xx_set_pll (rtlsdr_sysdev.c note_tuner_state); nothing is sent, changed or retried by Delta Box.
 *  - [statusRaw]: the 5-byte read of registers 0x00-0x04 made BEFORE programming, i.e. the state the previous tune
 *    left; bytes as on the wire (librtlsdr bit-reverses them before use); null when not seen;
 *  - [pllWriteRaw]: the values written to registers 0x10-0x16 (as sent; writes are not bit-reversed); null when not
 *    sent (librtlsdr skips the write when its shadow registers already hold the values);
 *  - [vcoRetryRaw]: the value of the last register-0x12 write (librtlsdr's VCO-current increase after a failed lock).
 * Decoded fields are split: "documented" = the meaning librtlsdr's own code gives the bits (tuner_r82xx.c
 * r82xx_set_pll), "hypothesis" = inferred from recordings only.
 */
data class TunerStateObservation(val statusReads: Long, val statusRaw: List<Int>?, val statusReadErrors: Long,
                                 val pllWrites: Long, val pllWriteRaw: List<Int>?, val pllWriteErrors: Long,
                                 val vcoRetryWrites: Long, val vcoRetryRaw: Int?) {
    val observed: Boolean get() = statusRaw != null || pllWriteRaw != null

    /** librtlsdr: vco_fine_tune = (R4 & 0x30) >> 4 after bit reversal; it moves div_num by -1 (> 2) or +1 (< 2) */
    val vcoFineTune: Int? get() = statusRaw?.let { (bitrev(it[4]) and 0x30) shr 4 }
    val divNum: Int? get() = pllWriteRaw?.let { (it[0] and 0xE0) shr 5 }

    fun toMap(): Map<String, Any?> {
        val doc = linkedMapOf<String, Any?>()
        val hyp = linkedMapOf<String, Any?>()
        statusRaw?.let { s ->
            val v = s.map(::bitrev)
            doc["status_r0_is_r82xx_check_value"] = s[0] == R82XX_CHECK_VAL
            doc["status_lock_before_programming"] = (v[2] and 0x40) != 0
            doc["vco_fine_tune"] = (v[4] and 0x30) shr 4
            doc["div_num_adjustment_by_librtlsdr"] = when { vcoFineTune!! > VCO_POWER_REF -> -1; vcoFineTune!! < VCO_POWER_REF -> 1; else -> 0 }
            hyp["status_r2_low6_vco_band_before_programming"] = v[2] and 0x3F
        }
        pllWriteRaw?.let { w ->
            val ni = w[4] and 0x3F
            val si = w[4] shr 6
            doc["div_num"] = (w[0] and 0xE0) shr 5
            doc["refdiv2"] = (w[0] and 0x10) != 0
            doc["vco_current"] = (w[2] and 0xE0) shr 5
            doc["pw_sdm"] = (w[2] and 0x08) != 0
            doc["nint"] = 4 * ni + si + 13
            doc["sdm"] = w[5] or (w[6] shl 8)
        }
        return linkedMapOf("schema" to SCHEMA, "status_reads" to statusReads, "status_read_raw" to statusRaw,
            "status_read_errors" to statusReadErrors, "pll_writes" to pllWrites, "pll_write_raw" to pllWriteRaw,
            "pll_write_errors" to pllWriteErrors, "vco_current_retry_writes" to vcoRetryWrites, "vco_current_retry_raw" to vcoRetryRaw,
            "decoded" to linkedMapOf("documented" to doc, "hypothesis" to hyp))
    }

    companion object {
        const val SCHEMA = "deltabox.tuner_state/1"
        const val NATIVE_FIELDS = 18
        const val R82XX_CHECK_VAL = 0x69          // librtlsdr: register 0x00 of an R82xx tuner
        const val VCO_POWER_REF = 2               // librtlsdr r82xx_set_pll for the R820T
        val UNOBSERVED = TunerStateObservation(0, null, 0, 0, null, 0, 0, null)

        fun bitrev(b: Int): Int { var x = b and 0xFF; var r = 0; repeat(8) { r = (r shl 1) or (x and 1); x = x shr 1 }; return r }

        /** from the native layout (dbx_m21_jni.c): st_reads, st_raw[5], st_read_errors, pllw_writes, pllw_raw[7],
         *  pllw_errors, vco_retry_writes, vco_retry_raw (-1 = none) */
        fun fromNative(o: LongArray, k: Int): TunerStateObservation {
            fun bytes(from: Int, n: Int): List<Int>? = (from until from + n).map { o[it] }.let { l -> if (l.any { it < 0 }) null else l.map { it.toInt() } }
            return TunerStateObservation(o[k], bytes(k + 1, 5), o[k + 6], o[k + 7], bytes(k + 8, 7), o[k + 15], o[k + 16],
                o[k + 17].takeIf { it >= 0 }?.toInt())
        }

        /** per-receiver summary over the retunes (bounded): fine-tune values, adjusted retunes, R2 low-6 by frequency */
        fun summary(rows: List<Triple<Long, Int, TunerStateObservation>>, maxSlots: Int = 100): Map<String, Any?> {
            val obs = rows.filter { it.third.observed }
            val adjusted = obs.filter { r -> r.third.vcoFineTune?.let { it != VCO_POWER_REF } == true }
            val band = obs.mapNotNull { r -> r.third.statusRaw?.let { r.second to (bitrev(it[2]) and 0x3F) } }
                .groupBy({ it.first }, { it.second }).toSortedMap().mapValues { e -> e.value.groupingBy { it }.eachCount().toSortedMap() }
            return linkedMapOf("schema" to SCHEMA, "retunes" to rows.size, "observed" to obs.size,
                "status_read_errors" to rows.sumOf { it.third.statusReadErrors }, "pll_write_errors" to rows.sumOf { it.third.pllWriteErrors },
                "pll_writes_skipped_by_librtlsdr" to obs.count { it.third.pllWriteRaw == null },
                "vco_fine_tune_counts" to obs.mapNotNull { it.third.vcoFineTune }.groupingBy { it }.eachCount().toSortedMap(),
                "div_num_counts" to obs.mapNotNull { it.third.divNum }.groupingBy { it }.eachCount().toSortedMap(),
                "div_num_adjusted_retunes" to mapOf("count" to adjusted.size,
                    "slots" to adjusted.take(maxSlots).map { mapOf("slot" to it.first, "hz" to it.second, "vco_fine_tune" to it.third.vcoFineTune) },
                    "truncated" to (adjusted.size > maxSlots)),
                "hypothesis_r2_low6_before_programming_by_hz" to band,
                "note" to "raw bytes per retune are in the timeline rows (tuner_state); 'documented' follows librtlsdr's code, " +
                    "'hypothesis' fields are inferences only")
        }
    }
}

data class InstrumentedRetune(val r: RetuneResult, val ctrl: CtrlSummary)

/** An M2.1 receiver: one documented clock for every timestamp, and an instrumented retune. */
interface M21Receiver : ReceiverDriver {
    /** the clock of every timestamp this receiver reports (stream statistics, retune request/ack) */
    val clockDomain: String
    fun clockNs(): Long
    fun retuneInstrumented(centerHz: Int): InstrumentedRetune
}

/** JNI surface of the M2.1 additions to libdeltabox_m1 (dbx_m21_jni.c). */
object NativeM21 {
    @JvmStatic external fun nativeClockNs(): Long
    @JvmStatic external fun nativeClockDomain(): String
    @JvmStatic external fun nativeRetuneInstrumented(h: Long, freqHz: Int, out: LongArray): Int
    @JvmStatic external fun nativeRetuneFields(): Int

    fun load() {
        NativeRtlSdr.load()
        check(nativeRetuneFields() == 13 + CtrlSummary.EDGES_MS.size + 1 + PllObservation.NATIVE_FIELDS + TunerStateObservation.NATIVE_FIELDS) {
            "native retune layout differs" }
    }
}

class NativeM21Receiver(private val d: NativeReceiverDriver) : M21Receiver, ReceiverDriver by d {
    override val clockDomain: String = NativeM21.nativeClockDomain()
    override fun clockNs(): Long = NativeM21.nativeClockNs()

    override fun retuneInstrumented(centerHz: Int): InstrumentedRetune {
        val o = LongArray(NativeM21.nativeRetuneFields())
        NativeM21.nativeRetuneInstrumented(d.handle, centerHz, o)
        val h = 13 + CtrlSummary.EDGES_MS.size + 1
        return InstrumentedRetune(RetuneResult(o[0].toInt(), o[1], o[2], o[3], o[4], o[5], o[6], o[7]),
            CtrlSummary(o[8], o[9], o[10], o[11], o[12], (13 until h).map { o[it] }, PllObservation.fromNative(o, h),
                TunerStateObservation.fromNative(o, h + PllObservation.NATIVE_FIELDS)))
    }
}

/** JNI surface of the native DSP (dbx_dsp_jni.c); in the app library, or a host build for tests ([loadFrom]). */
object NativeDsp {
    @Volatile private var loaded = false

    fun load() { if (!loaded) { NativeRtlSdr.load(); loaded = true } }
    /** host tests: a desktop build of dbx_dsp.c + dbx_dsp_jni.c */
    fun loadFrom(path: String) { if (!loaded) { System.load(path); loaded = true } }
    val isLoaded: Boolean get() = loaded

    @JvmStatic external fun nativeVersion(): String
    @JvmStatic external fun nativeMaxChunk(): Int
    @JvmStatic external fun nativeMonNew(rate: Int, windowSamples: Int, fft: Int): Long
    @JvmStatic external fun nativeMonFeed(h: Long, data: ByteArray, off: Int, len: Int, pos: Long, out: DoubleArray): Int
    @JvmStatic external fun nativeMonCounters(h: Long, out: LongArray)
    @JvmStatic external fun nativeMonFree(h: Long)
    @JvmStatic external fun nativeFmNew(inRate: Int, d1: Int, d2: Int, channelHz: Double, deviationHz: Double, deemphasisUs: Double,
                                        audioHz: Double): Long
    @JvmStatic external fun nativeFmProcess(h: Long, data: ByteArray, off: Int, len: Int, out: FloatArray, outOff: Int): Int
    @JvmStatic external fun nativeFmSilence(h: Long, bytes: Long, out: FloatArray, outOff: Int, maxOut: Int): Int
    @JvmStatic external fun nativeFmReset(h: Long)
    @JvmStatic external fun nativeFmCounters(h: Long, out: LongArray)
    @JvmStatic external fun nativeFmFree(h: Long)
    @JvmStatic external fun nativeBenchmark(rate: Int, seconds: Double, chunk: Int, capMs: Int, out: DoubleArray): Int
    /** M4: voice-activity features of [n] samples (dbx_vad_features); out: 9 doubles */
    @JvmStatic external fun nativeVad(data: FloatArray, n: Int, rate: Int, out: DoubleArray): Int
    /** M3: [nMonitors] monitors ([window]-sample windows) + one FM demodulator concurrently; out: 2 * 4 + 2 doubles */
    @JvmStatic external fun nativeBenchmarkN(rate: Int, seconds: Double, chunk: Int, capMs: Int, nMonitors: Int, window: Int,
                                             out: DoubleArray): Int
    /** Phase 3: [nMonitors] monitors + [nFm] FM demodulators concurrently (nMonitors + nFm <= 4); out: 2 * 4 + 2 doubles */
    @JvmStatic external fun nativeBenchmarkNM(rate: Int, seconds: Double, chunk: Int, capMs: Int, nMonitors: Int, nFm: Int,
                                              window: Int, out: DoubleArray): Int
}
