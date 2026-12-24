package org.deltabox.android.stream

import java.nio.ByteBuffer

/**
 * One receiver's acquisition counters, exactly as the native stream exports them (dbx_stream.h, enum
 * dbx_stat_index: the order of [FIELDS] must match it; NativeRtlSdr checks the count at load).
 */
class StreamStats(val values: LongArray) {
    init { require(values.size == FIELDS.size) { "stats layout: ${values.size} values, expected ${FIELDS.size}" } }

    operator fun get(name: String): Long = values[INDEX.getValue(name)]
    val state: StreamState get() = StreamState.entries.getOrElse(get("state").toInt()) { StreamState.FAILED }
    val gapHistogram: List<Long> get() = (0 until GAP_BUCKETS).map { values[INDEX.getValue("gap_hist0") + it] }

    fun toMap(): Map<String, Any?> = LinkedHashMap<String, Any?>().apply {
        FIELDS.forEachIndexed { i, f -> if (!f.startsWith("gap_hist")) put(f, this@StreamStats.values[i]) }
        put("state_name", state.name)
        put("callback_interval_histogram_ms", GAP_EDGES_MS.mapIndexed { i, e -> "<=$e" to gapHistogram[i] }.toMap() +
            mapOf(">${GAP_EDGES_MS.last()}" to gapHistogram.last()))
    }

    companion object {
        const val GAP_BUCKETS = 8
        val GAP_EDGES_MS = listOf(5, 10, 20, 30, 50, 100, 1000)
        val FIELDS = listOf(
            "state", "read_async_rc", "callbacks", "bytes_delivered", "bytes_accepted", "bytes_consumed",
            "short_callbacks", "drop_chunks", "drop_bytes", "ring_capacity", "ring_high_water",
            "first_callback_ns", "last_callback_ns", "max_callback_gap_ns", "start_ns", "stop_ns", "drop_events",
            "xfer_completed", "xfer_error", "xfer_timed_out", "xfer_cancelled", "xfer_stall", "xfer_no_device",
            "xfer_overflow", "xfer_other", "xfer_lost", "xfer_lost_bytes_nominal", "submit_failures",
            "last_submit_error", "buf_num", "buf_len",
        ) + (0 until GAP_BUCKETS).map { "gap_hist$it" }
        private val INDEX = FIELDS.withIndex().associate { (i, f) -> f to i }

        fun of(vararg pairs: Pair<String, Long>): StreamStats {
            val v = LongArray(FIELDS.size)
            for ((k, x) in pairs) v[INDEX.getValue(k)] = x
            return StreamStats(v)
        }
    }
}

enum class StreamState { IDLE, RUNNING, STOPPING, STOPPED, LOST, FAILED }

/**
 * Phase 2.2: one bounded late-callback event (> [DeliveryTiming.lateGapMs]), captured on the native callback thread.
 * Note: [tNs] is host USB completion delivery time (CLOCK_BOOTTIME), NOT exact ADC sample arrival or frequency attribution.
 */
data class LateCallbackEvent(
    val tNs: Long,
    val gapNs: Long,
    val atAccepted: Long,
    val atDelivered: Long,
    val ringFillBytes: Long,
)

/**
 * 010Q: one receiver's USB delivery timing, as the native callback measured it (dbx_stream.h, dbx_sec_stat): per
 * second of the stream (from the first callback) the callbacks, the longest and shortest interval, the intervals over
 * [lateGapMs] and the ring fill a callback found; the largest intervals; and (Phase 2.2) bounded late-callback event
 * telemetry with explicit overflow reporting.
 */
class DeliveryTiming(
    val seconds: List<LongArray>,
    val largest: List<LongArray>,
    val lateGapMs: Long,
    val bufLen: Long,
    val rate: Int?,
    val lateEvents: List<LateCallbackEvent> = emptyList(),
    val lateEventsTotal: Long = lateEvents.size.toLong(),
    val lateEventsCapacity: Int = DEFAULT_LATE_EVENTS_CAPACITY,
    val perSecondCapacity: Int = DEFAULT_PER_SECOND_CAPACITY,
    val secMaxIndex: Long = (seconds.size - 1).toLong(),
    val secOverflowCallbacks: Long = 0L,
    val secOverflowLate: Long = 0L,
    val secOverflowMaxGapNs: Long = 0L,
    val secOverflowMaxFillBytes: Long = 0L,
    val diagnosticWindows: List<Map<String, Any?>> = emptyList(),
) {
    fun toMap(role: String? = null): Map<String, Any?> {
        fun ms(ns: Long) = Math.round(ns / 1e3) / 1e3
        val nominal = rate?.takeIf { it > 0 }?.let { bufLen * 1000.0 / (2.0 * it) }
        val maxPerSec = seconds.map { it[1] }.filter { it > 0 }.sorted()
        val overflow = lateEventsTotal > lateEvents.size.toLong()
        val secOverflow = secOverflowCallbacks > 0L
        return linkedMapOf("schema" to DELIVERY_TIMING_SCHEMA,
            "source" to "native callback thread (dbx_stream.c timing_note); diagnostic and Level 2/4 telemetry",
            "clock" to "CLOCK_BOOTTIME", "nominal_interval_ms" to nominal, "late_threshold_ms" to lateGapMs,
            "seconds" to seconds.size, "per_second_capacity" to perSecondCapacity,
            "per_second_folding" to "NONE_EXPLICIT_OVERFLOW",
            "callback_diagnostics" to mapOf(
                "schema" to "deltabox.callback_windows/1", "cause" to "UNKNOWN",
                "basis" to "Host callback delivery only. Transfer and ring loss are accounted separately.",
                "columns" to "sequence entry_ns post_ring_ns thread_id delivered_before accepted_before ring_before length last_submit_start_ns last_submit_end_ns last_submit_rc".split(" "),
                "control_columns" to "request_ns ack_ns hz transfers longest_start_ns longest_duration_ns ordinal direction_bit rc".split(" "),
                "control_basis" to "First retune published after trigger. Check time overlap before attribution.",
                "capacity" to lateEventsCapacity, "observed" to lateEventsTotal,
                "overflow_count" to maxOf(0L, lateEventsTotal - lateEventsCapacity),
                "unavailable_count" to (lateEvents.size - diagnosticWindows.size),
                "windows" to diagnosticWindows),
            "per_second_overflow" to linkedMapOf(
                "overflow" to secOverflow,
                "capacity" to perSecondCapacity,
                "max_second_index" to secMaxIndex,
                "callbacks" to secOverflowCallbacks,
                "late" to secOverflowLate,
                "max_gap_ms" to ms(secOverflowMaxGapNs),
                "max_ring_fill_bytes" to secOverflowMaxFillBytes,
            ),
            "late_total" to (seconds.sumOf { it[3] } + secOverflowLate),
            "late_seconds" to seconds.withIndex().filter { it.value[3] > 0 }.map { it.index },
            "per_second_max_gap_ms_p50" to maxPerSec.getOrNull(maxPerSec.size / 2)?.let(::ms),
            "per_second_max_gap_ms_max" to maxPerSec.lastOrNull()?.let(::ms),
            "per_second" to linkedMapOf("columns" to listOf("callbacks", "max_gap_ms", "min_gap_ms", "late", "max_ring_fill_bytes"),
                "rows" to seconds.map { listOf(it[0], ms(it[1]), ms(it[2]), it[3], it[4]) }),
            "largest" to largest.map { linkedMapOf("t_ns" to it[0], "gap_ms" to ms(it[1]), "bytes_delivered_before" to it[2],
                "ring_fill_bytes" to it[3]) },
            "late_callback_events" to linkedMapOf(
                "schema" to LATE_EVENTS_SCHEMA,
                "receiver_role" to role,
                "threshold_ms" to lateGapMs,
                "capacity" to lateEventsCapacity,
                "total_observed" to lateEventsTotal,
                "recorded" to lateEvents.size,
                "overflow" to overflow,
                "overflow_count" to maxOf(0L, lateEventsTotal - lateEvents.size.toLong()),
                "attribution_note" to "Callback timestamps reflect host USB completion delivery, not exact ADC sample arrival or frequency attribution.",
                "events" to lateEvents.map { ev ->
                    linkedMapOf(
                        "receiver_role" to role,
                        "t_callback_ns" to ev.tNs,
                        "gap_ms" to ms(ev.gapNs),
                        "gap_ns" to ev.gapNs,
                        "accepted_byte_index" to ev.atAccepted,
                        "delivered_byte_index" to ev.atDelivered,
                        "ring_fill_bytes" to ev.ringFillBytes,
                    )
                },
            ))
    }

    companion object {
        const val DELIVERY_TIMING_SCHEMA = "deltabox.delivery_timing/2"
        const val LATE_EVENTS_SCHEMA = "deltabox.late_callback_events/1"
        const val DEFAULT_LATE_EVENTS_CAPACITY = 64
        const val LATE_EVENT_FIELDS = 5
        const val DEFAULT_PER_SECOND_CAPACITY = 7500
        const val SEC_OVERFLOW_FIELDS = 6
    }
}

/** A chunk the bounded ring dropped: [atAccepted] is where the gap lies in the recorded (accepted) byte stream. */
data class DropEvent(val atAccepted: Long, val atDelivered: Long, val bytes: Long, val tNs: Long)

data class ConfigReadback(
    val sampleRate: Long, val centerHz: Long, val gainTenthDb: Long, val tunerType: Long, val rtlXtal: Long,
    val tunerXtal: Long, val returnCodes: Map<String, Long>,
) {
    fun toMap(): Map<String, Any?> = mapOf("sample_rate" to sampleRate, "center_hz" to centerHz,
        "tuner_gain_tenth_db" to gainTenthDb, "tuner_type" to tunerType, "rtl_xtal_hz" to rtlXtal,
        "tuner_xtal_hz" to tunerXtal, "return_codes" to returnCodes)
}

/** One opened receiver.  Implementations: [NativeReceiverDriver] (librtlsdr) and test fakes. */
interface ReceiverDriver {
    fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback
    fun start(bufNum: Int, bufLen: Int)
    /** copies available bytes into [dst] (position 0..limit); waits up to [timeoutMs]; returns the count */
    fun read(dst: ByteBuffer, timeoutMs: Int): Int
    fun stats(): StreamStats
    fun dropEvents(): List<DropEvent>
    /** cancel and join; false when the stream thread did not exit (the device must then not be closed) */
    fun stop(timeoutMs: Int): Boolean
    /** false when closing was refused because the stream thread may still use the device */
    fun close(): Boolean
    /** 010Q: per-second delivery timing, when the driver measures it */
    fun deliveryTiming(rate: Int? = null): DeliveryTiming? = null
    /** M2: retune while streaming; M1 drivers do not support it */
    fun retune(centerHz: Int): RetuneResult = throw UnsupportedOperationException("retune not supported by this driver")
}

/** One hardware retune: return code, phone-clock times, and positions in the accepted (recorded) and delivered streams. */
data class RetuneResult(val rc: Int, val tRequestNs: Long, val tAckNs: Long, val acceptedAtRequest: Long, val acceptedAtAck: Long,
                        val deliveredAtRequest: Long, val deliveredAtAck: Long, val readbackHz: Long) {
    val ok: Boolean get() = rc == 0
}

class DriverException(message: String, val code: Long) : Exception(message)

/** JNI surface of libdeltabox_m1 (dbx_jni.c). */
object NativeRtlSdr {
    @Volatile private var loaded = false

    fun load() {
        if (loaded) return
        System.loadLibrary("deltabox_m1")
        check(nativeStatCount() == StreamStats.FIELDS.size) { "native stats layout differs from StreamStats.FIELDS" }
        loaded = true
    }

    @JvmStatic external fun nativeBuildInfo(): String
    @JvmStatic external fun nativeOpen(fd: Int, ringBytes: Long, err: LongArray): Long
    @JvmStatic external fun nativeConfigure(h: Long, rate: Int, freqHz: Int, gainTenthDb: Int, out: LongArray): Int
    @JvmStatic external fun nativeStart(h: Long, bufNum: Int, bufLen: Int): Int
    @JvmStatic external fun nativeRead(h: Long, buf: ByteBuffer, timeoutMs: Int): Int
    @JvmStatic external fun nativeStats(h: Long, out: LongArray)
    @JvmStatic external fun nativeStatCount(): Int
    @JvmStatic external fun nativeEvents(h: Long, out: LongArray): Int
    @JvmStatic external fun nativeStop(h: Long, timeoutMs: Int): Int
    @JvmStatic external fun nativeClose(h: Long): Int
    @JvmStatic external fun nativeRetune(h: Long, freqHz: Int, out: LongArray): Int
    @JvmStatic external fun nativeTimingLayout(out: LongArray)
    @JvmStatic external fun nativeSeconds(h: Long, out: LongArray): Int
    @JvmStatic external fun nativeSecondsOverflow(h: Long, out: LongArray)
    @JvmStatic external fun nativeTopGaps(h: Long, out: LongArray): Int
    @JvmStatic external fun nativeWindow(h: Long, index: Int, out: LongArray): Int
    @JvmStatic external fun nativeLateEvents(h: Long, out: LongArray, meta: LongArray): Int

    /** [seconds slots, fields per second, largest intervals, fields per interval, late threshold ms] */
    val timingLayout: LongArray by lazy { LongArray(5).also { nativeTimingLayout(it) } }
}

class NativeReceiverDriver private constructor(private val h: Long) : ReceiverDriver {
    /** true once the native handle is freed; afterwards nothing reaches native code */
    @Volatile var closed = false; private set
    private fun live() = check(!closed) { "receiver driver already closed" }
    /** the native handle, for the M2.1 bridge (m21.NativeM21); valid only while not closed */
    internal val handle: Long get() { live(); return h }

    override fun configure(rate: Int, centerHz: Int, gainTenthDb: Int): ConfigReadback {
        live()
        val o = LongArray(12)
        val r = NativeRtlSdr.nativeConfigure(h, rate, centerHz, gainTenthDb, o)
        val names = listOf("set_sample_rate", "set_center_freq", "set_tuner_gain_mode", "set_tuner_gain", "set_agc_mode",
                           "reset_buffer")
        val rb = ConfigReadback(o[0], o[1], o[2], o[3], o[4], o[5], names.mapIndexed { i, n -> n to o[6 + i] }.toMap())
        if (r != 0) throw DriverException("configuration failed at ${names[-r - 1]} (rc ${o[5 - r]}): $rb", r.toLong())
        return rb
    }

    override fun start(bufNum: Int, bufLen: Int) {
        live()
        val r = NativeRtlSdr.nativeStart(h, bufNum, bufLen)
        if (r != 0) throw DriverException("stream start failed ($r)", r.toLong())
    }

    override fun read(dst: ByteBuffer, timeoutMs: Int): Int {
        live()
        require(dst.isDirect && dst.position() == 0)
        val n = NativeRtlSdr.nativeRead(h, dst, timeoutMs)
        if (n < 0) throw DriverException("read failed ($n)", n.toLong())
        dst.limit(n)
        return n
    }

    override fun stats() = live().let { StreamStats(LongArray(StreamStats.FIELDS.size).also { NativeRtlSdr.nativeStats(h, it) }) }

    override fun dropEvents(): List<DropEvent> {
        live()
        val o = LongArray(4 * 256)
        val n = NativeRtlSdr.nativeEvents(h, o)
        return (0 until n).map { DropEvent(o[4 * it], o[4 * it + 1], o[4 * it + 2], o[4 * it + 3]) }
    }

    override fun stop(timeoutMs: Int) = closed || NativeRtlSdr.nativeStop(h, timeoutMs) == 0

    override fun deliveryTiming(rate: Int?): DeliveryTiming {
        live()
        val (slots, sf, top, gf, late) = NativeRtlSdr.timingLayout.map { it.toInt() }
        val s = LongArray(slots * sf); val n = NativeRtlSdr.nativeSeconds(h, s)
        val ov = LongArray(DeliveryTiming.SEC_OVERFLOW_FIELDS)
        NativeRtlSdr.nativeSecondsOverflow(h, ov)
        val g = LongArray(top * gf); val t = NativeRtlSdr.nativeTopGaps(h, g)
        val leCap = DeliveryTiming.DEFAULT_LATE_EVENTS_CAPACITY
        val leBuf = LongArray(leCap * DeliveryTiming.LATE_EVENT_FIELDS)
        val leMeta = LongArray(2)
        val leN = NativeRtlSdr.nativeLateEvents(h, leBuf, leMeta).coerceIn(0, leCap)
        val leList = (0 until leN).map { i ->
            val o = i * DeliveryTiming.LATE_EVENT_FIELDS
            LateCallbackEvent(leBuf[o], leBuf[o + 1], leBuf[o + 2], leBuf[o + 3], leBuf[o + 4])
        }
        val leTotal = maxOf(leMeta[0], leN.toLong())
        val leReportedCap = if (leMeta[1] > 0) leMeta[1].toInt() else leCap
        val reportedSecCap = if (ov[0] > 0) ov[0].toInt() else slots
        return DeliveryTiming(
            seconds = (0 until maxOf(n, 0)).map { s.copyOfRange(it * sf, (it + 1) * sf) },
            largest = (0 until maxOf(t, 0)).map { g.copyOfRange(it * gf, (it + 1) * gf) },
            lateGapMs = late.toLong(),
            bufLen = stats()["buf_len"],
            rate = rate,
            lateEvents = leList,
            lateEventsTotal = leTotal,
            lateEventsCapacity = leReportedCap,
            perSecondCapacity = reportedSecCap,
            secMaxIndex = ov[1],
            secOverflowCallbacks = ov[2],
            secOverflowLate = ov[3],
            secOverflowMaxGapNs = ov[4],
            secOverflowMaxFillBytes = ov[5],
            diagnosticWindows = (0 until leN).mapNotNull { i ->
                runCatching {
                    val data = LongArray(17 * 11 + 9)
                    if (NativeRtlSdr.nativeWindow(h, i, data) != 0) return@runCatching null
                    val rows = (0..16).map { j ->
                        if (data[j * 11] == 0L) null else data.slice(j * 11 until (j + 1) * 11)
                    }
                    mapOf("trigger" to i, "trigger_row" to 8, "rows" to rows,
                        "missing_rows" to rows.count { it == null },
                        "control" to if (data[187] == 0L) null else data.slice(187..195))
                }.getOrNull()
            },
        )
    }

    override fun retune(centerHz: Int): RetuneResult {
        live()
        val o = LongArray(8)
        NativeRtlSdr.nativeRetune(h, centerHz, o)
        return RetuneResult(o[0].toInt(), o[1], o[2], o[3], o[4], o[5], o[6], o[7])
    }

    override fun close(): Boolean {
        if (closed) return true
        closed = NativeRtlSdr.nativeClose(h) == 0
        return closed
    }

    companion object {
        /** [fd] from UsbDeviceConnection.getFileDescriptor(); the connection stays owned (and closed) by the caller */
        fun open(fd: Int, ringBytes: Long): NativeReceiverDriver {
            NativeRtlSdr.load()
            val err = LongArray(2)
            val h = NativeRtlSdr.nativeOpen(fd, ringBytes, err)        // 0 = failure (a tagged handle may be negative)
            if (h == 0L) throw DriverException(
                if (err[1] != 0L) "libusb could not use the USB fd (libusb error ${err[1]})" else "rtlsdr_open failed (${err[0]})",
                err[0])
            return NativeReceiverDriver(h)
        }
    }
}
