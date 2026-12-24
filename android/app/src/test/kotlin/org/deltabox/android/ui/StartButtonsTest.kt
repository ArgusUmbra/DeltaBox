package org.deltabox.android.ui

import org.deltabox.android.m21.OperatingMode
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** 010V: the start buttons' labels and the sessions they start (text changed, actions unchanged). */
class StartButtonsTest {
    @Test fun `labels say what each button starts`() {
        assertEquals("Start raw stream test (no sweep, no audio)", StartButtons.RAW_STREAM)
        assertEquals("Start Mode 1: synchronized dual sweep", StartButtons.sweep(OperatingMode.SYNCHRONISED_DUAL_SWEEP))
        assertEquals("Start Mode 2: sweep + fixed monitor", StartButtons.sweep(OperatingMode.SWEEP_PLUS_FIXED_MONITOR))
        assertFalse(StartButtons.RAW_STREAM.contains("M1") || StartButtons.RAW_STREAM.contains("Mode 1"))
        assertEquals("Start Mode 1: synchronized dual sweep (not available: no storage)",
            StartButtons.label(StartButtons.sweep(OperatingMode.SYNCHRONISED_DUAL_SWEEP), "no storage"))
    }

    @Test fun `each button starts the session it started before`() {
        assertNull(StartButtons.RAW_STREAM_SERVICE_MODE)                       // no extra: the service's default "m1"
        assertEquals("m3", StartButtons.sweepServiceMode(OperatingMode.SYNCHRONISED_DUAL_SWEEP))
        assertEquals("m21", StartButtons.sweepServiceMode(OperatingMode.SWEEP_PLUS_FIXED_MONITOR))
    }

    /** source checks: the activity uses these labels and actions, and the service default is still the raw stream test */
    @Test fun `the activity and the service are wired to them`() {
        val ui = File("src/main/kotlin/org/deltabox/android/ui")
        val act = File(ui, "MainActivity.kt").readText(); val svc = File(ui, "Session.kt").readText()
        assertTrue(act.contains("button(StartButtons.RAW_STREAM) { confirmStart() }"))
        assertTrue(act.contains("button(StartButtons.sweep(SessionHub.mode)) { confirmStartM2() }"))
        assertTrue(act.contains("putExtra(SessionService.EXTRA_MODE, StartButtons.sweepServiceMode(SessionHub.mode))"))
        assertFalse(act.contains("Start M1 test"))
        val raw = act.substringAfter("private fun confirmStart()").substringBefore("private fun confirmM4")
        assertTrue(raw.contains("startForegroundService(Intent(this, SessionService::class.java))") && !raw.contains("EXTRA_MODE"))
        assertTrue(svc.contains("val mode = intent?.getStringExtra(EXTRA_MODE) ?: \"m1\""))
    }
}
