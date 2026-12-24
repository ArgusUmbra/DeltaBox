package org.deltabox.android.record

import android.content.ContentResolver
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.StatFs
import android.os.storage.StorageManager
import android.provider.DocumentsContract
import android.system.Os
import java.io.FileDescriptor
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream

object AndroidStorage {
    /** app-specific folders on removable, mounted volumes (typically an SD card); USB drives are reached via SAF */
    fun removableAppDirs(ctx: Context): List<FileStorageTarget> = ctx.getExternalFilesDirs(null).filterNotNull().filter {
        runCatching { Environment.isExternalStorageRemovable(it) && Environment.getExternalStorageState(it) == Environment.MEDIA_MOUNTED }
            .getOrDefault(false)
    }.map { FileStorageTarget(it, StorageKind.REMOVABLE, "removable volume, app-specific folder") }
}

/**
 * A Storage Access Framework tree chosen by the operator (ACTION_OPEN_DOCUMENT_TREE).  It is REMOVABLE only when the
 * tree belongs to the external-storage provider AND its volume is a removable, non-primary StorageVolume; the primary
 * (internal) volume is INTERNAL; anything else is UNKNOWN and refused by [StoragePolicy].
 */
class SafStorageTarget(private val ctx: Context, private val tree: Uri) : StorageTarget {
    private val cr: ContentResolver = ctx.contentResolver
    private val treeDocId: String? = runCatching { DocumentsContract.getTreeDocumentId(tree) }.getOrNull()
    private val volumeId: String? = treeDocId?.substringBefore(':')
    /** looked up afresh on every use: a drive removed after selection must read as unavailable, not as it was */
    private fun resolveVolume() = ctx.getSystemService(StorageManager::class.java)?.storageVolumes?.firstOrNull {
        volumeId != null && (it.uuid == volumeId || (it.isPrimary && volumeId == "primary"))
    }
    private val volume = resolveVolume()                 // at selection: decides the kind

    override val kind: StorageKind = when {
        tree.authority != EXTERNAL_STORAGE_AUTHORITY || volume == null -> StorageKind.UNKNOWN
        volume.isPrimary || volumeId == "primary" -> StorageKind.INTERNAL
        volume.isRemovable -> StorageKind.REMOVABLE
        else -> StorageKind.UNKNOWN
    }
    override val description: String = "SAF tree on ${if (volume?.isRemovable == true) "removable" else "non-removable or unknown"} volume"
    override val selectedFolderLabel: String = SafTreeLabel.formatTreeDocumentId(treeDocId)

    override fun capacity(): CapacityReading {
        val v = resolveVolume()
        val facts = SafVolumeFacts(tree.authority == EXTERNAL_STORAGE_AUTHORITY, volumeId,
                                   v?.uuid ?: if (v?.isPrimary == true) "primary" else null, v?.isPrimary, v?.isRemovable, v?.state)
        return SafCapacity.measure(facts,
        treeQuery = {
            val doc = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
            cr.query(doc, arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID), null, null, null).use { c ->
                check(c != null && c.moveToFirst()) { "tree document not found" }
            }
        },
        childStat = { firstChildFile()?.let { u -> cr.openFileDescriptor(u, "r")?.use { statOf(it.fileDescriptor) } } },
        volumeDirStat = { if (Build.VERSION.SDK_INT >= 30) v?.directory?.let { statFs(it.path) } else null },
        internalStat = { statFs(Environment.getDataDirectory().path) },
        checkFile = { notes -> childDirs().let { dirs -> CheckFiles.measure(dirs.keys.toList(), notes) { f -> checkFileStat(dirs.getValue(f)) } } })
    }

    /** the folders directly inside the selected tree: display name -> document id */
    private fun childDirs(): Map<String, String> {
        val kids = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        val out = LinkedHashMap<String, String>()
        cr.query(kids, arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                               DocumentsContract.Document.COLUMN_MIME_TYPE), null, null, null)?.use { c ->
            while (c.moveToNext()) if (c.getString(2) == DocumentsContract.Document.MIME_TYPE_DIR) out[c.getString(1)] = c.getString(0)
        } ?: error("cannot list the selected folder")
        return out
    }

    /**
     * 010R: the check file inside the folder [folderDocId], opened READ-ONLY through this tree: a regular, non-empty
     * file read to its end (as many bytes as the provider reports), then measured through the same descriptor.
     */
    private fun checkFileStat(folderDocId: String): VfsStat? {
        val kids = DocumentsContract.buildChildDocumentsUriUsingTree(tree, folderDocId)
        var doc: String? = null; var size = -1L
        cr.query(kids, arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                               DocumentsContract.Document.COLUMN_MIME_TYPE, DocumentsContract.Document.COLUMN_SIZE), null, null, null)?.use { c ->
            while (c.moveToNext()) if (c.getString(1) == PreflightResult.FILE && c.getString(2) != DocumentsContract.Document.MIME_TYPE_DIR) {
                doc = c.getString(0); size = if (c.isNull(3)) -1 else c.getLong(3)
            }
        }
        val id = doc ?: return null
        if (size <= 0) return null
        return cr.openFileDescriptor(DocumentsContract.buildDocumentUriUsingTree(tree, id), "r")?.use { pfd ->
            val buf = ByteArray(64 * 1024); var pos = 0L
            while (true) { val n = Os.pread(pfd.fileDescriptor, buf, 0, buf.size, pos); if (n <= 0) break; pos += n }
            check(pos == size) { "read $pos of $size bytes" }
            statOf(pfd.fileDescriptor)
        }
    }

    /** 010U: a file of an existing session folder, opened READ-ONLY through this tree */
    override fun readSessionFile(session: String, file: String, maxBytes: Int): ByteArray? {
        val (id, size) = findSessionFile(session, file) ?: return null
        if (size < 0 || size > maxBytes) return null
        return cr.openInputStream(DocumentsContract.buildDocumentUriUsingTree(tree, id))?.use { it.readBytes() }
    }

    /** 4F.4A-M1: the same lookup as [readSessionFile], as a stream (no whole-file size limit) */
    override fun openSessionFile(session: String, file: String): InputStream? {
        val (id, _) = findSessionFile(session, file) ?: return null
        return cr.openInputStream(DocumentsContract.buildDocumentUriUsingTree(tree, id)) ?: throw java.io.IOException("the provider returned no stream")
    }

    /** document id and reported size (-1 if unknown) of [file] directly inside the session folder; null if absent */
    private fun findSessionFile(session: String, file: String): Pair<String, Long>? {
        val folder = childDirs()[session] ?: return null
        val kids = DocumentsContract.buildChildDocumentsUriUsingTree(tree, folder)
        var doc: String? = null; var size = -1L
        cr.query(kids, arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                               DocumentsContract.Document.COLUMN_MIME_TYPE, DocumentsContract.Document.COLUMN_SIZE), null, null, null)?.use { c ->
            while (c.moveToNext()) if (c.getString(1) == file && c.getString(2) != DocumentsContract.Document.MIME_TYPE_DIR) {
                doc = c.getString(0); size = if (c.isNull(3)) -1 else c.getLong(3)
            }
        }
        return doc?.let { it to size }
    }

    override fun countFolders(prefix: String): Int {
        val kids = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        return cr.query(kids, arrayOf(DocumentsContract.Document.COLUMN_DISPLAY_NAME, DocumentsContract.Document.COLUMN_MIME_TYPE),
                        null, null, null)?.use { c ->
            var n = 0
            while (c.moveToNext()) if (c.getString(1) == DocumentsContract.Document.MIME_TYPE_DIR && c.getString(0)?.startsWith(prefix) == true) n++
            n
        } ?: error("cannot list the selected folder")
    }

    private fun firstChildFile(): Uri? {
        val kids = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        cr.query(kids, arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_MIME_TYPE),
                 null, null, null)?.use { c ->
            while (c.moveToNext())
                if (c.getString(1) != DocumentsContract.Document.MIME_TYPE_DIR) return DocumentsContract.buildDocumentUriUsingTree(tree, c.getString(0))
        }
        return null
    }

    override fun createSession(name: String): SessionDir {
        val parent = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        val dir = create(parent, DocumentsContract.Document.MIME_TYPE_DIR, name)
        return object : SessionDir {
            private val created = HashMap<String, Uri>()
            override val name = name
            override fun create(file: String): Output {
                val u = create(dir, "application/octet-stream", file)
                created[file] = u
                val pfd = cr.openFileDescriptor(u, "w") ?: error("cannot open $file for writing")
                val s = FileOutputStream(pfd.fileDescriptor)
                return Output(object : java.io.FilterOutputStream(s) {
                    override fun write(b: ByteArray, off: Int, len: Int) = s.write(b, off, len)
                    override fun close() { s.close(); pfd.close() }
                }) { pfd.fileDescriptor.sync() }
            }
            override fun openRead(file: String): InputStream {
                val pfd = cr.openFileDescriptor(created.getValue(file), "r") ?: error("cannot re-read $file")
                return object : java.io.FilterInputStream(FileInputStream(pfd.fileDescriptor)) {
                    override fun close() { super.close(); pfd.close() }
                }
            }
            override fun exists(file: String) = file in created
            override fun capacityOf(file: String): CapacityReading = try {
                val st = cr.openFileDescriptor(created.getValue(file), "r")?.use { statOf(it.fileDescriptor) }
                CapacityReading(st, "fstatvfs of $file created in this session on the selected tree")
            } catch (e: Exception) {
                CapacityReading(null, "fstatvfs of $file", available = false, notes = listOf("${e.javaClass.simpleName}"))
            }
        }
    }

    /** create a document; the provider renames on a name clash, which is refused (nothing is overwritten) */
    private fun create(parent: Uri, mime: String, name: String): Uri {
        val u = DocumentsContract.createDocument(cr, parent, mime, name) ?: error("cannot create $name")
        val got = cr.query(u, arrayOf(DocumentsContract.Document.COLUMN_DISPLAY_NAME), null, null, null)?.use {
            if (it.moveToFirst()) it.getString(0) else null
        }
        check(got == name) { "storage provider created '$got' instead of '$name' (name exists); refused" }
        return u
    }

    companion object {
        const val EXTERNAL_STORAGE_AUTHORITY = "com.android.externalstorage.documents"
        /** statvfs through a provider-supplied fd: throws ErrnoException on failure, never returns 0 for an error */
        fun statOf(fd: FileDescriptor): VfsStat = Os.fstatvfs(fd).let { VfsStat(it.f_bavail * it.f_frsize, it.f_blocks * it.f_frsize, it.f_fsid) }
        /** android.os.StatFs throws IllegalArgumentException when statfs fails */
        fun statFs(path: String): VfsStat = StatFs(path).let { VfsStat(it.availableBytes, it.totalBytes) }
    }
}
