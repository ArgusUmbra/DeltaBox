package org.deltabox.android.record

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.RandomAccessFile
import java.security.MessageDigest

class EvidenceTest {
    @get:Rule val tmp = TemporaryFolder()

    private fun target(kind: StorageKind = StorageKind.REMOVABLE, reading: CapacityReading? = null) = object : StorageTarget {
        val inner = FileStorageTarget(tmp.root, kind, "test")
        override val kind = kind
        override val description = "test"
        override fun capacity() = reading ?: inner.capacity()
        override fun createSession(name: String) = inner.createSession(name)
        override fun countFolders(prefix: String) = inner.countFolders(prefix)
    }

    @Test fun `json is deterministic and escaped`() {
        val s = Json.write(mapOf("a" to 1, "b" to listOf(true, null, "x\"y\\z\n"), "c" to emptyMap<String, Any>(), "d" to 1.5,
                                 "e" to StorageKind.REMOVABLE, "f" to "\u0001"))
        assertEquals("{\n \"a\": 1,\n \"b\": [\n  true,\n  null,\n  \"x\\\"y\\\\z\\n\"\n ],\n \"c\": {},\n \"d\": 1.5,\n" +
                     " \"e\": \"REMOVABLE\",\n \"f\": \"\\u0001\"\n}\n", s)
    }

    @Test fun `recording sink hashes the exact bytes and the re-read detects later corruption`() {
        val dir = target().createSession("S1")
        val sink = RecordingSink(dir, "rx_A.iq.u8", syncEveryBytes = 1000)
        val data = ByteArray(10_000) { (it * 13).toByte() }
        sink.write(data, 0, 4000); sink.write(data, 4000, 6000)
        val sha = sink.close()
        assertEquals(hex(MessageDigest.getInstance("SHA-256").digest(data)), sha)
        assertEquals(10_000L to sha, sink.verify())
        RandomAccessFile(File(tmp.root, "S1/rx_A.iq.u8"), "rw").use { it.seek(5000); it.write(0x55) }
        assertNotEquals(sha, sink.verify().second)
    }

    @Test fun `nothing is ever overwritten`() {
        val t = target()
        val dir = t.createSession("S2")
        dir.create("a.bin").stream.close()
        assertFalse(runCatching { dir.create("a.bin") }.isSuccess)
        assertFalse(runCatching { t.createSession("S2") }.isSuccess)
    }

    @Test fun `bulk IQ is refused on internal or unverified storage and on too little space`() {
        assertTrue(StoragePolicy.check(target(), 40_000_000).ok)
        val internal = StoragePolicy.check(target(StorageKind.INTERNAL), 40_000_000)
        assertFalse(internal.ok); assertTrue(internal.reasons.single().startsWith("internal phone storage refused"))
        val over = StoragePolicy.check(target(StorageKind.INTERNAL), 40_000_000, allowInternal = true)
        assertTrue(over.ok && over.internalOverride)                      // explicit and recorded, never silent
        assertFalse(StoragePolicy.check(target(StorageKind.UNKNOWN), 1, allowInternal = true).ok)
        val small = StoragePolicy.check(target(reading = CapacityReading(VfsStat(100_000_000, 1L shl 37), "t")), 40_000_000)
        assertFalse(small.ok); assertEquals(CapacityStatus.INSUFFICIENT_SPACE, small.capacity.status)
        val unknown = StoragePolicy.check(target(reading = CapacityReading(null, "t")), 1)
        assertFalse(unknown.ok); assertEquals(CapacityStatus.CAPACITY_UNKNOWN, unknown.capacity.status)
    }

    @Test fun `preflight writes, re-reads and keeps its file`() {
        val dir = target().createSession("S3")
        val p = Preflight.run(dir, bytes = 300_000)
        assertTrue(p.readbackOk)
        assertEquals(300_000L, p.bytes)
        assertTrue(dir.exists(PreflightResult.FILE))
        assertEquals(p.sha256, RecordingSink.rehash(dir, PreflightResult.FILE).second)
    }
}
