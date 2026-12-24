package org.deltabox.android.usb

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbManager
import android.os.Build

/** UsbManager adapter: feeds [ReceiverRegistry] from enumeration and the attach / detach / permission broadcasts. */
class AndroidUsb(private val ctx: Context, val registry: ReceiverRegistry, private val onChange: (String?) -> Unit) {
    private val mgr: UsbManager? = ctx.getSystemService(UsbManager::class.java)

    fun hostSupported(): Boolean = ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_USB_HOST) && mgr != null

    private fun info(d: UsbDevice): UsbDeviceInfo {
        val serial = try { if (mgr?.hasPermission(d) == true) d.serialNumber?.takeIf { it.isNotEmpty() } else null } catch (e: SecurityException) { null }
        return UsbDeviceInfo(d.deviceName, d.deviceId, d.vendorId, d.productId, serial,
                             runCatching { d.manufacturerName }.getOrNull(), runCatching { d.productName }.getOrNull())
    }

    private fun infoFor(r: Receiver): UsbDeviceInfo? =
        devices().firstOrNull { it.deviceName == r.id.deviceName && it.deviceId == r.id.deviceId }?.let(::info)

    fun devices(): List<UsbDevice> = mgr?.deviceList?.values?.toList().orEmpty()
    fun otherDeviceCount(): Int = devices().count { !RtlSdrIds.isRtlSdr(info(it)) }

    /** UsbManager.hasPermission for the device attached NOW under this receiver's path and id (null: not attached) */
    private fun truth(r: Receiver): Boolean? {
        val m = mgr ?: return null
        return devices().firstOrNull { it.deviceName == r.id.deviceName && it.deviceId == r.id.deviceId }?.let(m::hasPermission)
    }

    fun scan() {
        val m = mgr ?: return
        val now = devices()
        registry.onScan(now.map(::info)) { d -> now.firstOrNull { it.deviceName == d.deviceName && it.deviceId == d.deviceId }?.let(m::hasPermission) == true }
        onChange(null)
    }

    private fun device(key: String): UsbDevice? {
        val r = registry.receiver(key) ?: return null
        return devices().firstOrNull { it.deviceName == r.id.deviceName && it.deviceId == r.id.deviceId }
    }

    private val requestCodes = java.util.concurrent.atomic.AtomicInteger(0)
    /** "grant all": the keys asked in this run; it stops at the first receiver that did not end GRANTED */
    private var chain: MutableList<String>? = null

    /**
     * One request for ONE attached device.  Android shows one USB permission dialog at a time, so a request while another
     * receiver's is outstanding is refused with a reason instead of being dropped.  Each request has its own one-shot
     * PendingIntent (unique request code) carrying the device's session key and attachment generation, so its answer can
     * never be applied to another device or to a later attachment at the same path.  Returns null when the request was made.
     */
    fun requestPermission(key: String): String? {
        val m = mgr ?: return "no USB host"
        val d = device(key) ?: return "receiver not attached"
        registry.pendingRequest()?.let { p -> if (p != key) return "another receiver's permission dialog is open; answer it first" }
        if (m.hasPermission(d)) { registry.reconcile(::truth, ::infoFor); onChange(null); return null }   // already granted: nothing to ask
        val seq = registry.onPermissionRequested(key) ?: return "receiver not requestable"
        val i = Intent(ACTION_PERMISSION).setPackage(ctx.packageName).putExtra(EXTRA_KEY, key).putExtra(EXTRA_SEQ, seq)
        val flags = PendingIntent.FLAG_ONE_SHOT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
        m.requestPermission(d, PendingIntent.getBroadcast(ctx, requestCodes.incrementAndGet(), i, flags))
        onChange(null)
        return null
    }

    /** ask every attached receiver lacking permission, one dialog at a time (the next after the previous resolved) */
    fun grantAll(): String? {
        chain = ArrayList()
        return chainStep()
    }

    private fun chainStep(): String? {
        val c = chain ?: return null
        repeat(4) {                                                     // bounded: at most one dialog is raised per step
            val failed = c.mapNotNull(registry::receiver).firstOrNull { it.link == Link.ATTACHED && it.permission != Permission.GRANTED &&
                                                                          it.permission != Permission.PENDING }
            if (failed != null) { chain = null; return "grant all stopped: ${failed.id.deviceName} ${failed.permission}" }
            val next = registry.nextToRequest() ?: run { if (registry.pendingRequest() == null) chain = null; return null }
            c += next
            requestPermission(next)?.let { chain = null; return it }
            if (registry.receiver(next)?.permission == Permission.PENDING) return null   // its dialog is up; continue on resume
        }
        chain = null
        return "grant all stopped: no progress"
    }

    /** the activity resumed: any dialog has closed; re-check every receiver, then continue a "grant all" */
    fun onResumed(): String? {
        val m = mgr ?: return null
        registry.onPermissionDialogClosed(
            { name -> devices().firstOrNull { it.deviceName == name }?.let(m::hasPermission) == true },
            ::infoFor,
        )
        registry.reconcile(::truth, ::infoFor)
        val r = chainStep()
        onChange(null)
        return r
    }

    /** opens the device for librtlsdr; the caller closes the connection after the driver is closed */
    fun open(key: String): UsbDeviceConnection {
        val m = mgr ?: error("no USB host")
        val d = device(key) ?: error("receiver $key is not attached")
        check(m.hasPermission(d)) { "no permission for $key" }
        return m.openDevice(d) ?: error("openDevice failed for ${d.deviceName}")
    }

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context, intent: Intent) {
            val d: UsbDevice? = if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(UsbManager.EXTRA_DEVICE, UsbDevice::class.java)
                                else @Suppress("DEPRECATION") intent.getParcelableExtra(UsbManager.EXTRA_DEVICE)
            when (intent.action) {
                UsbManager.ACTION_USB_DEVICE_ATTACHED -> { scan(); return }          // full enumeration + re-check
                UsbManager.ACTION_USB_DEVICE_DETACHED -> d?.let { registry.onDetached(it.deviceName); registry.reconcile(::truth, ::infoFor); onChange(it.deviceName); return }
                ACTION_PERMISSION -> d?.let {
                    val granted = intent.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false)
                    val seq = intent.getLongExtra(EXTRA_SEQ, -1L).takeIf { s -> s >= 0 }
                    registry.onPermissionResult(it.deviceName, it.deviceId, seq, granted, if (granted) info(it).serial else null, ::truth, ::infoFor)
                }
            }
            onChange(null)
        }
    }

    fun register() {
        val f = IntentFilter().apply {
            addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED); addAction(UsbManager.ACTION_USB_DEVICE_DETACHED); addAction(ACTION_PERMISSION)
        }
        if (Build.VERSION.SDK_INT >= 33) ctx.registerReceiver(receiver, f, Context.RECEIVER_NOT_EXPORTED)
        else ctx.registerReceiver(receiver, f)
    }

    fun unregister() = runCatching { ctx.unregisterReceiver(receiver) }

    companion object {
        const val ACTION_PERMISSION = "org.deltabox.android.USB_PERMISSION"
        const val EXTRA_KEY = "org.deltabox.android.extra.RECEIVER_KEY"
        const val EXTRA_SEQ = "org.deltabox.android.extra.ATTACH_SEQ"
    }
}
