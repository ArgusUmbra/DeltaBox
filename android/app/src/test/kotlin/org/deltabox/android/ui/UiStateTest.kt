package org.deltabox.android.ui

import org.deltabox.android.m2.CountingSink
import org.deltabox.android.m2.M2Status
import org.deltabox.android.m21.DspEngines
import org.deltabox.android.m21.DspPreflight
import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.DualSweepSession
import org.deltabox.android.m3.FakeRxD
import org.deltabox.android.record.CapacityReading
import org.deltabox.android.record.CapacityResult
import org.deltabox.android.record.CapacityStatus
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Preflight
import org.deltabox.android.record.SessionDir
import org.deltabox.android.record.StorageDecision
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.record.VfsStat
import org.deltabox.android.sb.SpiritBoxConfig
import org.deltabox.android.sb.SweepDirection
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.util.PriorityQueue

/**
 * Targeted JVM unit tests for Phase 2.1 UI responsiveness, config caching,
 * non-blocking async storage gate, session lifecycle phases and perf diagnostics.
 */
class UiStateTest {
    @get:Rule val tmp = TemporaryFolder()

    // ------------------------------------------------------------ 1. 50 Hz -> ~8 Hz coalescer
    @Test fun `render coalescer throttles 50 Hz live progress to 8 Hz and delivers structural transitions immediately`() {
        var now = 1_000L
        data class Scheduled(val at: Long, val seq: Long, val r: Runnable) : Comparable<Scheduled> {
            override fun compareTo(other: Scheduled) = compareValuesBy(this, other, { it.at }, { it.seq })
        }
        val pq = PriorityQueue<Scheduled>()
        var seq = 0L
        val delivered = ArrayList<Pair<Long, UiUpdateKind>>()
        val c = UiRenderCoalescer(
            minLiveIntervalMs = 125L,
            clockMs = { now },
            postImmediate = { r -> pq.add(Scheduled(now, seq++, r)) },
            postDelayed = { r, d -> pq.add(Scheduled(now + d, seq++, r)) },
            onDeliver = { k -> delivered += now to k },
        )

        // Simulate 50 Hz ticks over 1 000 ms (50 ticks, 20 ms apart)
        for (i in 0 until 50) {
            now = 1_000L + i * 20L
            while (pq.isNotEmpty() && pq.peek()!!.at <= now) pq.poll()!!.r.run()
            c.requestLive()
            while (pq.isNotEmpty() && pq.peek()!!.at <= now) pq.poll()!!.r.run()
        }
        // Drain final scheduled tick
        while (pq.isNotEmpty()) {
            val item = pq.poll()!!
            now = maxOf(now, item.at)
            item.r.run()
        }

        val liveTimes = delivered.filter { it.second == UiUpdateKind.LIVE_ONLY }.map { it.first }
        assertTrue("expected 5-10 Hz (5..10 renders/s), got ${liveTimes.size}", liveTimes.size in 5..10)
        assertTrue("most 50 Hz ticks must be coalesced: ${c.liveCoalesced.get()}", c.liveCoalesced.get() >= 38)
        assertTrue("spacing >= 125 ms", liveTimes.zipWithNext().all { (a, b) -> b - a >= 125L })

        // Structural transition upgrades a delayed live tick and executes immediately without waiting 125 ms
        now += 10L
        c.requestLive() // queued for +115 ms
        val beforeStruct = delivered.size
        c.requestStructural()
        while (pq.isNotEmpty() && pq.peek()!!.at <= now) pq.poll()!!.r.run()
        assertEquals(beforeStruct + 1, delivered.size)
        assertEquals(UiUpdateKind.STRUCTURAL, delivered.last().second)
    }

    // ------------------------------------------------------------ 2. Config validation & fingerprint cache
    @Test fun `config cache avoids redundant validation and recomputes only when settings or setup label change`() {
        val cache = SpiritBoxConfigCache()
        val base = SpiritBoxConfig.LEGACY_FM
        val e1 = cache.get(base, "setup-A")
        assertTrue(e1.validation.ok)
        assertEquals(1L, cache.recomputes.get())
        assertEquals(0L, cache.hits.get())

        repeat(50) {
            val hit = cache.get(base, "setup-A")
            assertEquals(e1.fingerprintSha256, hit.fingerprintSha256)
        }
        assertEquals(1L, cache.recomputes.get())
        assertEquals(50L, cache.hits.get())

        // Changing setup label or any config setting invalidates cache and recomputes once
        val e2 = cache.get(base, "setup-B")
        assertNotEquals(e1.fingerprintSha256, e2.fingerprintSha256)
        assertEquals(2L, cache.recomputes.get())

        val e3 = cache.get(base.copy(direction = SweepDirection.DESCENDING), "setup-B")
        assertNotEquals(e2.fingerprintSha256, e3.fingerprintSha256)
        assertEquals(3L, cache.recomputes.get())
    }

    // ------------------------------------------------------------ 3. Off-main-thread storage gate & stale rejection
    private class FailingCapacityTarget(override val description: String) : StorageTarget {
        override val kind = StorageKind.REMOVABLE
        override fun capacity(): CapacityReading = throw AssertionError("blocking capacity() must never be called on UI thread")
        override fun countFolders(prefix: String): Int = throw AssertionError("blocking countFolders() must never be called on UI thread")
        override fun createSession(name: String): SessionDir = error("unused")
    }

    private fun okDecision(freeBytes: Long = 10_000_000_000L): StorageDecision {
        val rd = CapacityReading(VfsStat(freeBytes, 64_000_000_000L), "test")
        val cap = CapacityResult(CapacityStatus.VERIFIED_FREE_SPACE, freeBytes, 100_000_000L, rd, "ok")
        return StorageDecision(ok = true, capacity = cap, reasons = emptyList(), internalOverride = false)
    }

    @Test fun `async storage gate never blocks caller, prevents overlaps, blocks passive probes while busy, and discards stale completions`() {
        var now = 10_000L
        val gate = AsyncStorageGate(nowMs = { now }, verifyMaxAgeMs = 600_000L)
        val t1 = FailingCapacityTarget("SanDisk-1")
        val t2 = FailingCapacityTarget("SanDisk-2")
        gate.setTarget(t1)

        // UI read never invokes capacity() on t1
        assertNull(gate.cachedDecision(t1))

        // Passive probe skipped while session is busy
        assertNull(gate.tryBeginPassiveProbe(t1, sessionBusy = true))
        val pGen = gate.tryBeginPassiveProbe(t1, sessionBusy = false)
        assertTrue(pGen != null)
        // Overlapping passive probe blocked
        assertNull(gate.tryBeginPassiveProbe(t1, sessionBusy = false))
        assertEquals(1L, gate.overlapsBlocked.get())
        assertTrue(gate.completePassiveProbe(t1, pGen!!, okDecision(8_000_000_000L), 12L))
        assertEquals(8_000_000_000L, gate.cachedDecision(t1)?.capacity?.freeBytes)

        // Explicit verification blocks overlapping verify calls
        val vGen = gate.tryBeginVerify(t1)!!
        assertNull(gate.tryBeginVerify(t1))
        assertEquals(2L, gate.overlapsBlocked.get())

        // Target switches mid-flight -> completion for t1 is discarded as stale!
        gate.setTarget(t2)
        assertFalse(gate.completeVerify(t1, vGen, okDecision(9_000_000_000L), 25L))
        assertEquals(1L, gate.staleDiscarded.get())
        assertNull(gate.verifiedFor(t2))
        assertNull(gate.cachedDecision(t2))

        // Fresh verify on t2 succeeds and stays cached for < 10 min
        val vGen2 = gate.tryBeginVerify(t2)!!
        assertTrue(gate.completeVerify(t2, vGen2, okDecision(12_000_000_000L), 18L))
        assertEquals(12_000_000_000L, gate.verifiedFor(t2)?.decision?.capacity?.freeBytes)
        assertEquals(12_000_000_000L, gate.cachedDecision(t2)?.capacity?.freeBytes)

        // After 10 min expiry, cachedDecision still returns passive snapshot without throwing or blocking
        now += 700_000L
        assertEquals(12_000_000_000L, gate.cachedDecision(t2)?.capacity?.freeBytes)
    }

    // ------------------------------------------------------------ 4. Lifecycle phase transitions & DualSweepSession hook
    @Test fun `session phases map accurately and DualSweepSession emits RUNNING, STOPPING, FINALIZING in order`() {
        assertEquals(SessionPhase.COMPLETED, SessionPhase.fromManifestStatus(M2Status.COMPLETE))
        assertEquals(SessionPhase.INCOMPLETE, SessionPhase.fromManifestStatus(M2Status.INCOMPLETE))
        assertEquals(SessionPhase.ABORTED, SessionPhase.fromManifestStatus(M2Status.ABORTED))
        assertEquals(SessionPhase.FAILED, SessionPhase.fromManifestStatus("UNKNOWN"))
        assertTrue(SessionPhase.FINALIZING.isActive && !SessionPhase.FINALIZING.isTerminal)
        assertTrue(SessionPhase.COMPLETED.isTerminal && !SessionPhase.COMPLETED.isActive)

        val rate = 64_000
        val cfg = DualConfig(
            base = M21Config(sweep = org.deltabox.android.m2.SweepPlan(dwellMs = 400), rate = rate, streamMs = 1_600,
                recordStartBytes = 6_400, recordBytes = 12_800, fftSize = 64, bufLen = 4096, stopTimeoutMs = 1_000),
            blockSamples = 640, maxStartLatenessMs = 150,
        )
        val storage = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = storage.createSession("PHASE_TEST")
        val pf = Preflight.run(dir, 4096)
        val phases = ArrayList<String>()
        val dsp = DspPreflight("test", 12.0, 9.0, 80.0, 110.0, true, 1.0, 3.0, 0)
        val s = DualSweepSession(
            cfg = cfg,
            rxA = FakeRxD(1, rate),
            rxB = FakeRxD(2, rate),
            dir = dir,
            meta = mapOf("run_id" to "PHASE_TEST", "simulated" to true),
            preflight = pf,
            audio = CountingSink(2_000),
            dspPreflight = dsp,
            engines = DspEngines.KOTLIN,
            onPhase = { synchronized(phases) { phases += it } },
        )
        val m = s.run()
        assertEquals(m["incomplete_reasons"].toString(), M2Status.COMPLETE, m["status"])
        assertEquals(listOf("RUNNING", "STOPPING", "FINALIZING"), phases)
    }

    // ------------------------------------------------------------ 5. Perf diagnostics formatting
    @Test fun `perf stats record render durations and format compact diagnostics`() {
        val perf = UiPerfStats()
        perf.recordRenderNs(1_500_000L, structural = false)
        perf.recordRenderNs(4_200_000L, structural = true)
        perf.permBoxRebuilds.incrementAndGet()
        perf.lastFinalizingMs.set(7_580L)
        val text = perf.formatSummary(null, SpiritBoxConfigCache(), AsyncStorageGate())
        assertTrue(text, "live=1 struct=1" in text)
        assertTrue(text, "permRebuilds=1" in text)
        assertTrue(text, "sealMs=7580ms" in text)
    }
}
