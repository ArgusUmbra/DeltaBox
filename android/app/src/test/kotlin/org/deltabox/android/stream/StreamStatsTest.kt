package org.deltabox.android.stream

import org.junit.Assert.assertEquals
import org.junit.Test
import java.io.File

class StreamStatsTest {
    /** the Kotlin field list must mirror enum dbx_stat_index in dbx_stream.h, position by position */
    @Test fun `field layout matches the native header`() {
        val h = File("src/main/cpp/dbx_stream.h").readText()
        val body = Regex("""enum dbx_stat_index \{(.*?)\};""", RegexOption.DOT_MATCHES_ALL).find(h)!!.groupValues[1]
            .lines().map { it.substringBefore("/*").trim() }.joinToString(" ")
        val names = body.split(",").map { it.trim() }.filter { it.isNotEmpty() }
        val before = names.takeWhile { !it.startsWith("DBX_S_GAP_HIST0") }
        val buckets = Regex("""#define DBX_GAP_BUCKETS (\d+)""").find(h)!!.groupValues[1].toInt()
        assertEquals(StreamStats.GAP_BUCKETS, buckets)
        assertEquals(StreamStats.FIELDS.size, before.size + buckets)
        val expected = mapOf("DBX_S_RC" to "read_async_rc", "DBX_S_RING_CAP" to "ring_capacity",
            "DBX_S_FIRST_CB_NS" to "first_callback_ns", "DBX_S_LAST_CB_NS" to "last_callback_ns",
            "DBX_S_MAX_GAP_NS" to "max_callback_gap_ns", "DBX_S_N_EVENTS" to "drop_events",
            "DBX_S_XFER_LOST_BYTES" to "xfer_lost_bytes_nominal")
        before.forEachIndexed { i, n -> assertEquals(n, expected[n] ?: n.removePrefix("DBX_S_").lowercase(), StreamStats.FIELDS[i]) }
        val edges = Regex("""DBX_GAP_EDGES_MS\[DBX_GAP_BUCKETS - 1\] = \{([^}]*)\}""")
            .find(File("src/main/cpp/dbx_stream.c").readText())!!.groupValues[1].split(",").map { it.trim().toInt() }
        assertEquals(StreamStats.GAP_EDGES_MS, edges)
    }

    @Test fun `stats map exposes named fields and the interval histogram`() {
        val s = StreamStats.of("state" to 3, "drop_chunks" to 2, "gap_hist7" to 4)
        assertEquals(StreamState.STOPPED, s.state)
        val m = s.toMap()
        assertEquals(2L, m["drop_chunks"])
        assertEquals(4L, (m["callback_interval_histogram_ms"] as Map<*, *>)[">1000"])
    }
}
