package org.deltabox.android.ui.design

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.util.TypedValue
import android.view.Gravity
import android.widget.LinearLayout
import androidx.core.widget.TextViewCompat
import com.google.android.material.button.MaterialButton
import org.deltabox.android.ui.shell.PrimaryControlAction
import org.deltabox.android.ui.shell.PrimaryControlState
import kotlin.math.roundToInt

/** The mapper owns the action and the optional second line. This view only renders them. */
class PrimaryCircleButton(context: Context) : MaterialButton(context) {
    init {
        val diameter = DeltaBoxChrome.dp(context, 108)
        layoutParams = LinearLayout.LayoutParams(diameter, diameter).apply {
            gravity = Gravity.CENTER_HORIZONTAL
            topMargin = DeltaBoxChrome.dp(context, 12)
            bottomMargin = DeltaBoxChrome.dp(context, 6)
        }
        insetTop = 0
        insetBottom = 0
        cornerRadius = diameter / 2
        strokeWidth = DeltaBoxChrome.dp(context, 2)

        // Fit a centered 86 x 56 dp text box inside the circular stroke.
        val side = DeltaBoxChrome.dp(context, 11)
        val vertical = DeltaBoxChrome.dp(context, 26)
        setPadding(side, vertical, side, vertical)
        gravity = Gravity.CENTER
        textAlignment = TEXT_ALIGNMENT_CENTER
        includeFontPadding = false
        isSingleLine = false
        setHorizontallyScrolling(false)
        isAllCaps = true
        setTypeface(null, Typeface.BOLD)
        letterSpacing = 0.04f
        maxLines = 1
        // Let the preferred size follow Android font scaling. Keep a physical fallback
        // floor so large accessibility scales cannot force an oversized minimum.
        val metrics = resources.displayMetrics
        val preferred = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 14f, metrics).roundToInt()
        val minimum = DeltaBoxChrome.dp(context, 9)
        TextViewCompat.setAutoSizeTextTypeUniformWithConfiguration(
            this, minimum, preferred.coerceAtLeast(minimum + 1), 1, TypedValue.COMPLEX_UNIT_PX
        )
        text = "BLOCKED"
    }

    fun render(state: PrimaryControlState) {
        isEnabled = state.enabled
        if (text.toString() != state.circleLabel) {
            maxLines = if ('\n' in state.circleLabel) 2 else 1
            text = state.circleLabel
        }
        when (state.action) {
            PrimaryControlAction.START -> {
                backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
                setTextColor(DeltaBoxTokens.ON_BRAND)
                strokeColor = ColorStateList.valueOf(DeltaBoxTokens.BRAND_600)
            }
            PrimaryControlAction.STOP -> {
                backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.ERR)
                setTextColor(DeltaBoxTokens.TEXT)
                strokeColor = ColorStateList.valueOf(DeltaBoxTokens.ERR)
            }
            PrimaryControlAction.NONE -> {
                backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.MUTED)
                setTextColor(DeltaBoxChrome.toneColor(state.tone))
                strokeColor = ColorStateList.valueOf(DeltaBoxTokens.DIVIDER)
            }
        }
    }
}
