package org.deltabox.android.m5

/**
 * The planner screen's text fields -> a [ScanConfig] (pure, so it is unit-tested without a device).  QUICK_SURVEY
 * ignores every field: it is the locked reference preset.  Units on screen: seconds for durations, milliseconds for
 * dwell, MHz for frequencies.
 */
data class FormFields(
    val mode: ScanMode,
    val frequencies: String = "",
    val durationS: String = "",
    val dwellMs: String = "",
    val repeats: String = "1",
    val order: ScanOrder = ScanOrder.ASCENDING,
    val seed: String = "0",
    val revisit: Revisit = Revisit.COVERAGE_FIRST,
    val surveyFrequencies: String = "88.1-107.9/0.2",
    val surveyDurationS: String = "180",
    val surveyDwellMs: String = "200",
)

object ScanForm {
    data class Parsed(val config: ScanConfig?, val errors: List<String>)

    fun parse(f: FormFields): Parsed {
        if (f.mode == ScanMode.QUICK_SURVEY) return Parsed(ScanConfig.QUICK_SURVEY, emptyList())
        val e = mutableListOf<String>()
        fun freqs(s: String, what: String): List<Int> = runCatching { FrequencySpec.parse(s) }
            .getOrElse { e += "$what: ${it.message}"; emptyList() }
        fun long(s: String, what: String, scale: Long = 1): Long = s.trim().toDoubleOrNull()?.let { Math.round(it * scale) }
            ?: run { e += "$what: not a number"; 0L }
        val ch = freqs(f.frequencies, "frequencies")
        val dwell = long(f.dwellMs, "dwell (ms)").toInt()
        val reps = long(f.repeats, "repeats").toInt()
        val seed = long(f.seed, "seed")
        val cfg = when (f.mode) {
            ScanMode.DEEP -> ScanConfig(ScanMode.DEEP, ch, dwell, repeats = reps, order = f.order, seed = seed, revisit = f.revisit)
            ScanMode.MANUAL -> ScanConfig(ScanMode.MANUAL, ch, dwell, long(f.durationS, "duration (s)", 1000), order = f.order,
                seed = seed, revisit = f.revisit)
            ScanMode.HYBRID -> ScanConfig(ScanMode.HYBRID, ch, dwell, repeats = reps, order = f.order, seed = seed, revisit = f.revisit,
                surveyChannelsHz = freqs(f.surveyFrequencies, "survey frequencies"),
                surveyDwellMs = long(f.surveyDwellMs, "survey dwell (ms)").toInt(),
                surveyMs = long(f.surveyDurationS, "survey duration (s)", 1000))
            ScanMode.QUICK_SURVEY -> error("unreachable")
        }
        if (e.isNotEmpty()) return Parsed(null, e)
        return Parsed(cfg, cfg.problems())
    }

    /** the preview text the screen shows (also used by tests); every resource line names its basis */
    fun describe(p: Preview, pf: PreflightResult?): String = buildString {
        appendLine("Grade: ${p.grade}   (config ${p.configSha256.take(12)}, ${ScanConfig.VERSION})")
        appendLine("Duration ${p.streamMs / 1000} s scheduled (${p.requestedStreamMs / 1000} s requested), ${p.slots} dwells")
        appendLine("Coverage ${p.covered}/${p.requested} channels; baseline-eligible ${p.baselineEligible} (>= 5 separated visits; provisional heuristic, not statistical independence)")
        appendLine("Usable after retunes: ${"%.0f".format(100 * p.usableFraction)} % (retune exclusion measured: 74 ms median)")
        val v = p.perChannel.values.filter { it.visits > 0 }
        if (v.isNotEmpty()) {
            appendLine("Visits per channel ${v.minOf { it.visits }}-${v.maxOf { it.visits }}, separated ${v.minOf { it.separatedVisits }}-" +
                "${v.maxOf { it.separatedVisits }}; usable per channel ${"%.1f".format(v.minOf { it.usableMsExpected } / 1000)}-" +
                "${"%.1f".format(v.maxOf { it.usableMsExpected } / 1000)} s")
            v.mapNotNull { it.revisitGap?.medianMs }.takeIf { it.isNotEmpty() }?.let {
                appendLine("Revisit gap (median per channel) ${"%.1f".format(it.minOrNull()!! / 1000.0)}-${"%.1f".format(it.maxOrNull()!! / 1000.0)} s")
            }
        }
        for ((name, x) in listOf("Storage" to p.storageMb, "DSP load" to p.dspLoadOneCore, "Native memory" to p.nativeMemoryMb,
                                 "Receiver power" to p.receiverPowerW, "Thermal" to p.thermal))
            appendLine("$name: ${x.value?.let { "%.2f".format(it) } ?: "-"} ${x.unit} [${x.basis}]")
        if (p.warnings.isNotEmpty()) { appendLine("Warnings:"); p.warnings.forEach { appendLine("  - $it") } }
        pf?.let { r ->
            appendLine("Preflight (${if (r.ok) "no failures" else "FAILURES"}):")
            r.checks.forEach { appendLine("  ${it.status} ${it.name}: ${it.value} (limit ${it.limit}) [${it.basis}]") }
        }
        appendLine("PREVIEW ONLY: not connected to acquisition in this build (operator review required).")
    }
}
