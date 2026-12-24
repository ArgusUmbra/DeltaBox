package org.deltabox.android.m5

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 011A-M1.5: device preflight evaluation (pure; the snapshot is a fake, nothing touches the phone) */
class PreflightTest {
    private val quick = Coverage.preview(ScanConfig.QUICK_SURVEY)
    private val hour = Coverage.preview(ScanConfig(ScanMode.MANUAL, Envelope.BAND, 200, 3_600_000))
    private val inventory = AndroidPreflight.INVENTORY            // D1 and retired D2 share 00000001; D3 is DEMO0002
    private val today = DeviceSnapshot(listOf("00000001", "DEMO0002"), true, inventory, setOf("D1", "D3"), 50_000.0, 80, false, 0,
        0, 0, 21.4, 15.0)
    /** a hypothetical setup in which every serial is unique in the inventory */
    private val unique = today.copy(receiverSerials = listOf("D1-UNIQUE", "DEMO0002"),
        inventory = mapOf("D1-UNIQUE" to listOf("D1"), "DEMO0002" to listOf("D3")))
    private fun check(r: PreflightResult, name: String) = r.checks.single { it.name == name }

    @Test fun `today's D1 serial is ambiguous and is never a verified pairing`() {
        val r = Preflight.evaluate(quick, today)
        val id = check(r, IDENTIFICATION)
        assertEquals(CheckStatus.FAIL, id.status)
        assertTrue("AMBIGUOUS [D1, D2 (retired)]" in id.value && "IDENTIFIED_BY_UNIQUE_SERIAL [D3]" in id.value)
        assertTrue("NOT a verified pairing" in id.limit && "prerequisite" in id.limit)
        assertFalse(r.verifiedPairing); assertFalse(r.ok)
        assertEquals(CheckStatus.PASS, check(r, ROLE_ASSIGNMENT).status)          // roles are assigned; identity is not
        assertTrue("not a physical identity" in check(r, ROLE_ASSIGNMENT).limit)
    }

    @Test fun `identification needs serials unique in the inventory and the expected receivers`() {
        assertTrue(Preflight.evaluate(quick, unique).verifiedPairing)
        assertEquals(IdentityStatus.AMBIGUOUS, ReceiverIdentity.classify("00000001", inventory).first)
        assertEquals(IdentityStatus.NOT_IN_INVENTORY, ReceiverIdentity.classify("12345678", inventory).first)
        assertEquals(IdentityStatus.UNREADABLE, ReceiverIdentity.classify(null, inventory).first)
        assertFalse(Preflight.evaluate(quick, unique.copy(receiverSerials = listOf("DEMO0002", "DEMO0002"))).verifiedPairing)  // one receiver twice
        assertFalse(Preflight.evaluate(quick, unique.copy(receiverSerials = listOf("D1-UNIQUE", null))).verifiedPairing)
        assertFalse(Preflight.evaluate(quick, unique.copy(receiverSerials = emptyList(), receiversReady = false)).ok)
        assertTrue(Preflight.evaluate(quick, unique.copy(receiverSerials = listOf("DEMO0002", "D1-UNIQUE"))).verifiedPairing)  // order free
    }

    @Test fun `a device with verified identity passes and every check names its basis`() {
        val r = Preflight.evaluate(quick, unique)
        assertTrue(r.ok)
        assertEquals(Basis.MEASURED, check(r, "storage").basis)
        assertEquals(Basis.ESTIMATE, check(r, "power draw").basis)               // never presented as measured
        assertEquals(Basis.ESTIMATE, check(r, "expected duration and size").basis)
        assertEquals(CheckStatus.PASS, check(r, "CPU headroom").status)
        assertEquals(CheckStatus.PASS, check(r, "USB acquisition health").status)
    }

    @Test fun `storage battery thermal and plan grade limits`() {
        assertFalse(Preflight.evaluate(quick, unique.copy(freeStorageMb = 200.0)).ok)                 // 2 x 121.5 MB
        assertFalse(Preflight.evaluate(hour, unique.copy(batteryPercent = 40)).ok)                    // > 10 min needs 50 %
        assertTrue(Preflight.evaluate(hour, unique.copy(batteryPercent = 40, charging = true)).ok)
        assertTrue(Preflight.evaluate(quick, unique.copy(batteryPercent = 40)).ok)
        assertFalse(Preflight.evaluate(quick, unique.copy(thermalStatus = 3)).ok)                      // SEVERE
        assertEquals(CheckStatus.WARN, check(Preflight.evaluate(hour, unique), "plan grade").status)   // PROVISIONAL
        val blocked = Coverage.preview(ScanConfig(ScanMode.MANUAL, Envelope.BAND, 100, 180_000))
        assertFalse(Preflight.evaluate(blocked, unique).ok)
    }

    @Test fun `missing measurements are NOT_MEASURED, never assumed good`() {
        val r = Preflight.evaluate(quick, unique.copy(lastLateCallbacks = null, lastDspXRealtime = null, thermalStatus = null,
            batteryPercent = null, freeStorageMb = null))
        listOf("USB acquisition health", "CPU headroom", "thermal", "battery", "storage").forEach {
            assertEquals(it, CheckStatus.NOT_MEASURED, check(r, it).status); assertEquals(it, Basis.NOT_MEASURED, check(r, it).basis)
        }
        assertEquals(CheckStatus.WARN, check(Preflight.evaluate(quick, unique.copy(lastLateCallbacks = 2)), "USB acquisition health").status)
        assertEquals(CheckStatus.FAIL, check(Preflight.evaluate(quick, unique.copy(lastDspXRealtime = 4.0)), "CPU headroom").status)
    }
}
