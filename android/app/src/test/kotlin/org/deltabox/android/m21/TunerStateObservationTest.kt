package org.deltabox.android.m21

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 010W: the tuner state copied by the native probe (dbx_m21_jni.c layout after the PLL fields: st_reads, st_raw[5],
 * st_read_errors, pllw_writes, pllw_raw[7], pllw_errors, vco_retry_writes, vco_retry_raw; -1 = none).  Raw bytes are kept;
 * decoded fields are split into librtlsdr-documented meanings and hypotheses.  The decode vector is the same as in
 * tests/unit/test_android_receiver_health.py (independent Python decoder).
 */
class TunerStateObservationTest {
    private val ni = (51 - 13) / 4
    private val si = (51 - 13) % 4
    private val pllw = longArrayOf(0x80, 0, 0x80, 0, (ni + (si shl 6)).toLong(), 0x34, 0x12)
    private fun native(stRaw: LongArray, pw: LongArray, retryRaw: Long = -1, retries: Long = 0) =
        LongArray(26) + longArrayOf(if (stRaw[0] >= 0) 1 else 0) + stRaw + longArrayOf(0, if (pw[0] >= 0) 1 else 0) + pw + longArrayOf(0, retries, retryRaw)

    @Test fun `the native layout is 18 fields and decodes raw bytes, or null when none was seen`() {
        val o = native(longArrayOf(0x69, 0, 0x0F, 0, 0x04), pllw)
        assertEquals(26 + TunerStateObservation.NATIVE_FIELDS, o.size)
        val t = TunerStateObservation.fromNative(o, 26)
        assertEquals(listOf(0x69, 0, 0x0F, 0, 0x04), t.statusRaw); assertEquals(pllw.map { it.toInt() }, t.pllWriteRaw)
        assertNull(t.vcoRetryRaw); assertTrue(t.observed)
        val none = TunerStateObservation.fromNative(native(LongArray(5) { -1 }, LongArray(7) { -1 }), 26)
        assertNull(none.statusRaw); assertNull(none.pllWriteRaw); assertFalse(none.observed)
        assertEquals(0x60, TunerStateObservation.fromNative(native(LongArray(5) { -1 }, LongArray(7) { -1 }, 0x60, 1), 26).vcoRetryRaw)
    }

    @Test fun `documented fields follow librtlsdr, hypotheses are kept apart`() {
        val m = TunerStateObservation.fromNative(native(longArrayOf(0x69, 0, 0x0F, 0, 0x04), pllw), 26).toMap()
        assertEquals(TunerStateObservation.SCHEMA, m["schema"])
        val dec = m["decoded"] as Map<*, *>
        assertEquals(mapOf("status_r0_is_r82xx_check_value" to true, "status_lock_before_programming" to true, "vco_fine_tune" to 2,
            "div_num_adjustment_by_librtlsdr" to 0, "div_num" to 4, "refdiv2" to false, "vco_current" to 4, "pw_sdm" to false,
            "nint" to 51, "sdm" to 0x1234), dec["documented"])
        assertEquals(mapOf("status_r2_low6_vco_band_before_programming" to 48), dec["hypothesis"])
    }

    @Test fun `fine tune above or below the reference is the divider adjustment librtlsdr makes`() {
        // R4 raw 0x0c -> reversed 0x30 -> fine tune 3 (> 2: div_num - 1); R4 raw 0x00 -> fine tune 0 (< 2: div_num + 1)
        fun adj(r4: Long) = ((TunerStateObservation.fromNative(native(longArrayOf(0x69, 0, 0x0F, 0, r4), pllw), 26).toMap()["decoded"]
            as Map<*, *>)["documented"] as Map<*, *>)["div_num_adjustment_by_librtlsdr"]
        assertEquals(-1, adj(0x0c)); assertEquals(1, adj(0x00)); assertEquals(0, adj(0x04))
        assertEquals(0x0F, TunerStateObservation.bitrev(0xF0)); assertEquals(0x80, TunerStateObservation.bitrev(0x01))
    }

    @Test fun `every timeline row carries tuner_state and the default is unobserved with null raw bytes`() {
        val m = CtrlSummary(11, 0, 1, 1, 1, List(7) { 0L }).toMap()["tuner_state"] as Map<*, *>
        assertEquals(TunerStateObservation.SCHEMA, m["schema"]); assertNull(m["status_read_raw"]); assertNull(m["pll_write_raw"])
        assertTrue(((m["decoded"] as Map<*, *>)["documented"] as Map<*, *>).isEmpty())
    }

    @Test fun `summary counts fine tune, divider and R2 low bits per frequency, bounded`() {
        val normal = TunerStateObservation.fromNative(native(longArrayOf(0x69, 0, 0x0F, 0, 0x04), pllw), 26)
        val adjusted = TunerStateObservation.fromNative(native(longArrayOf(0x69, 0, 0xFF, 0, 0x0c), pllw), 26)
        val rows = (1L..150L).map { s -> Triple(s, if (s % 6 == 2L) 90_300_000 else 90_500_000, if (s % 50 == 2L) adjusted else normal) } +
            Triple(151L, 90_500_000, TunerStateObservation.UNOBSERVED)
        val m = TunerStateObservation.summary(rows, maxSlots = 2)
        assertEquals(151, m["retunes"]); assertEquals(150, m["observed"])
        assertEquals(mapOf(2 to 147, 3 to 3), m["vco_fine_tune_counts"])
        val adj = m["div_num_adjusted_retunes"] as Map<*, *>
        assertEquals(3, adj["count"]); assertEquals(true, adj["truncated"]); assertEquals(2, (adj["slots"] as List<*>).size)
        val band = m["hypothesis_r2_low6_before_programming_by_hz"] as Map<*, *>
        assertEquals(mapOf(48 to 24, 63 to 1), band[90_300_000])
    }
}
