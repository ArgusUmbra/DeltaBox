package org.deltabox.android.record

/** Minimal JSON reader (objects, arrays, strings with simple escapes, numbers as Long or Double, true/false/null) for the
 *  app's own files (M4: the saved baseline). */
object JsonRead {
    fun parse(s: String): Any? = P(s).run { val v = value(); ws(); require(i == s.length) { "trailing data at $i" }; v }

    private class P(val s: String) {
        var i = 0
        fun ws() { while (i < s.length && s[i].isWhitespace()) i++ }
        fun value(): Any? {
            ws()
            return when (val c = s[i]) {
                '{' -> { i++; val m = LinkedHashMap<String, Any?>(); ws()
                         if (s[i] == '}') { i++; return m }
                         while (true) { ws(); val k = str(); ws(); require(s[i++] == ':'); m[k] = value(); ws()
                                        if (s[i++] == '}') return m }
                         @Suppress("UNREACHABLE_CODE") m }
                '[' -> { i++; val l = ArrayList<Any?>(); ws()
                         if (s[i] == ']') { i++; return l }
                         while (true) { l += value(); ws(); if (s[i++] == ']') return l }
                         @Suppress("UNREACHABLE_CODE") l }
                '"' -> str()
                't' -> { i += 4; true }
                'f' -> { i += 5; false }
                'n' -> { i += 4; null }
                else -> { val st = i; while (i < s.length && (s[i].isDigit() || s[i] in "+-.eE")) i++
                          val t = s.substring(st, i); require(t.isNotEmpty()) { "unexpected '$c' at $st" }
                          if (t.any { it in ".eE" }) t.toDouble() else t.toLong() }
            }
        }
        fun str(): String {
            require(s[i++] == '"'); val b = StringBuilder()
            while (s[i] != '"') {
                if (s[i] == '\\') { i++; when (val e = s[i]) { 'n' -> b.append('\n'); 't' -> b.append('\t'); 'u' -> { b.append(s.substring(i + 1, i + 5).toInt(16).toChar()); i += 4 }
                                                         else -> b.append(e) } }
                else b.append(s[i])
                i++
            }
            i++
            return b.toString()
        }
    }
}
