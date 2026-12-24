package org.deltabox.android.ui

import org.deltabox.android.m21.OperatingMode

/**
 * 010V: the labels of the two acquisition start buttons and the session each one starts, in one place, so the legacy
 * raw stream test (milestone M1: both receivers on fixed frequencies, no sweep, no audio) can no longer be mistaken for
 * Mode 1 (the synchronised dual sweep).  Only the text changed; each button starts exactly the session it started before.
 */
object StartButtons {
    const val RAW_STREAM = "Start raw stream test (no sweep, no audio)"
    const val RAW_STREAM_TITLE = "$RAW_STREAM?"
    const val MODE_1 = "Start Mode 1: synchronized dual sweep"
    const val MODE_2 = "Start Mode 2: sweep + fixed monitor"

    /** the SessionService mode extra: none for the raw stream test (the service's default, "m1") */
    val RAW_STREAM_SERVICE_MODE: String? = null
    fun sweepServiceMode(mode: OperatingMode): String = if (mode == OperatingMode.SYNCHRONISED_DUAL_SWEEP) "m3" else "m21"

    fun sweep(mode: OperatingMode): String = if (mode == OperatingMode.SYNCHRONISED_DUAL_SWEEP) MODE_1 else MODE_2
    fun sweepTitle(mode: OperatingMode): String = "${sweep(mode)}?"

    fun label(base: String, unavailable: String?): String = if (unavailable == null) base else "$base (not available: $unavailable)"
}
