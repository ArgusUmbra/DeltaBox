package org.deltabox.android.ui.rf

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Typeface
import android.view.View
import org.deltabox.android.ui.design.DeltaBoxTokens

/**
 * Lightweight, bounded rolling RF monitor power chart (dBFS) for Phase 4C.
 *
 * Design & scientific invariants:
 * - RX-A rendered in ice cyan (#BFEAFF); RX-B rendered in violet (#B39AFF); additional future roles fall back
 *   to distinct neutral accent strokes without breaking receiver-keyed rendering.
 * - Strictly reports dBFS (never dBm), fixed scale -65..0 dBFS.
 * - NEVER interpolates across invalid, stale, unavailable, or retuning samples.
 * - NEVER connects consecutive points across different frequencies/slots: a swept-frequency power history is
 *   drawn strictly as discrete frequency-attributed dwell markers/segments with explicit retune/gap shading.
 * - All Paints and geometry objects are pre-allocated; [onDraw] performs minimal work bounded by [RollingRfHistory.capacity].
 */
class RollingRfChartView(ctx: Context) : View(ctx) {
    private val density = ctx.resources.displayMetrics.density
    private fun dp(v: Float): Float = v * density

    private val bgRect = RectF()
    private val plotRect = RectF()

    private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.INSET
        style = Paint.Style.FILL
    }
    private val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.DIVIDER
        style = Paint.Style.STROKE
        strokeWidth = dp(1f)
    }
    private val gridPaint = Paint().apply {
        color = 0xFF1A222D.toInt()
        strokeWidth = dp(1f)
    }
    private val gapPaint = Paint().apply {
        color = 0x33E8B96A
        style = Paint.Style.FILL
    }
    private val stalePaint = Paint().apply {
        color = 0x33E56363
        style = Paint.Style.FILL
    }
    private val rxALinePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_A
        strokeWidth = dp(2.2f)
        strokeCap = Paint.Cap.ROUND
        style = Paint.Style.STROKE
    }
    private val rxADotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_A
        style = Paint.Style.FILL
    }
    private val rxBLinePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_B
        strokeWidth = dp(2.2f)
        strokeCap = Paint.Cap.ROUND
        style = Paint.Style.STROKE
    }
    private val rxBDotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.RX_B
        style = Paint.Style.FILL
    }
    private val otherLinePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.OK
        strokeWidth = dp(2.0f)
        strokeCap = Paint.Cap.ROUND
        style = Paint.Style.STROKE
    }
    private val otherDotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.OK
        style = Paint.Style.FILL
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT_DIM
        textSize = dp(10f)
        typeface = Typeface.MONOSPACE
    }
    private val legendPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = dp(10.5f)
        typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD)
    }
    private val emptyPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = DeltaBoxTokens.TEXT_DIM
        textSize = dp(11.5f)
        typeface = Typeface.MONOSPACE
        textAlign = Paint.Align.CENTER
    }

    private var history: RollingRfHistory? = null
    private var lastRenderedVersion: Long = -1L

    private val gridLevels = floatArrayOf(0f, -20f, -40f, -60f)
    private val gridLabels = arrayOf("0", "-20", "-40", "-60")

    fun bind(rollingHistory: RollingRfHistory) {
        history = rollingHistory
        lastRenderedVersion = -1L
        invalidate()
    }

    fun refreshIfChanged() {
        val h = history ?: return
        val ver = h.version
        if (ver != lastRenderedVersion) {
            lastRenderedVersion = ver
            invalidate()
        }
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val desiredH = dp(188f).toInt()
        val w = MeasureSpec.getSize(widthMeasureSpec)
        val h = resolveSize(desiredH, heightMeasureSpec)
        setMeasuredDimension(w, h)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val corner = dp(12f)
        bgRect.set(dp(0.5f), dp(0.5f), w - dp(0.5f), h - dp(0.5f))
        canvas.drawRoundRect(bgRect, corner, corner, bgPaint)
        canvas.drawRoundRect(bgRect, corner, corner, borderPaint)

        val padLeft = dp(38f)
        val padRight = dp(12f)
        val padTop = dp(26f)
        val padBottom = dp(22f)
        plotRect.set(padLeft, padTop, w - padRight, h - padBottom)
        if (plotRect.width() <= 10f || plotRect.height() <= 10f) return

        // Top legend row (receiver identities + dBFS unit + swept disclosure)
        val legendY = dp(16f)
        legendPaint.color = DeltaBoxTokens.RX_A
        canvas.drawText("RX-A", dp(10f), legendY, legendPaint)
        legendPaint.color = DeltaBoxTokens.RX_B
        canvas.drawText("RX-B", dp(48f), legendY, legendPaint)
        legendPaint.color = DeltaBoxTokens.TEXT_DIM
        val modeTag = if (history?.sweptFrequency != false) "dBFS • DISCRETE SLOTS (NO INTERP)" else "dBFS • FIXED FREQ"
        canvas.drawText(modeTag, dp(90f), legendY, legendPaint)

        // Horizontal dBFS gridlines
        for (i in gridLevels.indices) {
            val y = dbfsToY(gridLevels[i])
            canvas.drawLine(plotRect.left, y, plotRect.right, y, gridPaint)
            canvas.drawText(gridLabels[i], dp(6f), y + dp(3.5f), labelPaint)
        }

        val hist = history
        val snap = hist?.snapshot().orEmpty()
        var maxCount = 0
        var minMs = Long.MAX_VALUE
        var maxMs = Long.MIN_VALUE
        var primaryPts: List<RfSamplePoint>? = null
        for ((_, pts) in snap) {
            if (primaryPts == null) primaryPts = pts
            if (pts.size > maxCount) maxCount = pts.size
            if (pts.isNotEmpty()) {
                if (pts.first().sampleMs < minMs) minMs = pts.first().sampleMs
                if (pts.last().sampleMs > maxMs) maxMs = pts.last().sampleMs
            }
        }

        if (hist == null || maxCount == 0 || primaryPts == null) {
            canvas.drawText(
                "Awaiting live RF monitor observations (dBFS)",
                plotRect.centerX(),
                plotRect.centerY() + dp(4f),
                emptyPaint,
            )
            return
        }

        val capacity = hist.capacity
        val spanSlots = maxOf(1, capacity - 1)
        val stepX = plotRect.width() / spanSlots.toFloat()

        // Draw retune/invalid/stale gap bands from primary role
        val offset = capacity - primaryPts.size
        for (i in primaryPts.indices) {
            val st = primaryPts[i].state
            if (st != ReceiverObsState.VALID) {
                val x = plotRect.left + (offset + i) * stepX
                val paint = if (st == ReceiverObsState.STALE) stalePaint else gapPaint
                canvas.drawRect(x - stepX * 0.45f, plotRect.top, x + stepX * 0.45f, plotRect.bottom, paint)
            }
        }

        // Draw per-receiver discrete attributed segments in-place (zero segment allocations; no interpolation across gaps or frequency hops)
        val dotR = dp(2.8f)
        val segDotR = dotR * 0.85f
        val tickHalfW = maxOf(dp(2.5f), stepX * 0.42f)
        for ((role, pts) in snap) {
            val n = pts.size
            if (n == 0) continue
            val roleOffset = capacity - n

            val linePaint = when (role) {
                "RX-A" -> rxALinePaint
                "RX-B" -> rxBLinePaint
                else -> otherLinePaint
            }
            val dotPaint = when (role) {
                "RX-A" -> rxADotPaint
                "RX-B" -> rxBDotPaint
                else -> otherDotPaint
            }

            var i = 0
            while (i < n) {
                val pStart = pts[i]
                if (!pStart.isPlottable) {
                    i++
                    continue
                }
                val segHz = pStart.observedHz
                val segSlot = pStart.slot
                var j = i + 1
                while (j < n) {
                    val pj = pts[j]
                    if (!pj.isPlottable || pj.observedHz != segHz || pj.slot != segSlot) break
                    j++
                }
                val segLen = j - i
                if (segLen == 1) {
                    val x = plotRect.left + (roleOffset + i) * stepX
                    val y = dbfsToY(pStart.powerDbfs!!.toFloat())
                    canvas.drawLine(x - tickHalfW, y, x + tickHalfW, y, linePaint)
                    canvas.drawCircle(x, y, dotR, dotPaint)
                } else {
                    var x0 = plotRect.left + (roleOffset + i) * stepX
                    var y0 = dbfsToY(pts[i].powerDbfs!!.toFloat())
                    canvas.drawCircle(x0, y0, segDotR, dotPaint)
                    for (k in i + 1 until j) {
                        val x1 = plotRect.left + (roleOffset + k) * stepX
                        val y1 = dbfsToY(pts[k].powerDbfs!!.toFloat())
                        canvas.drawLine(x0, y0, x1, y1, linePaint)
                        canvas.drawCircle(x1, y1, segDotR, dotPaint)
                        x0 = x1
                        y0 = y1
                    }
                }
                i = j
            }
        }

        // Bottom X-axis time span labels (elapsed seconds)
        val bottomY = h - dp(6f)
        if (minMs != Long.MAX_VALUE && maxMs >= minMs) {
            canvas.drawText(formatElapsedSec1(minMs), plotRect.left, bottomY, labelPaint)
            val rightLbl = formatElapsedSec1(maxMs)
            canvas.drawText(rightLbl, plotRect.right - labelPaint.measureText(rightLbl), bottomY, labelPaint)
        }
    }

    private fun formatElapsedSec1(ms: Long): String {
        val tenths = (maxOf(0L, ms) + 50L) / 100L
        return "${tenths / 10L}.${tenths % 10L}s"
    }

    private fun dbfsToY(dbfs: Float): Float {
        val clamped = dbfs.coerceIn(MIN_DBFS, MAX_DBFS)
        val frac = (clamped - MIN_DBFS) / (MAX_DBFS - MIN_DBFS)
        return plotRect.bottom - frac * plotRect.height()
    }

    companion object {
        const val MIN_DBFS = -65f
        const val MAX_DBFS = 0f
    }
}
