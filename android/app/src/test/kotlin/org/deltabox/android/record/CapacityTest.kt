package org.deltabox.android.record

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.FileNotFoundException
import java.io.File

class CapacityTest {
    @get:Rule val tmp = TemporaryFolder()

    private val GB = 1_000_000_000L
    private val need = StoragePolicy.requiredBytes(40_960_000)
    private val usb = SafVolumeFacts(true, "1A2B-3C4D", "1A2B-3C4D", resolvedPrimary = false, resolvedRemovable = true, resolvedState = "mounted")
    private val internal = VfsStat(30 * GB, 110 * GB, fsId = 7)
    private val drive = VfsStat(119 * GB, 128 * GB, fsId = 42)

    private fun measure(f: SafVolumeFacts = usb, tree: () -> Unit = {}, child: () -> VfsStat? = { drive },
                        dir: () -> VfsStat? = { drive }, internalStat: () -> VfsStat? = { internal }) =
        Capacity.classify(SafCapacity.measure(f, tree, child, dir, internalStat), need)

    @Test fun `removable volume with a valid measurement is VERIFIED with its source`() {
        val c = measure()
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, c.status)
        assertEquals(119 * GB, c.freeBytes)
        assertTrue(c.reading.source.startsWith("fstatvfs of an existing document"))
    }

    @Test fun `genuine zero free space is INSUFFICIENT_SPACE, not unknown`() {
        val c = measure(child = { VfsStat(0, 128 * GB) })
        assertEquals(CapacityStatus.INSUFFICIENT_SPACE, c.status)
        assertEquals(0L, c.freeBytes)
        assertTrue(c.reason.startsWith("measured free 0 B"))
    }

    @Test fun `failed measurements are CAPACITY_UNKNOWN, never a number`() {
        // the original defect: a failed statfs read as 0 B; now every failure path yields no number
        val c = measure(child = { throw RuntimeException("ErrnoException EACCES") }, dir = { throw IllegalArgumentException("statfs") })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, c.status)
        assertNull(c.freeBytes)
        assertTrue(c.reading.notes.toString(), c.reading.notes.any { "fstatvfs through the provider failed" in it })
        assertTrue(c.reading.notes.any { "statfs of the volume directory failed" in it })
        val empty = measure(child = { null }, dir = { null })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, empty.status)
        assertTrue(empty.reading.notes.any { "contains no file" in it })
    }

    @Test fun `an empty folder falls back to the exactly resolved volume directory`() {
        val c = measure(child = { null })
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, c.status)
        assertEquals("statfs of the resolved volume directory", c.reading.source)
    }

    @Test fun `incorrect volume resolution never measures through a volume path`() {
        var dirCalled = false
        val wrongUuid = measure(f = usb.copy(resolvedUuid = "9999-0000"), child = { null }, dir = { dirCalled = true; drive })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, wrongUuid.status)
        assertFalse(dirCalled)
        assertTrue(wrongUuid.reading.notes.any { "volume resolution mismatch" in it })
        val primary = measure(f = usb.copy(resolvedPrimary = true), child = { null }, dir = { dirCalled = true; drive })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, primary.status)
        assertFalse(dirCalled)
        val notProvider = measure(f = usb.copy(authorityIsExternalStorage = false))
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, notProvider.status)
    }

    @Test fun `internal storage statistics are never substituted for the drive`() {
        val sameFs = measure(child = { null }, dir = { internal.copy() })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, sameFs.status)
        assertTrue(sameFs.reading.notes.any { "matches internal phone storage" in it })
        val sameNumbers = measure(child = { null }, dir = { VfsStat(internal.availableBytes, internal.totalBytes) })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, sameNumbers.status)
    }

    @Test fun `disconnected storage is STORAGE_UNAVAILABLE`() {
        val gone = measure(f = usb.copy(resolvedUuid = null, resolvedPrimary = null, resolvedRemovable = null, resolvedState = null))
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, gone.status)
        val unmounted = measure(f = usb.copy(resolvedState = "unmounted"))
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, unmounted.status)
        val revoked = measure(tree = { throw FileNotFoundException("tree") })
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, revoked.status)
        assertNull(revoked.freeBytes)
    }

    @Test fun `incomplete or inconsistent provider metadata is CAPACITY_UNKNOWN`() {
        for (s in listOf(VfsStat(5 * GB, 0), VfsStat(-1, 128 * GB), VfsStat(200 * GB, 128 * GB))) {
            val c = measure(child = { s })
            assertEquals(s.toString(), CapacityStatus.CAPACITY_UNKNOWN, c.status)
            assertNull(c.freeBytes)
        }
    }

    @Test fun `the recording gate is closed for every status but VERIFIED`() {
        val t = object : StorageTarget {
            var r = CapacityReading(null, "t")
            override val kind = StorageKind.REMOVABLE
            override val description = "t"
            override fun capacity() = r
            override fun createSession(name: String): SessionDir = error("unused")
            override fun countFolders(prefix: String) = 0
        }
        assertFalse(StoragePolicy.check(t, 40_960_000).ok)
        t.r = CapacityReading(null, "t", available = false)
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, StoragePolicy.check(t, 40_960_000).capacity.status)
        t.r = CapacityReading(VfsStat(need - 1, 128 * GB), "t")
        assertFalse(StoragePolicy.check(t, 40_960_000).ok)
        t.r = CapacityReading(VfsStat(need, 128 * GB), "t")
        assertTrue(StoragePolicy.check(t, 40_960_000).ok)
    }

    @Test fun `on-drive storage check measures the file it wrote and keeps its record`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val d = StorageCheck.run(t, 1_000, "dbx_storage_check_T")
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, d.capacity.status)
        assertEquals("file store of preflight.bin", d.capacity.reading.source)
        val folder = File(tmp.root, "dbx_storage_check_T")
        assertTrue(File(folder, PreflightResult.FILE).isFile && File(folder, StorageCheck.RECORD).readText().contains("VERIFIED_FREE_SPACE"))
        val again = StorageCheck.run(t, 1_000, "dbx_storage_check_T")          // never overwrites an existing check
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, again.capacity.status)        // drive present, check not possible
        assertFalse(again.ok)
    }

    @Test fun `a missing app folder is unavailable rather than zero`() {
        val r = FileStorageTarget(File(tmp.root, "absent"), StorageKind.REMOVABLE, "t").capacity()
        assertFalse(r.available)
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, Capacity.classify(r, 1).status)
    }

    private fun files(d: File) = d.walk().filter { it.isFile }.map { it.relativeTo(d).path }.sorted().toList()

    @Test fun `repeated Verify storage presses write one bounded check folder and then only re-measure`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val (d1, st) = StorageCheck.verify(t, 1_000, null, "dbx_storage_check_1")
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, d1.capacity.status)
        val after1 = files(tmp.root)
        assertEquals(listOf("dbx_storage_check_1${File.separator}preflight.bin", "dbx_storage_check_1${File.separator}storage_check.json"), after1)
        assertEquals(1L shl 20, File(tmp.root, "dbx_storage_check_1/preflight.bin").length())
        repeat(5) { i ->
            val (d, st2) = StorageCheck.verify(t, 1_000, st, "dbx_storage_check_${i + 2}")
            assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, d.capacity.status)
            assertTrue(d.capacity.reading.notes.any { "re-measured through the existing check file" in it })
            assertTrue(st2 === st)
        }
        assertEquals(after1, files(tmp.root))                                   // nothing new written
    }

    @Test fun `a changed check file is reported, not trusted`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val (_, st) = StorageCheck.verify(t, 1_000, null, "dbx_storage_check_1")
        java.io.RandomAccessFile(File(tmp.root, "dbx_storage_check_1/preflight.bin"), "rw").use { it.seek(9); it.write(0) }
        val (d, _) = StorageCheck.verify(t, 1_000, st, "x")
        assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, d.capacity.status)
        assertFalse(d.ok)
    }

    @Test fun `no new check folder once the limit is reached`() {
        repeat(StorageCheck.MAX_CHECK_FOLDERS) { File(tmp.root, "dbx_storage_check_old$it").mkdirs() }
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val (d, st) = StorageCheck.verify(t, 1_000, null, "dbx_storage_check_new")
        assertFalse(File(tmp.root, "dbx_storage_check_new").exists())
        assertNull(st)
        assertTrue(d.capacity.reading.notes.any { "no new check folder written: 10 check folders exist" in it })
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, d.capacity.status)    // the read-only measurement still applies
    }

    @Test fun `session start gate refuses before receivers when the on-drive check fails`() {
        val t = FileStorageTarget(tmp.root, StorageKind.REMOVABLE, "test")
        val dir = t.createSession("S")
        val pf = Preflight.run(dir, 4096)
        assertTrue(StorageCheck.onSessionDir(t, dir, 1_000, pf).ok)
        val dir2 = t.createSession("S2")
        val bad = Preflight.run(dir2, 4096).copy(readbackOk = false)
        val d = StorageCheck.onSessionDir(t, dir2, 1_000, bad)
        assertFalse(d.ok); assertEquals(CapacityStatus.STORAGE_UNAVAILABLE, d.capacity.status)
        val dir3 = t.createSession("S3")
        val huge = StorageCheck.onSessionDir(t, dir3, Long.MAX_VALUE / 4, Preflight.run(dir3, 4096))
        assertFalse(huge.ok); assertEquals(CapacityStatus.INSUFFICIENT_SPACE, huge.capacity.status)
        assertTrue(File(tmp.root, "S2/storage_check.json").readText().contains("STORAGE_UNAVAILABLE"))   // the refusal is recorded
    }

    // ------------------------------------------------------------------ 010R: the read-only fallback at the folder limit
    /**
     * The device after 010Q: a SAF tree whose root holds only folders, the volume path refused (Android gives an app no
     * path access to a USB volume), and the check-folder limit reached.  Every attempt to create anything is counted.
     */
    private inner class SafLikeTarget(val root: File, val measured: VfsStat = drive) : StorageTarget {
        var creates = 0
        val probed = ArrayList<String>()
        override val kind = StorageKind.REMOVABLE
        override val description = "SAF-like test tree"
        override fun capacity(): CapacityReading = SafCapacity.measure(usb, treeQuery = { check(root.isDirectory) },
            childStat = { root.listFiles()!!.firstOrNull { it.isFile }?.let { measured } },
            volumeDirStat = { throw IllegalArgumentException("statfs /storage/1A2B-3C4D") },
            internalStat = { internal },
            checkFile = { notes -> CheckFiles.measure(root.listFiles()!!.filter { it.isDirectory }.map { it.name }, notes) { f ->
                probed += f
                val pf = File(root, "$f/preflight.bin")
                if (!pf.isFile || pf.length() == 0L) null else { check(pf.readBytes().size.toLong() == pf.length()); measured } } })
        override fun countFolders(prefix: String) = root.listFiles()!!.count { it.isDirectory && it.name.startsWith(prefix) }
        override fun createSession(name: String): SessionDir { creates++; error("nothing may be created here") }
    }

    private val stamps = listOf("20261108_000001", "20261108_000002", "20261108_000003", "20261109_000001", "20261109_000002",
        "20261109_000004", "20261109_000006", "20261110_000002", "20261110_000004", "20261110_000006")

    /** the DeltaBox root on the drive as listed in 010R: ten check folders, sessions and other folders, no file */
    private fun deviceTree(newestUnreadable: Boolean = false): File {
        for (d in listOf("sessions", "test_scratch", "android", "20261110_000005_android_m4_bes")) File(tmp.root, d).mkdirs()
        for (st in stamps) File(tmp.root, "dbx_storage_check_$st").apply { mkdirs(); File(this, "preflight.bin").writeBytes(ByteArray(4096) { it.toByte() }) }
        if (newestUnreadable) File(tmp.root, "dbx_storage_check_20261110_000006/preflight.bin").apply { delete(); mkdirs() }  // not a regular file
        return tmp.root
    }

    private fun snapshot(d: File) = d.walkTopDown().filter { it.isFile }.associate { it.relativeTo(d).path to it.readBytes().contentHashCode() }

    @Test fun `at the ten-folder limit with only folders at the root, an existing check file measures the drive - nothing written`() {
        val root = deviceTree(); val before = snapshot(root)
        val t = SafLikeTarget(root)
        assertEquals(10, t.countFolders(StorageCheck.PREFIX))
        // the app has just restarted: no in-memory pointer to the check folder it wrote (prev = null)
        val (d, st) = StorageCheck.verify(t, 1_000, null, "dbx_storage_check_20261110_000007")
        assertEquals(d.reasons.toString(), CapacityStatus.VERIFIED_FREE_SPACE, d.capacity.status)
        assertTrue(d.ok); assertNull(st)
        assertEquals("fstatvfs of the existing check file dbx_storage_check_20261110_000006/preflight.bin (read-only)", d.capacity.reading.source)
        assertEquals(listOf("dbx_storage_check_20261110_000006"), t.probed)        // the newest, and only it
        assertTrue(d.capacity.reading.notes.any { "no new check folder written: 10 check folders exist (limit 10)" in it })
        assertEquals(0, t.creates); assertEquals(before, snapshot(root))            // zero writes: no folder, no file changed
        assertFalse(File(root, "dbx_storage_check_20261110_000007").exists())
    }

    @Test fun `an unreadable or invalid newest check file is skipped for the next newest, with a note`() {
        val root = deviceTree(newestUnreadable = true)
        File(root, "dbx_storage_check_20261110_000004/preflight.bin").writeBytes(ByteArray(0))             // empty: not valid
        val t = SafLikeTarget(root)
        val (d, _) = StorageCheck.verify(t, 1_000, null, "x")
        assertEquals(CapacityStatus.VERIFIED_FREE_SPACE, d.capacity.status)
        assertTrue(d.capacity.reading.source.contains("dbx_storage_check_20261110_000002/preflight.bin"))
        assertEquals(listOf("dbx_storage_check_20261110_000006", "dbx_storage_check_20261110_000004", "dbx_storage_check_20261110_000002"), t.probed)
        assertEquals(d.capacity.reading.notes.toString(), 2, d.capacity.reading.notes.count { "missing or empty" in it })
        // a probe that throws (an unreadable file) is skipped the same way
        val notes = ArrayList<String>()
        val r = CheckFiles.measure(listOf("dbx_storage_check_20261110_000006", "dbx_storage_check_20261109_000001"), notes) { f ->
            if (f.endsWith("000006")) throw java.io.IOException("EIO") else drive }
        assertEquals("dbx_storage_check_20261109_000001", r!!.folder)
        assertTrue(notes.single().contains("not readable (IOException)"))
        assertEquals(0, t.creates)
    }

    @Test fun `no measurable file anywhere stays CAPACITY_UNKNOWN - acquisition refused with the reason`() {
        val t = SafLikeTarget(tmp.root)                                           // an empty tree
        val r = StoragePolicy.check(t, 1_000)                                     // the read-only measurement alone
        assertFalse(r.ok); assertEquals(CapacityStatus.CAPACITY_UNKNOWN, r.capacity.status)
        assertTrue(r.reasons.single(), r.reasons.single().contains("no storage-check folder to measure through") &&
            r.reasons.single().contains("statfs of the volume directory failed: IllegalArgumentException"))
        // ten check folders, none with a usable file: refused at the limit, nothing created
        for (st in stamps) File(tmp.root, "dbx_storage_check_$st").mkdirs()
        val (d, _) = StorageCheck.verify(t, 1_000, null, "y")
        assertFalse(d.ok); assertEquals(CapacityStatus.CAPACITY_UNKNOWN, d.capacity.status)
        assertEquals(10, d.capacity.reading.notes.count { "missing or empty" in it })
        assertEquals(0, t.creates)
    }

    @Test fun `only recognised check folders are used and a direct volume path is never accepted`() {
        assertEquals(listOf("dbx_storage_check_20261110_000006", "dbx_storage_check_20261108_000001"),
            CheckFiles.newestFirst(listOf("dbx_storage_check_20261108_000001", "sessions", "dbx_storage_check_x", "dbx_storage_check_20261110_000006",
                "20261110_000005_android_m4_bes", "dbx_storage_check_20261110_1913")))
        for (d in listOf("sessions", "20261110_000005_android_m4_bes")) File(tmp.root, d).apply { mkdirs(); File(this, "preflight.bin").writeBytes(ByteArray(10)) }
        val t = SafLikeTarget(tmp.root)
        val r = t.capacity()
        assertNull(r.stat); assertTrue(t.probed.isEmpty())                        // a session folder's file is never used
        assertTrue(r.notes.any { "statfs of the volume directory failed: IllegalArgumentException" in it })
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, Capacity.classify(r, 1).status)
    }

    @Test fun `the free-space requirement is still enforced through the check file`() {
        val root = deviceTree()
        val (full, _) = StorageCheck.verify(SafLikeTarget(root, VfsStat(100_000_000, 128 * GB)), 40_960_000, null, "x")
        assertFalse(full.ok); assertEquals(CapacityStatus.INSUFFICIENT_SPACE, full.capacity.status)
        assertEquals(100_000_000L, full.capacity.freeBytes)
        val (bad, _) = StorageCheck.verify(SafLikeTarget(root, VfsStat(200 * GB, 128 * GB)), 1_000, null, "x")
        assertEquals(CapacityStatus.CAPACITY_UNKNOWN, bad.capacity.status)         // inconsistent metadata is never a pass
        val (ok, _) = StorageCheck.verify(SafLikeTarget(root), 40_960_000, null, "x")
        assertTrue(ok.ok); assertEquals(StoragePolicy.requiredBytes(40_960_000), ok.capacity.requiredBytes)
        assertTrue(StartGate.reasons(true, ok, StartGate.VERIFY_MAX_AGE_MS + 1, false).single().contains("older than"))
    }
}
