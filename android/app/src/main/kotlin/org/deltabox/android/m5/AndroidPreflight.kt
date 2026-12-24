package org.deltabox.android.m5

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.PowerManager
import org.deltabox.android.ui.SessionHub
import org.deltabox.android.usb.Readiness

/**
 * Gathers a [DeviceSnapshot] on the phone.  Read-only: it opens no receiver, writes nothing, and reads the chosen
 * storage's capacity without creating files.  USB health and DSP throughput come from the last sealed session's
 * manifest ([SessionHub.lastResult]); without one they are NOT_MEASURED.
 */
object AndroidPreflight {
    /** documented inventory (010X section 4): D1 and the retired D2 share 00000001; D3 carries DEMO0002 */
    val INVENTORY = mapOf("00000001" to listOf("D1", "D2 (retired)"), "DEMO0002" to listOf("D3"))
    val EXPECTED_RECEIVERS = setOf("D1", "D3")

    fun snapshot(ctx: Context): DeviceSnapshot {
        val a = SessionHub.registry.assess()
        val serials = if (a.attached.size == 2) a.attached.map { it.info.serial } else emptyList()
        val free = runCatching { SessionHub.storage?.capacity()?.stat?.availableBytes?.let { it / 1e6 } }.getOrNull()
        val bat = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = bat?.let { i ->
            val l = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1); val s = i.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
            if (l >= 0 && s > 0) 100 * l / s else null
        }
        val charging = bat?.getIntExtra(BatteryManager.EXTRA_STATUS, -1)?.let {
            it == BatteryManager.BATTERY_STATUS_CHARGING || it == BatteryManager.BATTERY_STATUS_FULL
        }
        val thermal = runCatching { (ctx.getSystemService(Context.POWER_SERVICE) as PowerManager).currentThermalStatus }.getOrNull()
        val m = SessionHub.lastResult
        fun path(vararg k: String): Any? = k.fold(m as Any?) { o, key -> (o as? Map<*, *>)?.get(key) }
        val late = listOf("RX-A", "RX-B").mapNotNull { (path("receivers", it, "delivery_timing", "late_total") as? Number)?.toInt() }
        val gap = listOf("RX-A", "RX-B").mapNotNull { (path("receivers", it, "delivery_timing", "per_second_max_gap_ms_max") as? Number)?.toDouble() }
        val drops = listOf("RX-A", "RX-B").mapNotNull { (path("sweep", it, "monitor_input_chunks_dropped") as? Number)?.toInt() }
        val xr = listOfNotNull(path("dsp", "throughput_preflight", "monitor_x_realtime") as? Number,
            path("dsp", "throughput_preflight", "fm_x_realtime") as? Number).map { it.toDouble() }
        return DeviceSnapshot(serials, a.readiness == Readiness.READY, INVENTORY, EXPECTED_RECEIVERS, free, level, charging, thermal,
            if (late.size == 2) late.sum() else null, if (drops.size == 2) drops.sum() else null, gap.maxOrNull(), xr.minOrNull())
    }
}
