package org.deltabox.android.diag

import org.deltabox.android.m21.TunerRange
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualPlan
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.m4.M4Protocol
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** 010W DIAG-W1: isolated from Mode 1 / BES / VPR -- every existing plan and protocol hash is unchanged. */
class DiagW1Test {
    @Test fun `Mode 1, M3 and M4 hashes are unchanged by the explicit-sequence support`() {
        // the values sealed in the 0.4.6-m4 hardware sessions (dual_plan_sha256, protocol definition_sha256)
        assertEquals("c655f5bb3783d707a37e89af45fa241c21247ffe35cc201452813892e1982b6a", DualPlan().sha256)
        assertEquals("c655f5bb3783d707a37e89af45fa241c21247ffe35cc201452813892e1982b6a", DualConfig().plan.sha256)
        assertEquals("47a86d46644a3d58fb1c12b9c38274bf08ceb2aecb9fe99da3d41084dc2220bb", DualConfig().base.sweep.sha256)
        assertEquals("7731c5d2fd2c53314801cce10dbd9c73398961d3b0caa7d55f1673700cb86790", M3Protocol.sha256)
        assertEquals("b386b888fef88f0afe16835fb9931d9ebc8dda606a58d62e67d8d0df708bae8f", M4Protocol.sha256)
        assertNull(DualPlan().toMap()["sequence_hz"])
    }

    @Test fun `each variant is a sequence plan with continuous recording and Mode 1 acquisition settings`() {
        for ((id, v) in DiagW1Protocol.VARIANTS) {
            val c = DiagW1Protocol.config(id)
            val p = c.plan
            assertEquals(v.sequenceHz, p.sequenceHz)
            for (k in 0L until p.slots) assertEquals(v.sequenceHz[(k % v.sequenceHz.size).toInt()], p.frequencyOfSlot(k))
            assertEquals(7L, p.cycleOfSlot(7L * v.sequenceHz.size))
            assertEquals(v.sequenceHz, (p.toMap()["sequence_hz"]))
            assertNotEquals(DualPlan().sha256, p.sha256)
            assertTrue(p.channels.all { TunerRange.check(it) == null })
            // unchanged acquisition: rate, gains, USB, dwell, settle, exclusion
            val d = DualConfig().base
            assertEquals(d.rate, c.base.rate); assertEquals(d.gainTenthDbA, c.base.gainTenthDbA); assertEquals(d.gainTenthDbB, c.base.gainTenthDbB)
            assertEquals(d.bufNum, c.base.bufNum); assertEquals(d.bufLen, c.base.bufLen)
            assertEquals(200, c.base.sweep.dwellMs); assertEquals(10, c.base.sweep.settleMs); assertEquals(DualConfig().exclusionBytes, c.exclusionBytes)
            // continuous raw IQ from byte 0 to (stream - 2 s)
            assertEquals(0L, c.base.recordStartBytes)
            assertEquals(2L * c.base.rate * (v.streamMs - 2_000) / 1000, c.base.recordBytes)
            assertEquals(v.streamMs, c.base.streamMs)
        }
        assertEquals(100, DiagW1Protocol.config("W1-A").plan.let { p -> (1 until p.slots).count { p.frequencyOfSlot(it.toLong()) == 90_500_000 &&
            p.frequencyOfSlot(it - 1L) == 90_300_000 } })
    }

    @Test fun `operator declarations are required, distinct and bounded`() {
        assertNull(DiagW1Protocol.declarationProblem("Dongle 1", "Dongle 2", "COLD"))
        assertNotNull(DiagW1Protocol.declarationProblem("", "Dongle 2", "COLD"))
        assertNotNull(DiagW1Protocol.declarationProblem("D1", "d1", "WARM"))
        assertNotNull(DiagW1Protocol.declarationProblem("D1", "D2", "HOT"))
        assertNotNull(DiagW1Protocol.declarationProblem("D1;rm", "D2", "COLD"))
        val d = DiagW1Protocol.declarations("W1-A", " Dongle 1 ", "Dongle 2", "COLD",
            mapOf("RX-A" to mapOf("device_name" to "/dev/bus/usb/001/004"), "RX-B" to mapOf("device_name" to "/dev/bus/usb/001/005")))
        val map = d["operator_receiver_mapping"] as Map<*, *>
        assertEquals("Dongle 1", (map["RX-A"] as Map<*, *>)["physical_label"])
    }

    @Test fun `the protocol definition is fixed and exported for the Python verifier registry`() {
        val def = DiagW1Protocol.definition
        assertEquals("DIAG-W1", def["protocol"]); assertEquals(M3Protocol.SESSION_SCHEMA, def["session_schema"])
        assertEquals(M3Protocol.definition["criteria"], def["criteria"])
        // the canonical JSON as the app hashes it; tests/unit/data/diag_w1_protocol_definition.json must be this file
        File("build/diag_w1_protocol_definition.json").apply { parentFile?.mkdirs(); writeText(DiagW1Protocol.canonical) }
        assertEquals(DIAG_W1_SHA256, DiagW1Protocol.sha256)
    }

    companion object {
        /** registered in scripts/verify_android_dual_sweep_session.py (REGISTERED_DEFINITION_SHA256["DIAG-W1"]) */
        const val DIAG_W1_SHA256 = "5b3dc4043e697520c924b331ad91f0a4521d17eb4df87660827769e31e099adc"
    }
}
