package org.deltabox.android.ui

import android.app.Activity
import android.os.Bundle
import android.text.InputType
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import android.widget.TextView
import org.deltabox.android.m5.AndroidPreflight
import org.deltabox.android.m5.Coverage
import org.deltabox.android.m5.FormFields
import org.deltabox.android.m5.M5Flags
import org.deltabox.android.m5.Preflight
import org.deltabox.android.m5.Revisit
import org.deltabox.android.m5.ScanForm
import org.deltabox.android.m5.ScanMode
import org.deltabox.android.m5.ScanOrder
import org.deltabox.android.m5.SharedPrefsFlagStore

/**
 * Configurable-BES planner (011A-M1.5): settings, coverage and resource preview, and device preflight.  PREVIEW ONLY:
 * there is no start control and nothing here touches a receiver.  Reachable only while the bes_modes_preview flag is
 * on (default off); it closes itself if the flag is off.
 */
class ScanPlannerActivity : Activity() {
    private var mode = ScanMode.QUICK_SURVEY
    private var order = ScanOrder.ASCENDING
    private var revisit = Revisit.COVERAGE_FIRST
    private lateinit var out: TextView
    private val fields = LinkedHashMap<String, EditText>()
    private val rows = LinkedHashMap<String, LinearLayout>()

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        if (!M5Flags(SharedPrefsFlagStore(this)).enabled(M5Flags.BES_MODES)) { finish(); return }
        title = "BES planner - PREVIEW ONLY"
        out = TextView(this)
        val col = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 24, 24, 24) }
        col.addView(TextView(this).apply {
            text = "PREVIEW ONLY - configurable BES planner. Quick Survey is the locked, validated BES (180 s, 200 ms, 88.1-107.9 MHz). " +
                "Other modes are previewed and checked; none can be started from this build. Receiver identity is not verified here."
        })
        col.addView(group(ScanMode.entries.map { it.name }, mode.ordinal) { mode = ScanMode.entries[it]; render() })
        field(col, "frequencies", "Frequencies (MHz; ranges like 88.1-107.9/0.2, lists like 99.1, 104.7)", "88.1-107.9/0.2", false)
        field(col, "durationS", "Total duration (s) [Manual]", "420", true)
        field(col, "dwellMs", "Dwell per frequency (ms) [Deep, Manual, Hybrid deep phase]", "20000", true)
        field(col, "repeats", "Repeats per channel [Deep, Hybrid]", "1", true)
        field(col, "surveyFrequencies", "Survey frequencies [Hybrid]", "88.1-107.9/0.2", false)
        field(col, "surveyDurationS", "Survey duration (s) [Hybrid]", "180", true)
        field(col, "surveyDwellMs", "Survey dwell (ms) [Hybrid]", "200", true)
        field(col, "seed", "Shuffle seed", "0", true)
        col.addView(TextView(this).apply { text = "Order" })
        col.addView(group(ScanOrder.entries.map { it.name }, order.ordinal) { order = ScanOrder.entries[it] })
        col.addView(TextView(this).apply { text = "Revisits" })
        col.addView(group(Revisit.entries.map { it.name }, revisit.ordinal) { revisit = Revisit.entries[it] })
        col.addView(Button(this).apply { text = "Preview coverage, resources and preflight"; setOnClickListener { preview() } })
        col.addView(out)
        setContentView(ScrollView(this).apply { addView(col) })
        render()
    }

    private fun group(labels: List<String>, checked: Int, on: (Int) -> Unit) = RadioGroup(this).apply {
        labels.forEachIndexed { i, l -> addView(RadioButton(this@ScanPlannerActivity).apply { id = 5000 + i; text = l }) }
        check(5000 + checked)
        setOnCheckedChangeListener { _, id -> on(id - 5000) }
    }

    private fun field(col: LinearLayout, key: String, label: String, default: String, numeric: Boolean) {
        val e = EditText(this).apply {
            setText(default)
            inputType = if (numeric) InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_FLAG_DECIMAL else InputType.TYPE_CLASS_TEXT
        }
        val row = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; addView(TextView(this@ScanPlannerActivity).apply { text = label }); addView(e) }
        fields[key] = e; rows[key] = row; col.addView(row)
    }

    /** a locked Quick Survey shows no editable field */
    private fun render() {
        val show = when (mode) {
            ScanMode.QUICK_SURVEY -> emptySet()
            ScanMode.DEEP -> setOf("frequencies", "dwellMs", "repeats", "seed")
            ScanMode.MANUAL -> setOf("frequencies", "durationS", "dwellMs", "seed")
            ScanMode.HYBRID -> setOf("frequencies", "dwellMs", "repeats", "surveyFrequencies", "surveyDurationS", "surveyDwellMs", "seed")
        }
        rows.forEach { (k, r) -> r.visibility = if (k in show) android.view.View.VISIBLE else android.view.View.GONE }
        out.text = ""
    }

    private fun preview() {
        fun f(k: String) = fields.getValue(k).text.toString()
        val parsed = ScanForm.parse(FormFields(mode, f("frequencies"), f("durationS"), f("dwellMs"), f("repeats"), order, f("seed"), revisit,
            f("surveyFrequencies"), f("surveyDurationS"), f("surveyDwellMs")))
        val cfg = parsed.config
        if (cfg == null || parsed.errors.isNotEmpty()) { out.text = "Not a valid configuration:\n" + parsed.errors.joinToString("\n"); return }
        val snap = AndroidPreflight.snapshot(this)
        val p = Coverage.preview(cfg, freeMb = snap.freeStorageMb)
        out.text = ScanForm.describe(p, Preflight.evaluate(p, snap))
    }
}
