package org.deltabox.android.m4

import org.deltabox.android.m21.TestJson
import org.deltabox.android.record.FileStorageTarget
import org.deltabox.android.record.Json
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.hex
import org.deltabox.android.ui.baseline.BaselineLabMapper
import org.deltabox.android.ui.shell.BaselineHistoryInspector
import org.deltabox.android.ui.shell.BaselineHistoryStatus
import org.deltabox.android.usb.BaselineReceiverSuggestion
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest

/**
 * 4F.4A-M1: long baseline audio histories (defect A), acquisition-excluded visits (defect B) and Baseline Lab estimator
 * labels (defect C).  Expected values are written by hand or derived here from the raw rows, never taken from the code
 * under test: the Kotlin and Python ports shared defect B, so their agreement proves nothing about it.
 */
class Phase4f4aM1Test {
    @get:Rule val tmp = TemporaryFolder()
    private val two = listOf(88_100_000, 88_300_000)
    private val hundred = (0 until 100).map { 88_100_000 + it * 200_000 }
    private val limit = 8 shl 20

    private fun sha(b: ByteArray) = hex(MessageDigest.getInstance("SHA-256").digest(b))
    private fun excl(vararg s: Pair<String, Any?>, count: Any? = s.size): Map<String, Any?> =
        mapOf("schema" to "deltabox.bes_acquisition_exclusions/1", "excluded_slot_count" to count, "excluded_slots" to mapOf(*s))
    private fun model(b: ByteArray, exclusions: Any? = Unit, freqs: List<Int> = two): Map<String, Any?> = linkedMapOf<String, Any?>(
        "baseline_id" to "BES", "source_files" to mapOf(M4AudioRecorder.VAD_FILE to sha(b)),
        "frequencies" to freqs.map { mapOf("hz" to it) }).also { if (exclusions != Unit) it["acquisition_exclusions"] = exclusions }
    private fun store(b: ByteArray): FileStorageTarget {
        val root = tmp.newFolder(); File(root, "BES").mkdirs(); File(root, "BES/${M4AudioRecorder.VAD_FILE}").writeBytes(b)
        return FileStorageTarget(root, StorageKind.REMOVABLE, "test")
    }
    private val names = listOf("VOICE_LIKE", "UNCERTAIN", "NOT_VOICE_LIKE", "SILENT")
    private fun cls(slot: Int) = names[(slot * 7 + slot / 100) % 4]
    /** production-shaped rows (about 322 bytes) for slots 0 until [slots] */
    private fun row(slot: Int) = "{\"receiver\": \"RX-A\",\"frequency_hz\": ${hundred[slot % 100]},\"slot\": $slot,\"class\": \"${cls(slot)}\",\"leading_zeros_stripped\": 10," +
        "\"samples\": 3776,\"features\": {\"n\": 3766,\"frames\": 10,\"voiced_frames\": 1,\"rms_dbfs\": -17.663895,\"voiced_fraction\": 0.1,\"f0_median_hz\": 80.808081," +
        "\"band_ratio\": 0.879101,\"flatness\": 0.048146,\"acf_peak_median\": 0.609855}}\n"
    private fun expected(slots: Int): Map<Int, Map<String, Int>> = (1 until slots).groupBy { hundred[it % 100] }.mapValues { (_, s) ->
        mapOf("analysed" to s.size) + names.associateWith { n -> s.count { cls(it) == n } } }

    // ------------------------------------------------------------------------------------------------ A
    @Test fun `A - files just below, at and above 8 MiB give the hand-derived history while whole-file reads stay limited`() {
        val sb = StringBuilder(); var slots = 0
        while (sb.length < limit - 2_000) sb.append(row(slots++))
        val base = sb.toString()
        for (size in listOf(limit - 1, limit, limit + 1, limit + 4_000_000)) {
            // pad with authentic blank space lines so that only the size varies; the last file adds real rows instead
            var n = slots
            val text = if (size <= limit + 1) base + " ".repeat(size - base.length - 1) + "\n" else StringBuilder(base).also { while (it.length < size) it.append(row(n++)) }.toString()
            val b = text.toByteArray(); if (size <= limit + 1) assertEquals(size, b.size)
            val st = store(b); val m = model(b, freqs = hundred)
            assertEquals("the 8 MiB whole-file limit is unchanged", b.size <= limit, st.readSessionFile("BES", M4AudioRecorder.VAD_FILE) != null)
            val t0 = System.nanoTime(); val h = BaselineHistoryLoader.load(st, m)
            println("history load: ${b.size} bytes, $n rows, ${(System.nanoTime() - t0) / 1_000_000} ms (interpreted=${System.getProperty("dbx.xint") != null})")
            assertEquals(h.note, HistoryLoadStatus.AVAILABLE, h.status); assertEquals(n, h.rowCount)
            assertEquals("size $size", expected(n), VprCalibration.vadHistory(h.rows!!, hundred, emptySet()))
            assertEquals(expected(n), BaselineHistoryInspector.inspect(st, m, "s").perFrequencyVad)
        }
    }

    @Test fun `A - a 120-minute continuous history is read in small pieces and retains one class per slot`() {
        val slots = 36_000; val md = MessageDigest.getInstance("SHA-256"); var bytes = 0L
        for (i in 0 until slots) row(i).toByteArray().let { md.update(it); bytes += it.size }
        assertTrue("$bytes", bytes > limit)
        val m = mapOf("baseline_id" to "BES", "source_files" to mapOf(M4AudioRecorder.VAD_FILE to hex(md.digest())))
        var largest = 0
        val lazy = object : InputStream() {
            var i = 0; var cur = ByteArray(0); var p = 0
            override fun read(): Int = throw AssertionError("single-byte reads")
            override fun read(b: ByteArray, off: Int, len: Int): Int {
                largest = maxOf(largest, len)
                if (p == cur.size) { if (i == slots) return -1; cur = row(i++).toByteArray(); p = 0 }
                val n = minOf(len, cur.size - p); System.arraycopy(cur, p, b, off, n); p += n; return n
            }
        }
        val h = BaselineHistoryLoader.load(m) { lazy }
        assertEquals(HistoryLoadStatus.AVAILABLE, h.status); assertEquals(slots, h.rows!!.size)
        assertTrue("reads of $largest bytes", largest <= 64 * 1024)
        assertEquals(expected(slots), VprCalibration.vadHistory(h.rows!!, hundred, emptySet()))
    }

    @Test fun `A - every failure gives no history, the right reason, and the same answer in the Baseline Lab`() {
        val good = "{\"slot\":1,\"class\":\"SILENT\"}\n{\"slot\":2,\"class\":\"VOICE_LIKE\"}\n".toByteArray(); val m = model(good)
        class Dying(val b: ByteArray) : InputStream() {
            var p = 0
            override fun read(): Int = if (p < b.size) b[p++].toInt() else throw IOException("device removed")
            override fun read(x: ByteArray, off: Int, len: Int): Int { if (p >= b.size) throw IOException("device removed"); x[off] = b[p++]; return 1 }
        }
        fun authentic(s: String) = s.toByteArray().let { model(it) to { ByteArrayInputStream(it) as InputStream? } }
        val malformed = authentic("{\"slot\":1,\"class\":\"SILENT\"}\nnot json\n")
        val noClass = authentic("{\"slot\":1}\n"); val negative = authentic("{\"slot\":-1,\"class\":\"SILENT\"}\n")
        val longLine = authentic("{\"slot\":1,\"class\":\"SILENT\",\"x\":\"" + "a".repeat(BaselineHistoryLoader.MAX_LINE_BYTES) + "\"}\n")
        val endless = object : InputStream() { override fun read() = 32; override fun read(b: ByteArray, off: Int, len: Int): Int { b.fill('\n'.code.toByte(), off, off + len); return len } }
        val cases = listOf(
            Triple(HistoryLoadStatus.NOT_LISTED, mapOf<String, Any?>("baseline_id" to "BES")) { ByteArrayInputStream(good) as InputStream? },
            Triple(HistoryLoadStatus.MISSING, m) { null },
            Triple(HistoryLoadStatus.READ_ERROR, m) { throw IllegalStateException("cannot list the selected folder") },
            Triple(HistoryLoadStatus.READ_ERROR, m) { Dying(good.copyOf(40)) },
            Triple(HistoryLoadStatus.HASH_MISMATCH, m) { ByteArrayInputStream(good.copyOf(good.size - 9)) },        // truncated last line
            Triple(HistoryLoadStatus.HASH_MISMATCH, m) { ByteArrayInputStream("tampered\n".toByteArray()) },
            Triple(HistoryLoadStatus.MALFORMED, malformed.first, malformed.second),
            Triple(HistoryLoadStatus.MALFORMED, noClass.first, noClass.second),
            Triple(HistoryLoadStatus.MALFORMED, negative.first, negative.second),
            Triple(HistoryLoadStatus.MALFORMED, longLine.first, longLine.second),
            Triple(HistoryLoadStatus.TOO_LARGE, m) { endless },
            Triple(HistoryLoadStatus.EXCLUSIONS_MALFORMED, model(good, "broken")) { ByteArrayInputStream(good) },
        )
        val notes = HashMap<HistoryLoadStatus, String>()
        for ((want, mod, open) in cases) {
            val h = BaselineHistoryLoader.load(mod, open)
            assertEquals(h.note, want, h.status); assertNull(h.rows); notes[want] = h.note
            val real = store(good)
            val st = object : org.deltabox.android.record.StorageTarget by real { override fun openSessionFile(session: String, file: String) = open() }
            val lab = BaselineHistoryInspector.inspect(st, mod, "s")
            if (want == HistoryLoadStatus.READ_ERROR || want == HistoryLoadStatus.MISSING) assertEquals(h.note, lab.detail)
            assertEquals(if (want == HistoryLoadStatus.HASH_MISMATCH) BaselineHistoryStatus.MISMATCH else BaselineHistoryStatus.UNAVAILABLE, lab.status)
            assertNull(lab.perFrequencyVad); assertNotNull(lab.hint)
            assertEquals("only a missing file is described as missing", want == HistoryLoadStatus.MISSING, lab.hint!!.contains("was not found directly inside"))
        }
        // a close failure after a complete, authenticated read neither escapes nor discards the history
        val closing = BaselineHistoryLoader.load(m) { object : ByteArrayInputStream(good) { override fun close() = throw IOException("device removed") } }
        assertEquals(HistoryLoadStatus.AVAILABLE, closing.status); assertEquals(2, closing.rows!!.size)
        assertEquals("each status has its own reason", notes.size, notes.values.toSet().size)
    }

    @Test fun `A - VPR start and the Baseline Lab both use the one loader`() {
        val root = listOf(File("src/main/kotlin"), File("app/src/main/kotlin"), File("android/app/src/main/kotlin")).first { it.isDirectory }
        fun src(p: String) = File(root, "org/deltabox/android/$p").readText()
        assertTrue(src("ui/Session.kt").contains("BaselineHistoryLoader.load(storage, u.model)"))
        assertTrue(src("ui/shell/ShellState.kt").contains("BaselineHistoryLoader.load(storage, baseline)"))
        val whole = Regex("readSessionFile\\([^\\n]*VAD_FILE")
        assertTrue(root.walkTopDown().filter { it.extension == "kt" }.none { whole.containsMatchIn(it.readText()) })
    }

    @Test fun `A - a 120-minute manifest stays inside the separate 2 MiB role-suggestion limit`() {
        val per = (0 until 7_200).joinToString(",") { "[$it,31.2,0,2048000,125,7.9]" }          // synthetic; padded to the 1.64 MB estimate
        val m = "{\"receivers\":{\"RX-A\":{\"identity\":{\"serial\":\"00000001\"},\"rows\":[$per]},\"RX-B\":{\"identity\":{\"serial\":\"DEMO0002\"},\"rows\":[$per]}},\"pad\":\""
        val b = (m + "x".repeat(1_640_000 - m.length - 2) + "\"}").toByteArray(); assertEquals(1_640_000, b.size)
        val root = tmp.newFolder(); File(root, "BES").mkdirs(); File(root, "BES/manifest.json").writeBytes(b)
        val s = BaselineReceiverSuggestion.fromStorage(FileStorageTarget(root, StorageKind.REMOVABLE, "t"), mapOf("baseline_id" to "BES"))
        assertEquals("00000001" to "DEMO0002", s!!.rxASerial to s.rxBSerial)
    }

    // ------------------------------------------------------------------------------------------------ B
    private val rows = listOf(1L to "VOICE_LIKE", 2L to "SILENT", 3L to "NOT_VOICE_LIKE", 4L to "UNCERTAIN", 5L to "SILENT", 7L to "SILENT", 9L to "SILENT")
    private fun counts(a: Int, v: Int, u: Int, n: Int, s: Int) = mapOf("analysed" to a, "VOICE_LIKE" to v, "UNCERTAIN" to u, "NOT_VOICE_LIKE" to n, "SILENT" to s)

    @Test fun `B - an excluded visit counts neither as voiced nor as analysed`() {
        val before = VprCalibration.vadHistory(rows, two, emptySet())
        assertEquals(counts(5, 1, 0, 1, 3), before[88_300_000]); assertEquals(counts(2, 0, 1, 0, 1), before[88_100_000])
        val m = model(ByteArray(0), excl("1" to listOf("RX-A: late_callback_second_0 (> 30.0 ms)"), "4" to listOf("RX-B: pll_unlocked")))
        val ex = VprCalibration.excludedSlots(m)!!
        assertEquals(setOf(1L, 4L), ex)
        val after = VprCalibration.vadHistory(rows, two, ex)
        assertEquals("RX-A exclusion: 5 analysed visits become 4, none voiced", counts(4, 0, 0, 1, 3), after[88_300_000])
        assertEquals("RX-B exclusion also removes the RX-A audio visit", counts(1, 0, 0, 0, 1), after[88_100_000])
        assertEquals(mapOf("model_excluded_slots" to 2, "analysed_visits_removed" to 2), VprCalibration.exclusionSummary(rows, ex))
        // an excluded slot without analysed audio, and slot 0, remove nothing
        assertEquals(mapOf("model_excluded_slots" to 3, "analysed_visits_removed" to 0), VprCalibration.exclusionSummary(rows + (0L to "VOICE_LIKE") + (6L to "NOT_ANALYSED"), setOf(0L, 6L, 8L)))
    }

    @Test fun `B - every window of an excluded long-dwell slot is removed and the loader keeps the same collapse`() {
        val text = listOf(1 to "SILENT", 1 to "VOICE_LIKE", 1 to "TOO_SHORT", 3 to "UNCERTAIN", 3 to "SILENT", 5 to "TOO_SHORT")
            .joinToString("") { "{\"slot\":${it.first},\"class\":\"${it.second}\"}\n" }.toByteArray()
        val h = BaselineHistoryLoader.load(model(text)) { text.inputStream() }
        assertEquals(6, h.rowCount); assertEquals(listOf(1L to "VOICE_LIKE", 3L to "UNCERTAIN", 5L to "TOO_SHORT"), h.rows)
        assertEquals(counts(2, 1, 1, 0, 0), VprCalibration.vadHistory(h.rows!!, two, emptySet())[88_300_000])
        assertEquals(counts(1, 0, 1, 0, 0), VprCalibration.vadHistory(h.rows!!, two, setOf(1L))[88_300_000])
    }

    @Test fun `B - models without exclusions behave as before and only the sealed record can remove a visit`() {
        for (m in listOf(null, model(ByteArray(0)), model(ByteArray(0), excl()), mapOf("coverage_summary" to mapOf("excluded_slots_total" to 0L))))
            assertEquals(emptySet<Long>(), VprCalibration.excludedSlots(m))
        // unusual but valid observations: every visit voiced, or a single loud exception, are all kept
        val voiced = (1L..18L).map { it to "VOICE_LIKE" }; val lone = (1L..18L).map { it to if (it == 7L) "VOICE_LIKE" else "SILENT" }
        assertEquals(counts(9, 9, 0, 0, 0), VprCalibration.vadHistory(voiced, two, VprCalibration.excludedSlots(model(ByteArray(0), excl()))!!)[88_300_000])
        assertEquals(counts(9, 1, 0, 0, 8), VprCalibration.vadHistory(lone, two, VprCalibration.excludedSlots(model(ByteArray(0), excl()))!!)[88_300_000])
    }

    @Test fun `B - a malformed exclusion record is refused, never read as no exclusions`() {
        val r = listOf("RX-A: x")
        for ((why, m) in listOf(
            "not a map" to mapOf("acquisition_exclusions" to 3), "null" to mapOf("acquisition_exclusions" to null),
            "slots missing" to mapOf("acquisition_exclusions" to excl() - "excluded_slots"),
            "schema" to mapOf("acquisition_exclusions" to excl() + ("schema" to "other/9")),
            "count" to mapOf("acquisition_exclusions" to excl("1" to r, count = 2)), "no count" to mapOf("acquisition_exclusions" to excl("1" to r) - "excluded_slot_count"),
            "key" to mapOf("acquisition_exclusions" to excl("one" to r)), "negative" to mapOf("acquisition_exclusions" to excl("-1" to r)),
            "same slot twice" to mapOf("acquisition_exclusions" to excl("1" to r, "01" to r)),
            "no reason" to mapOf("acquisition_exclusions" to excl("1" to emptyList<String>())),
            "stated but absent" to mapOf("coverage_summary" to mapOf("excluded_slots_total" to 6))))
            assertNull(why, VprCalibration.excludedSlots(m))
    }

    @Test fun `B - version 2 changes no threshold`() {
        val r = VprCalibration.RULES
        assertEquals("deltabox.vpr_calibration/2", r["version"])
        assertEquals(listOf(4.0, 3.0, 0.5, 20, 2.0, 5), listOf("z_threshold", "min_abs_change_db", "spread_floor_db", "min_session_slots", "notable_z", "speech_history_min_analysed").map { r[it] })
        assertTrue(r["speech_history_exclusions"].toString().contains("no other visit is removed, whatever its audio"))
    }

    /** the exact real baselines: counts derived here from the raw files, and exported for the independent Python check */
    @Test fun `B - real sealed baselines give the independently derived counts`() {
        val dirs = System.getProperty("dbx.replaySessions")?.split(';')?.map { File(it) }?.filter { File(it, "bes_baseline.json").isFile }.orEmpty()
        assumeTrue("DELTABOX_REPLAY_SESSIONS not set", dirs.isNotEmpty())
        val out = LinkedHashMap<String, Any?>()
        for (d in dirs) {
            @Suppress("UNCHECKED_CAST") val m = TestJson.parse(File(d, "bes_baseline.json").readText()) as Map<String, Any?>
            val ch = ((TestJson.parse(File(d, "dual_sweep_plan.json").readText()) as Map<*, *>)["sweep"] as Map<*, *>)["channels_hz"].let { l -> (l as List<*>).map { (it as Number).toInt() } }
            val h = BaselineHistoryLoader.load(FileStorageTarget(d.parentFile!!, StorageKind.REMOVABLE, "t"), m)
            if (!File(d, M4AudioRecorder.VAD_FILE).isFile) {                     // older selective exports hold no audio history locally
                assertEquals(HistoryLoadStatus.MISSING, h.status); continue
            }
            assertEquals("${d.name}: ${h.note}", HistoryLoadStatus.AVAILABLE, h.status)
            val got = VprCalibration.vadHistory(h.rows!!, ch, VprCalibration.excludedSlots(m)!!)
            out[d.name] = linkedMapOf("rows" to h.rowCount, "exclusions" to VprCalibration.exclusionSummary(h.rows!!, VprCalibration.excludedSlots(m)!!),
                "history" to got.mapKeys { it.key.toString() })
        }
        assertTrue("no replay session holds an audio history", out.isNotEmpty())
        System.getProperty("dbx.fixtureOut")?.let { File(it).mkdirs(); File(it, "m1_history_counts.json").writeText(Json.write(out)) }
    }

    // ------------------------------------------------------------------------------------------------ C
    private fun labModel(schema: String, rules: Map<String, Any?>?): Map<String, Any?> = mapOf("schema" to schema, "rules" to rules, "frequencies" to listOf(mapOf(
        "hz" to 88_300_000, "class" to "QUIET", "receivers" to mapOf("RX-A" to mapOf("n_slots" to 9, "floor_dbfs_median" to -62.5,
            "power_dbfs" to mapOf("n" to 9, "median" to -45.2, "mad" to 0.25, "spread" to 0.371, "p10" to -45.6, "p90" to -44.8, "min" to -46.0, "max" to -44.0),
            "center_over_floor_db" to mapOf("n" to 9, "median" to 1.1, "mad" to 0.2, "p10" to 0.7, "p90" to 1.5))))))
    private fun block(schema: String, rules: Map<String, Any?>?) = BaselineLabMapper.formatReceiverBlock(BaselineLabMapper.parseChannels(labModel(schema, rules)).single().rxA)

    @Test fun `C - labels name the statistic and the estimator the model records, with unchanged numbers`() {
        val v1 = block(Bes.SCHEMA, Bes.RULES); val v2 = block(Bes.SCHEMA_V2, Bes.RULES_V2)
        val none = block("other/1", null); val odd = block(Bes.SCHEMA_V2, mapOf("floor_estimator" to "new_one"))
        for (t in listOf(v1, v2, none, odd)) {
            assertTrue(t, t.contains("Spread / MAD:   0.37 dB (1.4826 × MAD)  •  MAD 0.25 dB\n"))
            assertTrue(t, t.contains("Range (p10–90): -45.60 dBFS .. -44.80 dBFS\n"))
            assertFalse(t, t.contains("p90−p10") || t.contains("p25"))
        }
        assertTrue(v1, v1.contains("Noise floor:    -62.50 dBFS/bin (median FFT bin)\n"))
        assertTrue(v2, v2.contains("Noise floor:    -62.50 dBFS/bin (in-band p15, bias-corrected)\n"))
        assertTrue(none, none.contains("(estimator not recorded)\n")); assertTrue(odd, odd.contains("(unrecognized estimator: new_one)\n"))
        // the block's widest line is still the unchanged centre/floor line, so the relabelled lines need no more width than before
        for (t in listOf(v1, v2)) assertTrue(t, t.lines().maxByOrNull { it.length }!!.startsWith("Center/floor:"))
    }
}
