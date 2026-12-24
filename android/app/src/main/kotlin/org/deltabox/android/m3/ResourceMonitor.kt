package org.deltabox.android.m3

import org.deltabox.android.m4.BesLimits

/**
 * Pure-JVM protective resource & runtime health monitor for extended and continuous acquisitions.
 *
 * Periodically checks storage free space, JVM heap pressure, Android thermal status, battery level
 * (when unplugged), and protective continuous duration cap. Never modifies or silently truncates
 * scientific evidence: when a protective threshold is breached, it returns a deterministic stop
 * reason so the session performs an ordered, clean shutdown and seals all acquired evidence.
 */
data class ResourceSnapshot(
    val freeBytes: Long?,
    val heapUsedBytes: Long,
    val heapMaxBytes: Long,
    val thermalStatus: Int?,
    val batteryPct: Int?,
    val batteryPlugged: Boolean?,
    val unavailableProbes: List<String> = emptyList(),
    val warning: String?,
    val stopReason: String?,
) {
    val heapFraction: Double
        get() = if (heapMaxBytes > 0L) heapUsedBytes.toDouble() / heapMaxBytes.toDouble() else 0.0
    val heapUsedMb: Int get() = (heapUsedBytes / (1024L * 1024L)).toInt()
    val heapMaxMb: Int get() = (heapMaxBytes / (1024L * 1024L)).toInt()

    fun toMap(): Map<String, Any?> = linkedMapOf(
        "free_bytes" to freeBytes,
        "heap_used_mb" to heapUsedMb,
        "heap_max_mb" to heapMaxMb,
        "heap_fraction" to Math.round(heapFraction * 1000.0) / 1000.0,
        "thermal_status" to thermalStatus,
        "battery_pct" to batteryPct,
        "battery_plugged" to batteryPlugged,
        "unavailable_probes" to unavailableProbes,
        "warning" to warning,
        "stop_reason" to stopReason,
    )
}

class SessionResourceMonitor(
    private val minFreeBytes: Long = BesLimits.RUNTIME_STORAGE_RESERVE_BYTES,
    private val maxHeapFraction: Double = DEFAULT_MAX_HEAP_FRACTION,
    private val hardHeapFraction: Double = DEFAULT_HARD_HEAP_FRACTION,
    private val thermalWarnStatus: Int = THERMAL_MODERATE,
    private val thermalStopStatus: Int = THERMAL_SEVERE,
    private val minUnpluggedBatteryPct: Int = DEFAULT_MIN_UNPLUGGED_BATTERY_PCT,
    private val checkIntervalMs: Long = DEFAULT_CHECK_INTERVAL_MS,
    private val storageMonitored: Boolean = false,
    private val maxConsecutiveStorageProbeFailures: Int = DEFAULT_MAX_STORAGE_PROBE_FAILURES,
    private val freeBytesProbe: () -> Long? = { null },
    private val heapProbe: () -> Pair<Long, Long> = {
        val rt = Runtime.getRuntime()
        (rt.totalMemory() - rt.freeMemory()) to rt.maxMemory()
    },
    private val thermalProbe: () -> Int? = { null },
    private val batteryProbe: () -> Pair<Int, Boolean>? = { null },
) {
    private var lastCheckMs: Long = Long.MIN_VALUE
    private var consecutiveHighHeap: Int = 0
    private var consecutiveStorageProbeFailures: Int = 0
    @Volatile var latest: ResourceSnapshot? = null
        private set
    @Volatile var triggeredStopReason: String? = null
        private set

    /**
     * Evaluates resource probes if [checkIntervalMs] has elapsed since the previous check (or [force] is true).
     * Returns the latest [ResourceSnapshot]; [ResourceSnapshot.stopReason] is non-null when controlled stop is required.
     */
    fun poll(elapsedMs: Long, force: Boolean = false): ResourceSnapshot {
        val prev = latest
        if (!force && prev != null && (elapsedMs - lastCheckMs) < checkIntervalMs) {
            return prev
        }
        lastCheckMs = elapsedMs
        val free = runCatching { freeBytesProbe() }.getOrNull()
        val (used, maxMem) = runCatching { heapProbe() }.getOrDefault(0L to 1L)
        val heapFrac = if (maxMem > 0L) used.toDouble() / maxMem.toDouble() else 0.0
        val thermal = runCatching { thermalProbe() }.getOrNull()
        val bat = runCatching { batteryProbe() }.getOrNull()
        val batPct = bat?.first
        val plugged = bat?.second

        var stop: String? = null
        val warns = ArrayList<String>()
        val unavailable = ArrayList<String>()

        if (free != null) {
            consecutiveStorageProbeFailures = 0
            if (free < minFreeBytes) {
                stop = "protective storage limit: free space ${free / (1024L * 1024L)} MiB < ${minFreeBytes / (1024L * 1024L)} MiB reserve"
            } else if (free < minFreeBytes * 2L) {
                warns += "low storage (${free / (1024L * 1024L)} MiB free)"
            }
        } else {
            unavailable += "storage_free_bytes"
            if (storageMonitored) {
                consecutiveStorageProbeFailures++
                warns += "storage free-space telemetry unavailable ($consecutiveStorageProbeFailures/$maxConsecutiveStorageProbeFailures)"
                if (consecutiveStorageProbeFailures >= maxConsecutiveStorageProbeFailures) {
                    stop = "protective storage limit: free-space telemetry unavailable for $consecutiveStorageProbeFailures consecutive checks"
                }
            }
        }

        if (heapFrac >= hardHeapFraction) {
            consecutiveHighHeap++
            if (stop == null) {
                stop = "protective memory limit: heap %.0f%% >= %.0f%%".format(heapFrac * 100.0, hardHeapFraction * 100.0)
            }
        } else if (heapFrac >= maxHeapFraction) {
            consecutiveHighHeap++
            warns += "high heap pressure (%.0f%%)".format(heapFrac * 100.0)
            if (consecutiveHighHeap >= 2 && stop == null) {
                stop = "protective memory limit: sustained heap %.0f%% >= %.0f%%".format(heapFrac * 100.0, maxHeapFraction * 100.0)
            }
        } else {
            consecutiveHighHeap = 0
        }

        if (thermal != null) {
            if (thermal >= thermalStopStatus && stop == null) {
                stop = "protective thermal limit: Android thermal status $thermal >= $thermalStopStatus (SEVERE)"
            } else if (thermal >= thermalWarnStatus) {
                warns += "elevated thermal status ($thermal)"
            }
        } else {
            unavailable += "thermal_status"
        }

        if (batPct != null && batPct in 0..100 && plugged == false) {
            if (batPct <= minUnpluggedBatteryPct && stop == null) {
                stop = "protective power limit: battery $batPct%% <= $minUnpluggedBatteryPct%% (unplugged)"
            } else if (batPct <= minUnpluggedBatteryPct + 5) {
                warns += "low unplugged battery ($batPct%%)"
            }
        } else if (batPct == null || batPct !in 0..100) {
            unavailable += "battery_status"
        }

        if (stop != null && triggeredStopReason == null) {
            triggeredStopReason = stop
        }
        val snap = ResourceSnapshot(
            freeBytes = free,
            heapUsedBytes = used,
            heapMaxBytes = maxMem,
            thermalStatus = thermal,
            batteryPct = batPct,
            batteryPlugged = plugged,
            unavailableProbes = unavailable,
            warning = warns.takeIf { it.isNotEmpty() }?.joinToString("; "),
            stopReason = stop,
        )
        latest = snap
        return snap
    }

    companion object {
        const val DEFAULT_CHECK_INTERVAL_MS = 5_000L
        const val DEFAULT_MAX_HEAP_FRACTION = 0.88
        const val DEFAULT_HARD_HEAP_FRACTION = 0.94
        const val THERMAL_MODERATE = 2
        const val THERMAL_SEVERE = 3
        const val DEFAULT_MIN_UNPLUGGED_BATTERY_PCT = 10
        const val DEFAULT_MAX_STORAGE_PROBE_FAILURES = 3
    }
}
