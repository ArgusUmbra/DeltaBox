package org.deltabox.android.ui.baseline

import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m4.BaselineGate
import org.deltabox.android.m4.BaselineRegistrySnapshot
import org.deltabox.android.m4.Bes
import org.deltabox.android.m4.M4Analyzer
import org.deltabox.android.m4.ModelLoadResult
import org.deltabox.android.ui.shell.BaselineAgeFormatter
import org.deltabox.android.ui.shell.BaselineHistoryState
import org.deltabox.android.ui.shell.BaselineHistoryStatus
import org.deltabox.android.usb.BaselineReceiverSuggestion
import java.time.Instant

/** Lifecycle state of a registry entry in the Baseline Lab history list. */
enum class BaselineLifecycleStatus(val label: String) {
    ACTIVE("ACTIVE CALIBRATION"),
    CANDIDATE("CANDIDATE (AWAITING APPROVAL)"),
    SUPERSEDED("SUPERSEDED"),
    REJECTED("REJECTED"),
    INVALID("INVALID / INELIGIBLE"),
    UNKNOWN("UNKNOWN"),
}

enum class ChannelOccupancyFilter(val label: String, val matchClass: String?) {
    ALL("All", null),
    OCCUPIED("Occupied", "OCCUPIED"),
    QUIET("Quiet", "QUIET"),
    UNCERTAIN("Uncertain", "UNCERTAIN"),
    UNSTABLE("Unstable", "UNSTABLE"),
    INSUFFICIENT("Insuff", "INSUFFICIENT"),
}

enum class ChannelCoverageFilter(val label: String, val matchCoverage: String?) {
    ALL("All Cov", null),
    FULL("Full", "FULL"),
    REDUCED("Reduced", "REDUCED"),
    INSUFFICIENT("Insuff Cov", "INSUFFICIENT"),
}

/** Authoritative summary statistics directly parsed from stored BES model JSON (never fabricated). */
data class DistributionStats(
    val n: Int?,
    val median: Double?,
    val mad: Double?,
    val spread: Double?,
    val p10: Double?,
    val p90: Double?,
    val min: Double?,
    val max: Double?,
) {
    val hasQuantiles: Boolean
        get() = min != null && p10 != null && median != null && p90 != null && max != null
}

/** Per-receiver stored statistics for a single frequency channel. */
data class ReceiverChannelStats(
    val role: String,
    val nSlots: Int?,
    val powerDbfs: DistributionStats?,
    val floorDbfsMedian: Double?,
    val legacyMedianFloorDbfsMedian: Double?,
    val centerOverFloorDb: DistributionStats?,
    /** 4F.4A-M1: how the model says [floorDbfsMedian] was estimated */
    val floorMethod: String = "estimator not recorded",
)

/** Per-channel visit coverage and acquisition exclusions (BES v2; unavailable in v1). */
data class ChannelCoverageInfo(
    val label: String?,
    val plannedVisits: Int?,
    val validVisitsRxA: Int?,
    val validVisitsRxB: Int?,
    val validSharedVisits: Int?,
    val excludedVisitsAcquisition: Int?,
    val validCoverageFraction: Double?,
)

/** Authenticated baseline VAD history for a single channel (derived only from authenticated vad_slots.jsonl). */
data class ChannelVadHistory(
    val available: Boolean,
    val analysed: Int = 0,
    val voiceLike: Int = 0,
    val uncertain: Int = 0,
    val notVoiceLike: Int = 0,
    val silent: Int = 0,
    val statusDetail: String = "UNAVAILABLE",
)

/** Authoritative model record for one channel in a baseline model (supports arbitrary N channels). */
data class BaselineChannelInfo(
    val index: Int,
    val hz: Int,
    val mhzLabel: String,
    val classification: String,
    val reasons: List<String>,
    val coverage: ChannelCoverageInfo?,
    val rxA: ReceiverChannelStats?,
    val rxB: ReceiverChannelStats?,
    val abDiffDb: DistributionStats?,
    val vadHistory: ChannelVadHistory,
) {
    val effectiveCoverageLabel: String
        get() = coverage?.label?.uppercase() ?: "UNKNOWN"
}

/** Authoritative overview of the currently inspected baseline (distinct from active calibration when inspecting history). */
data class BaselineOverview(
    val hasSelection: Boolean,
    val isActiveCalibration: Boolean,
    val lifecycleStatus: BaselineLifecycleStatus,
    val baselineId: String,
    val sourceSession: String,
    val sourceSeal: String,
    val fullSha256: String,
    val shortSha256: String,
    val createdIso: String,
    val activationAtIso: String?,
    val activationBy: String?,
    val ageText: String,
    val isExpired: Boolean,
    val freshnessLabel: String,
    val eligibilityVerdict: String,
    val registryStatus: String,
    val gateVersion: String,
    val schemaVersion: String,
    val rulesVersion: String,
    val compatibilityStatus: String,
    val incompatibilities: List<String>,
    val audioHistoryStatus: String,
    val audioHistoryDetail: String,
    val rxASerial: String,
    val rxBSerial: String,
    val setupLabel: String,
    val acquisitionConfigSummary: String,
    val classCounts: Map<String, Int>,
    val totalChannels: Int,
    val coverageFull: Int?,
    val coverageReduced: Int?,
    val coverageInsufficient: Int?,
    val coverageFrequenciesTotal: Int?,
    val excludedSlotsTotal: Int?,
    val plannedScoredSlots: Int?,
    val warnings: List<String>,
    val reasons: List<String>,
    val modelError: String?,
    val canActivate: Boolean,
    val activationRefusalReasons: List<String>,
)

/** Row item representing one historical baseline in the Baseline Registry. */
data class BaselineHistoryItem(
    val entryIndex: Int,
    val key: String,
    val baselineId: String,
    val fullSha256: String,
    val shortSha256: String,
    val lifecycleStatus: BaselineLifecycleStatus,
    val qualityVerdict: String,
    val recordedIso: String,
    val activationIso: String?,
    val setupLabel: String,
    val isActiveCalibration: Boolean,
    val isCurrentlyInspected: Boolean,
    val isPendingCandidate: Boolean,
    val summaryLine: String,
)

/** Pure-JVM state for the Baseline Lab Previous/Next channel stepper row. */
data class ChannelStepperState(
    val prevEnabled: Boolean,
    val nextEnabled: Boolean,
    val label: String,
    val selectedPosition: Int,
    val totalFiltered: Int,
)

/** Direction-sensitive touch decision produced by [StripGestureController]. */
data class StripGestureDecision(
    val consumed: Boolean,
    val disallowParentIntercept: Boolean,
    val selectX: Float?,
    val performClick: Boolean,
)

/**
 * Pure-JVM direction-sensitive touch-slop controller for [BaselineOccupancyStripView].
 *
 * - Taps (release within touch slop) select the tapped frequency and trigger click accessibility.
 * - Horizontal drags (|dx| > touchSlop && |dx| >= |dy|) claim parent touch interception and scrub frequencies.
 * - Vertical drags (|dy| > touchSlop && |dy| > |dx|) yield immediately to the parent scroll container without
 *   altering the selected frequency.
 * - Cancellation resets state cleanly without emitting a spurious selection.
 */
class StripGestureController(private val touchSlopPx: Float) {
    enum class State { IDLE, PENDING, HORIZONTAL_SCRUB, VERTICAL_SCROLL }

    var state: State = State.IDLE
        private set

    private var downX: Float = 0f
    private var downY: Float = 0f

    fun onDown(x: Float, y: Float): StripGestureDecision {
        downX = x
        downY = y
        state = State.PENDING
        return StripGestureDecision(
            consumed = true,
            disallowParentIntercept = false,
            selectX = null,
            performClick = false,
        )
    }

    fun onMove(x: Float, y: Float): StripGestureDecision {
        when (state) {
            State.IDLE -> return StripGestureDecision(false, false, null, false)
            State.VERTICAL_SCROLL -> return StripGestureDecision(false, false, null, false)
            State.HORIZONTAL_SCRUB -> return StripGestureDecision(true, true, x, false)
            State.PENDING -> {
                val dx = kotlin.math.abs(x - downX)
                val dy = kotlin.math.abs(y - downY)
                return when {
                    dx > touchSlopPx && dx >= dy -> {
                        state = State.HORIZONTAL_SCRUB
                        StripGestureDecision(true, true, x, false)
                    }
                    dy > touchSlopPx && dy > dx -> {
                        state = State.VERTICAL_SCROLL
                        StripGestureDecision(false, false, null, false)
                    }
                    else -> StripGestureDecision(true, false, null, false)
                }
            }
        }
    }

    fun onUp(x: Float): StripGestureDecision {
        val prev = state
        state = State.IDLE
        return when (prev) {
            State.PENDING -> StripGestureDecision(true, false, x, true)
            State.HORIZONTAL_SCRUB -> StripGestureDecision(true, false, x, true)
            State.VERTICAL_SCROLL, State.IDLE -> StripGestureDecision(false, false, null, false)
        }
    }

    fun onCancel(): StripGestureDecision {
        state = State.IDLE
        return StripGestureDecision(false, false, null, false)
    }
}

/** Pure-JVM mapper, filter, and formatter for the Phase 4F Baseline Lab. */
object BaselineLabMapper {
    const val UNAVAILABLE = "UNAVAILABLE"
    const val UNKNOWN = "UNKNOWN"

    fun lifecycleOf(entry: Map<String, Any?>?): BaselineLifecycleStatus {
        if (entry == null) return BaselineLifecycleStatus.UNKNOWN
        val st = entry["status"]?.toString()?.uppercase()
        val active = entry["active"] == true
        return when {
            st == "VALID" && active -> BaselineLifecycleStatus.ACTIVE
            st == "VALID" && !active -> BaselineLifecycleStatus.SUPERSEDED
            st == "CANDIDATE" -> BaselineLifecycleStatus.CANDIDATE
            st == "REJECTED" -> BaselineLifecycleStatus.REJECTED
            st == "INVALID" -> BaselineLifecycleStatus.INVALID
            else -> BaselineLifecycleStatus.UNKNOWN
        }
    }

    fun formatMhz(hz: Int): String {
        val mhz = hz / 1_000_000.0
        val tenthRounded = Math.round(mhz * 10.0) / 10.0
        return if (Math.abs(mhz - tenthRounded) < 1e-4) "%.1f MHz".format(mhz) else "%.3f MHz".format(mhz)
    }

    fun parseStats(raw: Any?): DistributionStats? {
        val m = raw as? Map<*, *> ?: return null
        val stats = DistributionStats(
            n = (m["n"] as? Number)?.toInt(),
            median = (m["median"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            mad = (m["mad"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            spread = (m["spread"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            p10 = (m["p10"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            p90 = (m["p90"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            min = (m["min"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            max = (m["max"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
        )
        return if (stats.n == null && stats.median == null && stats.mad == null &&
            stats.spread == null && stats.p10 == null && stats.p90 == null &&
            stats.min == null && stats.max == null
        ) null else stats
    }

    /** the noise-floor estimator, from the model's own schema and rules; never assumed */
    fun floorMethod(model: Map<*, *>?): String {
        val rules = model?.get("rules") as? Map<*, *>
        val estimator = rules?.get("floor_estimator")?.toString()
        return when {
            estimator == "inband_p15_gamma_corrected" -> "in-band p15, bias-corrected"
            estimator != null -> "unrecognized estimator: $estimator"
            model?.get("schema") == Bes.SCHEMA && rules?.get("version") == Bes.RULES_VERSION -> "median FFT bin"
            else -> "estimator not recorded"
        }
    }

    private fun parseReceiver(role: String, raw: Any?, floorMethod: String): ReceiverChannelStats? {
        val m = raw as? Map<*, *> ?: return null
        return ReceiverChannelStats(
            role = role,
            nSlots = (m["n_slots"] as? Number)?.toInt(),
            powerDbfs = parseStats(m["power_dbfs"]),
            floorDbfsMedian = (m["floor_dbfs_median"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            legacyMedianFloorDbfsMedian = (m["legacy_median_floor_dbfs_median"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
            centerOverFloorDb = parseStats(m["center_over_floor_db"]),
            floorMethod = floorMethod,
        )
    }

    private fun parseCoverage(raw: Any?): ChannelCoverageInfo? {
        val m = raw as? Map<*, *> ?: return null
        return ChannelCoverageInfo(
            label = m["coverage_label"]?.toString()?.takeIf { it.isNotBlank() },
            plannedVisits = (m["planned_visits"] as? Number)?.toInt(),
            validVisitsRxA = (m["valid_visits_rx_a"] as? Number)?.toInt(),
            validVisitsRxB = (m["valid_visits_rx_b"] as? Number)?.toInt(),
            validSharedVisits = (m["valid_shared_visits"] as? Number)?.toInt(),
            excludedVisitsAcquisition = (m["excluded_visits_acquisition"] as? Number)?.toInt(),
            validCoverageFraction = (m["valid_coverage_fraction"] as? Number)?.toDouble()?.takeIf { it.isFinite() },
        )
    }

    /**
     * Parses ALL channels in the model preserving the model's exact frequency order and measured values.
     * Supports arbitrary N-channel models (e.g., 100-channel FM, 12-channel subset, 250-channel scan) and
     * gracefully handles missing or malformed entries without fabricating data.
     */
    fun parseChannels(
        model: Map<String, Any?>?,
        vadByHz: Map<Int, Map<String, Int>>? = null,
        vadStatusDetail: String = UNAVAILABLE,
    ): List<BaselineChannelInfo> {
        val rawList = model?.get("frequencies") as? List<*> ?: return emptyList()
        val out = ArrayList<BaselineChannelInfo>(rawList.size)
        for (item in rawList) {
            val m = item as? Map<*, *> ?: continue
            val hz = (m["hz"] as? Number)?.toInt() ?: continue
            val cls = m["class"]?.toString()?.trim()?.uppercase()?.takeIf { it.isNotEmpty() } ?: UNKNOWN
            val reasons = (m["reasons"] as? List<*>)?.mapNotNull { it?.toString()?.takeIf { s -> s.isNotBlank() } }.orEmpty()
            val rxMap = m["receivers"] as? Map<*, *>
            val vadCounts = vadByHz?.get(hz)
            val vad = if (vadCounts != null) {
                ChannelVadHistory(
                    available = true,
                    analysed = vadCounts["analysed"] ?: 0,
                    voiceLike = vadCounts["VOICE_LIKE"] ?: 0,
                    uncertain = vadCounts["UNCERTAIN"] ?: 0,
                    notVoiceLike = vadCounts["NOT_VOICE_LIKE"] ?: 0,
                    silent = vadCounts["SILENT"] ?: 0,
                    statusDetail = "Authenticated baseline VAD history",
                )
            } else {
                ChannelVadHistory(
                    available = false,
                    statusDetail = vadStatusDetail,
                )
            }
            out += BaselineChannelInfo(
                index = out.size,
                hz = hz,
                mhzLabel = formatMhz(hz),
                classification = cls,
                reasons = reasons,
                coverage = parseCoverage(m["coverage"]),
                rxA = parseReceiver("RX-A", rxMap?.get("RX-A"), floorMethod(model)),
                rxB = parseReceiver("RX-B", rxMap?.get("RX-B"), floorMethod(model)),
                abDiffDb = parseStats(m["ab_diff_db"]),
                vadHistory = vad,
            )
        }
        return out
    }

    /** Filters channels by occupancy class and coverage quality while preserving exact frequency order. */
    fun filterChannels(
        channels: List<BaselineChannelInfo>,
        occupancyFilter: ChannelOccupancyFilter,
        coverageFilter: ChannelCoverageFilter,
    ): List<BaselineChannelInfo> = channels.filter { ch ->
        val occOk = occupancyFilter.matchClass == null || ch.classification == occupancyFilter.matchClass
        val covOk = coverageFilter.matchCoverage == null || ch.effectiveCoverageLabel == coverageFilter.matchCoverage
        occOk && covOk
    }

    /** Keeps the currently selected frequency if present in [filtered]; otherwise selects the first visible channel. */
    fun resolveSelectedHz(
        filtered: List<BaselineChannelInfo>,
        currentSelectedHz: Int?,
    ): Int? {
        if (filtered.isEmpty()) return null
        if (currentSelectedHz != null && filtered.any { it.hz == currentSelectedHz }) return currentSelectedHz
        return filtered.first().hz
    }

    fun stepSelectedHz(
        filtered: List<BaselineChannelInfo>,
        currentSelectedHz: Int?,
        delta: Int,
    ): Int? {
        if (filtered.isEmpty()) return null
        val idx = filtered.indexOfFirst { it.hz == currentSelectedHz }
        val next = if (idx < 0) 0 else (idx + delta).coerceIn(0, filtered.lastIndex)
        return filtered[next].hz
    }

    fun stepperState(
        filtered: List<BaselineChannelInfo>,
        selectedHz: Int?,
    ): ChannelStepperState {
        val selected = filtered.firstOrNull { it.hz == selectedHz }
        val pos = if (selected != null) filtered.indexOfFirst { it.hz == selected.hz } else -1
        return ChannelStepperState(
            prevEnabled = pos > 0,
            nextEnabled = pos in 0 until (filtered.size - 1),
            label = if (selected != null) "${selected.mhzLabel} (${pos + 1}/${filtered.size})" else "No match",
            selectedPosition = pos,
            totalFiltered = filtered.size,
        )
    }

    fun buildHistoryItems(
        entries: List<Map<String, Any?>>,
        activeSha: String?,
        inspectedKey: String?,
        keyFn: (Int, Map<String, Any?>) -> String,
    ): List<BaselineHistoryItem> {
        return entries.mapIndexed { idx, e ->
            val key = keyFn(idx, e)
            val id = e["baseline_id"]?.toString()?.takeIf { it.isNotBlank() } ?: UNAVAILABLE
            val fullSha = e["sha256"]?.toString()?.takeIf { it.isNotBlank() } ?: UNAVAILABLE
            val shortSha = if (fullSha == UNAVAILABLE) UNAVAILABLE else fullSha.take(12)
            val lifecycle = lifecycleOf(e)
            val verdict = e["quality_verdict"]?.toString()?.takeIf { it.isNotBlank() }
                ?: when (lifecycle) {
                    BaselineLifecycleStatus.ACTIVE, BaselineLifecycleStatus.CANDIDATE, BaselineLifecycleStatus.SUPERSEDED -> "ELIGIBLE"
                    BaselineLifecycleStatus.INVALID -> "INELIGIBLE"
                    else -> UNKNOWN
                }
            val recordedIso = e["recorded"]?.toString()?.takeIf { it.isNotBlank() } ?: UNAVAILABLE
            val activationIso = (e["activation"] as? Map<*, *>)?.get("at")?.toString()?.takeIf { it.isNotBlank() }
            val setupLabel = e["setup_label"]?.toString()?.takeIf { it.isNotBlank() } ?: UNKNOWN
            val isActive = lifecycle == BaselineLifecycleStatus.ACTIVE && activeSha != null && fullSha == activeSha
            val isPending = lifecycle == BaselineLifecycleStatus.CANDIDATE
            val summary = buildString {
                append("${lifecycle.label} • $verdict")
                if (setupLabel != UNKNOWN) append(" • setup '$setupLabel'")
                append(" • sha $shortSha")
            }
            BaselineHistoryItem(
                entryIndex = idx,
                key = key,
                baselineId = id,
                fullSha256 = fullSha,
                shortSha256 = shortSha,
                lifecycleStatus = lifecycle,
                qualityVerdict = verdict,
                recordedIso = recordedIso,
                activationIso = activationIso,
                setupLabel = setupLabel,
                isActiveCalibration = isActive,
                isCurrentlyInspected = inspectedKey != null && key == inspectedKey,
                isPendingCandidate = isPending,
                summaryLine = summary,
            )
        }.reversed() // newest first for operator ergonomics
    }

    /**
     * Maps the currently inspected entry + verified/unverified model + storage-derived audio history & receiver
     * identities into an authoritative [BaselineOverview]. Never fabricates missing values.
     */
    fun buildOverview(
        entry: Map<String, Any?>?,
        modelResult: ModelLoadResult?,
        channels: List<BaselineChannelInfo>,
        cfg: DualConfig,
        currentSetupLabel: String,
        historyState: BaselineHistoryState?,
        receiverSuggestion: BaselineReceiverSuggestion?,
        nowMs: Long,
    ): BaselineOverview {
        if (entry == null && modelResult == null) {
            return BaselineOverview(
                hasSelection = false,
                isActiveCalibration = false,
                lifecycleStatus = BaselineLifecycleStatus.UNKNOWN,
                baselineId = UNAVAILABLE,
                sourceSession = UNAVAILABLE,
                sourceSeal = UNAVAILABLE,
                fullSha256 = UNAVAILABLE,
                shortSha256 = UNAVAILABLE,
                createdIso = UNAVAILABLE,
                activationAtIso = null,
                activationBy = null,
                ageText = UNAVAILABLE,
                isExpired = false,
                freshnessLabel = UNKNOWN,
                eligibilityVerdict = UNAVAILABLE,
                registryStatus = "NONE",
                gateVersion = UNAVAILABLE,
                schemaVersion = UNAVAILABLE,
                rulesVersion = UNAVAILABLE,
                compatibilityStatus = UNAVAILABLE,
                incompatibilities = emptyList(),
                audioHistoryStatus = BaselineHistoryStatus.NO_ACTIVE_BASELINE.name,
                audioHistoryDetail = "No baseline recorded",
                rxASerial = UNAVAILABLE,
                rxBSerial = UNAVAILABLE,
                setupLabel = UNAVAILABLE,
                acquisitionConfigSummary = UNAVAILABLE,
                classCounts = emptyMap(),
                totalChannels = 0,
                coverageFull = null,
                coverageReduced = null,
                coverageInsufficient = null,
                coverageFrequenciesTotal = null,
                excludedSlotsTotal = null,
                plannedScoredSlots = null,
                warnings = emptyList(),
                reasons = emptyList(),
                modelError = null,
                canActivate = false,
                activationRefusalReasons = listOf("no baseline selected"),
            )
        }

        val model = (modelResult as? ModelLoadResult.Verified)?.model
        val modelError = when (modelResult) {
            is ModelLoadResult.Missing ->
                if (entry?.get("status") == "INVALID") "Model not retained (baseline was ineligible / INVALID)"
                else "Model file missing for SHA ${modelResult.sha256?.take(12) ?: UNKNOWN}"
            is ModelLoadResult.Corrupt -> "Model file malformed: ${modelResult.reason}"
            is ModelLoadResult.HashMismatch -> "Model integrity mismatch: expected ${modelResult.expectedSha256.take(12)}, computed ${modelResult.actualSha256.take(12)}"
            else -> null
        }

        val lifecycle = lifecycleOf(entry)
        val isActive = lifecycle == BaselineLifecycleStatus.ACTIVE
        val id = model?.get("baseline_id")?.toString()?.takeIf { it.isNotBlank() }
            ?: entry?.get("baseline_id")?.toString()?.takeIf { it.isNotBlank() }
            ?: UNAVAILABLE
        val fullSha = entry?.get("sha256")?.toString()?.takeIf { it.isNotBlank() }
            ?: (modelResult as? ModelLoadResult.Verified)?.sha256
            ?: UNAVAILABLE
        val shortSha = if (fullSha == UNAVAILABLE) UNAVAILABLE else fullSha.take(12)

        val srcRaw = entry?.get("source")?.toString().orEmpty()
        val (srcSession, srcSeal) = parseSource(srcRaw)

        val createdIso = model?.get("created")?.toString()?.takeIf { it.isNotBlank() } ?: UNAVAILABLE
        val maxAgeHours = ((model?.get("rules") as? Map<*, *>)?.get("max_age_hours") as? Number)?.toDouble()
            ?: BaselineAgeFormatter.DEFAULT_MAX_AGE_HOURS
        val ageHours = if (createdIso != UNAVAILABLE) BaselineAgeFormatter.ageHours(createdIso, nowMs) else null
        val isFuture = if (createdIso != UNAVAILABLE) {
            runCatching { Instant.parse(createdIso).toEpochMilli() > nowMs }.getOrDefault(false)
        } else false
        val isExpired = ageHours != null && ageHours >= maxAgeHours
        val ageText = if (createdIso != UNAVAILABLE) BaselineAgeFormatter.formatAge(createdIso, nowMs, maxAgeHours) else UNAVAILABLE
        val freshnessLabel = when {
            createdIso == UNAVAILABLE || ageHours == null -> UNKNOWN
            isFuture -> "CLOCK SKEW (FUTURE)"
            isExpired -> "EXPIRED (> ${maxAgeHours.toInt()} h)"
            else -> "FRESH (< ${maxAgeHours.toInt()} h)"
        }

        val actMap = entry?.get("activation") as? Map<*, *>
        val activationAtIso = actMap?.get("at")?.toString()?.takeIf { it.isNotBlank() }
        val activationBy = actMap?.get("by")?.toString()?.takeIf { it.isNotBlank() }

        val registryStatus = entry?.get("status")?.toString()?.takeIf { it.isNotBlank() } ?: UNKNOWN
        val eligibilityVerdict = entry?.get("quality_verdict")?.toString()?.takeIf { it.isNotBlank() }
            ?: when (registryStatus) {
                "VALID", "CANDIDATE" -> "ELIGIBLE"
                "INVALID" -> "INELIGIBLE"
                else -> UNKNOWN
            }
        val gateVersion = entry?.get("gate")?.toString()?.takeIf { it.isNotBlank() } ?: "legacy"
        val schemaVersion = model?.get("schema")?.toString()?.takeIf { it.isNotBlank() }
            ?: entry?.get("schema")?.toString()?.takeIf { it.isNotBlank() }
            ?: UNAVAILABLE
        val rulesVersion = (model?.get("rules") as? Map<*, *>)?.get("version")?.toString()?.takeIf { it.isNotBlank() }
            ?: entry?.get("rules_version")?.toString()?.takeIf { it.isNotBlank() }
            ?: UNAVAILABLE

        val fp = model?.get("fingerprint") as? Map<*, *>
        val setupLabel = fp?.get("setup_label")?.toString()?.takeIf { it.isNotBlank() }
            ?: entry?.get("setup_label")?.toString()?.takeIf { it.isNotBlank() }
            ?: UNAVAILABLE

        val incompatibilities: List<String>
        val compatibilityStatus: String
        if (model != null) {
            val nowFp = M4Analyzer.fingerprint(cfg, emptyMap(), currentSetupLabel, null)
            val skip = setOf("app_version", "tuner_type_rx_a", "tuner_type_rx_b")
            val diffs = Bes.incompatibilities(model, nowFp.filterKeys { it !in skip })
                .filter { d -> skip.none { d.startsWith("$it:") } }
            val schemaOk = Bes.isSupportedBaseline(model)
            incompatibilities = if (schemaOk) diffs else listOf("unsupported baseline schema/rules ($schemaVersion / $rulesVersion)") + diffs
            compatibilityStatus = if (incompatibilities.isEmpty()) "COMPATIBLE" else "INCOMPATIBLE"
        } else {
            incompatibilities = emptyList()
            compatibilityStatus = UNAVAILABLE
        }

        val acqSummary = formatAcqConfig(fp, channels)

        val classCounts = LinkedHashMap<String, Int>()
        val rawCounts = model?.get("class_counts") as? Map<*, *>
        if (rawCounts != null) {
            for (k in listOf("OCCUPIED", "QUIET", "UNCERTAIN", "UNSTABLE", "INSUFFICIENT")) {
                (rawCounts[k] as? Number)?.toInt()?.let { classCounts[k] = it }
            }
            for ((k, v) in rawCounts) {
                val ks = k?.toString() ?: continue
                if (ks !in classCounts) (v as? Number)?.toInt()?.let { classCounts[ks] = it }
            }
        } else if (channels.isNotEmpty()) {
            for (ch in channels) {
                classCounts[ch.classification] = (classCounts[ch.classification] ?: 0) + 1
            }
        }

        val covMap = (model?.get("coverage_summary") as? Map<*, *>) ?: (entry?.get("coverage_summary") as? Map<*, *>)
        val covFull = (covMap?.get("full") as? Number)?.toInt()
        val covReduced = (covMap?.get("reduced") as? Number)?.toInt()
        val covInsuff = (covMap?.get("insufficient") as? Number)?.toInt()
        val covTotal = (covMap?.get("frequencies_total") as? Number)?.toInt()
        val exclSlots = (entry?.get("excluded_slot_count") as? Number)?.toInt()
            ?: (covMap?.get("excluded_slots_total") as? Number)?.toInt()
        val plannedScored = (covMap?.get("planned_scored_slots") as? Number)?.toInt()

        val warnings = (entry?.get("warnings") as? List<*>)?.mapNotNull { it?.toString()?.takeIf { s -> s.isNotBlank() } }.orEmpty()
        val reasons = (entry?.get("reasons") as? List<*>)?.mapNotNull { it?.toString()?.takeIf { s -> s.isNotBlank() } }.orEmpty()

        val rxA = receiverSuggestion?.takeIf { it.baselineId == id }?.rxASerial ?: UNAVAILABLE
        val rxB = receiverSuggestion?.takeIf { it.baselineId == id }?.rxBSerial ?: UNAVAILABLE

        val histMatches = historyState != null && (historyState.baselineId == null || historyState.baselineId == id)
        val audioStatus = if (histMatches) historyState!!.status.name else UNAVAILABLE
        val audioDetail = if (histMatches) historyState!!.detail else "Audio history not checked for this model"

        // Explicit activation eligibility check (mirrors BaselineRegistry.activateCandidate without mutating)
        val activationRefusals = ArrayList<String>()
        if (lifecycle != BaselineLifecycleStatus.CANDIDATE) {
            activationRefusals += when (lifecycle) {
                BaselineLifecycleStatus.ACTIVE -> "already active calibration baseline"
                BaselineLifecycleStatus.SUPERSEDED -> "historical SUPERSEDED baseline (read-only; only pending CANDIDATE baselines may be activated)"
                BaselineLifecycleStatus.REJECTED -> "baseline was REJECTED by operator and cannot be activated"
                BaselineLifecycleStatus.INVALID -> "baseline is INVALID / INELIGIBLE and cannot be activated"
                else -> "entry status $registryStatus is not a pending CANDIDATE"
            }
        }
        if (lifecycle == BaselineLifecycleStatus.CANDIDATE) {
            if (gateVersion !in BaselineGate.ACCEPTED_GATES) {
                activationRefusals += "gate $gateVersion is not accepted (${BaselineGate.ACCEPTED_GATES})"
            }
            if (modelError != null) activationRefusals += modelError
            if (model == null) activationRefusals += "verified model file unavailable"
            if (isFuture) activationRefusals += "baseline creation timestamp is in the future"
            if (isExpired) activationRefusals += "baseline age ($ageText) exceeds ${maxAgeHours.toInt()} h limit"
            if (incompatibilities.isNotEmpty()) {
                activationRefusals += "incompatible with current configuration: ${incompatibilities.joinToString("; ")}"
            }
        }

        return BaselineOverview(
            hasSelection = true,
            isActiveCalibration = isActive,
            lifecycleStatus = lifecycle,
            baselineId = id,
            sourceSession = srcSession,
            sourceSeal = srcSeal,
            fullSha256 = fullSha,
            shortSha256 = shortSha,
            createdIso = createdIso,
            activationAtIso = activationAtIso,
            activationBy = activationBy,
            ageText = ageText,
            isExpired = isExpired,
            freshnessLabel = freshnessLabel,
            eligibilityVerdict = eligibilityVerdict,
            registryStatus = registryStatus,
            gateVersion = gateVersion,
            schemaVersion = schemaVersion,
            rulesVersion = rulesVersion,
            compatibilityStatus = compatibilityStatus,
            incompatibilities = incompatibilities,
            audioHistoryStatus = audioStatus,
            audioHistoryDetail = audioDetail,
            rxASerial = rxA,
            rxBSerial = rxB,
            setupLabel = setupLabel,
            acquisitionConfigSummary = acqSummary,
            classCounts = classCounts,
            totalChannels = channels.size,
            coverageFull = covFull,
            coverageReduced = covReduced,
            coverageInsufficient = covInsuff,
            coverageFrequenciesTotal = covTotal,
            excludedSlotsTotal = exclSlots,
            plannedScoredSlots = plannedScored,
            warnings = warnings,
            reasons = reasons,
            modelError = modelError,
            canActivate = lifecycle == BaselineLifecycleStatus.CANDIDATE && activationRefusals.isEmpty(),
            activationRefusalReasons = activationRefusals,
        )
    }

    private fun parseSource(src: String): Pair<String, String> {
        if (src.isBlank()) return UNAVAILABLE to UNAVAILABLE
        val sealMarker = " seal "
        val sealPos = src.indexOf(sealMarker)
        val sessionPart = if (src.startsWith("session ")) {
            val end = if (sealPos >= 0) sealPos else src.length
            src.substring("session ".length, end).trim().ifBlank { UNAVAILABLE }
        } else {
            src.trim()
        }
        val sealPart = if (sealPos >= 0) {
            src.substring(sealPos + sealMarker.length).trim().ifBlank { UNAVAILABLE }
        } else {
            UNAVAILABLE
        }
        return sessionPart to sealPart
    }

    private fun formatAcqConfig(fp: Map<*, *>?, channels: List<BaselineChannelInfo>): String {
        if (fp == null) return UNAVAILABLE
        val parts = ArrayList<String>()
        if (channels.isNotEmpty()) {
            val firstMhz = formatMhz(channels.first().hz)
            val lastMhz = formatMhz(channels.last().hz)
            parts += "${channels.size} ch ($firstMhz–$lastMhz)"
        }
        (fp["dwell_ms"] as? Number)?.toInt()?.let { parts += "${it} ms dwell" }
        (fp["settle_ms"] as? Number)?.toInt()?.let { parts += "${it} ms settle" }
        (fp["sample_rate"] as? Number)?.toInt()?.let { parts += "%.2f MS/s".format(it / 1e6) }
        val ga = (fp["gain_tenth_db_rx_a"] as? Number)?.toInt()
        val gb = (fp["gain_tenth_db_rx_b"] as? Number)?.toInt()
        if (ga != null || gb != null) {
            parts += "gain A=${ga?.let { "%.1f dB".format(it / 10.0) } ?: UNKNOWN} / B=${gb?.let { "%.1f dB".format(it / 10.0) } ?: UNKNOWN}"
        }
        (fp["agc"] as? Boolean)?.let { parts += "AGC ${if (it) "ON" else "OFF"}" }
        return if (parts.isEmpty()) UNAVAILABLE else parts.joinToString(" • ")
    }

    fun fmtDb(v: Double?, unit: String): String = v?.let { "%.2f %s".format(it, unit) } ?: UNAVAILABLE

    fun formatReceiverBlock(rx: ReceiverChannelStats?): String {
        if (rx == null) return "Receiver statistics: $UNAVAILABLE"
        return buildString {
            append("Slots analysed: ${rx.nSlots ?: UNAVAILABLE}\n")
            val p = rx.powerDbfs
            if (p != null) {
                append("Median power:   ${fmtDb(p.median, "dBFS")}\n")
                append("Spread / MAD:   ${fmtDb(p.spread, "dB")} (1.4826 × MAD)  •  MAD ${fmtDb(p.mad, "dB")}\n")
                append("Range (p10–90): ${fmtDb(p.p10, "dBFS")} .. ${fmtDb(p.p90, "dBFS")}\n")
                append("Min .. Max:     ${fmtDb(p.min, "dBFS")} .. ${fmtDb(p.max, "dBFS")}\n")
            } else {
                append("Received power: $UNAVAILABLE\n")
            }
            append("Noise floor:    ${fmtDb(rx.floorDbfsMedian, "dBFS/bin")} (${rx.floorMethod})\n")
            if (rx.legacyMedianFloorDbfsMedian != null) {
                append("Legacy floor:   ${fmtDb(rx.legacyMedianFloorDbfsMedian, "dBFS/bin")} (p50)\n")
            }
            val c = rx.centerOverFloorDb
            if (c != null) {
                append("Center/floor:   ${fmtDb(c.median, "dB")}  (p10=${fmtDb(c.p10, "dB")}, p90=${fmtDb(c.p90, "dB")}, MAD=${fmtDb(c.mad, "dB")})")
            } else {
                append("Center/floor:   $UNAVAILABLE")
            }
        }
    }

    fun formatDifferentialAndVad(ch: BaselineChannelInfo): String = buildString {
        append("Receiver Differential (RX-A − RX-B, relative dB):\n")
        val d = ch.abDiffDb
        if (d != null) {
            append("  median=${fmtDb(d.median, "dB")}  MAD=${fmtDb(d.mad, "dB")}  spread=${fmtDb(d.spread, "dB")}\n")
            append("  p10..p90=${fmtDb(d.p10, "dB")} .. ${fmtDb(d.p90, "dB")}  min..max=${fmtDb(d.min, "dB")} .. ${fmtDb(d.max, "dB")}  (n=${d.n ?: UNAVAILABLE})\n")
        } else {
            append("  $UNAVAILABLE\n")
        }
        append("\nCoverage & Exclusions:\n")
        val cov = ch.coverage
        if (cov != null) {
            val pct = cov.validCoverageFraction?.let { "%.1f%%".format(it * 100.0) } ?: UNAVAILABLE
            append("  quality=${cov.label ?: UNKNOWN} ($pct)  planned=${cov.plannedVisits ?: UNAVAILABLE}  shared=${cov.validSharedVisits ?: UNAVAILABLE}\n")
            append("  valid RX-A=${cov.validVisitsRxA ?: UNAVAILABLE}  RX-B=${cov.validVisitsRxB ?: UNAVAILABLE}  excluded_acq=${cov.excludedVisitsAcquisition ?: 0}\n")
        } else {
            append("  coverage summary $UNAVAILABLE (BES v1 or incomplete record)\n")
        }
        if (ch.reasons.isNotEmpty()) {
            append("  classification notes: ${ch.reasons.joinToString("; ")}\n")
        }
        append("\nAuthenticated Baseline VAD History:\n")
        val v = ch.vadHistory
        if (v.available) {
            append("  analysed=${v.analysed}  VOICE_LIKE=${v.voiceLike}  UNCERTAIN=${v.uncertain}  NOT_VOICE_LIKE=${v.notVoiceLike}  SILENT=${v.silent}")
        } else {
            append("  $UNAVAILABLE (${v.statusDetail})")
        }
    }
}
