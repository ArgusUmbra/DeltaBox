package org.deltabox.android.usb

import org.deltabox.android.record.CapacityReading
import org.deltabox.android.record.StartGate
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.VfsStat
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** The on-device situation of 2026-11-08: RX-B granted, RX-A never requested, and the permission button per device. */
class PermissionWorkflowTest {
    private fun rtl(addr: Int, id: Int) = UsbDeviceInfo("/dev/bus/usb/001/%03d".format(addr), id, 0x0bda, 0x2838, null)
    private val a = rtl(4, 1004)
    private val b = rtl(5, 1005)
    private fun key(d: UsbDeviceInfo) = "${d.deviceName}#${d.deviceId}"

    @Test fun `RX-A gets its own button when only RX-B is granted`() {
        val r = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b)) { false } }
        r.onPermissionRequested(key(b)); r.onPermissionResult(b.deviceName, b.deviceId, true, "00000001")
        val acts = PermissionActions.of(r.assess(), r.pendingRequest())
        assertEquals(1, acts.size)
        assertEquals(key(a), acts[0].key)                                  // bound to the device, not a role slot
        assertEquals("Grant USB permission: RX-A (/dev/bus/usb/001/004)", acts[0].label)
        assertTrue(acts[0].enabled)
    }

    @Test fun `every non-granted receiver has a button even without a role`() {
        val one = ReceiverRegistry { 0 }.apply { onScan(listOf(a)) { false } }
        assertEquals(listOf("Grant USB permission: receiver (/dev/bus/usb/001/004)"), PermissionActions.of(one.assess(), null).map { it.label })
        val three = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b, rtl(6, 1006))) { false } }
        assertEquals(3, PermissionActions.of(three.assess(), null).size)
        val both = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b)) { true } }
        assertTrue(PermissionActions.of(both.assess(), null).isEmpty())
    }

    @Test fun `while one dialog is open the other receiver's button is disabled, its own stays usable`() {
        val r = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b)) { false } }
        r.onPermissionRequested(key(a))
        val acts = PermissionActions.of(r.assess(), r.pendingRequest()).associateBy { it.key }
        assertTrue(acts.getValue(key(a)).enabled)
        assertFalse(acts.getValue(key(b)).enabled)
        assertEquals("another receiver's permission dialog is open", acts.getValue(key(b)).why)
        assertTrue(acts.getValue(key(a)).label.endsWith("- PENDING"))
    }

    @Test fun `a permission result changes only the device it names`() {
        val r = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b)) { false } }
        r.onPermissionRequested(key(a))
        r.onPermissionResult(b.deviceName, b.deviceId, true, "S")          // an answer for B does not touch A
        assertEquals(Permission.PENDING, r.receiver(key(a))!!.permission)
        assertEquals(Permission.GRANTED, r.receiver(key(b))!!.permission)
        r.onPermissionResult(a.deviceName, 9999, true, "S")                 // same path, other kernel id: not A
        assertEquals(Permission.PENDING, r.receiver(key(a))!!.permission)
    }

    @Test fun `denial is shown and the same receiver can be asked again`() {
        val r = ReceiverRegistry { 0 }.apply { onScan(listOf(a, b)) { false } }
        r.onPermissionRequested(key(a)); r.onPermissionResult(a.deviceName, a.deviceId, false, null)
        val act = PermissionActions.of(r.assess(), r.pendingRequest()).first { it.key == key(a) }
        assertEquals("Grant USB permission again: RX-A (/dev/bus/usb/001/004) - DENIED", act.label)
        assertTrue(act.enabled)
        assertEquals(Readiness.PERMISSION_DENIED, r.assess().readiness)
    }

    @Test fun `reconnect never reuses the old identity or its permission`() {
        var t = 0L
        val r = ReceiverRegistry { t }.apply { onScan(listOf(a, b)) { true } }
        t = 1_000; r.onDetached(a.deviceName)
        val a2 = rtl(7, 1007)                                               // same dongle, new path and id
        t = 2_000; r.onAttached(a2, hasPermission = false)
        assertEquals(Permission.NOT_REQUESTED, r.receiver(key(a2))!!.permission)
        assertEquals(Link.DETACHED, r.receiver(key(a))!!.link)
        assertEquals(listOf(key(a2)), PermissionActions.of(r.assess(), null).map { it.key })
        assertEquals(Readiness.PERMISSION_PENDING, r.assess().readiness)
        r.onPermissionResult(a.deviceName, a.deviceId, true, "S")           // a late answer for the vanished id
        assertEquals(Permission.NOT_REQUESTED, r.receiver(key(a2))!!.permission)
        // Android may keep the grant across a re-enumeration: then the fresh device is GRANTED by UsbManager's answer
        val a3 = rtl(8, 1008)
        t = 3_000; r.onDetached(a2.deviceName); r.onAttached(a3, hasPermission = true)
        assertEquals(Permission.GRANTED, r.receiver(key(a3))!!.permission)
    }

    private val storage = object : StorageTarget {
        override val kind = StorageKind.REMOVABLE
        override val description = "t"
        override fun capacity() = CapacityReading(VfsStat(114_686_689_280, 128_000_000_000), "t")
        override fun createSession(name: String): SessionDir = error("unused")
        override fun countFolders(prefix: String) = 0
    }

    @Test fun `start is offered only with both receivers granted and a fresh passing storage verification`() {
        val pass = StoragePolicy.check(storage, 40_960_000)
        assertTrue(StartGate.reasons(true, pass, 1_000, false).isEmpty())
        assertEquals(listOf("both receivers must be attached and GRANTED"), StartGate.reasons(false, pass, 1_000, false))
        assertEquals(listOf("run Verify storage on the selected storage"), StartGate.reasons(true, null, null, false))
        assertTrue(StartGate.reasons(true, pass, StartGate.VERIFY_MAX_AGE_MS + 1, false).single().contains("older than"))
        val fail = StoragePolicy.check(storage, 40_960_000, reading = CapacityReading(null, "t"))
        assertTrue(StartGate.reasons(true, fail, 1_000, false).single().contains("CAPACITY_UNKNOWN"))
        assertEquals(listOf("a session is running"), StartGate.reasons(true, pass, 1_000, true))
    }
}
