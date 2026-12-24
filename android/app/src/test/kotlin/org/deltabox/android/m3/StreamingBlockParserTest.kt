package org.deltabox.android.m3

import org.junit.Assert.*
import org.junit.Test
import java.util.Random

class StreamingBlockParserTest {
    private val values = linkedMapOf(
        "index" to "0", "from_accepted" to "0", "to_accepted" to "20480", "t_end_ns" to "369628259384467",
        "t_basis" to "\"clock\"", "power_dbfs" to "-35.469", "noise_floor_dbfs_per_bin" to "-75.083",
        "peak_dbfs_per_bin" to "-50.933", "peak_offset_hz" to "-24000.0", "peak_over_floor_db" to "24.15",
        "clipped_fraction" to "0.0", "complete" to "true", "center_dbfs_per_bin" to "-69.94",
        "center_over_floor_db" to "5.142", "robust_floor_dbfs_per_bin" to "-74.96",
        "center_over_robust_floor_db" to "5.019")
    private fun row(fields: Map<String, String> = values) =
        fields.entries.joinToString(",", "{", "}") { "\"${it.key}\": ${it.value}" }
    private val dst = MutableBlockRecord()

    private fun parse(line: String) = StreamingBlockParser.parseLine(line, 42, "blocks_B.jsonl", dst)
    private fun bad(line: String) {
        try {
            parse(line)
            fail("accepted invalid record: " + line.take(512))
        } catch (e: StreamingEvidenceException) {
            assertTrue(e.message!!.startsWith("blocks_B.jsonl:42:"))
        }
    }

    @Test fun boundedReaderHandlesShortReadsCrLfAndFinalRecord() {
        val line = row()
        val input = object : java.io.StringReader("$line\r\n$line\n$line") {
            override fun read(buf: CharArray, off: Int, len: Int) = super.read(buf, off, minOf(7, len))
        }
        val reader = BlockLines(input, "blocks_B.jsonl")
        for (n in 1L..3L) parse(reader.next(n)!!)
        assertNull(reader.next(4))
        val full = line.padEnd(65536)
        val boundary = BlockLines(java.io.StringReader("$line\n$full\n$line"), "B")
        assertEquals(line, boundary.next(1))
        assertEquals(full, boundary.next(2))
        assertEquals(line, boundary.next(3))
        bad(full + " ")
        bad("")
        try {
            BlockLines(java.io.StringReader(full + " \n"), "B").next(1)
            fail("oversized input")
        } catch (e: StreamingEvidenceException) { assertTrue(e.message!!.contains("oversized")) }
    }

    @Test fun duplicateMissingAndTruncated() {
        val good = row()
        for (i in good.indices) bad(good.take(i))
        for ((key, value) in values) {
            bad(good.dropLast(1) + ",\"$key\":$value}")
            bad("{\"$key\": $value," + good.drop(1))
            bad(row(values + (key to "[]")))
        }
        for (k in listOf("from_accepted", "to_accepted", "t_end_ns", "power_dbfs",
            "noise_floor_dbfs_per_bin", "peak_over_floor_db", "clipped_fraction", "complete")) {
            bad(row(values - k))
            bad(row(values + (k to "null")))
        }
        bad(good + " garbage")
        bad(good.dropLast(1) + ",}")
        bad(good.replace("power_dbfs", "power_\\u0064bfs"))
        bad(good.replace("power_dbfs", "power_dbfX"))
    }

    @Test fun strictSyntaxAndBounds() {
        for (s in listOf("+1", "01", "-01.0", "1.", ".5", "-.1", "1e", "1E-", "1e+",
            "1e309", "NaN", "Infinity", "-", "0x10", "2.0d", "\"1\"", "1 2", "--0")) {
            bad(row(values + ("power_dbfs" to s)))
            bad(row(values + ("peak_offset_hz" to s)))
        }
        for (s in listOf("-1", "01", "+0", "1.0", "1e0", "9223372036854775808", "99999999999999999999"))
            bad(row(values + ("to_accepted" to s)))
        bad(row(values + ("from_accepted" to "20481")))
        for (s in listOf("-0.01", "1.01")) bad(row(values + ("clipped_fraction" to s)))
        for (s in listOf("[1,]", "\"\\x\"", "\"\\uG000\"", "\"a\tb\"", "tru", "{\"x\":}",
            "[+1]", "[".repeat(64) + "0" + "]".repeat(64))) bad(row(values + ("extra" to s)))
        bad(row().dropLast(1) + ",\"x\":1,\"x\":2}")
    }

    @Test fun exactBitsIncludingSignedZeroLongMantissaAndSubnormals() {
        val rng = Random(37)
        fun check(s: String) {
            parse(row(values + ("power_dbfs" to s)))
            assertEquals(s, s.toDouble().toRawBits(), dst.powerDbfs.toRawBits())
        }
        for (s in listOf("0", "-0", "-0.000", "0.00000000000001", "999999999999999", "99999999999999.9",
            "9007199254740993", "1.234567890123456789", "5e-324", "-1e-999", "1.7976931348623157E308",
            "1.00000000000000011102230246251565404236316680908203125", "-1.02E+03")) check(s)
        repeat(10000) {
            val digits = (rng.nextLong().ushr(1) % 999999999999999L + 1).toString()
            val places = rng.nextInt(15)
            val s = digits.padStart(places + 1, '0')
            check((if (rng.nextBoolean()) "-" else "") +
                if (places == 0) s else s.dropLast(places) + "." + s.takeLast(places))
        }
    }

    @Test fun arbitraryOrderAndExtensionsKeepFieldIdentityAndReset() {
        val m = values + ("extra" to """[null,{"s":"a\"b\\c\u0041"},true,false,-1.5e+3]""")
        for (line in listOf(row(), row(m), row(m.entries.reversed().associate { it.toPair() }).replace(": ", " \t:"))) {
            parse(line)
            assertEquals(369628259384467L, dst.tEndNs)
            assertEquals(20480L, dst.toAccepted)
            assertEquals(-35.469, dst.powerDbfs, 0.0)
            assertEquals(-75.083, dst.floorDbfs, 0.0)
            assertEquals(24.15, dst.peakOverFloorDb, 0.0)
            assertTrue(dst.hasCenter && dst.hasRobustFloor && dst.complete)
            assertEquals(-69.94, dst.centerDbfs, 0.0)
            assertEquals(-74.96, dst.robustFloorDbfs, 0.0)
        }
        parse(row(values - "center_dbfs_per_bin" + ("robust_floor_dbfs_per_bin" to "null") +
            ("t_end_ns" to Long.MAX_VALUE.toString()) + ("complete" to "false")))
        assertEquals(Long.MAX_VALUE, dst.tEndNs)
        assertFalse(dst.hasCenter || dst.hasRobustFloor || dst.complete)
        assertTrue(dst.centerDbfs.isNaN() && dst.robustFloorDbfs.isNaN())
    }
}
