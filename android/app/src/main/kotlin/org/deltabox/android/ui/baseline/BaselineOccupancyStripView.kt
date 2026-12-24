package org.deltabox.android.ui.baseline

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import org.deltabox.android.ui.design.DeltaBoxTokens
import kotlin.math.max
import kotlin.math.min

/**
 * Interactive N-channel BES occupancy strip (Phase 4F).
 *
 * Renders every channel in the selected baseline in exact frequency order as discrete vertical cells with zero
 * interpolation or synthetic values. Supports arbitrary channel counts (including 100-channel FM without hardcoding
 * 100). Filtered-out channels remain dimly visible so frequency geometry is never distorted.
 */
class BaselineOccupancyStripView(context: Context) : View(context) {
    private val d = resources.displayMetrics.density
    private fun dp(v: Float) = v * d

    private var allChannels: List<BaselineChannelInfo> = emptyList()
    private var visibleHz: Set<Int> = emptySet()
    private var selectedHz: Int? = null
    private var onChannelSelected: ((Int) -> Unit)? = null
    private val gesture = StripGestureController(
        touchSlopPx = max(ViewConfiguration.get(context).scaledTouchSlop.toFloat(), dp(8f)),
    )

    private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = DeltaBoxTokens.INSET }
    private val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.DIVIDER
        style = Paint.Style.STROKE
        strokeWidth = dp(1f)
    }
    private val gridPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(60, 0x90, 0xA0, 0xB8)
        strokeWidth = dp(1f)
    }
    private val barPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val covPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val selectFillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(48, 0xBF, 0xEA, 0xFF)
        style = Paint.Style.FILL
    }
    private val selectStrokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT
        style = Paint.Style.STROKE
        strokeWidth = dp(1.5f)
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT_DIM
        textSize = dp(10f)
    }
    private val pillBgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.MUTED
        style = Paint.Style.FILL
    }
    private val pillTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT
        textSize = dp(10.5f)
        isFakeBoldText = true
    }
    private val emptyTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT_DIM
        textSize = dp(12f)
        textAlign = Paint.Align.CENTER
    }
    private val tmpRect = RectF()
    private val pillRect = RectF()

    init {
        isClickable = true
        isFocusable = true
        contentDescription = "Baseline channel occupancy visualization"
    }

    fun setOnChannelSelectedListener(listener: ((Int) -> Unit)?) {
        onChannelSelected = listener
    }

    fun updateData(
        channels: List<BaselineChannelInfo>,
        filteredChannels: List<BaselineChannelInfo>,
        selectedFrequencyHz: Int?,
    ) {
        val nextVisible = filteredChannels.mapTo(HashSet(filteredChannels.size)) { it.hz }
        if (allChannels === channels && visibleHz == nextVisible && selectedHz == selectedFrequencyHz) return
        allChannels = channels
        visibleHz = nextVisible
        selectedHz = selectedFrequencyHz
        val sel = channels.firstOrNull { it.hz == selectedFrequencyHz }
        contentDescription = if (channels.isEmpty()) {
            "Baseline occupancy strip unavailable: no channel data"
        } else if (sel != null) {
            "Baseline occupancy strip, ${channels.size} channels, ${filteredChannels.size} matching filters, selected ${sel.mhzLabel} ${sel.classification}"
        } else {
            "Baseline occupancy strip, ${channels.size} channels, ${filteredChannels.size} matching filters"
        }
        invalidate()
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val desiredH = dp(156f).toInt()
        val w = MeasureSpec.getSize(widthMeasureSpec)
        val h = resolveSize(desiredH, heightMeasureSpec)
        setMeasuredDimension(w, h)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (allChannels.isEmpty()) return super.onTouchEvent(event)
        val decision = when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> gesture.onDown(event.x, event.y)
            MotionEvent.ACTION_MOVE -> gesture.onMove(event.x, event.y)
            MotionEvent.ACTION_UP -> gesture.onUp(event.x)
            MotionEvent.ACTION_CANCEL -> gesture.onCancel()
            else -> return super.onTouchEvent(event)
        }
        parent?.requestDisallowInterceptTouchEvent(decision.disallowParentIntercept)
        decision.selectX?.let { selectAtX(it) }
        if (decision.performClick) performClick()
        return decision.consumed
    }

    override fun performClick(): Boolean = super.performClick()

    private fun selectAtX(x: Float) {
        val padL = dp(10f)
        val padR = dp(10f)
        val plotW = (width - padL - padR).coerceAtLeast(1f)
        val frac = ((x - padL) / plotW).coerceIn(0f, 0.9999f)
        val idx = (frac * allChannels.size).toInt().coerceIn(0, allChannels.lastIndex)
        val tapped = allChannels[idx]
        val chosen = if (visibleHz.isEmpty() || tapped.hz in visibleHz) {
            tapped
        } else {
            // Pick nearest visible channel to the tap position so active filters stay coherent
            allChannels
                .filter { it.hz in visibleHz }
                .minByOrNull { kotlin.math.abs(it.index - idx) }
                ?: tapped
        }
        if (chosen.hz != selectedHz) {
            selectedHz = chosen.hz
            invalidate()
            onChannelSelected?.invoke(chosen.hz)
        }
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        val radius = dp(10f)
        tmpRect.set(0f, 0f, w, h)
        canvas.drawRoundRect(tmpRect, radius, radius, bgPaint)
        canvas.drawRoundRect(tmpRect, radius, radius, borderPaint)

        if (allChannels.isEmpty()) {
            canvas.drawText("No channel model data available", w * 0.5f, h * 0.52f, emptyTextPaint)
            return
        }

        val padL = dp(10f)
        val padR = dp(10f)
        val topHeaderH = dp(24f)
        val bottomAxisH = dp(26f)
        val covStripH = dp(6f)
        val gapCov = dp(4f)
        val plotLeft = padL
        val plotRight = (w - padR).coerceAtLeast(plotLeft + 1f)
        val plotW = plotRight - plotLeft
        val plotTop = topHeaderH
        val plotBottom = (h - bottomAxisH - covStripH - gapCov).coerceAtLeast(plotTop + dp(24f))
        val plotH = plotBottom - plotTop
        val covTop = plotBottom + gapCov
        val covBottom = covTop + covStripH

        // Baseline floor reference line
        canvas.drawLine(plotLeft, plotBottom, plotRight, plotBottom, gridPaint)

        val n = allChannels.size
        val stepW = plotW / n.toFloat()
        val gap = if (stepW >= dp(4f)) dp(1f) else 0f
        var selectedRectCenter = -1f
        var selectedChannel: BaselineChannelInfo? = null

        for (i in 0 until n) {
            val ch = allChannels[i]
            val matchesFilter = visibleHz.isEmpty() || ch.hz in visibleHz
            val left = plotLeft + i * stepW + gap * 0.5f
            val right = max(left + 1f, plotLeft + (i + 1) * stepW - gap * 0.5f)
            val baseColor = colorForClass(ch.classification)
            val fracH = heightFractionForClass(ch.classification)
            val barTop = plotBottom - plotH * fracH

            barPaint.color = if (matchesFilter) baseColor else dimColor(baseColor, 42)
            canvas.drawRect(left, barTop, right, plotBottom, barPaint)

            val covColor = colorForCoverage(ch.effectiveCoverageLabel)
            covPaint.color = if (matchesFilter) covColor else dimColor(covColor, 36)
            canvas.drawRect(left, covTop, right, covBottom, covPaint)

            if (ch.hz == selectedHz) {
                selectedChannel = ch
                selectedRectCenter = (left + right) * 0.5f
                val selL = max(plotLeft, left - dp(1f))
                val selR = min(plotRight, right + dp(1f))
                canvas.drawRect(selL, plotTop, selR, covBottom, selectFillPaint)
                canvas.drawRect(selL, plotTop, selR, covBottom, selectStrokePaint)
            }
        }

        // Axis ticks (first, middle, last channel — never assumes 100 channels!)
        val axisY = h - dp(7f)
        val firstLabel = allChannels.first().mhzLabel
        val lastLabel = allChannels.last().mhzLabel
        labelPaint.textAlign = Paint.Align.LEFT
        canvas.drawText(firstLabel, plotLeft, axisY, labelPaint)
        if (n >= 3) {
            val midLabel = allChannels[n / 2].mhzLabel
            labelPaint.textAlign = Paint.Align.CENTER
            canvas.drawText(midLabel, (plotLeft + plotRight) * 0.5f, axisY, labelPaint)
        }
        labelPaint.textAlign = Paint.Align.RIGHT
        canvas.drawText(lastLabel, plotRight, axisY, labelPaint)

        // Top callout pill for currently selected channel
        if (selectedChannel != null && selectedRectCenter >= 0f) {
            val txt = "${selectedChannel.mhzLabel} • ${selectedChannel.classification}"
            val tw = pillTextPaint.measureText(txt)
            val pw = tw + dp(12f)
            val ph = dp(17f)
            val px = (selectedRectCenter - pw * 0.5f).coerceIn(plotLeft, max(plotLeft, plotRight - pw))
            val py = dp(4f)
            pillRect.set(px, py, px + pw, py + ph)
            canvas.drawRoundRect(pillRect, dp(6f), dp(6f), pillBgPaint)
            canvas.drawRoundRect(pillRect, dp(6f), dp(6f), borderPaint)
            canvas.drawText(txt, px + dp(6f), py + dp(12.5f), pillTextPaint)
        }
    }

    companion object {
        fun colorForClass(cls: String): Int = when (cls.uppercase()) {
            "OCCUPIED" -> DeltaBoxTokens.WARN
            "QUIET" -> DeltaBoxTokens.OK
            "UNCERTAIN" -> DeltaBoxTokens.RX_A
            "UNSTABLE" -> DeltaBoxTokens.RX_B
            "INSUFFICIENT" -> DeltaBoxTokens.ERR
            else -> DeltaBoxTokens.TEXT_DIM
        }

        fun colorForCoverage(cov: String): Int = when (cov.uppercase()) {
            "FULL" -> DeltaBoxTokens.OK
            "REDUCED" -> DeltaBoxTokens.WARN
            "INSUFFICIENT" -> DeltaBoxTokens.ERR
            else -> DeltaBoxTokens.DIVIDER
        }

        private fun heightFractionForClass(cls: String): Float = when (cls.uppercase()) {
            "OCCUPIED" -> 0.96f
            "UNSTABLE" -> 0.78f
            "UNCERTAIN" -> 0.62f
            "QUIET" -> 0.40f
            "INSUFFICIENT" -> 0.24f
            else -> 0.30f
        }

        private fun dimColor(c: Int, alpha: Int): Int =
            Color.argb(alpha, Color.red(c), Color.green(c), Color.blue(c))
    }
}

/**
 * Compact measured quantile bar view (min / p10–p90 / median / max) for RX-A and RX-B power_dbfs.
 * Only renders when stored quantiles are present in the baseline model; never synthesizes a time series.
 */
class ChannelQuantileView(context: Context) : View(context) {
    private val d = resources.displayMetrics.density
    private fun dp(v: Float) = v * d

    private var rxA: DistributionStats? = null
    private var rxB: DistributionStats? = null

    private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = DeltaBoxTokens.INSET }
    private val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.DIVIDER
        style = Paint.Style.STROKE
        strokeWidth = dp(1f)
    }
    private val trackPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.DIVIDER
        strokeWidth = dp(1.5f)
    }
    private val rxAWhisker = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_A
        strokeWidth = dp(2f)
    }
    private val rxABox = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(120, 0xBF, 0xEA, 0xFF)
        style = Paint.Style.FILL
    }
    private val rxBWhisker = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_B
        strokeWidth = dp(2f)
    }
    private val rxBBox = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(130, 0xB3, 0x9A, 0xFF)
        style = Paint.Style.FILL
    }
    private val medianPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT
        strokeWidth = dp(2.5f)
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT_DIM
        textSize = dp(10f)
    }
    private val tmpRect = RectF()

    fun updateQuantiles(a: DistributionStats?, b: DistributionStats?) {
        rxA = a?.takeIf { it.hasQuantiles }
        rxB = b?.takeIf { it.hasQuantiles }
        visibility = if (rxA != null || rxB != null) VISIBLE else GONE
        invalidate()
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val h = resolveSize(dp(84f).toInt(), heightMeasureSpec)
        setMeasuredDimension(MeasureSpec.getSize(widthMeasureSpec), h)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val a = rxA
        val b = rxB
        if (a == null && b == null) return

        val w = width.toFloat()
        val h = height.toFloat()
        tmpRect.set(0f, 0f, w, h)
        canvas.drawRoundRect(tmpRect, dp(8f), dp(8f), bgPaint)
        canvas.drawRoundRect(tmpRect, dp(8f), dp(8f), borderPaint)

        val mins = listOfNotNull(a?.min, b?.min)
        val maxs = listOfNotNull(a?.max, b?.max)
        val lo = (mins.minOrNull() ?: -80.0) - 1.0
        val hi = max(lo + 2.0, (maxs.maxOrNull() ?: 0.0) + 1.0)

        val left = dp(52f)
        val right = (w - dp(12f)).coerceAtLeast(left + dp(20f))
        fun xOf(v: Double): Float = left + ((v - lo) / (hi - lo)).toFloat().coerceIn(0f, 1f) * (right - left)

        fun drawRow(label: String, stats: DistributionStats?, cy: Float, whisker: Paint, box: Paint) {
            labelPaint.textAlign = Paint.Align.LEFT
            canvas.drawText(label, dp(10f), cy + dp(3.5f), labelPaint)
            canvas.drawLine(left, cy, right, cy, trackPaint)
            if (stats == null || !stats.hasQuantiles) return
            val xMin = xOf(stats.min!!)
            val xP10 = xOf(stats.p10!!)
            val xMed = xOf(stats.median!!)
            val xP90 = xOf(stats.p90!!)
            val xMax = xOf(stats.max!!)
            canvas.drawLine(xMin, cy, xMax, cy, whisker)
            canvas.drawLine(xMin, cy - dp(5f), xMin, cy + dp(5f), whisker)
            canvas.drawLine(xMax, cy - dp(5f), xMax, cy + dp(5f), whisker)
            val bxL = min(xP10, xP90)
            val bxR = max(bxL + dp(2f), max(xP10, xP90))
            canvas.drawRect(bxL, cy - dp(7f), bxR, cy + dp(7f), box)
            canvas.drawLine(xMed, cy - dp(8f), xMed, cy + dp(8f), medianPaint)
        }

        drawRow("RX-A", a, dp(24f), rxAWhisker, rxABox)
        drawRow("RX-B", b, dp(50f), rxBWhisker, rxBBox)

        val axisY = h - dp(8f)
        labelPaint.textAlign = Paint.Align.LEFT
        canvas.drawText("%.1f dBFS".format(lo), left, axisY, labelPaint)
        labelPaint.textAlign = Paint.Align.CENTER
        canvas.drawText("min • p10–p90 • median • max", (left + right) * 0.5f, axisY, labelPaint)
        labelPaint.textAlign = Paint.Align.RIGHT
        canvas.drawText("%.1f dBFS".format(hi), right, axisY, labelPaint)
    }
}
