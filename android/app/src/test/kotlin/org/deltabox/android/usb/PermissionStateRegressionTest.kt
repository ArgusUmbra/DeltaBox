package org.deltabox.android.usb

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Regression for the on-device defect of 2026-11-08: two identical RTL-SDR Blog V3s (0bda:2838, both EEPROM serial
 * 00000001).  [FakeUsb] models what Android does: per-device permission that a replug revokes, the same path and id
 * reused after a hub reconnect, the attach dialog granting one device without any app request, and asynchronous
 * permission callbacks carrying the request's attachment generation.
 */
class PermissionStateRegressionTest {
    class FakeUsb {
        var t = 0L
        val log = ArrayList<String>()
        val reg = ReceiverRegistry(logSink = { log += it }, clock = { t += 2_000; t })
        val attached = LinkedHashMap<String, Int>()              // path -> kernel id
        val permitted = HashSet<String>()                         // "path#id" Android holds permission for
        private val dialogs = ArrayList<Triple<String, Int, Long>>()

        fun info(path: String) = UsbDeviceInfo(path, attached.getValue(path), 0x0bda, 0x2838,
                                               if ("$path#${attached[path]}" in permitted) "00000001" else null)
        fun truth(r: Receiver): Boolean? = attached[r.id.deviceName]?.takeIf { it == r.id.deviceId }?.let { "${r.id.deviceName}#$it" in permitted }
        fun scan() = reg.onScan(attached.keys.map(::info)) { "${it.deviceName}#${it.deviceId}" in permitted }
        fun plug(path: String, id: Int) { attached[path] = id; scan() }
        fun unplug(path: String) { val id = attached.remove(path); permitted.remove("$path#$id"); reg.onDetached(path); reg.reconcile(::truth) }
        /** Android's own "open Delta Box M1 for RTL2838UHIDIR?" confirmation: grants that ONE device, no app request */
        fun attachConfirm(path: String) { permitted += "$path#${attached[path]}"; scan() }
        fun request(path: String): Long? { val k = "$path#${attached[path]}"; return reg.onPermissionRequested(k)?.also { dialogs += Triple(path, attached.getValue(path), it) } }
        fun answer(granted: Boolean) {
            val (p, id, seq) = dialogs.removeAt(0)
            if (granted && attached[p] == id) permitted += "$p#$id"
            reg.onPermissionResult(p, id, seq, granted, if (granted) "00000001" else null, ::truth)
        }
        fun state(path: String) = reg.receiver("$path#${attached[path]}")!!.permission
        fun actions() = PermissionActions.of(reg.assess(), reg.pendingRequest())
    }

    private val A = "/dev/bus/usb/001/004"
    private val B = "/dev/bus/usb/001/005"

    private fun twoAttached() = FakeUsb().apply { plug(A, 1004); plug(B, 1005) }

    private fun grantInOrder(u: FakeUsb, first: String, second: String) {
        assertEquals(2, u.actions().size)
        u.request(first); u.answer(true)
        assertEquals(Permission.GRANTED, u.state(first))
        assertEquals(Permission.NOT_REQUESTED, u.state(second))
        val left = u.actions()
        assertEquals("a grant for one receiver must leave the other requestable", 1, left.size)
        assertTrue(left[0].enabled)
        assertTrue(left[0].label.contains(second))
        u.request(second); u.answer(true)
        assertEquals(Readiness.READY, u.reg.assess().readiness)
        assertTrue(u.actions().isEmpty())
    }

    @Test fun `A granted first, then B`() = grantInOrder(twoAttached(), A, B)

    @Test fun `B granted first, then A`() = grantInOrder(twoAttached(), B, A)

    @Test fun `the reported sequence - hub reconnect revokes, attach dialog grants one, the other stays requestable`() {
        val u = twoAttached()
        u.request(B); u.answer(true)                              // 1-2: B granted
        assertEquals(listOf("$A#1004"), u.actions().map { it.key })            // 3: A has its action
        u.unplug(A); u.unplug(B)                                  // 4: hub reconnect: Android revokes both
        assertEquals(2, u.reg.assess().disconnected.size)
        u.plug(A, 1004); u.plug(B, 1005)                          //    same paths and ids come back
        u.attachConfirm(A)                                        // 5: Android's attach dialog grants A only
        assertEquals(Permission.GRANTED, u.state(A))
        assertEquals(Permission.NOT_REQUESTED, u.state(B))        // 6: B's old grant is NOT carried over
        val acts = u.actions()
        assertEquals(listOf("$B#1005"), acts.map { it.key })
        assertTrue(acts[0].enabled)
        u.request(B); u.answer(true)
        assertEquals(Readiness.READY, u.reg.assess().readiness)
    }

    @Test fun `a callback from before a reconnect at the same path and id is ignored`() {
        val u = twoAttached()
        val seq1 = u.request(A)!!
        u.unplug(A); u.plug(A, 1004)                              // replug before the answer arrives
        val now = u.reg.receiver("$A#1004")!!
        assertTrue(now.attachSeq != seq1)
        u.reg.onPermissionResult(A, 1004, seq1, true, "00000001", u::truth)   // the old dialog's late "granted"
        assertEquals(Permission.NOT_REQUESTED, u.state(A))        // Android holds no permission for the new attachment
        assertTrue(u.log.any { "stale permission result" in it })
    }

    @Test fun `a grant Android no longer reports is not kept (missed detach)`() {
        val u = twoAttached()
        u.request(A); u.answer(true); u.request(B); u.answer(true)
        assertEquals(Readiness.READY, u.reg.assess().readiness)
        u.permitted.remove("$A#1004")                             // revoked without the app seeing a detach
        u.scan()
        assertEquals(Permission.NOT_REQUESTED, u.state(A))
        assertEquals(Readiness.PERMISSION_PENDING, u.reg.assess().readiness)
        assertTrue(u.log.any { "permission LOST" in it })
        assertEquals(listOf("$A#1004"), u.actions().map { it.key })
    }

    @Test fun `identical VID-PID and identical serials stay two independent receivers`() {
        val u = twoAttached()
        u.request(A); u.answer(true); u.request(B); u.answer(true)
        val s = u.reg.assess()
        assertEquals(2, s.attached.map { it.id.key }.toSet().size)
        assertEquals(SerialStatus.DUPLICATE, s.serialStatus)
        assertEquals(listOf("RX-A" to A, "RX-B" to B), s.attached.map { it.role to it.id.deviceName })
    }

    @Test fun `results apply only to a currently attached device`() {
        val u = twoAttached()
        u.request(B)
        u.unplug(B)
        u.answer(true)                                            // the dialog's answer arrives after the unplug
        assertNull(u.reg.assess().attached.firstOrNull { it.id.deviceName == B })
        assertTrue(u.log.any { "not attached now" in it })
        assertEquals(Permission.NOT_REQUESTED, u.state(A))
    }

    @Test fun `grant all asks one receiver at a time, in role order, and never re-asks a denial automatically`() {
        val u = twoAttached()
        assertEquals("$A#1004", u.reg.nextToRequest())
        u.request(A)
        assertNull(u.reg.nextToRequest())                         // A's dialog is outstanding
        u.answer(false)
        assertEquals(Permission.DENIED, u.state(A))
        assertEquals("$B#1005", u.reg.nextToRequest())            // the denied one is not asked again by itself
        u.request(B); u.answer(true)
        assertNull(u.reg.nextToRequest())
        assertEquals(Readiness.PERMISSION_DENIED, u.reg.assess().readiness)
        assertTrue(u.actions().single().label.endsWith("- DENIED"))   // explicit retry still available
    }

    @Test fun `every state is explicit and the log never contains serials`() {
        val u = twoAttached()
        u.request(A)
        assertEquals(Permission.PENDING, u.state(A))
        u.answer(true); u.request(B); u.answer(false)
        u.unplug(A)
        assertEquals(listOf(Permission.DENIED), u.reg.assess().attached.map { it.permission })
        assertEquals(A, u.reg.assess().disconnected.single().id.deviceName)
        assertTrue(u.log.any { "-> DISCONNECTED" in it } && u.log.any { "-> PENDING" in it } && u.log.any { "-> DENIED" in it })
        assertFalse(u.log.any { "00000001" in it })
    }

    @Test fun `Phase 4B regression - cached null serial refreshes on reconcile, resume, and Rescan USB without force stop`() {
        var t = 0L
        val log = ArrayList<String>()
        val reg = ReceiverRegistry(logSink = { log += it }, clock = { t += 2_000; t })
        val serials = mutableMapOf("$A#1004" to "00000001", "$B#1005" to "DEMO0002")
        val permitted = HashSet<String>()
        fun info(path: String, id: Int): UsbDeviceInfo {
            val k = "$path#$id"
            return UsbDeviceInfo(path, id, 0x0bda, 0x2838, if (k in permitted) serials[k] else null, "Realtek", "RTL2838UHIDIR")
        }
        fun infoFor(r: Receiver) = info(r.id.deviceName, r.id.deviceId)
        fun truth(r: Receiver): Boolean = r.id.key in permitted

        // 1. Both receivers attach before permission: both serials cached as null
        reg.onScan(listOf(info(A, 1004), info(B, 1005))) { "${it.deviceName}#${it.deviceId}" in permitted }
        assertEquals(SerialStatus.UNREADABLE, reg.assess().serialStatus)
        assertNull(reg.receiver("$A#1004")!!.info.serial)
        assertNull(reg.receiver("$B#1005")!!.info.serial)

        // 2. System attach dialog grants A without ACTION_PERMISSION broadcast -> Rescan USB refreshes A's serial
        permitted += "$A#1004"
        reg.onScan(listOf(info(A, 1004), info(B, 1005))) { "${it.deviceName}#${it.deviceId}" in permitted }
        assertEquals(Permission.GRANTED, reg.receiver("$A#1004")!!.permission)
        assertEquals("00000001", reg.receiver("$A#1004")!!.info.serial)
        assertEquals(SerialStatus.UNREADABLE, reg.assess().serialStatus)

        // 3. B's permission dialog closes and Activity resumes -> onPermissionDialogClosed + reconcile refreshes B's serial
        reg.onPermissionRequested("$B#1005")
        permitted += "$B#1005"
        reg.onPermissionDialogClosed({ it == B || it == A }, ::infoFor)
        reg.reconcile(::truth, ::infoFor)
        val ready = reg.assess()
        assertEquals(Readiness.READY, ready.readiness)
        assertEquals(SerialStatus.UNIQUE, ready.serialStatus)
        assertEquals(listOf("00000001", "DEMO0002"), ready.attached.map { it.info.serial })

        // 4. Replug D1 at new address/id -> attaches null, granted via reconcile -> serial recovers cleanly
        val a2 = "/dev/bus/usb/001/007"
        serials["$a2#1007"] = "00000001"
        permitted.remove("$A#1004")
        reg.onDetached(A)
        reg.onAttached(info(a2, 1007), hasPermission = false)
        assertNull(reg.receiver("$a2#1007")!!.info.serial)
        permitted += "$a2#1007"
        reg.reconcile(::truth, ::infoFor)
        assertEquals("00000001", reg.receiver("$a2#1007")!!.info.serial)
        assertEquals(SerialStatus.UNIQUE, reg.assess().serialStatus)
        assertFalse("serials must never be logged", log.any { "00000001" in it || "DEMO0002" in it })
    }

    @Test fun `metadata refresh during locked session never changes attachSeq or reassigns roles`() {
        val reg = ReceiverRegistry()
        val a0 = UsbDeviceInfo(A, 1004, 0x0bda, 0x2838, null)
        val b0 = UsbDeviceInfo(B, 1005, 0x0bda, 0x2838, null)
        reg.onScan(listOf(a0, b0)) { true }
        val locked = reg.lockRoles()
        val seqA = reg.receiver("$A#1004")!!.attachSeq
        val seqB = reg.receiver("$B#1005")!!.attachSeq
        assertEquals(SerialStatus.UNREADABLE, reg.assess().serialStatus)

        // Rescan delivers newly readable serials while session roles are locked
        reg.onScan(listOf(a0.copy(serial = "00000001"), b0.copy(serial = "DEMO0002"))) { true }
        assertEquals(seqA, reg.receiver("$A#1004")!!.attachSeq)
        assertEquals(seqB, reg.receiver("$B#1005")!!.attachSeq)
        assertEquals(locked["RX-A"], reg.assess().attached.first { it.role == "RX-A" }.id.key)
        assertEquals(locked["RX-B"], reg.assess().attached.first { it.role == "RX-B" }.id.key)
        assertEquals(SerialStatus.UNIQUE, reg.assess().serialStatus)
    }

    @Test fun `permission loss clears stale serial and unreadable serial never falls back to topology`() {
        val reg = ReceiverRegistry()
        val a = UsbDeviceInfo(A, 1004, 0x0bda, 0x2838, "00000001")
        val b = UsbDeviceInfo(B, 1005, 0x0bda, 0x2838, null)       // genuinely unreadable EEPROM serial
        reg.onScan(listOf(a, b)) { true }
        assertEquals(Readiness.READY, reg.assess().readiness)
        assertEquals(SerialStatus.UNREADABLE, reg.assess().serialStatus)
        assertNull(reg.receiver("$B#1005")!!.info.serial)          // topology never substituted

        // Permission revoked for A without detach -> stale serial must be cleared
        reg.onScan(listOf(a.copy(serial = null), b)) { it.deviceName == B }
        assertEquals(Permission.NOT_REQUESTED, reg.receiver("$A#1004")!!.permission)
        assertNull(reg.receiver("$A#1004")!!.info.serial)
    }
}
