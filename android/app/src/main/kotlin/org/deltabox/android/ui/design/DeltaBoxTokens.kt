package org.deltabox.android.ui.design

/**
 * Pure-JVM visual design tokens aligned with Aural Umbra's Material 3 Dark palette,
 * extended with distinct receiver identity tokens (RX-A / D1 vs. RX-B / D3) that stay
 * separate from semantic health colors. Kept dependency-free for future shared UI-kit extraction.
 */
object DeltaBoxTokens {
    const val BG = 0xFF07090C.toInt()
    const val PANEL = 0xFF0D1117.toInt()
    const val INSET = 0xFF0A0E13.toInt()
    const val MUTED = 0xFF121821.toInt()
    const val DIVIDER = 0xFF202936.toInt()

    const val TEXT = 0xFFF4F7FA.toInt()
    const val TEXT_DIM = 0xFF8C99A8.toInt()

    const val BRAND = 0xFFBFEAFF.toInt()
    const val BRAND_600 = 0xFFD6F2FF.toInt()
    const val BRAND_700 = 0xFFEAF9FF.toInt()
    const val ON_BRAND = 0xFF071016.toInt()
    const val LINK = 0xFF9FDFFF.toInt()

    // Semantic health / status colors (never reused as receiver identity)
    const val OK = 0xFF6ED6A5.toInt()
    const val WARN = 0xFFE8B96A.toInt()
    const val ERR = 0xFFE56363.toInt()

    // Receiver identity colors (always paired with explicit RX-A / RX-B labels)
    const val RX_A = 0xFFBFEAFF.toInt()
    const val RX_B = 0xFFB39AFF.toInt()
    const val RX_A_TINT = 0xFF1A2833.toInt()
    const val RX_B_TINT = 0xFF211C33.toInt()

    // Geometry tokens (dp)
    const val CARD_RADIUS_DP = 16f
    const val BUTTON_RADIUS_DP = 14f
    const val STROKE_DP = 1f
    const val SCREEN_PADDING_DP = 16
    const val CARD_PADDING_DP = 14
    const val SECTION_GAP_DP = 12
}
