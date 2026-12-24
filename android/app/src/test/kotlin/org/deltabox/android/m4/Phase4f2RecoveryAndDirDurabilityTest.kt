package org.deltabox.android.m4

import org.deltabox.android.m21.M21Config
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.record.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/**
 * Phase 4F.2 — Strict Directory Durability, Transaction Finalization, and First-Ever Initialization Recovery Tests.
 *
 * Exercises production [BaselineRegistry] persistence ordering through injectable [DurableFileWriter] boundaries.
 * NOTE: Simulated JVM failure injections do not substitute for physical Android storage or power-loss validation.
 */
class Phase4f2RecoveryAndDirDurabilityTest {
    @get:Rule
    val tmp = TemporaryFolder()

    private val t0 = Instant.parse("2026-12-20T22:00:00Z").toEpochMilli()
    private var now = t0
    private val cfg = DualConfig(base = M21Config(streamMs = M4Protocol.INVESTIGATION_STREAM_MS))
    private val setup = "home-bench-v3x2"
    private val fp = M4Analyzer.fingerprint(
        cfg,
        mapOf("RX-A" to mapOf("tuner_type" to 5), "RX-B" to mapOf("tuner_type" to 5)),
        setup,
        "0.11.2-p4f",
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

    private open class DelegatingWriter : DurableFileWriter {
        override fun writeAtomic(target: File, content: String) = DurableFileWriter.DEFAULT.writeAtomic(target, content)
        override fun appendLine(target: File, line: String) = DurableFileWriter.DEFAULT.appendLine(target, line)
        override fun deleteIfExists(target: File) = DurableFileWriter.DEFAULT.deleteIfExists(target)
        override fun syncDirectory(dir: File, contextLabel: String) = DurableFileWriter.DEFAULT.syncDirectory(dir, contextLabel)
        override fun moveAtomicNoReplace(source: File, target: File) = DurableFileWriter.DEFAULT.moveAtomicNoReplace(source, target)
    }

    private fun seedActiveAndCandidate(dir: File): Pair<Pair<String, String>, Pair<String, String>> {
        val reg = BaselineRegistry(dir) { now }
        val m1 = model("bes_1", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        reg.consider(manifest("bes_1"), m1, sha1)
        assertEquals(emptyList<String>(), reg.activateCandidate("bes_1", sha1, "operator", cfg = cfg, setupLabel = setup).second)

        val m2 = model("bes_2", createdMs = t0 + 60_000L)
        val sha2 = Bes.sha256(m2)
        now = t0 + 120_000L
        reg.consider(manifest("bes_2"), m2, sha2)
        return ("bes_1" to sha1) to ("bes_2" to sha2)
    }

    // ------------------------------------------------------------------ 1. Intent dir-sync failure prevents model and registry writes
    @Test
    fun `intent directory sync failure aborts before model write and registry replacement`() {
        val m1 = model("bes_first", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val modelWrites = AtomicInteger(0)
        val registryWrites = AtomicInteger(0)

        val writer = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.parentFile?.name == "baselines") modelWrites.incrementAndGet()
                if (target.name == BaselineRegistry.REGISTRY_FILE) registryWrites.incrementAndGet()
                val res = super.writeAtomic(target, content)
                if (target.name == BaselineRegistry.TX_FILE) {
                    throw PostCommitDirSyncException("simulated intent dir sync failure")
                }
                return res
            }
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, writer)
        val res = reg.considerDetailed(manifest("bes_first"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, res.status)
        assertEquals(0, modelWrites.get())
        assertEquals(0, registryWrites.get())
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())
        assertFalse(File(tmp.root, BaselineRegistry.REGISTRY_FILE).exists())
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(0, reg.events().size)
    }

    // ------------------------------------------------------------------ 2. Model dir-sync failure prevents registry commit
    @Test
    fun `model directory sync failure prevents registry commit, retains tx journal, and recovers cleanly via quarantine`() {
        val m1 = model("bes_first_model_sync", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val registryWrites = AtomicInteger(0)

        val writer = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) registryWrites.incrementAndGet()
                val res = super.writeAtomic(target, content)
                if (target.parentFile?.name == "baselines") {
                    throw PostCommitDirSyncException("simulated model dir sync failure")
                }
                return res
            }
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, writer)
        val res = reg.considerDetailed(manifest("bes_first_model_sync"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, res.status)
        assertEquals(0, registryWrites.get())
        assertFalse(File(tmp.root, BaselineRegistry.REGISTRY_FILE).exists())
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(File(tmp.root, "baselines/$sha1.json").isFile)
        assertNotNull(reg.blockedReason())
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Startup recovery quarantines the uncommitted model cleanly and allows subsequent initialization!
        val restarted = BaselineRegistry(tmp.root) { now + 5_000L }
        val rep = restarted.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_ROLLED_BACK, rep.status)
        assertNotNull(rep.quarantinedModelPath)
        assertTrue(File(rep.quarantinedModelPath!!).isFile)
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())

        // Subsequent first-time consider succeeds cleanly
        val okRes = restarted.considerDetailed(manifest("bes_first_model_sync"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.COMMITTED, okRes.status)
        assertEquals(1, restarted.entries().size)
    }

    // ------------------------------------------------------------------ 3, 4, 5. Registry dir-sync failure -> repeated recovery failure -> successful recovery
    @Test
    fun `registry dir sync failure retains journal and defers audit events and repeated recovery sync failure stays blocked until sync succeeds`() {
        val (_, cand2) = seedActiveAndCandidate(tmp.root)
        val eventsBefore = File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()

        val writer = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                val res = super.writeAtomic(target, content)
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw PostCommitDirSyncException("simulated registry parent-dir fsync EIO")
                }
                return res
            }
        }

        val reg = BaselineRegistry.withWriter(tmp.root, { now }, writer)
        val res = reg.activateCandidateDetailed(cand2.first, cand2.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING, res.status)
        assertEquals(cand2.second, res.verifiedActiveSha)
        assertTrue(res.message.contains("UNRESOLVED DIRECTORY DURABILITY"))
        // Journal RETAINED, audit events DEFERRED (byte-for-byte unchanged!), mutations & VPR BLOCKED!
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))
        assertNotNull(reg.blockedReason())
        assertTrue(reg.forInvestigation(cfg, setup) is BaselineUse.Refused)
        assertEquals(BaselinePersistenceStatus.INDETERMINATE, reg.rejectCandidateDetailed(cand2.first, cand2.second, "nope", "operator").status)

        // Repeated directory-sync failure DURING recovery: journal stays intact, audit events STILL deferred, remains BLOCKED!
        val failRecoverySync = object : DelegatingWriter() {
            override fun syncDirectory(dir: File, contextLabel: String): AtomicWriteResult {
                throw PostCommitDirSyncException("simulated persistent dir fsync EIO during recovery")
            }
        }
        val recFailReg = BaselineRegistry.withWriter(tmp.root, { now + 5_000L }, failRecoverySync)
        val failRep = recFailReg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, failRep.status)
        assertTrue(failRep.isBlocked)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(eventsBefore.contentEquals(File(tmp.root, BaselineRegistry.EVENTS_FILE).readBytes()))
        assertTrue(recFailReg.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Subsequent recovery once directory sync succeeds: syncs dir FIRST, reconciles deferred events, clears journal, unblocks!
        val recOkReg = BaselineRegistry(tmp.root) { now + 10_000L }
        val okRep = recOkReg.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_COMMITTED, okRep.status)
        assertEquals(2, okRep.reconciledEventCount) // SUPERSEDED + ACTIVATED
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(cand2.second, recOkReg.activeSha())
        assertTrue(recOkReg.forInvestigation(cfg, setup) is BaselineUse.Usable)
        assertEquals(1, recOkReg.events().count { it["event"] == "ACTIVATED" && it["sha256"] == cand2.second })
        assertEquals(1, recOkReg.events().count { it["event"] == "TX_RECOVERED" })

        // Repeated restart after recovery produces ZERO duplicate events
        val recRepeat = BaselineRegistry(tmp.root) { now + 15_000L }
        assertEquals(RecoveryStatus.CLEAN, recRepeat.recoverIfNeeded().status)
        assertEquals(recOkReg.events().size, recRepeat.events().size)
    }

    // ------------------------------------------------------------------ 6. Journal unlink failure vs post-unlink dir-sync failure
    @Test
    fun `journal unlink failure vs post-unlink dir sync failure are explicitly distinguished and keep admission fail-closed`() {
        // Case A: unlink failure BEFORE removing txFile (journal remains on disk)
        val dirA = tmp.newFolder("unlink_fail")
        val (_, candA) = seedActiveAndCandidate(dirA)
        val unlinkFailWriter = object : DelegatingWriter() {
            override fun deleteIfExists(target: File): AtomicWriteResult {
                if (target.name == BaselineRegistry.TX_FILE) {
                    throw JournalUnlinkException("simulated EACCES before unlinking tx journal")
                }
                return super.deleteIfExists(target)
            }
        }
        val regA = BaselineRegistry.withWriter(dirA, { now }, unlinkFailWriter)
        val resA = regA.activateCandidateDetailed(candA.first, candA.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING, resA.status)
        assertTrue(resA.message, resA.message.contains("journal unlink failure") && resA.message.contains("may remain on disk"))
        assertTrue(File(dirA, BaselineRegistry.TX_FILE).exists())
        assertNotNull(regA.blockedReason())
        assertTrue(regA.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Restart recovery sees all events already present -> reconciles 0 duplicates and clears journal!
        val recA = BaselineRegistry(dirA) { now + 5_000L }
        val repA = recA.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_COMMITTED, repA.status)
        assertEquals(0, repA.reconciledEventCount)
        assertFalse(File(dirA, BaselineRegistry.TX_FILE).exists())
        assertEquals(1, recA.events().count { it["event"] == "ACTIVATED" && it["sha256"] == candA.second })

        // Case B: unlink SUCCEEDED, post-unlink dir sync failed (must NOT claim journal remains present!)
        val dirB = tmp.newFolder("post_unlink_sync_fail")
        val (_, candB) = seedActiveAndCandidate(dirB)
        val postUnlinkSyncWriter = object : DelegatingWriter() {
            override fun deleteIfExists(target: File): AtomicWriteResult {
                val r = super.deleteIfExists(target) // actually unlinks txFile!
                if (target.name == BaselineRegistry.TX_FILE) {
                    throw PostUnlinkDirSyncException("simulated dir fsync failure after unlink")
                }
                return r
            }
        }
        val regB = BaselineRegistry.withWriter(dirB, { now }, postUnlinkSyncWriter)
        val resB = regB.activateCandidateDetailed(candB.first, candB.second, "operator", cfg = cfg, setupLabel = setup)
        assertEquals(BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING, resB.status)
        assertTrue(resB.message, resB.message.contains("unlinked") && resB.message.contains("post-unlink"))
        assertFalse("must not claim journal remains on disk when unlink succeeded", resB.message.contains("may remain on disk"))
        assertFalse(File(dirB, BaselineRegistry.TX_FILE).exists())
        assertNotNull(regB.blockedReason())
        assertTrue(regB.forInvestigation(cfg, setup) is BaselineUse.Refused)

        // Next restart finds registry clean and unblocks cleanly with zero duplicates
        val recB = BaselineRegistry(dirB) { now + 5_000L }
        assertEquals(RecoveryStatus.CLEAN, recB.recoverIfNeeded().status)
        assertTrue(recB.forInvestigation(cfg, setup) is BaselineUse.Usable)
    }

    // ------------------------------------------------------------------ 7. First-ever init interrupted BEFORE model creation
    @Test
    fun `first-ever initialization interrupted before model creation recovers cleanly and permits subsequent initialization`() {
        val m1 = model("bes_init_pre_model", createdMs = t0)
        val sha1 = Bes.sha256(m1)

        // Inject pre-commit failure on model write AFTER tx journal was written!
        val failModelAndKeepTx = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.parentFile?.name == "baselines") {
                    throw AtomicReplaceFailedException("simulated failure before model created")
                }
                return super.writeAtomic(target, content)
            }
            override fun deleteIfExists(target: File): AtomicWriteResult {
                // Simulate hard crash before tx cleanup so startup recovery handles it!
                throw JournalUnlinkException("simulated sudden crash leaving tx journal behind")
            }
        }
        val reg = BaselineRegistry.withWriter(tmp.root, { now }, failModelAndKeepTx)
        val res = reg.considerDetailed(manifest("bes_init_pre_model"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, res.status)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())
        assertFalse(File(tmp.root, BaselineRegistry.REGISTRY_FILE).exists())

        // Startup recovery sees first-time tx with no model created yet -> RECOVERED_ROLLED_BACK
        val rec = BaselineRegistry(tmp.root) { now + 5_000L }
        val rep = rec.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_ROLLED_BACK, rep.status)
        assertEquals(null, rep.quarantinedModelPath)
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(0, rec.events().size)

        // Subsequent first-ever initialization succeeds cleanly
        val ok = rec.considerDetailed(manifest("bes_init_pre_model"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.COMMITTED, ok.status)
        assertEquals(1, rec.entries().size)
    }

    // ------------------------------------------------------------------ 8, 9, 10, 11. First-ever init interrupted AFTER model creation + recovery interrupted before/after quarantine + repeated recovery
    @Test
    fun `first-ever initialization interrupted after model creation preserves exact model bytes across interrupted and repeated quarantine recovery`() {
        val m1 = model("bes_init_post_model", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val expectedModelBytes = Bes.canonical(m1).toByteArray(Charsets.UTF_8)

        // Write txFile + model file, then fail registry write AND simulate hard crash before cleanup!
        val crashBeforeRegistry = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.name == BaselineRegistry.REGISTRY_FILE) {
                    throw AtomicReplaceFailedException("simulated crash after model write, before initial registry create")
                }
                return super.writeAtomic(target, content)
            }
            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult {
                throw AtomicReplaceFailedException("simulated crash before quarantine movement")
            }
        }
        val reg0 = BaselineRegistry.withWriter(tmp.root, { now }, crashBeforeRegistry)
        val res0 = reg0.considerDetailed(manifest("bes_init_post_model"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.FAILED_UNCOMMITTED, res0.status)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(File(tmp.root, "baselines/$sha1.json").isFile)
        assertFalse(File(tmp.root, BaselineRegistry.REGISTRY_FILE).exists())

        // Attempt 1 of recovery: interrupted BEFORE quarantine movement -> journal retained, staged model untouched!
        val failBeforeQuarantine = object : DelegatingWriter() {
            override fun moveAtomicNoReplace(source: File, target: File): AtomicWriteResult {
                throw AtomicReplaceFailedException("simulated transient failure before quarantine move")
            }
        }
        val r1 = BaselineRegistry.withWriter(tmp.root, { now + 1_000L }, failBeforeQuarantine).recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, r1.status)
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(File(tmp.root, "baselines/$sha1.json").isFile)

        // Attempt 2 of recovery: quarantine movement SUCCEEDS, then interrupted BEFORE tx finalization!
        val failAfterQuarantine = object : DelegatingWriter() {
            override fun deleteIfExists(target: File): AtomicWriteResult {
                if (target.name == BaselineRegistry.TX_FILE) {
                    throw JournalUnlinkException("simulated crash after quarantine move, before tx delete")
                }
                return super.deleteIfExists(target)
            }
        }
        val r2 = BaselineRegistry.withWriter(tmp.root, { now + 2_000L }, failAfterQuarantine).recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, r2.status)
        assertNotNull(r2.quarantinedModelPath)
        val qFile = File(r2.quarantinedModelPath!!)
        assertTrue(qFile.isFile)
        assertTrue("quarantined model bytes must match original byte-for-byte", expectedModelBytes.contentEquals(qFile.readBytes()))
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())

        // Attempt 3 of recovery: recognizes ALREADY-QUARANTINED model, verifies SHA-256, syncs dirs, clears journal!
        val reg3 = BaselineRegistry(tmp.root) { now + 3_000L }
        val r3 = reg3.recoverIfNeeded()
        assertEquals(RecoveryStatus.RECOVERED_ROLLED_BACK, r3.status)
        assertEquals(qFile.path, r3.quarantinedModelPath)
        assertTrue(qFile.isFile)
        assertTrue(expectedModelBytes.contentEquals(qFile.readBytes()))
        assertFalse(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertEquals(0, reg3.events().size)

        // Attempt 4 (repeated recovery): strictly CLEAN and idempotent!
        val r4 = BaselineRegistry(tmp.root) { now + 4_000L }.recoverIfNeeded()
        assertEquals(RecoveryStatus.CLEAN, r4.status)

        // Subsequent first-ever initialization now succeeds cleanly while quarantined evidence stays preserved!
        val ok = reg3.considerDetailed(manifest("bes_init_post_model"), m1, sha1)
        assertEquals(BaselinePersistenceStatus.COMMITTED, ok.status)
        assertTrue(qFile.isFile) // Historical quarantined artifact preserved untouched!
        assertEquals(1, reg3.entries().size)
    }

    // ------------------------------------------------------------------ 12. Existing quarantine destination collision
    @Test
    fun `existing quarantine destination collision fails closed and never overwrites existing quarantine artifact`() {
        val m1 = model("bes_q_collision", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val txId = "tx-collision-001"
        val modelsDir = File(tmp.root, "baselines").apply { mkdirs() }
        val stagedFile = File(modelsDir, "$sha1.json").apply { writeText(Bes.canonical(m1)) }
        val qDir = File(modelsDir, BaselineRegistry.UNCOMMITTED_SUBDIR).apply { mkdirs() }
        val existingQ = File(qDir, "${txId}_${sha1}.json")
        val sentinelContent = """{"sentinel":"existing-quarantine-do-not-overwrite"}"""
        existingQ.writeText(sentinelContent)

        val txDoc = linkedMapOf<String, Any?>(
            "schema" to BaselineRegistry.TX_SCHEMA,
            "tx_id" to txId,
            "mutation" to "CONSIDER",
            "created_at" to Instant.ofEpochMilli(now).toString(),
            "baseline_id" to "bes_q_collision",
            "sha256" to sha1,
            "prev_registry_exists" to false,
            "prev_registry_sha256" to null,
            "intended_registry_sha256" to "a".repeat(64),
            "intended_events" to emptyList<Any>(),
            "staged_model_sha256" to sha1,
            "staged_model_created" to true,
            "quarantine_rel_path" to "baselines/${BaselineRegistry.UNCOMMITTED_SUBDIR}/${txId}_${sha1}.json",
            "state" to "INTENT_WRITTEN",
        )
        File(tmp.root, BaselineRegistry.TX_FILE).writeText(Json.write(txDoc))

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertTrue(rep.message, rep.message.contains("quarantine collision"))
        assertEquals(sentinelContent, existingQ.readText()) // NEVER overwritten!
        assertTrue(stagedFile.isFile) // Staged file preserved!
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists()) // Journal preserved!
    }

    // ------------------------------------------------------------------ 13. Staged model hash mismatch
    @Test
    fun `staged model hash mismatch fails closed without moving or deleting staged file`() {
        val m1 = model("bes_hash_mismatch", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val txId = "tx-mismatch-001"
        val modelsDir = File(tmp.root, "baselines").apply { mkdirs() }
        val tamperedText = Bes.canonical(m1).replace("\"OCCUPIED\": 30", "\"OCCUPIED\": 31")
        val stagedFile = File(modelsDir, "$sha1.json").apply { writeText(tamperedText) }

        val txDoc = linkedMapOf<String, Any?>(
            "schema" to BaselineRegistry.TX_SCHEMA,
            "tx_id" to txId,
            "mutation" to "CONSIDER",
            "created_at" to Instant.ofEpochMilli(now).toString(),
            "baseline_id" to "bes_hash_mismatch",
            "sha256" to sha1,
            "prev_registry_exists" to false,
            "prev_registry_sha256" to null,
            "intended_registry_sha256" to "b".repeat(64),
            "intended_events" to emptyList<Any>(),
            "staged_model_sha256" to sha1,
            "staged_model_created" to true,
            "quarantine_rel_path" to "baselines/${BaselineRegistry.UNCOMMITTED_SUBDIR}/${txId}_${sha1}.json",
            "state" to "INTENT_WRITTEN",
        )
        File(tmp.root, BaselineRegistry.TX_FILE).writeText(Json.write(txDoc))

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertTrue(rep.message, rep.message.contains("SHA-256 mismatch"))
        assertTrue(stagedFile.isFile)
        assertEquals(tamperedText, stagedFile.readText())
        assertFalse(File(modelsDir, "${BaselineRegistry.UNCOMMITTED_SUBDIR}/${txId}_${sha1}.json").exists())
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
    }

    // ------------------------------------------------------------------ 14. Missing historical registry remains strictly fail-closed
    @Test
    fun `missing historical registry remains fail-closed even if an unrelated first-init tx journal is present`() {
        val m1 = model("bes_hist_1", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val m2 = model("bes_staged_2", createdMs = t0 + 60_000L)
        val sha2 = Bes.sha256(m2)

        // Historical model sha1 exists alongside staged model sha2 while baseline_registry.json is missing!
        val modelsDir = File(tmp.root, "baselines").apply { mkdirs() }
        File(modelsDir, "$sha1.json").writeText(Bes.canonical(m1))
        File(modelsDir, "$sha2.json").writeText(Bes.canonical(m2))
        val txDoc = linkedMapOf<String, Any?>(
            "schema" to BaselineRegistry.TX_SCHEMA,
            "tx_id" to "tx-spoof-first-init",
            "mutation" to "CONSIDER",
            "created_at" to Instant.ofEpochMilli(now).toString(),
            "baseline_id" to "bes_staged_2",
            "sha256" to sha2,
            "prev_registry_exists" to false,
            "prev_registry_sha256" to null,
            "intended_registry_sha256" to "c".repeat(64),
            "intended_events" to emptyList<Any>(),
            "staged_model_sha256" to sha2,
            "staged_model_created" to true,
            "quarantine_rel_path" to "baselines/${BaselineRegistry.UNCOMMITTED_SUBDIR}/tx-spoof-first-init_${sha2}.json",
            "state" to "INTENT_WRITTEN",
        )
        File(tmp.root, BaselineRegistry.TX_FILE).writeText(Json.write(txDoc))

        val reg = BaselineRegistry(tmp.root) { now }
        val rep = reg.recoverIfNeeded()
        assertEquals(RecoveryStatus.BLOCKED_AMBIGUOUS, rep.status)
        assertTrue(rep.message, rep.message.contains("missing while existing historical evidence is present"))
        assertTrue(File(tmp.root, BaselineRegistry.TX_FILE).exists())
        assertTrue(File(modelsDir, "$sha1.json").isFile)
        assertTrue(File(modelsDir, "$sha2.json").isFile)
    }

    // ------------------------------------------------------------------ 15. requalifyRecorded enforces intent-before-model ordering
    @Test
    fun `requalifyRecorded enforces intent-before-model ordering and aborts before model write on intent dir sync failure`() {
        val regSeed = BaselineRegistry(tmp.root) { now }
        val m1 = model("bes_req_1", createdMs = t0)
        val sha1 = Bes.sha256(m1)
        val seal = "9".repeat(64)
        // Record an INVALID refused entry (incomplete session)
        val badManifest = manifest("bes_req_1") + mapOf("status" to "INCOMPLETE", "seal_sha256" to seal)
        assertEquals("INVALID", regSeed.consider(badManifest, m1, sha1)["status"])
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())

        val modelWritten = AtomicBoolean(false)
        val failIntentSync = object : DelegatingWriter() {
            override fun writeAtomic(target: File, content: String): AtomicWriteResult {
                if (target.parentFile?.name == "baselines") modelWritten.set(true)
                val r = super.writeAtomic(target, content)
                if (target.name == BaselineRegistry.TX_FILE) {
                    throw PostCommitDirSyncException("simulated intent dir sync failure during requalifyRecorded")
                }
                return r
            }
        }
        val reg = BaselineRegistry.withWriter(tmp.root, { now + 1000L }, failIntentSync)
        val verifier = linkedMapOf<String, Any?>(
            "verifier" to "verify_android_m4_session/2",
            "verdict" to "PASS",
            "session" to "bes_req_1",
            "baseline_assessment" to mapOf("eligibility" to mapOf("pass" to true), "baseline_sha256" to sha1),
        )
        var threw = false
        try {
            reg.requalifyRecorded(manifest("bes_req_1"), m1, sha1, seal, verifier, "operator")
        } catch (_: Exception) {
            threw = true
        }
        assertTrue("requalifyRecorded must fail when intent dir sync fails", threw)
        assertFalse("requalifyRecorded must NOT write model file before intent dir sync succeeds", modelWritten.get())
        assertFalse(File(tmp.root, "baselines/$sha1.json").exists())
        assertEquals(null, reg.activeSha())
    }
}
