package org.deltabox.android.ui.baseline

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.os.Build
import android.view.Gravity
import android.view.View
import android.widget.LinearLayout
import android.widget.NumberPicker
import android.widget.TextView
import com.google.android.material.button.MaterialButton
import com.google.android.material.switchmaterial.SwitchMaterial
import org.deltabox.android.m4.BesAcquisitionConfig
import org.deltabox.android.m4.BesAcquisitionPlan
import org.deltabox.android.m4.BesAcquisitionPlanner
import org.deltabox.android.m4.BesCoverageExpectation
import org.deltabox.android.m4.BesDurationMode
import org.deltabox.android.m4.BesLimits
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.ui.design.DeltaBoxChrome
import org.deltabox.android.ui.design.DeltaBoxTokens
import org.deltabox.android.ui.shell.StatusTone

/**
 * Phase 4F.3 Extended BES Configuration UI component.
 *
 * Provides:
 * - Timed vs. Continuous acquisition mode selector
 * - Native Android alarm-clock-style scrolling Hours / Minutes / Seconds NumberPicker wheels
 * - Quick duration preset chips (3, 5, 10, 15, 30, 60 min)
 * - Separate scrolling Seconds / Milliseconds NumberPicker dwell wheels (200 ms .. 5,000 ms, 50 ms step)
 * - Quick dwell chips (200 ms, 500 ms, 1 s, 2 s, 5 s)
 * - Explicit Silent Monitoring toggle (ON by default; live playback mute only, scientific recording unchanged)
 * - Dynamic acquisition planner & storage estimator readout with explicit validation & compatibility notices
 */
class BesConfigPanel(
    private val ctx: Context,
    initial: BesAcquisitionConfig,
    private val onConfigChanged: (BesAcquisitionConfig) -> Unit,
) {
    private var config: BesAcquisitionConfig = initial
    private var updatingWheels = false

    val root: LinearLayout = LinearLayout(ctx).apply {
        orientation = LinearLayout.VERTICAL
        layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        )
    }

    private val timedModeBtn: MaterialButton
    private val continuousModeBtn: MaterialButton
    private val durationWheelsContainer: LinearLayout
    private val hourPicker: NumberPicker
    private val minPicker: NumberPicker
    private val secPicker: NumberPicker
    private val durationReadout: TextView
    private val durationPresetBtns: Map<Int, MaterialButton>

    private val dwellSecPicker: NumberPicker
    private val dwellMsPicker: NumberPicker
    private val dwellReadout: TextView
    private val dwellPresetBtns: Map<Int, MaterialButton>

    private val silentSwitch: SwitchMaterial
    private val validationBadge: TextView
    private val planSummaryView: TextView

    private val msValues: Array<String> = Array(20) { i -> "%03d".format(i * 50) }

    init {
        // 1. Duration Mode Toggle (Timed vs. Continuous)
        root.addView(DeltaBoxChrome.overline(ctx, "Acquisition Duration Mode", topMarginDp = 6))
        timedModeBtn = compactChip("Timed") {
            updateConfig(config.copy(durationMode = BesDurationMode.TIMED))
        }
        continuousModeBtn = compactChip("Continuous (Until Stop)") {
            updateConfig(config.copy(durationMode = BesDurationMode.CONTINUOUS))
        }
        root.addView(LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(ctx, 6) }
            addView(timedModeBtn, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = DeltaBoxChrome.dp(ctx, 6)
            })
            addView(continuousModeBtn, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        })

        // 2. Alarm-style Hours / Minutes / Seconds scrolling wheels
        durationReadout = TextView(ctx).apply {
            textSize = 15f
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(DeltaBoxTokens.BRAND)
            gravity = Gravity.CENTER
            setPadding(0, DeltaBoxChrome.dp(ctx, 4), 0, DeltaBoxChrome.dp(ctx, 4))
        }
        root.addView(durationReadout)

        val hourValues = Array(2) { "%02d".format(it) }
        val minSecValues = Array(60) { "%02d".format(it) }
        val dwellSecValues = Array(6) { "${it}s" }

        hourPicker = styledPicker(0, 1, "BES duration hours", displayed = hourValues, wrap = false)
        minPicker = styledPicker(0, 59, "BES duration minutes", displayed = minSecValues, wrap = false)
        secPicker = styledPicker(0, 59, "BES duration seconds", displayed = minSecValues, wrap = false)

        val onDurWheelChanged = NumberPicker.OnValueChangeListener { _, _, _ ->
            if (updatingWheels) return@OnValueChangeListener
            val rawSec = hourPicker.value * 3600 + minPicker.value * 60 + secPicker.value
            val clamped = rawSec.coerceIn(BesLimits.MIN_TIMED_DURATION_SEC, BesLimits.MAX_TIMED_DURATION_SEC)
            updateConfig(config.copy(durationMode = BesDurationMode.TIMED, durationSec = clamped))
        }
        hourPicker.setOnValueChangedListener(onDurWheelChanged)
        minPicker.setOnValueChangedListener(onDurWheelChanged)
        secPicker.setOnValueChangedListener(onDurWheelChanged)

        durationWheelsContainer = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            background = DeltaBoxChrome.roundedRect(
                DeltaBoxTokens.INSET,
                DeltaBoxChrome.dp(ctx, 10).toFloat(),
                DeltaBoxTokens.DIVIDER,
                DeltaBoxChrome.dp(ctx, 1),
            )
            val pad = DeltaBoxChrome.dp(ctx, 6)
            setPadding(pad, pad, pad, pad)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(ctx, 6) }
            addView(wheelColumn("HRS", hourPicker), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(wheelSeparator(":"))
            addView(wheelColumn("MIN", minPicker), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(wheelSeparator(":"))
            addView(wheelColumn("SEC", secPicker), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        }
        root.addView(durationWheelsContainer)

        // Duration preset shortcut chips (3, 5, 10, 15, 30, 60 min)
        durationPresetBtns = BesLimits.DURATION_PRESETS_MIN.associateWith { mins ->
            val label = if (mins == 3) "3m ★" else "${mins}m"
            compactChip(label) {
                updateConfig(config.copy(durationMode = BesDurationMode.TIMED, durationSec = mins * 60))
            }
        }
        root.addView(chipRow(listOf(3, 5, 10).map { durationPresetBtns.getValue(it) }))
        root.addView(chipRow(listOf(15, 30, 60).map { durationPresetBtns.getValue(it) }))

        // 3. Separate Scrolling Dwell Selector (Seconds + Milliseconds, 200 ms .. 5,000 ms)
        root.addView(DeltaBoxChrome.overline(ctx, "Frequency Dwell (200 ms – 5 s)", topMarginDp = 10))
        dwellReadout = TextView(ctx).apply {
            textSize = 14f
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(DeltaBoxTokens.TEXT)
            gravity = Gravity.CENTER
            setPadding(0, DeltaBoxChrome.dp(ctx, 2), 0, DeltaBoxChrome.dp(ctx, 4))
        }
        root.addView(dwellReadout)

        dwellSecPicker = styledPicker(0, 5, "BES dwell seconds", displayed = dwellSecValues, wrap = false)
        dwellMsPicker = styledPicker(0, msValues.lastIndex, "BES dwell milliseconds", displayed = msValues, wrap = false)
        val onDwellWheelChanged = NumberPicker.OnValueChangeListener { _, _, _ ->
            if (updatingWheels) return@OnValueChangeListener
            val rawMs = dwellSecPicker.value * 1_000 + dwellMsPicker.value * BesLimits.DWELL_STEP_MS
            val clamped = rawMs.coerceIn(BesLimits.MIN_DWELL_MS, BesLimits.MAX_DWELL_MS)
            updateConfig(config.copy(dwellMs = clamped))
        }
        dwellSecPicker.setOnValueChangedListener(onDwellWheelChanged)
        dwellMsPicker.setOnValueChangedListener(onDwellWheelChanged)

        root.addView(LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            background = DeltaBoxChrome.roundedRect(
                DeltaBoxTokens.INSET,
                DeltaBoxChrome.dp(ctx, 10).toFloat(),
                DeltaBoxTokens.DIVIDER,
                DeltaBoxChrome.dp(ctx, 1),
            )
            val pad = DeltaBoxChrome.dp(ctx, 6)
            setPadding(pad, pad, pad, pad)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(ctx, 6) }
            addView(wheelColumn("SEC", dwellSecPicker), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(wheelSeparator("."))
            addView(wheelColumn("MS", dwellMsPicker), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        })

        dwellPresetBtns = BesLimits.DWELL_PRESETS_MS.associateWith { ms ->
            val label = when (ms) {
                200 -> "200ms ★"
                500 -> "500ms"
                else -> "${ms / 1_000}s"
            }
            compactChip(label) {
                updateConfig(config.copy(dwellMs = ms))
            }
        }
        root.addView(chipRow(BesLimits.DWELL_PRESETS_MS.map { dwellPresetBtns.getValue(it) }))

        // 4. Silent Monitoring Toggle (ON by default for BES)
        silentSwitch = SwitchMaterial(ctx).apply {
            text = "Silent monitoring (no live speaker output)"
            isChecked = initial.silentMonitoring
            setTextColor(DeltaBoxTokens.TEXT)
            textSize = 13f
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(ctx, 8) }
            setOnCheckedChangeListener { _, checked ->
                if (!updatingWheels) updateConfig(config.copy(silentMonitoring = checked))
            }
        }
        root.addView(silentSwitch)
        root.addView(DeltaBoxChrome.bodyText(
            ctx,
            "Mutes live playback only — RX-A & RX-B scientific PCM, VAD, RF blocks & timelines record normally. Your preferred VPR listening mode is preserved.",
            dim = true,
            topMarginDp = 2,
        ))

        // 5. Dynamic Planner Badge & Summary
        validationBadge = DeltaBoxChrome.statusPill(ctx, "VALIDATED LEGACY", StatusTone.OK)
        root.addView(LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(ctx, 10); bottomMargin = DeltaBoxChrome.dp(ctx, 4) }
            addView(validationBadge)
        })
        planSummaryView = DeltaBoxChrome.insetMono(ctx, sizeSp = 11.5f, topMarginDp = 2)
        root.addView(planSummaryView)

        syncFromConfig(initial, enabled = true, freeBytes = null)
    }

    private fun updateConfig(next: BesAcquisitionConfig) {
        if (next == config) {
            syncWheelsOnly(next)
            return
        }
        config = next
        syncWheelsOnly(next)
        onConfigChanged(next)
    }

    private fun syncWheelsOnly(cfg: BesAcquisitionConfig) {
        updatingWheels = true
        try {
            val h = cfg.durationSec / 3600
            val m = (cfg.durationSec % 3600) / 60
            val s = cfg.durationSec % 60
            if (hourPicker.value != h) hourPicker.value = h.coerceIn(0, 1)
            if (minPicker.value != m) minPicker.value = m.coerceIn(0, 59)
            if (secPicker.value != s) secPicker.value = s.coerceIn(0, 59)

            val ds = (cfg.dwellMs / 1_000).coerceIn(0, 5)
            val dmsIdx = ((cfg.dwellMs % 1_000) / BesLimits.DWELL_STEP_MS).coerceIn(0, msValues.lastIndex)
            if (dwellSecPicker.value != ds) dwellSecPicker.value = ds
            if (dwellMsPicker.value != dmsIdx) dwellMsPicker.value = dmsIdx

            if (silentSwitch.isChecked != cfg.silentMonitoring) silentSwitch.isChecked = cfg.silentMonitoring
        } finally {
            updatingWheels = false
        }
    }

    fun syncFromConfig(cfg: BesAcquisitionConfig, enabled: Boolean, freeBytes: Long?) {
        config = cfg
        syncWheelsOnly(cfg)
        val plan = BesAcquisitionPlanner.plan(cfg)

        val isTimed = cfg.durationMode == BesDurationMode.TIMED
        styleChip(timedModeBtn, selected = isTimed)
        styleChip(continuousModeBtn, selected = !isTimed)
        timedModeBtn.isEnabled = enabled
        continuousModeBtn.isEnabled = enabled

        durationWheelsContainer.alpha = if (isTimed) 1.0f else 0.4f
        hourPicker.isEnabled = enabled && isTimed
        minPicker.isEnabled = enabled && isTimed
        secPicker.isEnabled = enabled && isTimed
        durationReadout.text = if (isTimed) {
            "Duration: ${BesAcquisitionConfig.formatHms(cfg.durationSec)} (provisional max 01:00:00)"
        } else {
            "Continuous until Stop (provisional cap ${BesAcquisitionConfig.formatHms(cfg.continuousMaxDurationSec)})"
        }

        for ((mins, btn) in durationPresetBtns) {
            styleChip(btn, selected = isTimed && cfg.durationSec == mins * 60)
            btn.isEnabled = enabled
        }

        dwellSecPicker.isEnabled = enabled
        dwellMsPicker.isEnabled = enabled
        dwellReadout.text = "Dwell: ${BesAcquisitionConfig.formatDwell(cfg.dwellMs)} / channel"
        for ((ms, btn) in dwellPresetBtns) {
            styleChip(btn, selected = cfg.dwellMs == ms)
            btn.isEnabled = enabled
        }
        silentSwitch.isEnabled = enabled

        val tone = when {
            !plan.ok -> StatusTone.ERROR
            cfg.isLegacyEnvelope -> StatusTone.OK
            plan.coverageExpectation == BesCoverageExpectation.INSUFFICIENT_WARNING -> StatusTone.ERROR
            else -> StatusTone.WARN
        }
        DeltaBoxChrome.updateStatusPill(validationBadge, plan.validationLabel, tone)
        planSummaryView.text = formatPlanSummary(plan, freeBytes)
    }

    private fun formatPlanSummary(plan: BesAcquisitionPlan, freeBytes: Long?): String = buildString {
        val cfg = plan.config
        val cycleSec = plan.sweepCycleMs / 1000.0
        append("Protocol:    ${cfg.protocol.ID}  •  ${plan.channelCount} ch (88.1–107.9 MHz, 200 kHz)\n")
        append("Sweep cycle: ${"%.1f".format(cycleSec)} s (${BesAcquisitionConfig.formatDwell(cfg.dwellMs)} dwell, 10 ms settle)\n")
        if (cfg.durationMode == BesDurationMode.TIMED) {
            append("Est. sweeps: ~${"%.2f".format(plan.estimatedCompleteSweeps ?: 0.0)}  •  Visits/ch: ${plan.estimatedVisitsPerChannelMin}–${plan.estimatedVisitsPerChannelMax}\n")
        } else {
            append("Est. sweeps: Continuous (1 sweep every ${"%.1f".format(cycleSec)} s)\n")
        }
        val fiveSweepsPureSec = ((plan.sweepCycleMs * BesLimits.MIN_VISITS_FOR_ELIGIBILITY) / 1_000L).toInt()
        val sixSweepsPureSec = ((plan.sweepCycleMs * BesLimits.RECOMMENDED_VISITS_FOR_FULL) / 1_000L).toInt()
        val min5Label = if (plan.minDurationForSufficientMs % 1_000L != 0L) {
            "${BesAcquisitionConfig.formatHms(plan.minDurationForSufficientSec)} (exact ${"%.1f".format(plan.minDurationForSufficientMs / 1_000.0)} s = 5 sweeps ${BesAcquisitionConfig.formatHms(fiveSweepsPureSec)} + slot 0, ceil to 1 s)"
        } else {
            "${BesAcquisitionConfig.formatHms(plan.minDurationForSufficientSec)} (5 sweeps ${BesAcquisitionConfig.formatHms(fiveSweepsPureSec)} + init slot 0)"
        }
        val min6Label = if (plan.minDurationForFullMs % 1_000L != 0L) {
            "${BesAcquisitionConfig.formatHms(plan.minDurationForFullSec)} (exact ${"%.1f".format(plan.minDurationForFullMs / 1_000.0)} s, ceil to 1 s)"
        } else {
            "${BesAcquisitionConfig.formatHms(plan.minDurationForFullSec)} (6 sweeps ${BesAcquisitionConfig.formatHms(sixSweepsPureSec)} + slot 0)"
        }
        append("Min time:    $min5Label  •  $min6Label\n")
        append("Expected:    ${plan.coverageExpectation.label}\n")
        val estMb = plan.storage.estimatedTotalBytes / (1024.0 * 1024.0)
        val rateMb = plan.storage.growingBytesPerMin / (1024.0 * 1024.0)
        val reqBytes = StoragePolicy.requiredBytes(plan.storage.preflightRequiredBytes)
        val reqMb = reqBytes / (1024.0 * 1024.0)
        append("Est. size:   ~${"%.0f".format(estMb)} MiB (~${"%.1f".format(rateMb)} MiB/min + 82 MiB bounded IQ)\n")
        append("Preflight:   requires >= ${"%.0f".format(reqMb)} MiB free (2x + 256 MiB margin)")
        if (freeBytes != null) {
            val freeGib = freeBytes / (1024.0 * 1024.0 * 1024.0)
            append(if (freeBytes >= reqBytes) " — OK (${"%.2f".format(freeGib)} GiB free)" else " — INSUFFICIENT (${"%.2f".format(freeGib)} GiB free)")
        }
        append("\nVPR compat:  ${if (plan.vpr200msCompatible) "COMPATIBLE with 200 ms VPR" else "INCOMPATIBLE with 200 ms VPR (fail-closed)"}")
        if (plan.vadChunkingEnabled) {
            append("\nVAD mode:    Chunked ${BesLimits.SINGLE_VAD_WINDOW_MS} ms windows (~${plan.vadWindowsPerSlotEstimate}/slot; no truncation)")
        }
        if (plan.errors.isNotEmpty()) {
            append("\nERRORS: ${plan.errors.joinToString("; ")}")
        }
        if (plan.warnings.isNotEmpty()) {
            append("\nNotices:\n" + plan.warnings.joinToString("\n") { "  • $it" })
        }
    }

    private fun styledPicker(
        minVal: Int,
        maxVal: Int,
        desc: String,
        displayed: Array<String>,
        wrap: Boolean = false,
    ): NumberPicker = NumberPicker(ctx).apply {
        require(displayed.size == (maxVal - minVal + 1)) {
            "displayedValues size ${displayed.size} != expected ${maxVal - minVal + 1}"
        }
        displayedValues = null
        minValue = minVal
        maxValue = maxVal
        displayedValues = displayed
        wrapSelectorWheel = wrap
        contentDescription = desc
        if (Build.VERSION.SDK_INT >= 29) {
            textColor = DeltaBoxTokens.TEXT
            textSize = DeltaBoxChrome.dp(ctx, 18).toFloat()
        }
        layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            DeltaBoxChrome.dp(ctx, 112),
        )
        invalidate()
    }

    private fun wheelColumn(label: String, picker: NumberPicker): LinearLayout = LinearLayout(ctx).apply {
        orientation = LinearLayout.VERTICAL
        gravity = Gravity.CENTER_HORIZONTAL
        addView(TextView(ctx).apply {
            text = label
            textSize = 10f
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            gravity = Gravity.CENTER
        })
        addView(picker)
    }

    private fun wheelSeparator(sym: String): TextView = TextView(ctx).apply {
        text = sym
        textSize = 20f
        setTypeface(Typeface.MONOSPACE, Typeface.BOLD)
        setTextColor(DeltaBoxTokens.BRAND)
        gravity = Gravity.CENTER
        setPadding(DeltaBoxChrome.dp(ctx, 4), DeltaBoxChrome.dp(ctx, 14), DeltaBoxChrome.dp(ctx, 4), 0)
    }

    private fun compactChip(label: String, onClick: () -> Unit): MaterialButton =
        DeltaBoxChrome.secondaryButton(ctx, label, topMarginDp = 0, onClick = onClick).apply {
            textSize = 11.5f
            maxLines = 1
            minimumHeight = DeltaBoxChrome.dp(ctx, 36)
            minHeight = DeltaBoxChrome.dp(ctx, 36)
            setPadding(DeltaBoxChrome.dp(ctx, 6), 0, DeltaBoxChrome.dp(ctx, 6), 0)
        }

    private fun chipRow(btns: List<MaterialButton>): LinearLayout = LinearLayout(ctx).apply {
        orientation = LinearLayout.HORIZONTAL
        layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = DeltaBoxChrome.dp(ctx, 4) }
        btns.forEachIndexed { i, b ->
            addView(b, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                if (i < btns.lastIndex) marginEnd = DeltaBoxChrome.dp(ctx, 4)
            })
        }
    }

    private fun styleChip(btn: MaterialButton, selected: Boolean) {
        if (selected) {
            btn.backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
            btn.setTextColor(DeltaBoxTokens.ON_BRAND)
            btn.strokeColor = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
        } else {
            btn.backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.MUTED)
            btn.setTextColor(DeltaBoxTokens.TEXT)
            btn.strokeColor = ColorStateList.valueOf(DeltaBoxTokens.DIVIDER)
        }
    }
}
