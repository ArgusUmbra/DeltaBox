package org.deltabox.android.usb

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ReceiverRegistryTest {
    private fun rtl(bus: Int, addr: Int, id: Int, serial: String? = null) =
        UsbDeviceInfo("/dev/bus/usb/%03d/%03d".format(bus, addr), id, 0x0bda, 0x2838, serial)
    private val drive = UsbDeviceInfo("/dev/bus/usb/001/009", 9009, 0x0781, 0x5581, "X")
    private val hub = UsbDeviceInfo("/dev/bus/usb/001/002", 1002, 0x05e3, 0x0610, null)

    /** the clock advances 2 s per reading, so a dialog-closed check always sees the request as settled */
    private fun reg(vararg d: UsbDeviceInfo, granted: Set<String> = emptySet()): ReceiverRegistry {
        var t = 0L
        return ReceiverRegistry(clock = { t += 2_000; t }).apply { onScan(d.toList()) { it.deviceName in granted } }
    }

    @Test fun `distinguishes the two receivers from other USB devices and orders roles by topology`() {
        val r = reg(drive, rtl(1, 7, 1007), hub, rtl(1, 4, 1004))
        val a = r.assess()
        assertEquals(2, a.attached.size)
        assertEquals(listOf("RX-A" to "/dev/bus/usb/001/004", "RX-B" to "/dev/bus/usb/001/007"),
                     a.attached.map { it.role to it.id.deviceName })
        assertEquals(Readiness.PERMISSION_PENDING, a.readiness)
        assertEquals(SerialStatus.UNREADABLE, a.serialStatus)
        assertEquals(1 to 4, a.attached[0].id.bus to a.attached[0].id.address)
    }

    @Test fun `0bda 2832 is recognised and non-RTL devices are ignored`() {
        val r = reg(rtl(1, 4, 1).copy(productId = 0x2832), drive)
        assertEquals(Readiness.ONE_RECEIVER, r.assess().readiness)
        assertEquals(Readiness.NO_RECEIVERS, reg(drive, hub).assess().readiness)
    }

    @Test fun `permissions are independent per receiver, denial is explicit and can be re-requested`() {
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = reg(a, b)
        r.onPermissionRequested("${a.deviceName}#1"); r.onPermissionRequested("${b.deviceName}#2")
        r.onPermissionResult(a.deviceName, 1, true, "00000001")
        r.onPermissionResult(b.deviceName, 2, false, null)
        assertEquals(Readiness.PERMISSION_DENIED, r.assess().readiness)
        assertEquals(listOf(Permission.GRANTED, Permission.DENIED), r.assess().attached.map { it.permission })
        r.onPermissionRequested("${b.deviceName}#2")
        assertEquals(Permission.PENDING, r.receiver("${b.deviceName}#2")!!.permission)
        r.onPermissionResult(b.deviceName, 2, true, "00000001")
        val s = r.assess()
        assertEquals(Readiness.READY, s.readiness)
        assertEquals(SerialStatus.DUPLICATE, s.serialStatus)
        assertTrue(s.notes.any { "UNVERIFIED" in it })
    }

    @Test fun `unique serials are reported as such`() {
        val r = reg(rtl(1, 4, 1, "DBX-A"), rtl(1, 5, 2, "DBX-B"), granted = setOf("/dev/bus/usb/001/004", "/dev/bus/usb/001/005"))
        assertEquals(SerialStatus.UNIQUE, r.assess().serialStatus)
        assertEquals(Readiness.READY, r.assess().readiness)
    }

    @Test fun `a permission answer for a detached or unknown device changes nothing`() {
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = reg(a, b)
        r.onDetached(a.deviceName)
        r.onPermissionResult(a.deviceName, 1, true, "S")
        r.onPermissionResult("/dev/bus/usb/009/009", 99, true, "S")
        assertEquals(Readiness.ONE_RECEIVER, r.assess().readiness)
        assertEquals(Link.DETACHED, r.receiver("${a.deviceName}#1")!!.link)
        assertEquals(Permission.NOT_REQUESTED, r.receiver("${a.deviceName}#1")!!.permission)
    }

    @Test fun `three receivers are refused, none is chosen`() {
        val r = reg(rtl(1, 4, 1), rtl(1, 5, 2), rtl(1, 6, 3))
        assertEquals(Readiness.TOO_MANY_RECEIVERS, r.assess().readiness)
        assertTrue(r.assess().attached.all { it.role == null })
    }

    @Test fun `detach during a locked session marks the role lost and a re-plug is never rebound`() {
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = reg(a, b, granted = setOf(a.deviceName, b.deviceName))
        val roles = r.lockRoles()
        assertEquals("${a.deviceName}#1", roles["RX-A"])
        r.onDetached(a.deviceName)
        assertEquals(listOf("RX-A"), r.lostRoles())
        r.onAttached(rtl(1, 8, 3), hasPermission = true)              // the same dongle re-plugged: new address and id
        assertEquals(listOf("RX-A"), r.lostRoles())
        assertNull(r.receiver("/dev/bus/usb/001/008#3")!!.role)
        assertTrue(r.assess().notes.any { "RX-A LOST" in it })
        r.unlockRoles()                                               // a new session may use it, with fresh roles
        assertEquals(listOf("RX-A" to "/dev/bus/usb/001/005", "RX-B" to "/dev/bus/usb/001/008"),
                     r.assess().attached.map { it.role to it.id.deviceName })
    }

    @Test fun `roles cannot be locked unless exactly two receivers are permitted`() {
        val r = reg(rtl(1, 4, 1), rtl(1, 5, 2), granted = setOf("/dev/bus/usb/001/004"))
        assertFalse(runCatching { r.lockRoles() }.isSuccess)
    }

    @Test fun `rescan detaches what is gone and keeps granted permission of what stays`() {
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = reg(a, b, granted = setOf(a.deviceName))
        r.onScan(listOf(a)) { it.deviceName == a.deviceName }
        assertEquals(Readiness.ONE_RECEIVER, r.assess().readiness)
        assertEquals(Permission.GRANTED, r.assess().attached.single().permission)
        assertNull(r.assess().attached.single().role)
        assertTrue(r.log.any { "/dev/bus/usb/001/005 id 2 #2: GRANTED -> DISCONNECTED" in it || "/dev/bus/usb/001/005 id 2 #2: NOT_REQUESTED -> DISCONNECTED" in it })
    }

    @Test fun `device names that are not usbfs paths have no topology`() {
        val id = SessionIdentity.of(UsbDeviceInfo("weird", 5, 0x0bda, 0x2838, null))
        assertNull(id.bus); assertNull(id.address)
    }

    @Test fun `only one permission dialog at a time, and an unanswered request can be repeated`() {
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = reg(a, b)
        r.onPermissionRequested("${a.deviceName}#1")
        assertEquals("${a.deviceName}#1", r.pendingRequest())                 // AndroidUsb refuses B while this is open
        r.onPermissionDialogClosed { false }                                  // dialog gone, no answer for A
        assertEquals(Permission.NO_ANSWER, r.receiver("${a.deviceName}#1")!!.permission)
        assertNull(r.pendingRequest())
        assertTrue(r.assess().notes.any { "RX-A: permission request got no answer" in it })
        r.onPermissionRequested("${b.deviceName}#2")                          // B independently
        r.onPermissionDialogClosed { it == b.deviceName }                     // granted, seen on resume before the broadcast
        assertEquals(Permission.GRANTED, r.receiver("${b.deviceName}#2")!!.permission)
        r.onPermissionRequested("${a.deviceName}#1")                          // A again
        r.onPermissionResult(a.deviceName, 1, true, "00000001")
        assertEquals(Readiness.READY, r.assess().readiness)
    }

    @Test fun `a late denial after the dialog closed is still recorded`() {
        val a = rtl(1, 4, 1)
        val r = reg(a, rtl(1, 5, 2))
        r.onPermissionRequested("${a.deviceName}#1")
        r.onPermissionDialogClosed { false }
        r.onPermissionResult(a.deviceName, 1, false, null)
        assertEquals(Permission.DENIED, r.receiver("${a.deviceName}#1")!!.permission)
    }

    @Test fun `a re-enumerated receiver is reported and needs permission again`() {
        var now = 0L
        val a = rtl(1, 4, 1); val b = rtl(1, 5, 2)
        val r = ReceiverRegistry { now }.apply { onScan(listOf(a, b)) { true } }
        assertEquals(Readiness.READY, r.assess().readiness)
        now = 10_000; r.onDetached(b.deviceName)
        now = 11_200; r.onAttached(rtl(1, 6, 3), hasPermission = false)     // B came back at a new address: new identity
        val s = r.assess()
        assertEquals(Readiness.PERMISSION_PENDING, s.readiness)
        assertEquals(listOf(Permission.GRANTED, Permission.NOT_REQUESTED), s.attached.map { it.permission })
        assertEquals("RX-B", s.attached[1].role)
        assertTrue(s.notes.any { "1 receiver re-enumeration(s) seen" in it })
        assertTrue(r.log.any { "RE-ENUMERATION? an RTL receiver detached 1200 ms ago" in it })
    }
}
