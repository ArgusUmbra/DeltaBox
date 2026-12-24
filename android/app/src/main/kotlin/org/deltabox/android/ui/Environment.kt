package org.deltabox.android.ui

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import android.os.SystemClock

/**
 * 010Q: the phone's thermal and power state during a session, as Android reports it to an app: the thermal status at
 * start and every change, and every [periodMs] the thermal headroom and the battery (level, plug, voltage, current).
 * Bounded; diagnostic only (no criterion uses it).  Times are CLOCK_BOOTTIME (elapsedRealtimeNanos), the clock of the
 * stream statistics.  Cooling-device states and the under-voltage / over-current mitigations of 010P are not visible
 * to an app: they remain in logcat.
 */
class EnvironmentRecorder(private val ctx: Context, private val periodMs: Long = 5_000, private val maxRows: Int = 1_500,
                          private val diagnostics: org.deltabox.android.record.BesDiagnostics? = null) {
    private val pm = ctx.getSystemService(PowerManager::class.java)
    private val bm = ctx.getSystemService(BatteryManager::class.java)
    private val changes = ArrayList<Map<String, Any?>>()
    private val samples = ArrayList<Map<String, Any?>>()
    @Volatile private var running = true
    @Volatile private var receiptOnly = false
    private val listener = PowerManager.OnThermalStatusChangedListener { s ->
        synchronized(changes) { if (changes.size < maxRows && !receiptOnly) changes += mapOf("t_ns" to SystemClock.elapsedRealtimeNanos(), "status" to s) }
    }
    private val sampler = Thread({
        while (running) {
            if (receiptOnly) sampleDiagnostics() else sample()
            try { Thread.sleep(periodMs) } catch (_: InterruptedException) { break }
        }
    }, "dbx-environment").apply { isDaemon = true; priority = Thread.MIN_PRIORITY }
    private val startStatus = pm?.currentThermalStatus

    fun start(): EnvironmentRecorder {
        runCatching { pm?.addThermalStatusListener(ctx.mainExecutor, listener) }
        sampler.start()
        return this
    }

    private var rssAt = -1L

    fun sampleDiagnostics() {
        if (diagnostics == null) return
        runCatching {
            val b = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            recordDiagnostics(SystemClock.elapsedRealtimeNanos(), b, pm?.currentThermalStatus)
        }
    }

    @Synchronized private fun recordDiagnostics(ns: Long, b: Intent?, thermal: Int?) {
        val p = diagnostics ?: return
        val due = rssAt < 0 || ns - rssAt >= 60_000_000_000L
        val rss = if (!due) null else runCatching {
            rssAt = ns
            java.io.File("/proc/self/status").useLines { lines ->
                lines.first { it.startsWith("VmRSS:") }.substringAfter(':').trim().substringBefore(' ').toLong() * 1024
            }
        }.getOrNull()
        p.sample(ns, runCatching { android.os.Debug.getNativeHeapAllocatedSize() }.getOrNull(), rss, due,
            b?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)?.takeIf { it in 0..100 },
            b?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE)?.takeUnless { it == Int.MIN_VALUE }, thermal)
    }

    private fun sample() {
        val b = runCatching { ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)) }.getOrNull()
        val row = linkedMapOf<String, Any?>("t_ns" to SystemClock.elapsedRealtimeNanos(),
            "thermal_status" to pm?.currentThermalStatus,
            "thermal_headroom_10s" to (if (Build.VERSION.SDK_INT >= 30) pm?.getThermalHeadroom(10)?.takeIf { it.isFinite() }?.toDouble() else null),
            "battery_level_pct" to b?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1), "plugged" to b?.getIntExtra(BatteryManager.EXTRA_PLUGGED, -1),
            "battery_voltage_mv" to b?.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1),
            "battery_temp_decic" to b?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -1),
            "battery_current_ua" to bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW))
        runCatching { recordDiagnostics(row.getValue("t_ns") as Long, b, row["thermal_status"] as? Int) }
        synchronized(samples) { if (samples.size < maxRows) samples += row }
    }

    fun stopSampler() {
        running = false
        sampler.interrupt()
        runCatching { sampler.join(1_000) }
        runCatching { pm?.removeThermalStatusListener(listener) }
    }

    /** Freeze the manifest section. BES continues sampling only into the private receipt. */
    fun finish(): Map<String, Any?> {
        if (diagnostics == null) stopSampler() else receiptOnly = true
        sample()
        return linkedMapOf("source" to "Android PowerManager / BatteryManager (app-visible only); diagnostic, not a criterion",
            "clock" to "CLOCK_BOOTTIME (SystemClock.elapsedRealtimeNanos)", "period_ms" to periodMs,
            "thermal_status_scale" to "0 NONE, 1 LIGHT, 2 MODERATE, 3 SEVERE, 4 CRITICAL, 5 EMERGENCY, 6 SHUTDOWN",
            "thermal_status_at_start" to startStatus, "thermal_status_changes" to synchronized(changes) { changes.toList() },
            "samples" to synchronized(samples) { samples.toList() },
            "not_visible" to "cooling-device states, CPU frequency caps and battery under-voltage / over-current mitigations (logcat only)")
    }
}
