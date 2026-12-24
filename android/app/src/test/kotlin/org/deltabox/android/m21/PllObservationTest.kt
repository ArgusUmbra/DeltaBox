package org.deltabox.android.m21

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 010V: the PLL observation decoded from the native retune layout (dbx_m21_jni.c: checks, first, final, raw first,
 * raw final, read errors; -1 = none).  An unobserved lock is UNKNOWN, never reported as locked or unlocked.
 */
class PllObservationTest {
    private fun native(vararg v: Long) = LongArray(20) + v

    @Test fun `native layout decodes every observed case`() {
        val k = 20
        assertEquals("LOCKED", PllObservation.fromNative(native(1, 1, 1, 0x52, 0x52, 0), k).status)
        val retry = PllObservation.fromNative(native(2, 0, 1, 0x50, 0x52, 0), k)
        assertEquals("LOCKED_AFTER_RETRY", retry.status); assertTrue(retry.retried)
        assertEquals(0x50, retry.rawFirst); assertEquals(0x52, retry.rawFinal)
        val bad = PllObservation.fromNative(native(2, 0, 0, 0x50, 0x50, 0), k)
        assertEquals("NOT_LOCKED", bad.status); assertEquals(false, bad.finalLocked)
    }

    @Test fun `no lock-check read or only failed reads is UNOBSERVED, with null lock fields`() {
        for (o in listOf(PllObservation.fromNative(native(0, -1, -1, -1, -1, 0), 20), PllObservation.fromNative(native(0, -1, -1, -1, -1, 1), 20),
                         PllObservation.UNOBSERVED)) {
            assertEquals("UNOBSERVED", o.status)
            assertNull(o.firstLocked); assertNull(o.finalLocked); assertNull(o.rawFinal); assertFalse(o.retried)
            val m = o.toMap()
            assertNull(m["final_check_locked"]); assertEquals("UNOBSERVED", m["status"])
        }
        assertEquals(1L, PllObservation.fromNative(native(0, -1, -1, -1, -1, 1), 20).readErrors)
    }

    @Test fun `CtrlSummary carries the observation into every timeline row, and the default is UNOBSERVED`() {
        val c = CtrlSummary(11, 0, 1, 1, 1, List(7) { 0L })
        assertEquals("UNOBSERVED", (c.toMap()["pll"] as Map<*, *>)["status"])
        assertEquals("UNOBSERVED", (CtrlSummary.NONE.toMap()["pll"] as Map<*, *>)["status"])
    }

    @Test fun `summary counts by status, lists retry slots by frequency and is bounded`() {
        val locked = PllObservation(1, true, true, 0x52, 0x52, 0)
        val retry = PllObservation(2, false, true, 0x50, 0x52, 0)
        val rows = (1L..250L).map { s -> Triple(s, if (s % 100 == 11L) 90_300_000 else 88_100_000 + (s % 100).toInt() * 200_000,
            if (s % 100 == 11L) retry else if (s == 7L) PllObservation.UNOBSERVED else locked) }
        val m = PllObservation.summary(rows)
        assertEquals(250, m["retunes"]); assertEquals(249, m["observed"]); assertEquals(1, m["unobserved"])
        assertEquals(3, m["locked_after_retry"]); assertEquals(0, m["not_locked"])
        assertEquals(mapOf(90_300_000 to 3), (m["retries_by_frequency_hz"] as Map<*, *>).toMap())
        val big = PllObservation.summary(rows.map { Triple(it.first, it.second, retry) }, maxSlots = 100)
        val rs = big["retry_slots"] as Map<*, *>
        assertEquals(250, rs["count"]); assertEquals(100, (rs["slots"] as List<*>).size); assertEquals(true, rs["truncated"])
        assertTrue((m["limits"] as List<*>).any { it.toString().contains("not captured") })
    }
}
