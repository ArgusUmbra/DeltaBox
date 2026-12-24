package org.deltabox.android.ui

import android.app.Activity
import android.app.Instrumentation
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Canvas
import android.os.Bundle
import android.util.Base64
import android.view.ContextThemeWrapper
import android.view.View
import org.deltabox.android.R
import org.deltabox.android.ui.design.PrimaryCircleButton
import org.deltabox.android.ui.shell.LiveAcquisitionMode
import org.deltabox.android.ui.shell.PrimaryControlMapper
import java.io.ByteArrayOutputStream
import kotlin.math.abs

/** Device render test only. No activity, service, receivers or acquisition listeners. */
class CircleCheck : Instrumentation() {
    override fun onCreate(arguments: Bundle?) {
        super.onCreate(arguments)
        start()
    }

    override fun onStart() {
        var failure: Throwable? = null
        var checked = 0
        runOnMainSync {
            try {
                for ((width, dpi) in listOf(320 to 160, 411 to 420, 448 to 360, 600 to 320)) {
                    for (scale in listOf(0.85f, 1f, 1.3f, 1.5f, 2f)) {
                        val cfg = Configuration(targetContext.resources.configuration).apply {
                            orientation = Configuration.ORIENTATION_PORTRAIT
                            screenWidthDp = width
                            screenHeightDp = width * 2
                            smallestScreenWidthDp = width
                            densityDpi = dpi
                            fontScale = scale
                        }
                        val ctx = ContextThemeWrapper(targetContext.createConfigurationContext(cfg), R.style.Theme_DeltaBox)
                        val button = PrimaryCircleButton(ctx)
                        val size = button.layoutParams.width
                        check(size == button.layoutParams.height && size <= (width - 56) * dpi / 160)
                        val spec = View.MeasureSpec.makeMeasureSpec(size, View.MeasureSpec.EXACTLY)
                        val cases = listOf(
                            "start" to PrimaryControlMapper.map(SessionPhase.IDLE, LiveAcquisitionMode.SB_DS1, emptyList()),
                            "stop" to PrimaryControlMapper.map(SessionPhase.RUNNING, LiveAcquisitionMode.SB_DS1, emptyList()),
                            "stopping" to PrimaryControlMapper.map(SessionPhase.STOPPING, LiveAcquisitionMode.SB_DS1, emptyList()),
                            "sealing" to PrimaryControlMapper.map(SessionPhase.FINALIZING, LiveAcquisitionMode.SB_DS1, emptyList()),
                            "blocked" to PrimaryControlMapper.map(SessionPhase.IDLE, LiveAcquisitionMode.VPR, listOf("blocked")),
                            "vpr" to PrimaryControlMapper.map(SessionPhase.IDLE, LiveAcquisitionMode.VPR, emptyList())
                        )
                        for ((key, state) in cases) {
                            button.render(state)
                            button.jumpDrawablesToCurrentState()
                            repeat(2) {
                                button.measure(spec, spec)
                                button.layout(0, 0, size, size)
                            }
                            val layout = checkNotNull(button.layout)
                            val expected = state.circleLabel.split('\n')
                            val label = "$width/$dpi/$scale/$key"
                            check(layout.lineCount == expected.size && button.scrollX == 0) { "lines $label" }
                            check(button.isEnabled == state.enabled && (key != "stop" || state.confirmStopRequired))
                            val offset = button.baseline - layout.getLineBaseline(0)
                            check(abs(offset * 2 + layout.height - size) <= 2) { "vertical $label" }
                            for (n in expected.indices) {
                                val text = layout.text.subSequence(layout.getLineStart(n), layout.getLineEnd(n)).toString().trimEnd()
                                check(text == expected[n] && layout.getEllipsisCount(n) == 0) { "text $label" }
                                val l = button.compoundPaddingLeft + layout.getLineLeft(n)
                                val r = button.compoundPaddingLeft + layout.getLineRight(n)
                                check(l >= button.paddingLeft - 1 && r <= size - button.paddingRight + 1) { "width $label $l $r" }
                                check(abs(l + r - size) <= 2) { "horizontal $label" }
                            }
                            check(layout.height <= size - button.paddingTop - button.paddingBottom + 1) { "height $label" }
                            if ((width == 448 && scale == 1f) || (width == 320 && scale == 2f)) {
                                val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
                                button.draw(Canvas(bitmap))
                                val bytes = ByteArrayOutputStream()
                                bitmap.compress(Bitmap.CompressFormat.PNG, 100, bytes)
                                val png = Base64.encodeToString(bytes.toByteArray(), Base64.NO_WRAP)
                                sendStatus(1, Bundle().apply { putString("png", "$width-$key:$png") })
                            }
                            checked++
                        }
                    }
                }
            } catch (t: Throwable) {
                failure = t
            }
        }
        finish(if (failure == null) Activity.RESULT_OK else Activity.RESULT_CANCELED, Bundle().apply {
            putString("result", failure?.stackTraceToString() ?: "PASS $checked render checks")
        })
    }
}
