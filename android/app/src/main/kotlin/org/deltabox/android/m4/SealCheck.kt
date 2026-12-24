package org.deltabox.android.m4

import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.hex
import java.io.File
import java.security.MessageDigest

/**
 * 010S: a session folder against its seal (`deltabox.android.session_seal/1`): every file but the seal is covered, and
 * every covered file exists with its recorded size and SHA-256.  Used on a verified copy of the evidence before a
 * baseline is re-qualified from it; read-only.
 */
object SealCheck {
    fun sha256(f: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        f.inputStream().use { s -> val b = ByteArray(1 shl 16); while (true) { val n = s.read(b); if (n < 0) break; md.update(b, 0, n) } }
        return hex(md.digest())
    }

    /** problems found (empty = the seal holds) and the seal file's own SHA-256 */
    fun check(dir: File, sealFile: String = "seal.json"): Pair<List<String>, String?> {
        val seal = File(dir, sealFile)
        if (!seal.isFile) return listOf("no $sealFile") to null
        val covers = runCatching { (JsonRead.parse(seal.readText()) as Map<*, *>)["covers"] as Map<*, *> }.getOrNull()
            ?: return listOf("$sealFile unreadable") to sha256(seal)
        val why = ArrayList<String>()
        for ((name, v) in covers) {
            val f = File(dir, name.toString()); val e = v as Map<*, *>
            when {
                !f.isFile -> why += "$name missing"
                f.length() != (e["bytes"] as Number).toLong() -> why += "$name size ${f.length()} != ${e["bytes"]}"
                sha256(f) != e["sha256"] -> why += "$name hash differs from the seal"
            }
        }
        dir.listFiles()!!.filter { it.isFile && it.name != sealFile && it.name !in covers.keys.map(Any?::toString) }.forEach { why += "${it.name} not covered by the seal" }
        return why to sha256(seal)
    }
}
