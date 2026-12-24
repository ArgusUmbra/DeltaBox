package org.deltabox.android.record

import java.io.File
import java.io.FileOutputStream
import java.io.FilterInputStream
import java.io.InputStream

fun interface BesClock { operator fun invoke(): Long }

/** One session. Only the coordinator writes stage counters. The environment sampler
 * writes fixed width rows. Neither the rows nor the receipt are acceptance inputs. */
class BesDiagnostics(private val capacity: Int = 2048, val clock: BesClock = BesClock(System::nanoTime)) {
    enum class Stage { STREAM, BLOCK_READ, LINE_DECODE, JSON_PARSE, AGGREGATE, DUAL_BUILD,
        DUAL_SERIALIZE, BES, R1, OUTPUT, SHA256, HASH_READ, REHASH, SYNC, MANIFEST, SEAL, REGISTRY }
    private val stages = Array(Stage.values().size) { LongArray(5) }
    private val rows = Array(capacity) { LongArray(COLUMNS.size) }
    private val peaks = Array(2) { LongArray(COLUMNS.size) { MISSING } }
    private val peakAt = Array(2) { LongArray(COLUMNS.size) { MISSING } }
    private val failures = IntArray(COLUMNS.size)
    private var count = 0
    private var overflow = 0
    private var missed = 0L
    private var last = -1L
    @Volatile var finalizing = false
    @Volatile var queues: (() -> IntArray)? = null
    @Volatile var latestA: org.deltabox.android.stream.StreamStats? = null
    @Volatile var latestB: org.deltabox.android.stream.StreamStats? = null
    private val boundaries = linkedMapOf("session_start" to clock())
    var samplerAvailable = false
    var registryResult: String? = null
    var seal: String? = null
    var complete = false

    fun mark(name: String) { boundaries[name] = clock() }

    fun add(stage: Stage, start: Long, bytes: Long = 0) {
        val stop = clock()
        val r = stages[stage.ordinal]
        if (r[0] == 0L) r[3] = start
        r[0]++
        r[1] += stop - start
        r[2] += bytes
        r[4] = stop
    }

    inline fun <T> measure(stage: Stage, bytes: Long = 0, task: () -> T): T {
        val start = clock()
        return try { task() } finally { add(stage, start, bytes) }
    }

    fun reading(input: InputStream) = object : FilterInputStream(input) {
        override fun read(b: ByteArray, off: Int, len: Int): Int {
            val start = clock()
            val n = super.read(b, off, len)
            add(Stage.BLOCK_READ, start, maxOf(n, 0).toLong())
            return n
        }
    }

    @Synchronized
    fun sample(ns: Long, native: Long?, rss: Long?, rssDue: Boolean, battery: Int?, temp: Int?, thermal: Int?) {
        val phase = if (finalizing) 1 else 0
        if (last >= 0) missed += maxOf(0L, (ns - last) / 5_000_000_000L - 1)
        last = ns
        val row = if (count < capacity) rows[count++] else { overflow++; scratch }
        row.fill(MISSING)
        row[0] = ns
        row[1] = phase.toLong()
        val rt = Runtime.getRuntime()
        row[3] = rt.totalMemory()
        row[2] = (row[3] - rt.freeMemory()).coerceAtLeast(0)
        row[4] = rt.maxMemory()
        row[5] = native ?: MISSING
        row[6] = rss ?: MISSING
        row[7] = battery?.toLong() ?: MISSING
        row[8] = temp?.toLong() ?: MISSING
        row[9] = thermal?.toLong() ?: MISSING
        val q = runCatching { queues?.invoke() }.getOrNull()
        q?.forEachIndexed { i, v -> if (v >= 0) row[10 + i] = v.toLong() }
        if (phase == 0) {
            fun ring(at: Int, s: org.deltabox.android.stream.StreamStats?) {
                if (s == null) return
                val fill = s["bytes_accepted"] - s["bytes_consumed"]
                if (fill in 0L..s["ring_capacity"]) row[at] = fill
                row[at + 1] = s["ring_high_water"]
            }
            ring(18, latestA)
            ring(20, latestB)
        }
        for (i in 2..row.lastIndex) {
            if (row[i] == MISSING) {
                if ((i != 6 || rssDue) && (i < 10 || phase == 0 && queues != null)) failures[i]++
            } else if (row[i] > peaks[phase][i]) {
                peaks[phase][i] = row[i]
                peakAt[phase][i] = ns
            }
        }
    }

    private val scratch = LongArray(COLUMNS.size)
    private fun values(row: LongArray) = row.map { it.takeUnless { v -> v == MISSING } }

    @Synchronized fun summary(id: String) = linkedMapOf(
        "schema" to "deltabox.bes_diagnostics/1", "run_id" to id, "seal_sha256" to seal,
        "registry_result" to registryResult, "application_finalized" to complete, "clock" to "CLOCK_BOOTTIME",
        "boundaries_ns" to boundaries.toMap(), "columns" to COLUMNS,
        "sampler_available" to samplerAvailable, "capacity" to capacity, "target_period_ms" to 5000, "samples" to count, "overflow" to overflow,
        "missed_periods" to missed, "probe_failures" to failures.toList(),
        "phases" to listOf("acquisition", "finalization"),
        "sampled_max" to peaks.map(::values), "sampled_max_at_ns" to peakAt.map(::values),
        "stage_columns" to listOf("calls","inclusive_ns","bytes","first_start_ns","last_end_ns"),
        "stages" to Stage.values().associate { it.name to stages[it.ordinal].toList() },
        "note" to "Nested times overlap. LINE_DECODE includes BLOCK_READ. Queue peaks are sampled except timeline and ring high water. Ring data uses the latest progress snapshot. RSS sampled approximately once per minute."
    )

    /** A private, create-only sidecar. A partial write never appears under the completed name. */
    @Synchronized fun publish(parent: File, id: String) {
        require(id.matches(Regex("[A-Za-z0-9_-]+")))
        val dir = File(parent, "bes_diagnostics")
        check(dir.mkdirs() || dir.isDirectory)
        val dest = File(dir, "$id.json")
        val tmp = File(dir, "$id.partial")
        check(!dest.exists() && tmp.createNewFile())
        FileOutputStream(tmp).use { stream ->
            val writer = stream.bufferedWriter()
            writer.write("{\"summary\":")
            writer.write(Json.write(summary(id)))
            writer.write(",\"rows\":[")
            repeat(count) { i ->
                if (i != 0) writer.write(",")
                writer.write(values(rows[i]).joinToString(prefix = "[", postfix = "]"))
            }
            writer.write("]}")
            writer.flush()
            stream.fd.sync()
        }
        check(tmp.renameTo(dest))
    }

    companion object {
        private const val MISSING = Long.MIN_VALUE
        val COLUMNS = "t_ns phase heap_used_bytes heap_committed_bytes heap_max_bytes native_allocated_bytes rss_bytes battery_pct battery_temp_decic thermal timeline timeline_high monitor_a monitor_b fm_a fm_b vad_a vad_b ring_a_bytes ring_a_high_bytes ring_b_bytes ring_b_high_bytes".split(" ")
        val current = ThreadLocal<BesDiagnostics>()
        inline fun <T> timed(stage: Stage, bytes: Long = 0, task: () -> T): T {
            val p = current.get() ?: return task()
            return p.measure(stage, bytes, task)
        }
    }
}
