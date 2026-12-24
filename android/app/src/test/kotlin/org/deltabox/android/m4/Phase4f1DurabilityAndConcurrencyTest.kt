package org.deltabox.android.m4

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.record.Json
import org.deltabox.android.record.hex
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.nio.file.AtomicMoveNotSupportedException
import java.security.MessageDigest
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.CyclicBarrier
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/**
 * Phase 4F.1 — Durability, Transaction Journal Recovery, Strict Validation, Honest Persistence Outcomes,
 * and Atomic Admission Concurrency Regression Suite.
 *
 * NOTE: Failure scenarios below are deterministic simulated I/O & crash-boundary injections on host JVM;
 * they do not substitute for physical Android storage or power-loss testing.
 */
class Phase4f1DurabilityAndConcurrencyTest {
    @get:Rule
    val tmp = TemporaryFolder()

    private val t0 = Instant.parse("2026-12-20T21:00:00Z").toEpochMilli()
    private var now = t0
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val setup = "home-bench-v3x2"
    private val fp = M4Analyzer.fingerprint(
        cfg,
        mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)),
        setup,
        "0.11.1-p4f",
    )

    private fun model(id: String, createdMs: Long = t0, insufficient: Int = 0): Map<String, Any?> = linkedMapOf(
        "schema" to Bes.SCHEMA,
        "rules" to Bes.RULES,
        "baseline_id" to id,
        "created" to Instant.ofEpochMilli(createdMs).toString(),
        "fingerprint" to fp,
        "class_counts" to linkedMapOf(
            "INSUFFICIENT" to insufficient,
            "OCCUPIED" to 30,
            "QUIET" to 30,
            "UNSTABLE" to 10,
            "UNCERTAIN" to (30 - insufficient),
        ),
        "frequencies" to (0 until 100).map { mapOf("hz" to 88_100_000 + it * 200_000) },
    )

    private fun manifest(id: String): Map<String, Any?> =
        GateFixtures.manifest(id, fp) + mapOf("status" to "COMPLETE", "incomplete_reasons" to emptyList<String>())

    private fun shaBytes(f: File): String =
        hex(MessageDigest.getInstance("SHA-256").digest(f.readBytes()))

    private fun seedActiveAndCandidate(dir: File): Triple<BaselineRegistry, Pair<String, String>, Pair<String, String>> {
        val reg = BaselineRegistry(dir) { now }
        val m1 = model("bes_1", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        reg.consider(manifest("bes_1"), m1, sha1)
        assertEquals(emptyList<String>(), reg.activateCandidate("bes_1", sha1, "operator", cfg = cfg, setupLabel = setup).second)

        val m2 = model("bes_2", createdMs = t0 + 60_000L)
        val sha2 = Bes.sha256(m2)
        now = t0 + 120_000L
        reg.consider(manifest("bes_2"), m2, sha2)
        return Triple(reg, "bes_1" to sha1, "bes_2" to sha2)
    }

    // ------------------------------------------------------------------ 1. Atomic move unsupported / failed
    @Test
    fun `atomic move unsupported fails closed without deleting target or writing phantom audit events`() {
        val (_, active1, cand2) = seedActiveAndCandidate(tmp.root)
        val regFile = File(tmp.root, BaselineRegistry.REGISTRY_FILE)
        val eventsFile = File(tmp.root, BaselineRegistry.EVENTS_FILE)
        val regBytesBefore = regFile.readBytes()
        val eventsBytesBefore = eventsFile.readBytes()

        val unsupportedWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw AtomicReplaceFailedException(
                        "atomic replacement unsupported",
                        AtomicMoveNotSupportedException("tmp", target.name, "simulated fs without ATOMIC_MOVE"),
                    )
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, unsupportedWriter)
        val res = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, res.status)
        assertEquals(active1.second, res.verifiedActiveSha)
        // Destination file preserved byte-for-byte (never deleted!) and zero phantom events appended!
        assertTrue(regBytesBefore.contentEquals(regFile.readBytes()))
        assertTrue(eventsBytesBefore.contentEquals(eventsFile.readBytes()))
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
    }

    // ------------------------------------------------------------------ 2. Post-replacement directory sync failure
    @Test
    fun `post-replacement directory sync failure reports COMMITTED_AUDIT_WARNING rather than uncommitted failure`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val dirSyncFailWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                val res = DurableFileWriter.DEFAULT.writeAtomic(target, content)
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw PostCommitDirSyncException("simulated EIO on parent dir fsync after rename")
                }
                return res
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, dirSyncFailWriter)
        val res = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING, res.status)
        assertEquals(cand2.second, res.verifiedActiveSha)
        assertEquals(cand2.second, reg.activeSha())
        assertTrue(res.warnings.any { "parent dir fsync" in it })
        // Phase 4F.2 strict durability: tx journal MUST be retained, committed audit events DEFERRED, and mutations/VPR BLOCKED!
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertFalse(reg.events().any { it["event"] == "ACTIVATED" && it["sha256"] == cand2.second })
        assertNotNull(reg.blockedReason())
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Recovery once directory sync succeeds reconciles the deferred audit events and unblocks cleanly!
        val restarted = BaselineRegistry(tmp.root) { now + 2_000L }
        val rep = restarted.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_COMMITTED, rep.status)
        assertEquals(2, rep.reconciledEventCount)
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(restarted.events().any { it["event"] == "ACTIVATED" && it["sha256"] == cand2.second })
        assertTrue(restarted.forInvestigation(cfg, setup) is BaselineUse.Usable)
    }

    // ------------------------------------------------------------------ 3. Ambiguous replacement error (disk actually replaced)
    @Test
    fun `ambiguous replacement exception after actual replacement reports INDETERMINATE and preserves tx journal`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val ambiguousWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                val res = DurableFileWriter.DEFAULT.writeAtomic(target, content)
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    // Generic IOException AFTER target was replaced on disk (ambiguous!)
                    throw IOException("simulated ambiguous I/O error after move")
                }
                return res
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, ambiguousWriter)
        val res = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, res.status)
        assertEquals(cand2.second, res.verifiedActiveSha)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertNotNull(reg.blockedReason())
        // VPR and further mutations MUST be blocked while indeterminate
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Fresh restart recovery verifies disk matches intended hash and reconciles missing audit events cleanly!
        val restarted = BaselineRegistry(tmp.root) { now + 1000L }
        val rep = restarted.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_COMMITTED, rep.status)
        assertEquals(2, rep.reconciledEventCount) // SUPERSEDED + ACTIVATED
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(cand2.second, restarted.activeSha())
        assertTrue(restarted.forInvestigation(cfg, setup) is BaselineUse.Usable)
    }

    // ------------------------------------------------------------------ 4. Interrupted tx BEFORE registry replacement
    @Test
    fun `interrupted transaction before registry replacement recovers cleanly with zero phantom events and is idempotent`() {
        val (_, active1, cand2) = seedActiveAndCandidate(tmp.root)
        val eventsBefore = File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()

        // Simulate crash immediately after tx journal was written, BEFORE baseline_registry.json replacement
        val crashBeforeReplace = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw Error("simulated sudden process kill before registry replace")
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }
        val crashingReg = BaselineRegistry.withWriter(tmp.root, { now }, crashBeforeReplace)
        try {
            crashingReg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        } catch (_: Throwable) {
            // Even though catch in executeTransaction catches Throwable, verify tx file scenario directly:
        }
        // Explicitly simulate hard crash leaving TX_FILE behind with previous registry untouched
        val prevSha = shaBytes(File(tmp.root, BaselineRegistry.REGISTRY_FILE))
        val txDoc = linkedMapOf<String, Any?>(
            "schema" to BaselineRegistry.TX_SCHEMA,
            "tx_id" to "tx-pre-commit-001",
            "mutation" to "ACTIVATE",
            "created_at" to Instant.ofEpochMilli(now).toString(),
            "baseline_id" to cand2.first,
            "sha256" to cand2.second,
            "prev_registry_exists" to true,
            "prev_registry_sha256" to prevSha,
            "intended_registry_sha256" to "f".repeat(64),
            "intended_events" to listOf(
                mapOf("schema" to BaselineRegistry.EVENT_SCHEMA, "seq" to 4L, "tx_id" to "tx-pre-commit-001", "event_id" to "tx-pre-commit-001:0", "event" to "ACTIVATED"),
            ),
            "state" to "INTENT_WRITTEN",
        )
        File(tmp.root, BaselineRegistry.TX_FILE).writeText(Json.write(txDoc))

        // First restart recovery
        val reg1 = BaselineRegistry(tmp.root) { now + 5_000L }
        val r1 = reg1.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_ROLLED_BACK, r1.status)
        assertEquals(0, r1.reconciledEventCount)
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(active1.second, reg1.activeSha())
        assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))

        // Second restart recovery -> strictly idempotent CLEAN
        val reg2 = BaselineRegistry(tmp.root) { now + 10_000L }
        val r2 = reg2.recoverIfNeeded()
        assertEquals(RecoveryStatus.CLEAN, r2.status)
        assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))
    }

    // ------------------------------------------------------------------ 5 & 6. Interrupted recovery after partial audit append + torn line + repeated restarts
    @Test
    fun `interrupted recovery after partial audit append and torn line preserves history bytes and reconciles idempotently`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val eventsFile = File(tmp.root, BaselineRegistry.EVENTS_FILE)
        val initialEventCount = BaselineRegistry(tmp.root) { now }.events().size

        // Fail on the 2nd appendLine (after SUPERSEDED succeeds, fail before ACTIVATED!)
        val appendCalls = AtomicInteger(0)
        val failSecondEvent = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String) = DurableFileWriter.DEFAULT.writeAtomic(target, content)
            override fun appendLine(target: File, line: String): AtomicWriteResult {
                if (appendCalls.incrementAndGet() == 2) {
                    // Simulate torn half-written JSON line without trailing newline before I/O failure!
                    target.appendBytes("""{"schema":"deltabox.baseline_registry_event/1","seq":99,"trun""".toByteArray(Charsets.UTF_8))
                    throw IOException("simulated I/O failure mid-append on ACTIVATED event")
                }
                return DurableFileWriter.DEFAULT.appendLine(target, line)
            }
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, failSecondEvent)
        val res = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING, res.status)
        assertEquals(cand2.second, res.verifiedActiveSha)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        val bytesBeforeRecovery = eventsFile.readBytes()

        // First restart recovery: preserves historical bytes + torn line verbatim, reconciles ONLY missing ACTIVATED + TX_RECOVERED!
        val r1Reg = BaselineRegistry(tmp.root) { now + 5_000L }
        val r1 = r1Reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_COMMITTED, r1.status)
        assertEquals(1, r1.reconciledEventCount) // ONLY ACTIVATED (SUPERSEDED was already present!)
        assertTrue(r1.auditIntegrityWarnings.toString(), r1.auditIntegrityWarnings.any { "malformed or torn" in it })
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())

        // Historical prefix preserved byte-for-byte (including the torn line — never rewritten!)
        val bytesAfterR1 = eventsFile.readBytes()
        assertTrue(bytesAfterR1.size > bytesBeforeRecovery.size)
        assertTrue(bytesAfterR1.copyOfRange(0, bytesBeforeRecovery.size).contentEquals(bytesBeforeRecovery))

        val eventsAfterR1 = r1Reg.events()
        // Exactly 1 SUPERSEDED, 1 ACTIVATED for cand2, 1 TX_RECOVERED (zero duplicates!)
        assertEquals(1, eventsAfterR1.count { it["event"] == "SUPERSEDED" })
        assertEquals(1, eventsAfterR1.count { it["event"] == "ACTIVATED" && it["sha256"] == cand2.second })
        assertEquals(1, eventsAfterR1.count { it["event"] == "TX_RECOVERED" })
        assertEquals(initialEventCount + 3, eventsAfterR1.size)

        // Repeated restarts (2nd and 3rd): zero duplicate events, file bytes unchanged, warning still surfaced
        val r2Reg = BaselineRegistry(tmp.root) { now + 10_000L }
        val r2 = r2Reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.CLEAN, r2.status)
        assertTrue(r2.auditIntegrityWarnings.isNotEmpty())
        assertTrue(bytesAfterR1.contentEquals(eventsFile.readBytes()))

        // Also test idempotency when TX_FILE was NOT deleted after reconciliation (crash before tx delete)
        val r3Reg = BaselineRegistry(tmp.root) { now + 15_000L }
        val r3 = r3Reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.CLEAN, r3.status)
        assertEquals(eventsAfterR1.size, r3Reg.events().size)
    }

    // ------------------------------------------------------------------ 7. Registry matches NEITHER previous NOR intended hash
    @Test
    fun `registry hash matching neither previous nor intended fails closed and preserves tx journal`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val txDoc = linkedMapOf<String, Any?>(
            "schema" to BaselineRegistry.TX_SCHEMA,
            "tx_id" to "tx-divergent-001",
            "mutation" to "ACTIVATE",
            "created_at" to Instant.ofEpochMilli(now).toString(),
            "baseline_id" to cand2.first,
            "sha256" to cand2.second,
            "prev_registry_exists" to true,
            "prev_registry_sha256" to "1".repeat(64),
            "intended_registry_sha256" to "2".repeat(64),
            "intended_events" to emptyList<Any>(),
            "state" to "INTENT_WRITTEN",
        )
        val txFile = File(tmp.root, BaselineRegistry.TX_FILE)
        txFile.writeText(Json.write(txDoc))

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertTrue(rep.isBlocked)
        assertTrue(txFile.exists()) // NEVER deleted or overwritten!
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)
        val mut = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, mut.status)
    }

    // ------------------------------------------------------------------ 8. Missing registry alongside existing historical artifacts
    @Test
    fun `missing baseline_registry json alongside historical models or audit log fails closed without resetting empty`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val regFile = File(tmp.root, BaselineRegistry.REGISTRY_FILE)
        assertTrue(regFile.delete()) // Registry missing while baselines/ and events.jsonl still exist!

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertTrue(rep.message, rep.message.contains("missing while existing historical evidence is present"))
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // All mutating paths refuse rather than creating a fresh empty registry!
        val m3 = model("bes_3", createdMs = t0 + 180_000L)
        val cons = reg.considerDetailed(manifest("bes_3"), m3, Bes.sha256(m3))
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, cons.status)
        assertFalse(regFile.exists()) // Still NOT silently recreated!

        val rej = reg.rejectCandidateDetailed(cand2.first, cand2.second, "test", "operator")
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, rej.status)
        assertFalse(regFile.exists())
    }

    // ------------------------------------------------------------------ 9. Malformed registry and malformed tx journal
    @Test
    fun `malformed baseline_registry json and malformed tx journal fail closed without overwriting`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)
        val regFile = File(tmp.root, BaselineRegistry.REGISTRY_FILE)
        val corruptRegistry = "{corrupt-registry-json"
        regFile.writeText(corruptRegistry)

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertEquals(corruptRegistry, regFile.readText()) // Preserved untouched!
        val m3 = model("bes_3", createdMs = t0 + 180_000L)
        val cons = reg.considerDetailed(manifest("bes_3"), m3, Bes.sha256(m3))
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, cons.status)
        assertEquals(corruptRegistry, regFile.readText()) // Never wiped!

        // Now test malformed tx journal in a clean folder
        val dir2 = tmp.newFolder("malformed_tx")
        seedActiveAndCandidate(dir2)
        val txFile = File(dir2, BaselineRegistry.TX_FILE)
        val corruptTx = "{broken-tx"
        txFile.writeText(corruptTx)
        val reg2 = BaselineRegistry(dir2) { now }
        val rep2 = reg2.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep2.status)
        assertEquals(corruptTx, txFile.readText()) // Preserved untouched!
        assertTrue(reg2.forInvestigation(cfg, setup) is BaselineUse.Refused)
    }

    // ------------------------------------------------------------------ 10. consider() failure & rejectCandidateAsync persistence failure
    @Test
    fun `consider model failure and rejectCandidateAsync replacement failure leave prior state intact with zero phantom events`() {
        val (_, active1, cand2) = seedActiveAndCandidate(tmp.root)
        val eventsBefore = File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()

        val failModelAndReject = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.parentFile?.name == "baselines" || target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw AtomicReplaceFailedException("simulated write error on ${target.name}")
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, failModelAndReject)
        // consider() fails cleanly at model write before touching registry or audit log
        val m3 = model("bes_3", createdMs = t0 + 180_000L)
        val cons = reg.considerDetailed(manifest("bes_3"), m3, Bes.sha256(m3))
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, cons.status)
        assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))

        // rejectCandidateAsync fails cleanly at registry replace with ZERO phantom REJECTED events
        val ctrl = AsyncBaselineRegistryController(reg, nowMs = { now })
        try {
            val done = CountDownLatch(1)
            val outRef = AtomicReference<BaselineOpOutcome>()
            ctrl.rejectCandidateAsync(cand2.first, cand2.second, "noisy", "operator", cfg, setup) { o, _ ->
                outRef.set(o)
                done.countDown()
            }
            assertTrue(done.await(5, TimeUnit.SECONDS))
            assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, outRef.get().persistenceStatus)
            assertEquals(active1.second, reg.activeSha())
            assertEquals("CANDIDATE", reg.latestPendingCandidate()?.get("status"))
            assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))
        } finally {
            ctrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 11. Simultaneous acquisition & mutation admission + BES finalization without deadlock
    @Test
    fun `shared OperationAdmissionGate enforces strict mutual exclusion while allowing internal BES finalization without deadlock`() {
        val (reg, _, cand2) = seedActiveAndCandidate(tmp.root)
        val gate = OperationAdmissionGate()
        val ctrl = AsyncBaselineRegistryController(reg, admissionGate = gate, nowMs = { now })
        val pool = Executors.newFixedThreadPool(2)
        try {
            // Stress 25 simultaneous races between acquisition admission and operator mutation admission
            repeat(25) { round ->
                val barrier = CyclicBarrier(2)
                val acqWon = AtomicBoolean(false)
                val mutWon = AtomicBoolean(false)
                val f1 = pool.submit {
                    barrier.await(5, TimeUnit.SECONDS)
                    val res = gate.tryAcquireForAcquisition("vpr-$round")
                    if (res is AdmissionResult.Granted) {
                        acqWon.set(true)
                        Thread.sleep(2)
                        gate.release(res.lease)
                    }
                }
                val f2 = pool.submit {
                    barrier.await(5, TimeUnit.SECONDS)
                    val res = gate.tryAcquireForRegistryMutation("act-$round")
                    if (res is AdmissionResult.Granted) {
                        mutWon.set(true)
                        Thread.sleep(2)
                        gate.release(res.lease)
                    }
                }
                f1.get(5, TimeUnit.SECONDS)
                f2.get(5, TimeUnit.SECONDS)
                // Strictly mutually exclusive: never both winners simultaneously (and at least 1 wins!)
                assertTrue("round $round: acq=${acqWon.get()} mut=${mutWon.get()}", acqWon.get() xor mutWon.get())
            }

            // While an acquisition lease IS active, operator activation MUST be denied, yet internal BES considerBaselineBlocking MUST succeed without deadlock!
            val acq = gate.tryAcquireForAcquisition("m4bes") as AdmissionResult.Granted
            val actOutcome = AtomicReference<BaselineOpOutcome>()
            val started = ctrl.activateCandidateAsync(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup) { o, _ ->
                actOutcome.set(o)
            }
            assertFalse(started)
            assertEquals(BaselinePersistenceStatus.REFUSED, actOutcome.get().persistenceStatus)
            assertTrue(actOutcome.get().message.contains("ACQUISITION_ACTIVE"))

            // Internal BES finalization runs on serialized registry executor cleanly without deadlock!
            val m3 = model("bes_3", createdMs = t0 + 180_000L)
            val (consRes, snap) = ctrl.considerBaselineBlocking(manifest("bes_3"), m3, Bes.sha256(m3), cfg, setup)
            assertEquals(BaselinePersistenceStatus.COMMITTED, consRes.status)
            assertEquals("bes_3", snap.pendingCandidate?.get("baseline_id"))

            assertTrue(gate.release(acq.lease))
            assertTrue(gate.isIdle)
        } finally {
            pool.shutdownNow()
            ctrl.shutdown()
        }
    }

    // ------------------------------------------------------------------ 12. Stale confirmation dialog identity revalidation
    @Test
    fun `stale confirmation dialog baseline identity and candidate state are refused`() {
        val (reg, active1, cand2) = seedActiveAndCandidate(tmp.root)
        val usable1 = reg.forInvestigation(cfg, setup)
        assertTrue(usable1 is BaselineUse.Usable)

        // Exact match passes
        assertNull(ConfirmationIdentityGuard.verifyConfirmedVprBaseline(active1.first, active1.second, usable1))
        // Different SHA (e.g. baseline switched after dialog opened) -> refused!
        val mismatchSha = ConfirmationIdentityGuard.verifyConfirmedVprBaseline(active1.first, cand2.second, usable1)
        assertNotNull(mismatchSha)
        assertTrue(mismatchSha!!, mismatchSha.contains("active baseline changed since confirmation"))
        // Different ID -> refused!
        val mismatchId = ConfirmationIdentityGuard.verifyConfirmedVprBaseline("other_id", active1.second, usable1)
        assertNotNull(mismatchId)
        assertTrue(mismatchId!!, mismatchId.contains("baseline ID changed"))
        // Refused BaselineUse -> refused!
        val refusedUse = ConfirmationIdentityGuard.verifyConfirmedVprBaseline(active1.first, active1.second, BaselineUse.Refused("expired"))
        assertNotNull(refusedUse)

        // Candidate dialog revalidation: passes while CANDIDATE, fails once activated or unresolved issue present
        val snapCand = BaselineRegistrySnapshot(entries = reg.entries())
        assertNull(ConfirmationIdentityGuard.verifyConfirmedCandidate(cand2.first, cand2.second, snapCand))
        val snapBlocked = snapCand.copy(unresolvedIssueDetail = "tx journal pending")
        assertNotNull(ConfirmationIdentityGuard.verifyConfirmedCandidate(cand2.first, cand2.second, snapBlocked))
        assertEquals(emptyList<String>(), reg.activateCandidate(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup).second)
        val snapActivated = BaselineRegistrySnapshot(entries = reg.entries())
        val staleCandErr = ConfirmationIdentityGuard.verifyConfirmedCandidate(cand2.first, cand2.second, snapActivated)
        assertNotNull(staleCandErr)
        assertTrue(staleCandErr!!, staleCandErr.contains("now VALID"))
    }

    // ------------------------------------------------------------------ 13. Monotonic snapshot versions, opKind protection, executor failure, process-wide outcome across rotation
    @Test
    fun `snapshot versions never regress, inspect and refresh preserve mutation opKind, executor rejection releases lease, and onOutcome survives rotation`() {
        val (_, _, cand2) = seedActiveAndCandidate(tmp.root)

        val enterReplace = CountDownLatch(1)
        val releaseReplace = CountDownLatch(1)
        val blockingWriter = object : DurableFileWriter {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    enterReplace.countDown()
                    assertTrue(releaseReplace.await(5, TimeUnit.SECONDS))
                }
                return DurableFileWriter.DEFAULT.writeAtomic(target, content)
            }
            override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
            override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
            override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
            override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
        }
        val reg = BaselineRegistry.withWriter(tmp.root, { now }, blockingWriter)
        val gate = OperationAdmissionGate()
        val maxSeenVersion = AtomicLong(-1L)
        val regressed = AtomicBoolean(false)
        val processWideOutcomes = java.util.Collections.synchronizedList(ArrayList<BaselineOpOutcome>())
        val ctrl = AsyncBaselineRegistryController(
            registry = reg,
            admissionGate = gate,
            nowMs = { now },
            onSnapshot = { s ->
                val prev = maxSeenVersion.getAndSet(s.stateVersion)
                if (s.stateVersion < prev) regressed.set(true)
            },
            onOutcome = { processWideOutcomes += it },
        )
        try {
            val initLatch = CountDownLatch(1)
            ctrl.initializeAsync(cfg, setup) { initLatch.countDown() }
            assertTrue(initLatch.await(5, TimeUnit.SECONDS))

            val activityCallbackFired = AtomicBoolean(false)
            assertTrue(ctrl.activateCandidateAsync(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup) { _, _ ->
                activityCallbackFired.set(true)
            })
            assertTrue(enterReplace.await(5, TimeUnit.SECONDS))
            assertEquals(BaselineOpKind.ACTIVATING, ctrl.snapshot.opKind)
            assertTrue(gate.isRegistryMutationActive)

            // Concurrent inspectEntryAsync & refreshAsync while ACTIVATING MUST NOT clobber opKind!
            ctrl.inspectEntryAsync(0, cfg, setup)
            assertEquals(BaselineOpKind.ACTIVATING, ctrl.snapshot.opKind)
            ctrl.refreshAsync(cfg, setup)
            assertEquals(BaselineOpKind.ACTIVATING, ctrl.snapshot.opKind)

            // Simulate Activity onDestroy / rotation while mutation is in flight
            ctrl.invalidatePendingCallbacks()
            releaseReplace.countDown()

            // Wait for activation + queued tasks to settle
            val settle = CountDownLatch(1)
            ctrl.refreshAsync(cfg, setup) { settle.countDown() }
            assertTrue(settle.await(5, TimeUnit.SECONDS))

            assertFalse("snapshot stateVersion must never regress", regressed.get())
            assertFalse("detached Activity callback must not fire after rotation", activityCallbackFired.get())
            assertTrue("process-wide onOutcome must survive Activity rotation", processWideOutcomes.any {
                it.kind == BaselineOpKind.ACTIVATING && it.persistenceStatus == BaselinePersistenceStatus.COMMITTED
            })
            assertTrue("admission gate must be released after authoritative publication", gate.isIdle)
        } finally {
            ctrl.shutdown()
        }

        // Executor submission failure (RejectedExecutionException) MUST release admission lease cleanly!
        val rejectingExec = object : java.util.concurrent.AbstractExecutorService() {
            override fun execute(command: Runnable) { throw RejectedExecutionException("simulated shutdown executor") }
            override fun shutdown() {}
            override fun shutdownNow(): MutableList<Runnable> = mutableListOf()
            override fun isShutdown(): Boolean = true
            override fun isTerminated(): Boolean = true
            override fun awaitTermination(timeout: Long, unit: TimeUnit): Boolean = true
        }
        val gate2 = OperationAdmissionGate()
        val ctrl2 = AsyncBaselineRegistryController(reg, admissionGate = gate2, executor = rejectingExec, nowMs = { now })
        val rejOut = AtomicReference<BaselineOpOutcome>()
        val started = ctrl2.activateCandidateAsync("bes_2", cand2.second, "operator", cfg = cfg, setupLabel = setup) { o, _ ->
            rejOut.set(o)
        }
        assertFalse(started)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, rejOut.get().persistenceStatus)
        assertTrue("admission gate must NOT be stranded on executor rejection", gate2.isIdle)
        assertFalse(ctrl2.snapshot.mutationInFlight)
    }
}
