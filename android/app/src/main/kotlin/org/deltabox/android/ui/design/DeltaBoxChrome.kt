package org.deltabox.android.ui.design

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.content.ContextCompat
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import org.deltabox.android.R
import org.deltabox.android.ui.shell.StatusTone

/**
 * Reusable Aural Umbra-aligned Android view builders for DeltaBox workspaces.
 * Isolated under ui.design so these primitives can later move into an optional shared UI kit.
 */
object DeltaBoxChrome {
    fun dp(ctx: Context, value: Int): Int = (value * ctx.resources.displayMetrics.density).toInt()
    fun dpF(ctx: Context, value: Float): Float = value * ctx.resources.displayMetrics.density

    fun toneColor(tone: StatusTone): Int = when (tone) {
        StatusTone.BRAND -> DeltaBoxTokens.BRAND
        StatusTone.OK -> DeltaBoxTokens.OK
        StatusTone.WARN -> DeltaBoxTokens.WARN
        StatusTone.ERROR -> DeltaBoxTokens.ERR
        StatusTone.MUTED -> DeltaBoxTokens.TEXT_DIM
    }

    fun sectionHeader(ctx: Context, title: String, subtitle: String? = null): LinearLayout =
        LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(ctx, 10) }
            addView(TextView(ctx).apply {
                text = title.uppercase()
                setTextColor(DeltaBoxTokens.TEXT)
                textSize = 18f
                setTypeface(null, Typeface.BOLD)
                letterSpacing = 0.10f
            })
            if (!subtitle.isNullOrBlank()) {
                addView(TextView(ctx).apply {
                    text = subtitle.uppercase()
                    setTextColor(DeltaBoxTokens.TEXT_DIM)
                    textSize = 11f
                    letterSpacing = 0.11f
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { topMargin = dp(ctx, 2) }
                })
            }
        }

    fun card(
        ctx: Context,
        title: String,
        subtitle: String? = null,
        badgeText: String? = null,
        badgeTone: StatusTone = StatusTone.MUTED,
        badgeView: TextView? = null,
        body: LinearLayout.() -> Unit,
    ): MaterialCardView = MaterialCardView(ctx).apply {
        layoutParams = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = dp(ctx, DeltaBoxTokens.SECTION_GAP_DP) }
        setCardBackgroundColor(DeltaBoxTokens.PANEL)
        radius = dpF(ctx, DeltaBoxTokens.CARD_RADIUS_DP)
        cardElevation = 0f
        strokeWidth = dp(ctx, 1)
        strokeColor = DeltaBoxTokens.DIVIDER

        val col = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            val pad = dp(ctx, DeltaBoxTokens.CARD_PADDING_DP)
            setPadding(pad, pad, pad, pad)
            val headerRow = LinearLayout(ctx).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                addView(TextView(ctx).apply {
                    text = title.uppercase()
                    setTextColor(DeltaBoxTokens.TEXT)
                    textSize = 12f
                    setTypeface(null, Typeface.BOLD)
                    letterSpacing = 0.10f
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                })
                if (badgeView != null) {
                    addView(badgeView)
                } else if (!badgeText.isNullOrBlank()) {
                    addView(statusPill(ctx, badgeText, badgeTone))
                }
            }
            addView(headerRow)
            if (!subtitle.isNullOrBlank()) {
                addView(TextView(ctx).apply {
                    text = subtitle
                    setTextColor(DeltaBoxTokens.TEXT_DIM)
                    textSize = 12f
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { topMargin = dp(ctx, 4) }
                })
            }
            body()
        }
        addView(col)
    }

    fun placeholderCard(
        ctx: Context,
        title: String,
        phaseLabel: String,
        description: String,
    ): MaterialCardView = card(
        ctx = ctx,
        title = title,
        badgeText = phaseLabel,
        badgeTone = StatusTone.MUTED,
    ) {
        addView(TextView(ctx).apply {
            text = description
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            textSize = 13f
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, 8) }
        })
    }

    fun statusPill(ctx: Context, label: String, tone: StatusTone): TextView = TextView(ctx).apply {
        text = label
        background = ContextCompat.getDrawable(ctx, R.drawable.dbx_status_chip)
        setTextColor(toneColor(tone))
        textSize = 10.5f
        setTypeface(null, Typeface.BOLD)
        letterSpacing = 0.08f
        setPadding(dp(ctx, 10), dp(ctx, 4), dp(ctx, 10), dp(ctx, 4))
    }

    fun updateStatusPill(pill: TextView, label: String, tone: StatusTone) {
        if (pill.text.toString() != label) pill.text = label
        val color = toneColor(tone)
        if (pill.currentTextColor != color) pill.setTextColor(color)
    }

    fun roundedRect(fillColor: Int, radiusPx: Float, strokeColor: Int, strokeWidthPx: Int): GradientDrawable =
        GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = radiusPx
            setColor(fillColor)
            setStroke(strokeWidthPx, strokeColor)
        }

    fun rxBadge(ctx: Context, isRxA: Boolean, label: String): TextView = TextView(ctx).apply {
        text = label
        background = ContextCompat.getDrawable(ctx, if (isRxA) R.drawable.dbx_rx_badge_a else R.drawable.dbx_rx_badge_b)
        setTextColor(if (isRxA) DeltaBoxTokens.RX_A else DeltaBoxTokens.RX_B)
        textSize = 11f
        setTypeface(Typeface.MONOSPACE, Typeface.BOLD)
        setPadding(dp(ctx, 10), dp(ctx, 5), dp(ctx, 10), dp(ctx, 5))
    }

    fun overline(ctx: Context, label: String, topMarginDp: Int = 10): TextView = TextView(ctx).apply {
        text = label.uppercase()
        setTextColor(DeltaBoxTokens.TEXT_DIM)
        textSize = 11f
        setTypeface(null, Typeface.BOLD)
        letterSpacing = 0.09f
        layoutParams = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(ctx, topMarginDp); bottomMargin = dp(ctx, 4) }
    }

    fun bodyText(ctx: Context, textStr: String = "", dim: Boolean = false, topMarginDp: Int = 6): TextView =
        TextView(ctx).apply {
            text = textStr
            setTextColor(if (dim) DeltaBoxTokens.TEXT_DIM else DeltaBoxTokens.TEXT)
            textSize = 13f
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, topMarginDp) }
        }

    fun insetMono(ctx: Context, sizeSp: Float = 12f, selectable: Boolean = true, topMarginDp: Int = 8): TextView =
        TextView(ctx).apply {
            background = ContextCompat.getDrawable(ctx, R.drawable.dbx_inset_box)
            typeface = Typeface.MONOSPACE
            setTextColor(DeltaBoxTokens.TEXT)
            textSize = sizeSp
            setTextIsSelectable(selectable)
            val p = dp(ctx, 12)
            setPadding(p, p, p, p)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, topMarginDp) }
        }

    fun divider(ctx: Context, verticalMarginDp: Int = 10): View = View(ctx).apply {
        setBackgroundColor(DeltaBoxTokens.DIVIDER)
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(ctx, 1)).apply {
            topMargin = dp(ctx, verticalMarginDp)
            bottomMargin = dp(ctx, verticalMarginDp)
        }
    }

    fun styledEditText(ctx: Context, hintStr: String, inputTypeFlags: Int? = null): EditText = EditText(ctx).apply {
        hint = hintStr
        background = ContextCompat.getDrawable(ctx, R.drawable.dbx_input_bg)
        setTextColor(DeltaBoxTokens.TEXT)
        setHintTextColor(DeltaBoxTokens.TEXT_DIM)
        textSize = 14f
        minHeight = dp(ctx, 46)
        val h = dp(ctx, 12)
        val v = dp(ctx, 10)
        setPadding(h, v, h, v)
        if (inputTypeFlags != null) inputType = inputTypeFlags
        layoutParams = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = dp(ctx, 6) }
    }

    fun primaryButton(ctx: Context, label: String, topMarginDp: Int = 8, onClick: () -> Unit): MaterialButton =
        MaterialButton(ctx).apply {
            text = label
            isAllCaps = false
            textSize = 14f
            setTypeface(null, Typeface.BOLD)
            backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
            setTextColor(DeltaBoxTokens.ON_BRAND)
            cornerRadius = dp(ctx, 14)
            minHeight = dp(ctx, 50)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, topMarginDp) }
            setOnClickListener { onClick() }
        }

    fun secondaryButton(ctx: Context, label: String, topMarginDp: Int = 8, onClick: () -> Unit): MaterialButton =
        MaterialButton(ctx, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = label
            isAllCaps = false
            textSize = 13.5f
            backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.MUTED)
            setTextColor(DeltaBoxTokens.BRAND)
            strokeColor = ColorStateList.valueOf(DeltaBoxTokens.DIVIDER)
            strokeWidth = dp(ctx, 1)
            cornerRadius = dp(ctx, 14)
            minHeight = dp(ctx, 48)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, topMarginDp) }
            setOnClickListener { onClick() }
        }

    fun dangerButton(ctx: Context, label: String, topMarginDp: Int = 8, onClick: () -> Unit): MaterialButton =
        MaterialButton(ctx).apply {
            text = label
            isAllCaps = false
            textSize = 14f
            setTypeface(null, Typeface.BOLD)
            backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.ERR)
            setTextColor(DeltaBoxTokens.TEXT)
            cornerRadius = dp(ctx, 14)
            minHeight = dp(ctx, 52)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(ctx, topMarginDp) }
            setOnClickListener { onClick() }
        }
}
