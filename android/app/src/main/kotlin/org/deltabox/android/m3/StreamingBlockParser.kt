package org.deltabox.android.m3

import java.io.Reader

// Much larger than an Observation, but bound malformed input before allocating a String.
private const val MAX_BLOCK_CHARS = 65_536

internal class BlockLines(private val source: Reader, private val file: String) {
    private val chars = CharArray(MAX_BLOCK_CHARS + 1)
    private var start = 0
    private var limit = 0

    fun next(number: Long): String? {
        var pos = start
        while (true) {
            while (pos < limit) {
                if (chars[pos] == '\n') {
                    val line = String(chars, start, pos - start)
                    start = pos + 1
                    return line
                }
                pos++
            }
            val length = limit - start
            if (length > MAX_BLOCK_CHARS) throw StreamingEvidenceException("$file:$number: oversized block")
            if (start != 0 && length != 0) chars.copyInto(chars, 0, start, limit)
            start = 0
            pos = length
            limit = length
            val count = source.read(chars, length, chars.size - length)
            if (count < 0) {
                start = limit
                return if (length == 0) null else String(chars, 0, length)
            }
            if (count == 0) throw StreamingEvidenceException("$file:$number: stalled reader")
            limit += count
        }
    }
}

/** Strict parser for Observation.toMap(). No maps or per-field strings on the ordinary path.
 * The eight original required keys retain their bit positions. Additive fields remain optional.
 */
object StreamingBlockParser {
    private const val REQUIRED = 0xff
    // Observation.toMap insertion order, indexed by position, with stable field IDs.
    // Matching the entire literal consumes the key and separator in one comparison.
    private val ordered = arrayOf("index", "from_accepted", "to_accepted", "t_end_ns", "t_basis",
        "power_dbfs", "noise_floor_dbfs_per_bin", "peak_dbfs_per_bin", "peak_offset_hz",
        "peak_over_floor_db", "clipped_fraction", "complete", "center_dbfs_per_bin",
        "center_over_floor_db", "robust_floor_dbfs_per_bin", "center_over_robust_floor_db")
        .map { "\"$it\": " }.toTypedArray()
    private val ids = intArrayOf(10, 0, 1, 2, 11, 3, 4, 12, 13, 5, 6, 7, 8, 14, 9, 15)
    private val scale = doubleArrayOf(1.0, 10.0, 100.0, 1000.0, 10000.0, 100000.0,
        1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15)

    fun parseLine(line: String, lineNo: Long, fileName: String, dst: MutableBlockRecord) {
        dst.reset()
        if (line.length > MAX_BLOCK_CHARS) throw StreamingEvidenceException("$fileName:$lineNo: oversized block")
        Cursor(line, lineNo, fileName).parse(dst)
    }

    private class Cursor(val line: String, val number: Long, val file: String) {
        private var i = 0
        private val end = line.length
        private fun fail(reason: String): Nothing =
            throw StreamingEvidenceException("$file:$number: $reason at column " + (i + 1))

        private fun take(c: Char): Boolean {
            if (i == end || line[i] != c) return false
            i++
            return true
        }

        private fun ws() {
            while (i < end) when (line[i]) {
                ' ', '\t', '\r', '\n' -> i++
                else -> return
            }
        }

        private fun literal(s: String) {
            if (!line.startsWith(s, i)) fail("invalid literal")
            i += s.length
        }

        private fun digit() = i < end && line[i] in '0'..'9'

        // All integral block fields are nonnegative byte positions, clock ticks or indices.
        private fun integer(): Long {
            if (!digit()) fail("expected unsigned integer")
            if (take('0')) return 0L // any further digit fails the delimiter check
            var x = 0L
            do {
                val d = line[i++] - '0'
                if (x > Long.MAX_VALUE / 10 || (x == Long.MAX_VALUE / 10 && d > 7))
                    fail("integer overflow")
                x = x * 10 + d
            } while (digit())
            return x
        }

        private fun decimal(nullable: Boolean = false): Double {
            if (nullable && i < end && line[i] == 'n') {
                literal("null")
                return Double.NaN
            }
            val start = i
            val negative = take('-')
            if (!digit()) fail("expected number")
            val first = i
            var mantissa = 0L
            if (!take('0')) {
                do {
                    if (i - first < 15) mantissa = mantissa * 10 + (line[i] - '0')
                    i++
                } while (digit())
            }
            var digits = i - first
            var places = 0
            if (take('.')) {
                if (!digit()) fail("missing fractional digits")
                do {
                    if (digits < 15) mantissa = mantissa * 10 + (line[i] - '0')
                    digits++
                    places++
                    i++
                } while (digit())
            }
            if (take('e') || take('E')) {
                if (!take('-')) take('+')
                if (!digit()) fail("missing exponent")
                do { i++ } while (digit())
            } else if (digits <= 15) {
                // Both operands are exact integers below 2^53. One IEEE-754 division
                // rounds the exact rational once. Applying the sign last preserves -0.
                val magnitude = mantissa.toDouble() / scale[places]
                return if (negative) -magnitude else magnitude
            }
            val x = try { line.substring(start, i).toDouble() }
                catch (_: NumberFormatException) { fail("invalid number") }
            if (!x.isFinite()) fail("non-finite number")
            return x
        }

        private fun string() {
            if (!take('"')) fail("expected string")
            while (i < end) {
                val c = line[i++]
                if (c == '"') return
                if (c < ' ') fail("control in string")
                if (c != '\\') continue
                if (i == end) fail("truncated escape")
                when (line[i++]) {
                    '"', '\\', '/', 'b', 'f', 'n', 'r', 't' -> Unit
                    'u' -> repeat(4) {
                        if (i == end || line[i++] !in "0123456789abcdefABCDEF") fail("bad unicode escape")
                    }
                    else -> fail("invalid escape")
                }
            }
            fail("unterminated string")
        }

        // Extension values are never scientific inputs, but must still be well-formed.
        private fun skip(depth: Int) {
            if (depth > 32 || i == end) fail("invalid extension depth or value")
            when (line[i]) {
                '"' -> string()
                't' -> literal("true")
                'f' -> literal("false")
                'n' -> literal("null")
                '{', '[' -> {
                    val obj = line[i++] == '{'
                    val close = if (obj) '}' else ']'
                    ws()
                    if (take(close)) return
                    do {
                        ws()
                        if (obj) {
                            string()
                            ws()
                            if (!take(':')) fail("missing colon")
                            ws()
                        }
                        skip(depth + 1)
                        ws()
                    } while (take(','))
                    if (!take(close)) fail("missing closing delimiter")
                }
                else -> decimal()
            }
        }

        private fun field(): Int {
            if (!take('"')) fail("expected key")
            val start = i
            while (i < end && line[i] != '"') {
                if (line[i] == '\\' || line[i] < ' ') fail("invalid block key")
                i++
            }
            val size = i - start
            if (!take('"')) fail("unterminated key")
            ws()
            if (!take(':')) fail("missing colon")
            for (k in ordered.indices) {
                val prefix = ordered[k]
                if (size == prefix.length - 4 && line.regionMatches(start, prefix, 1, size)) return ids[k]
            }
            return -1
        }

        fun parse(dst: MutableBlockRecord) {
            ws()
            if (!take('{')) fail("expected object")
            var seen = 0
            var ordinal = 0
            var extensions: MutableSet<String>? = null
            do {
                ws()
                val start = i + 1
                val id = if (ordinal < ordered.size && line.startsWith(ordered[ordinal], i)) {
                    i += ordered[ordinal].length
                    ids[ordinal]
                } else field()
                ordinal++
                ws()
                if (id >= 0) {
                    val bit = 1 shl id
                    if (seen and bit != 0) fail("duplicate block field")
                    seen = seen or bit
                }
                when (id) {
                    0 -> dst.fromAccepted = integer()
                    1 -> dst.toAccepted = integer()
                    2 -> dst.tEndNs = integer()
                    3 -> dst.powerDbfs = decimal()
                    4 -> dst.floorDbfs = decimal()
                    5 -> dst.peakOverFloorDb = decimal()
                    6 -> {
                        dst.clippedFraction = decimal()
                        if (dst.clippedFraction < 0.0 || dst.clippedFraction > 1.0) fail("invalid clipped fraction")
                    }
                    7 -> {
                        dst.complete = i < end && line[i] == 't'
                        literal(if (dst.complete) "true" else "false")
                    }
                    8 -> {
                        dst.centerDbfs = decimal(true)
                        dst.hasCenter = !dst.centerDbfs.isNaN()
                    }
                    9 -> {
                        dst.robustFloorDbfs = decimal(true)
                        dst.hasRobustFloor = !dst.robustFloorDbfs.isNaN()
                    }
                    10 -> integer()
                    11 -> string()
                    12, 13, 14, 15 -> decimal()
                    else -> {
                        if (extensions == null) extensions = HashSet()
                        if (!extensions.add(line.substring(start, line.indexOf('"', start)))) fail("duplicate extension")
                        skip(0)
                    }
                }
                ws()
            } while (take(','))
            if (!take('}')) fail("missing closing brace")
            ws()
            if (i != end) fail("trailing characters")
            dst.reqMask = seen and REQUIRED
            if (dst.reqMask != REQUIRED) fail("missing required block fields")
            if (dst.toAccepted < dst.fromAccepted) fail("reversed accepted byte interval")
        }
    }
}
