package org.deltabox.android.usb

import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.Bes
import org.deltabox.android.m4.M4Analyzer
import org.deltabox.android.record.Json
import org.deltabox.android.ui.shell.KeyValueStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Phase 4B.3 regression suite covering all 18 persistent serial-role binding, fail-closed migration,
 * hot-plug address inversion, permission reconciliation, lock-protection, and baseline compatibility cases.
 */
class RoleBindingRegressionTest {
    private class MemoryStore : KeyValueStore {
        val data = LinkedHashMap<String, String>()
        override fun getString(key: String): String? = data[key]
        override fun putString(key: String, value: String) { data[key] = value }
    }

    private fun rtl(bus: Int, addr: Int, id: Int, serial: String? = null) =
        UsbDeviceInfo("/dev/bus/usb/%03d/%03d".format(bus, addr), id, 0x0bda, 0x2838, serial, "Realtek", "RTL2838UHIDIR")

    private fun boundRegistry(rxA: String = "00000001", rxB: String = "DEMO0002"): Pair<ReceiverRegistry, RoleBindingStore> {
        var now = 0L
        val store = RoleBindingStore(MemoryStore())
        val saved = store.save(RoleBindings(rxA, rxB))
        val reg = ReceiverRegistry(requireBindings = true, clock = { now += 2_000; now })
        assertNull(reg.setBindings(saved))
        return reg to store
    }

    @Test fun `01 exact Test 3 address-order inversion reproduces legacy flaw and stays bound with persistent serials`() {
        // Legacy unbound mode reproduces the exact Test 3 role inversion when D1 enumerates at 007 > 006
        val legacy = ReceiverRegistry(requireBindings = false)
        legacy.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        assertEquals("00000001", legacy.assess().attached.first { it.role == "RX-A" }.info.serial)
        legacy.onDetached("/dev/bus/usb/001/005")
        legacy.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 6, 1006, "DEMO0002"))) { true }
        assertEquals("00000001", legacy.assess().attached.first { it.role == "RX-A" }.info.serial)
        legacy.onDetached("/dev/bus/usb/001/004")
        legacy.onScan(listOf(rtl(1, 6, 1006, "DEMO0002"), rtl(1, 7, 1007, "00000001"))) { true }
        // Legacy mistakenly swaps RX-A -> DEMO0002
        assertEquals("DEMO0002", legacy.assess().attached.first { it.role == "RX-A" }.info.serial)

        // Persistent serial binding preserves RX-A = 00000001 and RX-B = DEMO0002 across the identical sequence
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), reg.assess().attached.map { it.role to it.info.serial })

        // Reconnect D3 at 006
        reg.onDetached("/dev/bus/usb/001/005")
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 6, 1006, "DEMO0002"))) { true }
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), reg.assess().attached.map { it.role to it.info.serial })

        // Reconnect D1 at 007 (> 006): roles stay RX-A = 00000001 (007), RX-B = DEMO0002 (006)
        reg.onDetached("/dev/bus/usb/001/004")
        reg.onScan(listOf(rtl(1, 6, 1006, "DEMO0002"), rtl(1, 7, 1007, "00000001"))) { true }
        val a = reg.assess()
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(BindingState.MATCHED, a.bindingState)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
        assertEquals("/dev/bus/usb/001/007", a.attached[0].id.deviceName)
        assertEquals("/dev/bus/usb/001/006", a.attached[1].id.deviceName)
        val locked = reg.lockRoles()
        assertEquals("/dev/bus/usb/001/007#1007", locked["RX-A"])
        assertEquals("/dev/bus/usb/001/006#1006", locked["RX-B"])
    }

    @Test fun `02 D1-only reconnect preserves D3 as RX-B and restores D1 as RX-A`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        reg.onDetached("/dev/bus/usb/001/004")
        assertEquals(listOf("RX-B" to "DEMO0002"), reg.assess().attached.map { it.role to it.info.serial })
        reg.onAttached(rtl(1, 9, 1009, "00000001"), hasPermission = true)
        val a = reg.assess()
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
    }

    @Test fun `03 D3-only reconnect preserves D1 as RX-A and restores D3 as RX-B`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        reg.onDetached("/dev/bus/usb/001/005")
        assertEquals(listOf("RX-A" to "00000001"), reg.assess().attached.map { it.role to it.info.serial })
        reg.onAttached(rtl(1, 8, 1008, "DEMO0002"), hasPermission = true)
        val a = reg.assess()
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
    }

    @Test fun `04 reverse USB bus and address enumeration order still maps RX-A and RX-B by serial`() {
        val (reg, _) = boundRegistry()
        // RX-B on bus 1 addr 2; RX-A on bus 2 addr 19
        reg.onScan(listOf(rtl(1, 2, 1002, "DEMO0002"), rtl(2, 19, 2019, "00000001"))) { true }
        val a = reg.assess()
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
        assertEquals("/dev/bus/usb/002/019#2019", reg.lockRoles()["RX-A"])
    }

    @Test fun `05 application restart restores persisted bindings and fresh install never auto-adopts inverted USB order`() {
        val backing = MemoryStore()
        // Fresh migration (no persisted bindings): inverted USB state must NOT be auto-adopted
        val freshReg = ReceiverRegistry(requireBindings = true)
        freshReg.applyBindings(RoleBindingStore(backing).load())
        freshReg.onScan(listOf(rtl(1, 6, 1006, "DEMO0002"), rtl(1, 7, 1007, "00000001"))) { true }
        val before = freshReg.assess()
        assertEquals(Readiness.ROLE_BINDING_REQUIRED, before.readiness)
        assertEquals(BindingState.UNCONFIGURED, before.bindingState)
        assertTrue(before.attached.all { it.role == null })
        assertFalse(runCatching { freshReg.lockRoles() }.isSuccess)
        assertTrue("migration must never auto-persist", backing.data.isEmpty())

        // Operator explicitly confirms RX-A = 00000001, RX-B = DEMO0002
        RoleBindingStore(backing).save(RoleBindings("00000001", "DEMO0002"))

        // Simulated process restart: new registry loads persisted bindings from same store
        val restarted = ReceiverRegistry(requireBindings = true)
        restarted.applyBindings(RoleBindingStore(backing).load())
        restarted.onScan(listOf(rtl(1, 6, 1006, "DEMO0002"), rtl(1, 7, 1007, "00000001"))) { true }
        val after = restarted.assess()
        assertEquals(Readiness.READY, after.readiness)
        assertEquals(BindingState.MATCHED, after.bindingState)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), after.attached.map { it.role to it.info.serial })
    }

    @Test fun `06 hub disconnect and reconnect restores bound roles regardless of new enumeration order`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        reg.onDetached("/dev/bus/usb/001/004")
        reg.onDetached("/dev/bus/usb/001/005")
        assertEquals(Readiness.NO_RECEIVERS, reg.assess().readiness)
        reg.onScan(listOf(rtl(1, 11, 1011, "DEMO0002"), rtl(1, 12, 1012, "00000001"))) { true }
        assertEquals(Readiness.READY, reg.assess().readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), reg.assess().attached.map { it.role to it.info.serial })
    }

    @Test fun `07 permission initially unavailable then granted via callback resolves bound roles cleanly`() {
        val (reg, _) = boundRegistry()
        val d3 = rtl(1, 6, 1006, null)
        val d1 = rtl(1, 7, 1007, null)
        reg.onScan(listOf(d3, d1)) { false }
        val pre = reg.assess()
        assertEquals(Readiness.PERMISSION_PENDING, pre.readiness)
        assertTrue("unpermitted devices must not be assigned bound roles", pre.attached.all { it.role == null })

        val seq3 = reg.onPermissionRequested("${d3.deviceName}#1006")!!
        reg.onPermissionResult(d3.deviceName, 1006, seq3, true, "DEMO0002", null)
        assertEquals("RX-B", reg.receiver("${d3.deviceName}#1006")!!.role)
        assertEquals(Readiness.PERMISSION_PENDING, reg.assess().readiness)

        val seq1 = reg.onPermissionRequested("${d1.deviceName}#1007")!!
        reg.onPermissionResult(d1.deviceName, 1007, seq1, true, "00000001", null)
        val post = reg.assess()
        assertEquals(Readiness.READY, post.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), post.attached.map { it.role to it.info.serial })
    }

    @Test fun `08 automatic USB permission reconciliation via reconcile and dialog-closed resolves cached-null serials into bound roles`() {
        val (reg, _) = boundRegistry()
        val d3Pre = rtl(1, 6, 1006, null)
        val d1Pre = rtl(1, 7, 1007, null)
        reg.onScan(listOf(d3Pre, d1Pre)) { false }

        // D3 granted via system dialog -> reconcile(truth, infoOf)
        reg.reconcile(
            truth = { it.id.deviceId == 1006 },
            infoOf = { if (it.id.deviceId == 1006) d3Pre.copy(serial = "DEMO0002") else d1Pre },
        )
        assertEquals("RX-B", reg.receiver("${d3Pre.deviceName}#1006")!!.role)
        assertNull(reg.receiver("${d1Pre.deviceName}#1007")!!.role)

        // D1 granted while dialog closed on resume -> onPermissionDialogClosed(hasPerm, infoOf)
        reg.onPermissionRequested("${d1Pre.deviceName}#1007")
        reg.onPermissionDialogClosed(
            hasPermission = { it == d1Pre.deviceName },
            infoOf = { if (it.id.deviceId == 1007) d1Pre.copy(serial = "00000001") else null },
        )
        val a = reg.assess()
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
    }

    @Test fun `09 Rescan USB refreshes metadata and preserves bound roles without duplicate entries`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 6, 1006, null), rtl(1, 7, 1007, null))) { true }
        assertEquals(Readiness.ROLE_BINDING_MISMATCH, reg.assess().readiness)
        // Rescan delivers newly readable serials
        reg.onScan(listOf(rtl(1, 6, 1006, "DEMO0002"), rtl(1, 7, 1007, "00000001"))) { true }
        val a = reg.assess()
        assertEquals(2, a.attached.size)
        assertEquals(Readiness.READY, a.readiness)
        assertEquals(listOf("RX-A" to "00000001", "RX-B" to "DEMO0002"), a.attached.map { it.role to it.info.serial })
    }

    @Test fun `10 missing RX-A never promotes RX-B to RX-A`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "DEMO0002"))) { true }
        val a = reg.assess()
        assertEquals(Readiness.ONE_RECEIVER, a.readiness)
        assertEquals(BindingState.INCOMPLETE, a.bindingState)
        assertEquals("RX-B", a.attached.single().role)
        assertTrue(a.bindingProblem!!.contains("RX-A"))
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `11 missing RX-B never turns RX-A into RX-B`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"))) { true }
        val a = reg.assess()
        assertEquals(Readiness.ONE_RECEIVER, a.readiness)
        assertEquals(BindingState.INCOMPLETE, a.bindingState)
        assertEquals("RX-A", a.attached.single().role)
        assertTrue(a.bindingProblem!!.contains("RX-B"))
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `12 duplicate serial identities fail closed and assign no bound roles`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "00000001"))) { true }
        val a = reg.assess()
        assertEquals(SerialStatus.DUPLICATE, a.serialStatus)
        assertEquals(BindingState.AMBIGUOUS, a.bindingState)
        assertEquals(Readiness.ROLE_BINDING_MISMATCH, a.readiness)
        assertTrue(a.attached.all { it.role == null })
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `13 unreadable serial on permitted receiver fails closed without substituting USB topology`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, null))) { true }
        val a = reg.assess()
        assertEquals(SerialStatus.UNREADABLE, a.serialStatus)
        assertEquals(BindingState.AMBIGUOUS, a.bindingState)
        assertEquals(Readiness.ROLE_BINDING_MISMATCH, a.readiness)
        assertNull(reg.receiver("/dev/bus/usb/001/005#1005")!!.role)
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `14 explicit receiver replacement works for arbitrary non-hardcoded researcher serials`() {
        val (reg, store) = boundRegistry("LAB-REF-01", "LAB-SURV-02")
        // Operator swaps out LAB-REF-01 for replacement dongle LAB-REF-09
        reg.onScan(listOf(rtl(1, 4, 1004, "LAB-REF-09"), rtl(1, 5, 1005, "LAB-SURV-02"))) { true }
        val before = reg.assess()
        assertEquals(Readiness.ROLE_BINDING_MISMATCH, before.readiness)
        assertEquals(BindingState.INCOMPLETE, before.bindingState)
        assertEquals("RX-B", before.attached.first { it.info.serial == "LAB-SURV-02" }.role)
        assertNull(before.attached.first { it.info.serial == "LAB-REF-09" }.role)
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)

        // Operator explicitly confirms replacement binding
        val updated = store.save(RoleBindings("LAB-REF-09", "LAB-SURV-02"))
        assertNull(reg.setBindings(updated))
        val after = reg.assess()
        assertEquals(Readiness.READY, after.readiness)
        assertEquals(BindingState.MATCHED, after.bindingState)
        assertEquals(listOf("RX-A" to "LAB-REF-09", "RX-B" to "LAB-SURV-02"), after.attached.map { it.role to it.info.serial })
    }

    @Test fun `15 invalid or corrupted persisted binding configurations fail closed`() {
        // Corrupted schema
        val s1 = MemoryStore().apply {
            putString(RoleBindingStore.KEY_SCHEMA, "wrong/99")
            putString(RoleBindingStore.KEY_RX_A_SERIAL, "00000001")
            putString(RoleBindingStore.KEY_RX_B_SERIAL, "DEMO0002")
        }
        assertTrue(RoleBindingStore(s1).load() is BindingLoadResult.Invalid)

        // Duplicate serials in store
        val s2 = MemoryStore().apply {
            putString(RoleBindingStore.KEY_SCHEMA, RoleBindings.SCHEMA)
            putString(RoleBindingStore.KEY_RX_A_SERIAL, "SAME")
            putString(RoleBindingStore.KEY_RX_B_SERIAL, "SAME")
        }
        val inv = RoleBindingStore(s2).load()
        assertTrue(inv is BindingLoadResult.Invalid)

        // Blank RX-B serial
        val s3 = MemoryStore().apply {
            putString(RoleBindingStore.KEY_SCHEMA, RoleBindings.SCHEMA)
            putString(RoleBindingStore.KEY_RX_A_SERIAL, "00000001")
            putString(RoleBindingStore.KEY_RX_B_SERIAL, "   ")
        }
        assertTrue(RoleBindingStore(s3).load() is BindingLoadResult.Invalid)

        val reg = ReceiverRegistry(requireBindings = true)
        reg.applyBindings(inv)
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        val a = reg.assess()
        assertEquals(BindingState.INVALID, a.bindingState)
        assertEquals(Readiness.ROLE_BINDING_REQUIRED, a.readiness)
        assertTrue(a.attached.all { it.role == null })
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `16 role binding modification is refused during active locked acquisition and allowed after unlock`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"))) { true }
        val locked = reg.lockRoles()
        assertEquals("/dev/bus/usb/001/004#1004", locked["RX-A"])

        val err = reg.setBindings(RoleBindings("DEMO0002", "00000001"))
        assertNotNull("reassignment must be refused while locked", err)
        assertEquals("00000001", reg.assess().configuredBindings!!.rxASerial)
        assertEquals("RX-A", reg.receiver("/dev/bus/usb/001/004#1004")!!.role)

        reg.unlockRoles()
        assertNull(reg.setBindings(RoleBindings("DEMO0002", "00000001")))
        assertEquals("DEMO0002", reg.assess().attached.first { it.role == "RX-A" }.info.serial)
    }

    @Test fun `17 extra third receiver fails closed even when bound pair is present`() {
        val (reg, _) = boundRegistry()
        reg.onScan(listOf(rtl(1, 4, 1004, "00000001"), rtl(1, 5, 1005, "DEMO0002"), rtl(1, 6, 1006, "EXTRA3"))) { true }
        val a = reg.assess()
        assertEquals(Readiness.TOO_MANY_RECEIVERS, a.readiness)
        assertEquals(BindingState.AMBIGUOUS, a.bindingState)
        assertTrue(a.attached.all { it.role == null })
        assertFalse(runCatching { reg.lockRoles() }.isSuccess)
    }

    @Test fun `18 baseline receiver suggestion and compatibility safeguards distinguish stable vs changed role assignments`() {
        val manifestJson = Json.write(
            mapOf(
                "receivers" to mapOf(
                    "RX-A" to mapOf("identity" to mapOf("serial" to "00000001")),
                    "RX-B" to mapOf("identity" to mapOf("serial" to "DEMO0002")),
                ),
            ),
        ).toByteArray(Charsets.UTF_8)

        val sug = BaselineReceiverSuggestion.fromManifestBytes("20261214_000001_android_m4_bes", manifestJson)
        assertNotNull(sug)
        assertEquals("00000001", sug!!.rxASerial)
        assertEquals("DEMO0002", sug.rxBSerial)

        // Stable binding matches baseline; swapped or replaced binding triggers mismatch
        assertTrue(sug.matches(RoleBindings("00000001", "DEMO0002")))
        assertFalse(sug.matches(RoleBindings("DEMO0002", "00000001")))
        assertFalse(sug.matches(RoleBindings("00000009", "DEMO0002")))

        // Existing BES fingerprint compatibility rules stay intact (unchanged setup matches; changed setup label refuses)
        val cfg = DualConfig()
        val rb = mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5))
        val fpBase = M4Analyzer.fingerprint(cfg, rb, "BES-V2-Phase1-HardwareValidation", "0.6.0-p3")
        val fakeBaseline = mapOf<String, Any?>("fingerprint" to fpBase)
        val fpSame = M4Analyzer.fingerprint(cfg, rb, "BES-V2-Phase1-HardwareValidation", "0.7.3-p4b3")
        val fpChangedSetup = M4Analyzer.fingerprint(cfg, rb, "BES-V2-Replaced-RXA", "0.7.3-p4b3")
        assertTrue(Bes.incompatibilities(fakeBaseline, fpSame).isEmpty())
        assertTrue(Bes.incompatibilities(fakeBaseline, fpChangedSetup).any { it.contains("setup_label") })
    }
}
