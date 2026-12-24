package org.deltabox.android.m3

import org.deltabox.android.record.BesDiagnostics
import org.deltabox.android.record.BesDiagnostics.Stage
import org.junit.Assert.*
import org.junit.Test
import java.nio.file.Files

class BesDiagnosticsTest {
    @Test fun phasesAndOverflowRetainPeaks() {
        var now = 0L
        val d = BesDiagnostics { now }
        repeat(2049) { i ->
            d.finalizing = i >= 1440
            d.sample(now, i.toLong(), null, false, 77, 300, 0)
            now += 5_000_000_000L
        }
        val result = d.summary("x")
        assertEquals(2048, result["samples"])
        assertEquals(1, result["overflow"])
        val peaks = result["sampled_max"] as List<*>
        assertEquals(1439L, (peaks[0] as List<*>)[5])
        assertEquals(2048L, (peaks[1] as List<*>)[5])
        assertEquals(0L, result["missed_periods"])
    }

    @Test fun unavailableIsNotZeroAndInterruptionCannotClaimCompletion() {
        var now = 0L
        val d = BesDiagnostics(4) { now }
        d.queues = { error("probe unavailable") }
        d.sample(0, null, null, true, null, null, null)
        d.sample(15_000_000_000L, null, null, false, null, null, null)
        assertTrue(runCatching { d.measure(Stage.SEAL) { now = 11; error("interrupted") } }.isFailure)
        val r = d.summary("interrupted")
        assertEquals(2L, r["missed_periods"])
        assertEquals(1, (r["probe_failures"] as List<*>)[6])
        assertEquals(false, r["application_finalized"])
        assertNull(r["seal_sha256"])
        assertEquals(11L, ((r["stages"] as Map<*, *>)["SEAL"] as List<*>)[1])
    }

    @Test fun profileClocksDoNotAffectTheProtectionCadence() {
        val monitor = SessionResourceMonitor(heapProbe = { 88L to 100L })
        val p = BesDiagnostics()
        BesDiagnostics.current.set(p)
        try {
            assertNull(monitor.poll(0).stopReason)
            repeat(10) { p.sample(it * 5_000_000_000L, null, null, false, null, null, null) }
            assertNull(monitor.poll(4999).stopReason)
            assertNotNull(monitor.poll(5000).stopReason)
            assertNotNull(SessionResourceMonitor(heapProbe = { 94L to 100L }).poll(0).stopReason)
        } finally {
            BesDiagnostics.current.remove()
        }
    }

    @Test fun receiptIsOutsideEvidenceAndCreateOnly() {
        val dir = Files.createTempDirectory("dbx-receipt").toFile()
        val d = BesDiagnostics(1)
        d.seal = "a".repeat(64)
        d.sample(1, 10, null, false, 60, 230, 1)
        d.publish(dir,"test")
        val first = dir.resolve("bes_diagnostics/test.json").readText()
        assertTrue(first.contains(d.seal!!))
        assertTrue(runCatching { d.publish(dir, "test") }.isFailure)
        assertEquals(first, dir.resolve("bes_diagnostics/test.json").readText())
    }
}
