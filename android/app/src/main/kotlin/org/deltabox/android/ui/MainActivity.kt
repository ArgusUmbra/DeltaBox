package org.deltabox.android.ui

import android.Manifest
import android.app.AlertDialog
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.media.AudioDeviceCallback
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.widget.NestedScrollView
import com.google.android.material.bottomnavigation.BottomNavigationView
import com.google.android.material.button.MaterialButton
import com.google.android.material.button.MaterialButtonToggleGroup
import com.google.android.material.card.MaterialCardView
import org.deltabox.android.BuildConfig
import org.deltabox.android.R
import org.deltabox.android.m2.AndroidAudioDeviceProbe
import org.deltabox.android.m2.AudioListeningMode
import org.deltabox.android.m2.AudioMonitoringUiMapper
import org.deltabox.android.m2.AudioOutputDeviceInfo
import org.deltabox.android.m21.OperatingMode
import org.deltabox.android.m21.TunerRange
import org.deltabox.android.m3.DualConfig
import org.deltabox.android.m3.LedgerPersistenceState
import org.deltabox.android.m3.M3Protocol
import org.deltabox.android.m3.OperatorEventCategory
import org.deltabox.android.m3.OperatorMarkRecord
import org.deltabox.android.m4.BaselineOpKind
import org.deltabox.android.m4.BaselinePersistenceStatus
import org.deltabox.android.m4.BesAcquisitionConfig
import org.deltabox.android.m4.BesAcquisitionPlanner
import org.deltabox.android.m4.BesDurationMode
import org.deltabox.android.m4.BesLiveProgressFormatter
import org.deltabox.android.m4.ConfirmationIdentityGuard
import org.deltabox.android.m4.ModelLoadResult
import org.deltabox.android.m4.RecoveryStatus
import org.deltabox.android.record.AndroidStorage
import org.deltabox.android.record.StartGate
import org.deltabox.android.record.StoragePolicy
import org.deltabox.android.sb.SpiritBoxConfig
import org.deltabox.android.sb.SpiritBoxLimits
import org.deltabox.android.sb.SpiritBoxProtocol
import org.deltabox.android.sb.SpiritBoxValidation
import org.deltabox.android.sb.SweepDirection
import org.deltabox.android.sb.SweepPreset
import org.deltabox.android.stream.M1Plan
import org.deltabox.android.stream.StreamStats
import org.deltabox.android.ui.baseline.BaselineChannelInfo
import org.deltabox.android.ui.baseline.BaselineLabMapper
import org.deltabox.android.ui.baseline.BaselineLifecycleStatus
import org.deltabox.android.ui.baseline.BesConfigPanel
import org.deltabox.android.ui.baseline.BaselineOccupancyStripView
import org.deltabox.android.ui.baseline.ChannelCoverageFilter
import org.deltabox.android.ui.baseline.ChannelOccupancyFilter
import org.deltabox.android.ui.baseline.ChannelQuantileView
import org.deltabox.android.ui.design.DeltaBoxChrome
import org.deltabox.android.ui.design.DeltaBoxTokens
import org.deltabox.android.ui.rf.LiveRfEvaluator
import org.deltabox.android.ui.rf.LiveInstrumentationSnapshot
import org.deltabox.android.ui.rf.LiveStatusTone
import org.deltabox.android.ui.rf.ReceiverObsState
import org.deltabox.android.ui.rf.RollingRfChartView
import org.deltabox.android.ui.rf.StabilizedLiveDisplay
import org.deltabox.android.ui.shell.AcquisitionRefusalFormatter
import org.deltabox.android.ui.shell.BaselineAgeFormatter
import org.deltabox.android.ui.shell.BaselineHistoryStatus
import org.deltabox.android.ui.shell.DeltaBoxTab
import org.deltabox.android.ui.shell.ExperienceMode
import org.deltabox.android.ui.shell.ExperienceModeStore
import org.deltabox.android.ui.shell.KeyValueStore
import org.deltabox.android.ui.shell.LiveAcquisitionMode
import org.deltabox.android.ui.shell.NotificationAvailability
import org.deltabox.android.ui.shell.NotificationPermissionEvaluator
import org.deltabox.android.ui.shell.NotificationStatusSnapshot
import org.deltabox.android.ui.design.PrimaryCircleButton
import org.deltabox.android.ui.shell.PrimaryControlMapper
import org.deltabox.android.ui.shell.ShellNavigationController
import org.deltabox.android.ui.shell.ShellStatusMapper
import org.deltabox.android.ui.shell.StatusTone
import org.deltabox.android.ui.shell.StorageReadinessEvaluator
import org.deltabox.android.usb.BindingLoadResult
import org.deltabox.android.usb.Permission
import org.deltabox.android.usb.PermissionActions
import org.deltabox.android.usb.Readiness
import org.deltabox.android.usb.RoleBindings

/**
 * Phase 4B Aural Umbra-aligned application shell hosting 5 persistent workspaces (Live, Baseline, Lab,
 * Events, Setup) over the single unchanged process-wide SessionHub + SessionService acquisition owner.
 *
 * Switching tabs or toggling Simple/Advanced presentation mode never interrupts an active session,
 * reopens USB receivers, alters configuration, or creates duplicate acquisition owners.
 * Nothing starts automatically: a USB attach only refreshes hardware status.
 */
class MainActivity : AppCompatActivity() {
    // Persistent header & navigation chrome
    private lateinit var tvAppSubtitle: TextView
    private lateinit var tvHeaderStatusChip: TextView
    private lateinit var experienceToggle: MaterialButtonToggleGroup
    private lateinit var btnSimpleMode: MaterialButton
    private lateinit var btnAdvancedMode: MaterialButton
    private lateinit var bottomNav: BottomNavigationView
    private lateinit var panes: Map<DeltaBoxTab, NestedScrollView>
    private lateinit var shell: ShellNavigationController
    private var syncingModeUi = false

    // Presentation containers toggled by Simple / Advanced mode (display only)
    private val advancedOnlyViews = ArrayList<View>()

    // Live workspace views (Phase 4C Simple hero + Advanced RF instrumentation)
    private lateinit var liveFreqReadout: TextView
    private lateinit var liveFreqSubtitle: TextView
    private lateinit var liveRfStateBadge: TextView
    private lateinit var liveTimerReadout: TextView
    private lateinit var liveRecordingStatus: TextView
    private lateinit var liveModeSbBtn: MaterialButton
    private lateinit var liveModeVprBtn: MaterialButton
    private lateinit var primaryCircleBtn: PrimaryCircleButton
    private lateinit var primaryControlHelper: TextView
    private lateinit var compactRxAPower: TextView
    private lateinit var compactRxBPower: TextView
    private lateinit var liveEssentialStatus: TextView
    private lateinit var liveBanner: TextView
    private lateinit var liveRxAStatus: TextView
    private lateinit var liveRxBStatus: TextView
    private lateinit var advRxACardBody: TextView
    private lateinit var advRxBCardBody: TextView
    private lateinit var advComparisonBadge: TextView
    private lateinit var advComparisonBody: TextView
    private lateinit var rfChartView: RollingRfChartView
    private lateinit var advObsToggleBtn: MaterialButton
    private lateinit var advObsDetailView: TextView
    private lateinit var liveDiagView: TextView
    // Phase 4D Audio Monitoring routing controls (visible in Simple & Advanced)
    private lateinit var audioModeBadge: TextView
    private lateinit var audioModeSummary: TextView
    private lateinit var audioChannelMap: TextView
    private lateinit var audioOutputDeviceView: TextView
    private lateinit var audioStereoTipView: TextView
    private lateinit var audioVolumeLabel: TextView
    private lateinit var audioVolumeSeek: SeekBar
    private lateinit var audioModeButtons: Map<AudioListeningMode, MaterialButton>
    private lateinit var audioAdvTelemetryView: TextView
    private var audioDeviceCallbackReg: Pair<AudioManager, AudioDeviceCallback>? = null
    // Phase 4E Operator Event Marker (MARK EVENT) controls (visible in Simple & Advanced)
    private lateinit var markEventBadge: TextView
    private lateinit var markEventBtn: MaterialButton
    private lateinit var markEventLastSummary: TextView
    private lateinit var markAnnotateLatestBtn: MaterialButton
    private lateinit var markViewEventsBtn: MaterialButton
    private lateinit var stopBtn: MaterialButton
    private lateinit var sbStart: Button
    private lateinit var startInv: Button
    private var selectedLiveMode: LiveAcquisitionMode = LiveAcquisitionMode.SB_DS1
    private var rfObsExpanded: Boolean = false
    private val uiClockHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private val idleClockTick = object : Runnable {
        override fun run() {
            if (!SessionHub.busy) {
                SessionHub.refreshBaselineIfExpired()
                render()
            } else {
                renderLiveOnly(recordTiming = false)
            }
            uiClockHandler.postDelayed(this, IDLE_CLOCK_REFRESH_MS)
        }
    }

    // Baseline workspace views (Phase 4F Baseline Lab + Phase 4F.3 Extended BES)
    private lateinit var setupLabel: EditText
    private lateinit var besNotifStatusView: TextView
    private lateinit var startBes: Button
    private lateinit var besConfigPanel: BesConfigPanel
    private lateinit var liveBesCard: View
    private lateinit var liveBesHeadline: TextView
    private lateinit var liveBesSimpleBody: TextView
    private lateinit var liveBesAdvBody: TextView
    private lateinit var liveBesStopBtn: MaterialButton
    private lateinit var candidateCard: MaterialCardView
    private lateinit var activateCand: Button
    private lateinit var rejectCand: Button
    private lateinit var baselineSummaryView: TextView
    private lateinit var baselineOpBanner: TextView
    private lateinit var baselineOverviewBadge: TextView
    private lateinit var baselineOverviewBody: TextView
    private lateinit var baselineToggleShaBtn: MaterialButton
    private lateinit var baselineShaDetailView: TextView
    private lateinit var baselineOccFilterBtns: Map<ChannelOccupancyFilter, MaterialButton>
    private lateinit var baselineCovFilterBtns: Map<ChannelCoverageFilter, MaterialButton>
    private lateinit var baselineStripCountView: TextView
    private lateinit var baselineOccupancyStrip: BaselineOccupancyStripView
    private lateinit var baselinePrevChBtn: MaterialButton
    private lateinit var baselineStepLabel: TextView
    private lateinit var baselineNextChBtn: MaterialButton
    private lateinit var baselineChannelBadge: TextView
    private lateinit var baselineChannelHeaderView: TextView
    private lateinit var baselineQuantileView: ChannelQuantileView
    private lateinit var baselineRxAChannelBody: TextView
    private lateinit var baselineRxBChannelBody: TextView
    private lateinit var baselineDiffVadBody: TextView
    private lateinit var baselineHistoryListBox: LinearLayout
    private lateinit var baselineToggleEventsBtn: MaterialButton
    private lateinit var baselineEventsLogView: TextView
    private var baselineOccFilter: ChannelOccupancyFilter = ChannelOccupancyFilter.ALL
    private var baselineCovFilter: ChannelCoverageFilter = ChannelCoverageFilter.ALL
    private var baselineSelectedHz: Int? = null
    private var baselineShaExpanded: Boolean = false
    private var baselineEventsExpanded: Boolean = false
    private var lastBaselineLabSignature: String? = null
    private var cachedBaselineChannelsKey: String? = null
    private var cachedBaselineChannels: List<BaselineChannelInfo> = emptyList()

    // Lab workspace views (Phase 4G placeholder + read-only dual-audio availability)
    private lateinit var labSessionSummaryView: TextView

    // Events workspace views
    private lateinit var eventsSummaryView: TextView
    private lateinit var eventsMarksBadge: TextView
    private lateinit var eventsScopeLatestBtn: MaterialButton
    private lateinit var eventsScopeAllBtn: MaterialButton
    private lateinit var eventsCategoryFilter: Spinner
    private lateinit var eventsLedgerSummary: TextView
    private lateinit var eventsMarksListBox: LinearLayout
    private var eventsScopeAll: Boolean = false
    private var eventsSelectedCategory: OperatorEventCategory? = null
    private var lastEventsRenderSignature: String? = null

    // Setup workspace views (Hardware, Storage, SB-DS1 Config, Legacy/DIAG-W1/Flags/Log)
    private lateinit var permBox: LinearLayout
    private lateinit var hardwareStatusView: TextView
    private lateinit var roleBindingSummaryView: TextView
    private lateinit var assignRolesBtn: MaterialButton
    private lateinit var storageStatusView: TextView
    private lateinit var notifStatusBadge: TextView
    private lateinit var notifStatusBody: TextView
    private lateinit var notifActionBtn: MaterialButton
    private var pendingAfterNotifPrompt: (() -> Unit)? = null
    private val notifPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        markNotificationPermissionRequested()
        val cb = pendingAfterNotifPrompt
        pendingAfterNotifPrompt = null
        if (!granted) {
            SessionHub.report("Notification permission not granted — scientific recording and in-app Stop remain fully available.")
        }
        render()
        cb?.invoke()
    }
    private lateinit var sbPreset: Spinner
    private lateinit var sbStartMhz: EditText
    private lateinit var sbStopMhz: EditText
    private lateinit var sbStepKhz: EditText
    private lateinit var sbDwellMs: EditText
    private lateinit var sbDurationSec: EditText
    private lateinit var sbDirection: RadioGroup
    private lateinit var sbSeed: EditText
    private lateinit var sbGainA: Spinner
    private lateinit var sbGainB: Spinner
    private lateinit var sbExclusions: EditText
    private lateinit var sbStatus: TextView
    private lateinit var sbSetupStartBtn: Button
    private lateinit var modeGroup: RadioGroup
    private lateinit var fixedMhz: EditText
    private lateinit var start: Button
    private lateinit var startM2: Button
    private lateinit var diagVariant: RadioGroup
    private lateinit var diagLabelA: EditText
    private lateinit var diagLabelB: EditText
    private lateinit var diagThermal: RadioGroup
    private lateinit var startDiag: Button
    private lateinit var text: TextView

    private var syncingSbUi = false
    private var sbParseError: String? = null
    private var lastPermSignature: String? = null
    private var lastDiagUpdateMs: Long = 0L

    private val refresh: (UiUpdateKind) -> Unit = { kind ->
        if (kind == UiUpdateKind.LIVE_ONLY) renderLiveOnly() else render()
    }
    private val plan = M1Plan()
    private val cfg3 = DualConfig()
    private val cfg2 = cfg3.base

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Theme.DeltaBox inherits Theme.Material3.Dark.NoActionBar unconditionally, so calling
        // AppCompatDelegate.setDefaultNightMode() here is unnecessary and caused cold-start relaunches.
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_main)

        SessionHub.init(this)

        val shellRoot = findViewById<View>(R.id.shellRoot)
        ViewCompat.setOnApplyWindowInsetsListener(shellRoot) { view, insets ->
            val safe = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout(),
            )
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom)
            insets
        }
        ViewCompat.requestApplyInsets(shellRoot)

        val prefStore = SharedPrefsKeyValueStore(this, ExperienceModeStore.PREFS_NAME)
        val restoredTab = DeltaBoxTab.fromKey(savedInstanceState?.getString(KEY_ACTIVE_TAB))
        shell = ShellNavigationController(ExperienceModeStore(prefStore), initialTab = restoredTab)

        bindHeaderAndNav()
        initOperationalControls()
        buildLiveWorkspace(findViewById(R.id.colLive))
        buildBaselineWorkspace(findViewById(R.id.colBaseline))
        buildLabWorkspace(findViewById(R.id.colLab))
        buildEventsWorkspace(findViewById(R.id.colEvents))
        buildSetupWorkspace(findViewById(R.id.colSetup))

        applySpiritBoxToUi(SessionHub.spiritBoxConfig)
        applyNavigation()
        applyExperienceMode()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString(KEY_ACTIVE_TAB, shell.activeTab.key)
    }

    private fun bindHeaderAndNav() {
        tvAppSubtitle = findViewById(R.id.tvAppSubtitle)
        tvHeaderStatusChip = findViewById(R.id.tvHeaderStatusChip)
        experienceToggle = findViewById(R.id.experienceModeToggle)
        btnSimpleMode = findViewById(R.id.btnSimpleMode)
        btnAdvancedMode = findViewById(R.id.btnAdvancedMode)
        bottomNav = findViewById(R.id.bottomNavigation)
        panes = mapOf(
            DeltaBoxTab.LIVE to findViewById(R.id.paneLive),
            DeltaBoxTab.BASELINE to findViewById(R.id.paneBaseline),
            DeltaBoxTab.LAB to findViewById(R.id.paneLab),
            DeltaBoxTab.EVENTS to findViewById(R.id.paneEvents),
            DeltaBoxTab.SETUP to findViewById(R.id.paneSetup),
        )

        val (vName, vCode) = installedVersionInfo()
        tvAppSubtitle.text = ShellStatusMapper.formatVersionSubtitle(vName, vCode)

        syncingModeUi = true
        experienceToggle.check(if (shell.experienceMode == ExperienceMode.SIMPLE) btnSimpleMode.id else btnAdvancedMode.id)
        syncingModeUi = false

        experienceToggle.addOnButtonCheckedListener { _, checkedId, isChecked ->
            if (!isChecked || syncingModeUi) return@addOnButtonCheckedListener
            val target = when (checkedId) {
                btnSimpleMode.id -> ExperienceMode.SIMPLE
                btnAdvancedMode.id -> ExperienceMode.ADVANCED
                else -> return@addOnButtonCheckedListener
            }
            if (shell.setExperienceMode(target)) {
                applyExperienceMode()
            }
        }

        bottomNav.selectedItemId = tabToMenuId(shell.activeTab)
        bottomNav.setOnItemSelectedListener { item ->
            val next = menuIdToTab(item.itemId)
            if (shell.selectTab(next)) {
                applyNavigation()
            }
            true
        }
    }

    private fun installedVersionInfo(): Pair<String, Long> = runCatching {
        val pi = if (Build.VERSION.SDK_INT >= 33) {
            packageManager.getPackageInfo(packageName, PackageManager.PackageInfoFlags.of(0))
        } else {
            @Suppress("DEPRECATION")
            packageManager.getPackageInfo(packageName, 0)
        }
        val code = if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode else @Suppress("DEPRECATION") pi.versionCode.toLong()
        (pi.versionName ?: BuildConfig.VERSION_NAME) to code
    }.getOrElse { BuildConfig.VERSION_NAME to BuildConfig.VERSION_CODE.toLong() }

    private fun tabToMenuId(tab: DeltaBoxTab): Int = when (tab) {
        DeltaBoxTab.LIVE -> R.id.nav_live
        DeltaBoxTab.BASELINE -> R.id.nav_baseline
        DeltaBoxTab.LAB -> R.id.nav_lab
        DeltaBoxTab.EVENTS -> R.id.nav_events
        DeltaBoxTab.SETUP -> R.id.nav_setup
    }

    private fun menuIdToTab(id: Int): DeltaBoxTab = when (id) {
        R.id.nav_live -> DeltaBoxTab.LIVE
        R.id.nav_baseline -> DeltaBoxTab.BASELINE
        R.id.nav_lab -> DeltaBoxTab.LAB
        R.id.nav_events -> DeltaBoxTab.EVENTS
        R.id.nav_setup -> DeltaBoxTab.SETUP
        else -> DeltaBoxTab.LIVE
    }

    private fun applyNavigation() {
        val active = shell.activeTab
        panes.forEach { (tab, view) ->
            view.visibility = if (tab == active) View.VISIBLE else View.GONE
        }
        if (::liveFreqReadout.isInitialized) {
            if (active == DeltaBoxTab.BASELINE || active == DeltaBoxTab.LIVE || active == DeltaBoxTab.SETUP || active == DeltaBoxTab.EVENTS) {
                SessionHub.refreshBaselineIfExpired()
                render()
            }
        }
    }

    private fun applyExperienceMode() {
        val adv = shell.isAdvanced
        val vis = if (adv) View.VISIBLE else View.GONE
        advancedOnlyViews.forEach { it.visibility = vis }
        styleToggleButton(btnSimpleMode, selected = !adv)
        styleToggleButton(btnAdvancedMode, selected = adv)
        if (adv && ::liveFreqReadout.isInitialized) {
            lastDiagUpdateMs = 0L
            renderLiveOnly(recordTiming = false)
        }
    }

    private fun styleToggleButton(btn: MaterialButton, selected: Boolean) {
        btn.backgroundTintList = ColorStateList.valueOf(if (selected) DeltaBoxTokens.BRAND else DeltaBoxTokens.PANEL)
        btn.setTextColor(if (selected) DeltaBoxTokens.ON_BRAND else DeltaBoxTokens.TEXT_DIM)
    }

    private fun initOperationalControls() {
        permBox = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        liveFreqReadout = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            setTextColor(DeltaBoxTokens.TEXT)
            textSize = 28f
            gravity = android.view.Gravity.CENTER_HORIZONTAL
            setTypeface(typeface, android.graphics.Typeface.BOLD)
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            text = "IDLE"
        }
        liveFreqSubtitle = TextView(this).apply {
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            textSize = 12f
            gravity = android.view.Gravity.CENTER_HORIZONTAL
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            text = "Ready — no active frequency"
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 2) }
        }
        liveRfStateBadge = DeltaBoxChrome.statusPill(this, "IDLE", StatusTone.MUTED).apply {
            gravity = android.view.Gravity.CENTER
            maxLines = 1
            minWidth = DeltaBoxChrome.dp(this@MainActivity, 108)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                gravity = android.view.Gravity.CENTER_HORIZONTAL
                topMargin = DeltaBoxChrome.dp(this@MainActivity, 6)
            }
        }
        liveTimerReadout = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            setTextColor(DeltaBoxTokens.BRAND)
            textSize = 22f
            gravity = android.view.Gravity.CENTER_HORIZONTAL
            setTypeface(typeface, android.graphics.Typeface.BOLD)
            maxLines = 1
            text = "00:00"
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
        }
        liveRecordingStatus = TextView(this).apply {
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            textSize = 12f
            gravity = android.view.Gravity.CENTER_HORIZONTAL
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            text = "Idle — not recording"
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 2) }
        }
        liveModeSbBtn = DeltaBoxChrome.secondaryButton(this, "SB-DS1 Sweep", topMarginDp = 0) {
            selectedLiveMode = LiveAcquisitionMode.SB_DS1
            render()
        }.apply {
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 40)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = DeltaBoxChrome.dp(this@MainActivity, 6)
            }
        }
        liveModeVprBtn = DeltaBoxChrome.secondaryButton(this, "VPR 60s", topMarginDp = 0) {
            selectedLiveMode = LiveAcquisitionMode.VPR
            render()
        }.apply {
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 40)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        primaryCircleBtn = PrimaryCircleButton(this).apply {
            setOnClickListener { onPrimaryCircleTapped() }
        }
        primaryControlHelper = TextView(this).apply {
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            textSize = 12f
            gravity = android.view.Gravity.CENTER_HORIZONTAL
            text = ""
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
        }
        compactRxAPower = DeltaBoxChrome.insetMono(this, sizeSp = 12f, selectable = false, topMarginDp = 0).apply {
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = DeltaBoxChrome.dp(this@MainActivity, 6)
            }
            setLines(3)
            maxLines = 3
            text = "RX-A • IDLE\n-- dBFS\nIDLE"
        }
        compactRxBPower = DeltaBoxChrome.insetMono(this, sizeSp = 12f, selectable = false, topMarginDp = 0).apply {
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            setLines(3)
            maxLines = 3
            text = "RX-B • IDLE\n-- dBFS\nIDLE"
        }
        liveEssentialStatus = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, selectable = false, topMarginDp = 8)
        liveBanner = DeltaBoxChrome.insetMono(this, sizeSp = 12.5f)
        liveRxAStatus = DeltaBoxChrome.bodyText(this, "RX-A / D1: awaiting USB scan", topMarginDp = 6)
        liveRxBStatus = DeltaBoxChrome.bodyText(this, "RX-B / D3: awaiting USB scan", topMarginDp = 6)
        advRxACardBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f, selectable = false, topMarginDp = 8).apply {
            minLines = 4
        }
        advRxBCardBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f, selectable = false, topMarginDp = 8).apply {
            minLines = 4
        }
        advComparisonBadge = DeltaBoxChrome.statusPill(this, "IDLE", StatusTone.MUTED).apply {
            gravity = android.view.Gravity.CENTER
            maxLines = 1
            minWidth = DeltaBoxChrome.dp(this@MainActivity, 120)
        }
        advComparisonBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f, selectable = false, topMarginDp = 8)
        rfChartView = RollingRfChartView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
            bind(SessionHub.rfHistory)
        }
        advObsDetailView = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, topMarginDp = 8).apply {
            visibility = View.GONE
        }
        advObsToggleBtn = DeltaBoxChrome.secondaryButton(this, "Show RF Observation Details", topMarginDp = 8) {
            rfObsExpanded = !rfObsExpanded
            advObsDetailView.visibility = if (rfObsExpanded) View.VISIBLE else View.GONE
            advObsToggleBtn.text = if (rfObsExpanded) "Hide RF Observation Details" else "Show RF Observation Details"
            if (rfObsExpanded) renderLiveOnly(recordTiming = false)
        }
        liveDiagView = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f)
        audioModeBadge = DeltaBoxChrome.statusPill(this, SessionHub.listeningMode.badgeLabel, StatusTone.BRAND)
        audioModeSummary = DeltaBoxChrome.bodyText(this, "", topMarginDp = 8).apply {
            setTypeface(null, android.graphics.Typeface.BOLD)
        }
        audioChannelMap = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            setTextColor(DeltaBoxTokens.TEXT)
            textSize = 12f
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 2) }
        }
        audioOutputDeviceView = DeltaBoxChrome.bodyText(this, "", dim = true, topMarginDp = 4)
        audioStereoTipView = DeltaBoxChrome.bodyText(this, "", topMarginDp = 4).apply {
            setTextColor(DeltaBoxTokens.WARN)
            textSize = 12f
            visibility = View.GONE
        }
        fun modeSelectorBtn(m: AudioListeningMode, endMarginDp: Int): MaterialButton =
            DeltaBoxChrome.secondaryButton(this, m.shortLabel, topMarginDp = 0) {
                SessionHub.setListeningMode(m)
            }.apply {
                minHeight = DeltaBoxChrome.dp(this@MainActivity, 46)
                textSize = 13f
                setTypeface(null, android.graphics.Typeface.BOLD)
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = DeltaBoxChrome.dp(this@MainActivity, endMarginDp)
                }
            }
        audioModeButtons = linkedMapOf(
            AudioListeningMode.RX_A_ONLY to modeSelectorBtn(AudioListeningMode.RX_A_ONLY, endMarginDp = 6),
            AudioListeningMode.RX_B_ONLY to modeSelectorBtn(AudioListeningMode.RX_B_ONLY, endMarginDp = 0),
            AudioListeningMode.COMPARATIVE_STEREO to modeSelectorBtn(AudioListeningMode.COMPARATIVE_STEREO, endMarginDp = 6),
            AudioListeningMode.SILENT to modeSelectorBtn(AudioListeningMode.SILENT, endMarginDp = 0),
        )
        audioVolumeLabel = DeltaBoxChrome.overline(this, "Monitoring Volume", topMarginDp = 10)
        audioVolumeSeek = SeekBar(this).apply {
            max = 100
            progress = Math.round(SessionHub.volume * 100f)
            progressTintList = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
            thumbTintList = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(s: SeekBar, p: Int, fromUser: Boolean) {
                    if (fromUser) {
                        SessionHub.volume = p / 100f
                        updateAudioMonitoringUi()
                    }
                }
                override fun onStartTrackingTouch(s: SeekBar) {}
                override fun onStopTrackingTouch(s: SeekBar) {}
            })
        }
        audioAdvTelemetryView = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, selectable = false, topMarginDp = 8)
        markEventBadge = DeltaBoxChrome.statusPill(this, "IDLE", StatusTone.MUTED)
        markEventBtn = MaterialButton(this).apply {
            text = "MARK EVENT"
            contentDescription = "Mark operator event timestamp"
            isAllCaps = true
            textSize = 16f
            setTypeface(null, android.graphics.Typeface.BOLD)
            letterSpacing = 0.08f
            cornerRadius = DeltaBoxChrome.dp(this@MainActivity, 16)
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 64)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 10) }
            setOnClickListener {
                SessionHub.markOperatorEvent()
            }
        }
        markEventLastSummary = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, selectable = false, topMarginDp = 8).apply {
            text = "Start an acquisition to record timestamped operator marks."
        }
        markAnnotateLatestBtn = DeltaBoxChrome.secondaryButton(this, "Add Note / Category to Latest Mark…", topMarginDp = 8) {
            val target = SessionHub.lastMarkedEvent ?: SessionHub.eventLedger?.latestEvent()
            if (target != null) showEditMarkDialog(target)
        }.apply { visibility = View.GONE }
        markViewEventsBtn = DeltaBoxChrome.secondaryButton(this, "Open Marked Events…", topMarginDp = 6) {
            bottomNav.selectedItemId = tabToMenuId(DeltaBoxTab.EVENTS)
        }
        stopBtn = DeltaBoxChrome.dangerButton(this, "Stop session") { confirmStopSession() }

        val presets = SweepPreset.entries
        val gains = SpiritBoxLimits.SUPPORTED_GAINS_TENTH_DB
        val gainLabels = gains.map { SpiritBoxLimits.formatGain(it) }

        fun sbNumField(hint: String, decimal: Boolean = false): EditText = DeltaBoxChrome.styledEditText(
            this,
            hint,
            android.text.InputType.TYPE_CLASS_NUMBER or (if (decimal) android.text.InputType.TYPE_NUMBER_FLAG_DECIMAL else 0),
        ).apply {
            addTextChangedListener(object : android.text.TextWatcher {
                override fun afterTextChanged(e: android.text.Editable?) { if (!syncingSbUi) onSpiritBoxFieldEdited() }
                override fun beforeTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
                override fun onTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
            })
        }

        sbPreset = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, presets.map { it.label })
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(p: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                    if (syncingSbUi) return
                    val chosen = presets[pos]
                    if (chosen != SweepPreset.CUSTOM) {
                        val cur = SessionHub.spiritBoxConfig
                        val next = SpiritBoxConfig.forPreset(
                            chosen, seed = cur.seed, durationSec = cur.durationSec,
                            gainA = cur.gainTenthDbA, gainB = cur.gainTenthDbB,
                            exclusionsHz = cur.normalizedExclusionsHz, setupLabel = SessionHub.setupLabel,
                        )
                        SessionHub.updateSpiritBoxConfig(next)
                        applySpiritBoxToUi(next)
                    } else {
                        SessionHub.updateSpiritBoxConfig(SessionHub.spiritBoxConfig.copy(preset = SweepPreset.CUSTOM))
                    }
                    render()
                }
                override fun onNothingSelected(p: AdapterView<*>?) {}
            }
        }
        sbStartMhz = sbNumField("Start MHz (e.g. 88.1)", decimal = true)
        sbStopMhz = sbNumField("Stop MHz (e.g. 107.9)", decimal = true)
        sbStepKhz = sbNumField("Step kHz (10..1000, e.g. 200)")
        sbDwellMs = sbNumField("Dwell ms (${SpiritBoxLimits.MIN_DWELL_MS}..${SpiritBoxLimits.MAX_DWELL_MS}; 200 validated)")
        sbDurationSec = sbNumField("Duration s (${SpiritBoxLimits.MIN_DURATION_SEC}..${SpiritBoxLimits.MAX_DURATION_SEC})")
        sbDirection = RadioGroup(this).apply {
            orientation = LinearLayout.HORIZONTAL
            SweepDirection.entries.forEachIndexed { i, d ->
                addView(RadioButton(this@MainActivity).apply {
                    id = 4000 + i; text = d.label; setTextColor(DeltaBoxTokens.TEXT)
                })
            }
            setOnCheckedChangeListener { _, _ -> if (!syncingSbUi) onSpiritBoxFieldEdited() }
        }
        sbSeed = sbNumField("Random seed (integer, e.g. 1)")
        fun gainSpinner(): Spinner = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, gainLabels)
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(p: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                    if (!syncingSbUi) onSpiritBoxFieldEdited()
                }
                override fun onNothingSelected(p: AdapterView<*>?) {}
            }
        }
        sbGainA = gainSpinner()
        sbGainB = gainSpinner()
        sbExclusions = DeltaBoxChrome.styledEditText(
            this,
            "Excluded MHz (optional, e.g. 99.1, 104.7 or 95.1-95.5/0.2)",
        ).apply {
            addTextChangedListener(object : android.text.TextWatcher {
                override fun afterTextChanged(e: android.text.Editable?) { if (!syncingSbUi) onSpiritBoxFieldEdited() }
                override fun beforeTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
                override fun onTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
            })
        }
        sbStatus = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        sbStart = DeltaBoxChrome.primaryButton(this, "Start configurable spirit-box sweep (SB-DS1)…") { confirmStartSpiritBox() }
        sbSetupStartBtn = DeltaBoxChrome.primaryButton(this, "Start configurable spirit-box sweep (SB-DS1)…") { confirmStartSpiritBox() }

        setupLabel = DeltaBoxChrome.styledEditText(
            this,
            "Setup label (required): antennas, placement, cables",
        ).apply {
            setText(SessionHub.setupLabel)
            addTextChangedListener(object : android.text.TextWatcher {
                override fun afterTextChanged(e: android.text.Editable?) {
                    SessionHub.declareSetupLabel(e?.toString().orEmpty()); render()
                }
                override fun beforeTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
                override fun onTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
            })
        }
        besNotifStatusView = DeltaBoxChrome.bodyText(this, "", dim = true, topMarginDp = 6)
        startBes = DeltaBoxChrome.primaryButton(this, "Run baseline scan (BES, 00:03:00 • 200 ms • Silent)…") {
            promptNotificationBeforeBesStart { confirmM4("m4bes") }
        }
        besConfigPanel = BesConfigPanel(this, SessionHub.besConfig) { nextCfg ->
            SessionHub.updateBesConfig(nextCfg)
            render()
        }
        liveBesHeadline = DeltaBoxChrome.statusPill(this, "BES RUNNING", StatusTone.OK)
        liveBesSimpleBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f, topMarginDp = 6)
        liveBesAdvBody = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, topMarginDp = 6)
        liveBesStopBtn = DeltaBoxChrome.dangerButton(this, "Stop BES safely…", topMarginDp = 8) { confirmStopSession() }
        startInv = DeltaBoxChrome.secondaryButton(this, "Start investigation (VPR, 60 s)…") { confirmM4("m4inv") }
        activateCand = DeltaBoxChrome.primaryButton(this, "Activate candidate baseline…") { confirmActivateCandidate() }
        rejectCand = DeltaBoxChrome.secondaryButton(this, "Reject candidate baseline…") { confirmRejectCandidate() }
        baselineSummaryView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        baselineOpBanner = TextView(this).apply {
            textSize = 12f
            setTextColor(DeltaBoxTokens.TEXT)
            background = DeltaBoxChrome.roundedRect(DeltaBoxTokens.MUTED, DeltaBoxChrome.dp(this@MainActivity, 10).toFloat(), DeltaBoxTokens.DIVIDER, DeltaBoxChrome.dp(this@MainActivity, 1))
            val p = DeltaBoxChrome.dp(this@MainActivity, 10)
            setPadding(p, p, p, p)
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
        }
        baselineOverviewBadge = DeltaBoxChrome.statusPill(this, "LOADING", StatusTone.MUTED)
        baselineOverviewBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        baselineToggleShaBtn = DeltaBoxChrome.secondaryButton(this, "Show Full SHA-256 & Provenance") {
            baselineShaExpanded = !baselineShaExpanded
            renderBaselineLab(force = true)
        }
        baselineShaDetailView = DeltaBoxChrome.insetMono(this, sizeSp = 11f).apply {
            visibility = View.GONE
        }
        baselineOccFilterBtns = ChannelOccupancyFilter.entries.associateWith { f ->
            DeltaBoxChrome.secondaryButton(this, f.label) {
                if (baselineOccFilter != f) {
                    baselineOccFilter = f
                    renderBaselineLab(force = true)
                }
            }.apply {
                textSize = 11f
                minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 36)
                minHeight = DeltaBoxChrome.dp(this@MainActivity, 36)
                val lp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                lp.marginEnd = DeltaBoxChrome.dp(this@MainActivity, 4)
                layoutParams = lp
                setPadding(DeltaBoxChrome.dp(this@MainActivity, 4), 0, DeltaBoxChrome.dp(this@MainActivity, 4), 0)
            }
        }
        baselineCovFilterBtns = ChannelCoverageFilter.entries.associateWith { f ->
            DeltaBoxChrome.secondaryButton(this, f.label) {
                if (baselineCovFilter != f) {
                    baselineCovFilter = f
                    renderBaselineLab(force = true)
                }
            }.apply {
                textSize = 11f
                minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 36)
                minHeight = DeltaBoxChrome.dp(this@MainActivity, 36)
                val lp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                lp.marginEnd = DeltaBoxChrome.dp(this@MainActivity, 4)
                layoutParams = lp
                setPadding(DeltaBoxChrome.dp(this@MainActivity, 4), 0, DeltaBoxChrome.dp(this@MainActivity, 4), 0)
            }
        }
        baselineStripCountView = TextView(this).apply {
            textSize = 11.5f
            setTextColor(DeltaBoxTokens.TEXT_DIM)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
        }
        baselineOccupancyStrip = BaselineOccupancyStripView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                DeltaBoxChrome.dp(this@MainActivity, 156),
            ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
            setOnChannelSelectedListener { hz ->
                baselineSelectedHz = hz
                renderBaselineLab(force = true)
            }
        }
        baselinePrevChBtn = DeltaBoxChrome.secondaryButton(this, "◀ Prev", topMarginDp = 0) {
            stepBaselineChannel(-1)
        }.apply {
            textSize = 12f
            maxLines = 1
            isSingleLine = true
            ellipsize = android.text.TextUtils.TruncateAt.END
            minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 44)
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 44)
            minimumWidth = DeltaBoxChrome.dp(this@MainActivity, 84)
            minWidth = DeltaBoxChrome.dp(this@MainActivity, 84)
            val hPad = DeltaBoxChrome.dp(this@MainActivity, 12)
            setPadding(hPad, 0, hPad, 0)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { marginEnd = DeltaBoxChrome.dp(this@MainActivity, 8) }
        }
        baselineStepLabel = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            textSize = 12f
            setTextColor(DeltaBoxTokens.TEXT)
            gravity = android.view.Gravity.CENTER
            maxLines = 2
            ellipsize = android.text.TextUtils.TruncateAt.END
            val hPad = DeltaBoxChrome.dp(this@MainActivity, 4)
            setPadding(hPad, 0, hPad, 0)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        baselineNextChBtn = DeltaBoxChrome.secondaryButton(this, "Next ▶", topMarginDp = 0) {
            stepBaselineChannel(+1)
        }.apply {
            textSize = 12f
            maxLines = 1
            isSingleLine = true
            ellipsize = android.text.TextUtils.TruncateAt.END
            minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 44)
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 44)
            minimumWidth = DeltaBoxChrome.dp(this@MainActivity, 84)
            minWidth = DeltaBoxChrome.dp(this@MainActivity, 84)
            val hPad = DeltaBoxChrome.dp(this@MainActivity, 12)
            setPadding(hPad, 0, hPad, 0)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { marginStart = DeltaBoxChrome.dp(this@MainActivity, 8) }
        }
        baselineChannelBadge = DeltaBoxChrome.statusPill(this, "NO CHANNEL", StatusTone.MUTED)
        baselineChannelHeaderView = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            textSize = 12.5f
            setTextColor(DeltaBoxTokens.TEXT)
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                topMargin = DeltaBoxChrome.dp(this@MainActivity, 6)
                bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6)
            }
        }
        baselineQuantileView = ChannelQuantileView(this).apply {
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                DeltaBoxChrome.dp(this@MainActivity, 84),
            ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
        }
        baselineRxAChannelBody = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f)
        baselineRxBChannelBody = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f)
        baselineDiffVadBody = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f)
        baselineHistoryListBox = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        baselineToggleEventsBtn = DeltaBoxChrome.secondaryButton(this, "Show Registry Audit Event Log") {
            baselineEventsExpanded = !baselineEventsExpanded
            renderBaselineLab(force = true)
        }
        baselineEventsLogView = DeltaBoxChrome.insetMono(this, sizeSp = 11f).apply {
            visibility = View.GONE
        }
        eventsSummaryView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        eventsMarksBadge = DeltaBoxChrome.statusPill(this, "0 MARKS", StatusTone.MUTED)
        eventsScopeLatestBtn = DeltaBoxChrome.secondaryButton(this, "Latest Session", topMarginDp = 0) {
            eventsScopeAll = false
            updateEventsMarksUi(force = true)
        }.apply {
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 42)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = DeltaBoxChrome.dp(this@MainActivity, 6)
            }
        }
        eventsScopeAllBtn = DeltaBoxChrome.secondaryButton(this, "All Sessions", topMarginDp = 0) {
            eventsScopeAll = true
            updateEventsMarksUi(force = true)
        }.apply {
            minHeight = DeltaBoxChrome.dp(this@MainActivity, 42)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val categoryFilterLabels = listOf("All Categories") + OperatorEventCategory.entries.map { it.label }
        eventsCategoryFilter = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, categoryFilterLabels)
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(p: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                    eventsSelectedCategory = if (pos <= 0) null else OperatorEventCategory.entries[pos - 1]
                    updateEventsMarksUi(force = true)
                }
                override fun onNothingSelected(p: AdapterView<*>?) {}
            }
        }
        eventsLedgerSummary = DeltaBoxChrome.bodyText(this, "No operator marks recorded yet.", dim = true, topMarginDp = 6)
        eventsMarksListBox = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
        }
        labSessionSummaryView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        hardwareStatusView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        roleBindingSummaryView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        assignRolesBtn = DeltaBoxChrome.secondaryButton(this, "Assign / Reassign Receiver Roles…") { confirmAssignRoles() }
        storageStatusView = DeltaBoxChrome.insetMono(this, sizeSp = 12f)
        notifStatusBadge = DeltaBoxChrome.statusPill(this, "CHECKING", StatusTone.MUTED)
        notifStatusBody = DeltaBoxChrome.insetMono(this, sizeSp = 12f, topMarginDp = 6)
        notifActionBtn = DeltaBoxChrome.secondaryButton(this, "Enable Notifications…", topMarginDp = 8) {
            val snap = evaluateNotificationStatus()
            if (snap.openSystemSettings) {
                openAppNotificationSettings()
            } else {
                showNotificationRationaleDialog(
                    positiveLabel = "Allow Notifications",
                    negativeLabel = "Not Now",
                    onContinue = null,
                )
            }
        }
        text = DeltaBoxChrome.insetMono(this, sizeSp = 11.5f)

        fun button(label: String, f: () -> Unit) = DeltaBoxChrome.secondaryButton(this, label, onClick = f)
        start = button(StartButtons.RAW_STREAM) { confirmStart() }
        startM2 = button(StartButtons.sweep(SessionHub.mode)) { confirmStartM2() }
        modeGroup = RadioGroup(this).apply {
            for (m in OperatingMode.entries) addView(RadioButton(this@MainActivity).apply {
                id = 1000 + m.ordinal
                text = (if (m == OperatingMode.SYNCHRONISED_DUAL_SWEEP) "Mode 1 (primary): " else "Mode 2: ") + m.label
                setTextColor(DeltaBoxTokens.TEXT)
            })
            check(1000 + SessionHub.mode.ordinal)
            setOnCheckedChangeListener { _, id -> SessionHub.mode = OperatingMode.entries[id - 1000]; render() }
        }
        fixedMhz = DeltaBoxChrome.styledEditText(
            this,
            "RX-B fixed frequency, MHz (Mode 2)",
            android.text.InputType.TYPE_CLASS_NUMBER or android.text.InputType.TYPE_NUMBER_FLAG_DECIMAL,
        ).apply {
            setText("%.3f".format(SessionHub.fixedMonitorHz / 1e6))
            addTextChangedListener(object : android.text.TextWatcher {
                override fun afterTextChanged(e: android.text.Editable?) {
                    e?.toString()?.toDoubleOrNull()?.let { SessionHub.fixedMonitorHz = Math.round(it * 1e6).toInt() }; render()
                }
                override fun beforeTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
                override fun onTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
            })
        }

        val dw = org.deltabox.android.diag.DiagW1Protocol
        diagVariant = RadioGroup(this).apply {
            dw.VARIANTS.values.forEachIndexed { i, v ->
                addView(RadioButton(this@MainActivity).apply {
                    id = 2000 + i
                    text = "${v.id} (${v.streamMs / 1000} s): ${v.purpose}"
                    setTextColor(DeltaBoxTokens.TEXT)
                })
            }
            check(2000)
            setOnCheckedChangeListener { _, _ -> render() }
        }
        fun diagField(hint: String) = DeltaBoxChrome.styledEditText(this, hint).apply {
            addTextChangedListener(object : android.text.TextWatcher {
                override fun afterTextChanged(e: android.text.Editable?) { render() }
                override fun beforeTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
                override fun onTextChanged(c: CharSequence?, a: Int, b: Int, d: Int) {}
            })
        }
        diagLabelA = diagField("Physical label of dongle at RX-A USB position")
        diagLabelB = diagField("Physical label of dongle at RX-B USB position")
        diagThermal = RadioGroup(this).apply {
            orientation = LinearLayout.HORIZONTAL
            dw.THERMAL.forEachIndexed { i, t ->
                addView(RadioButton(this@MainActivity).apply {
                    id = 3000 + i; text = t; setTextColor(DeltaBoxTokens.TEXT)
                })
            }
            check(3000 + dw.THERMAL.indexOf("UNSPECIFIED"))
            setOnCheckedChangeListener { _, _ -> render() }
        }
        startDiag = DeltaBoxChrome.secondaryButton(this, "DIAG-W1 diagnostic run…") { confirmDiag() }
    }

    private fun buildLiveWorkspace(root: LinearLayout) {
        root.addView(DeltaBoxChrome.sectionHeader(this, "Live Investigation", "Dual-receiver RF instrumentation & monitoring"))

        // Primary live session hero card (Simple & Advanced — Aural Umbra-inspired circular primary control)
        root.addView(DeltaBoxChrome.card(this, "Live Session Control", "Independent 32 kHz PCM recording on RX-A and RX-B") {
            val modeRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8); bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(liveModeSbBtn)
                addView(liveModeVprBtn)
            }
            addView(modeRow)
            addView(liveFreqReadout)
            addView(liveFreqSubtitle)
            addView(liveRfStateBadge)
            addView(liveTimerReadout)
            addView(liveRecordingStatus)
            addView(primaryCircleBtn)
            addView(primaryControlHelper)

            val compactRxRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
                addView(compactRxAPower)
                addView(compactRxBPower)
            }
            addView(compactRxRow)
            addView(liveEssentialStatus)

            val configShortcut = DeltaBoxChrome.secondaryButton(this@MainActivity, "Sweep & Hardware Setup…", topMarginDp = 8) {
                bottomNav.selectedItemId = tabToMenuId(DeltaBoxTab.SETUP)
            }
            addView(configShortcut)

            // Advanced direct launch & explicit stop controls preserved
            val advQuickActions = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                addView(DeltaBoxChrome.divider(this@MainActivity))
                addView(liveBanner)
                addView(stopBtn)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Direct Acquisition Controls", topMarginDp = 6))
                addView(sbStart)
                addView(startInv)
            }
            advancedOnlyViews += advQuickActions
            addView(advQuickActions)
        })

        // Phase 4F.3 Live BES Progress Card (visible while a BES scan is actively running; Simple clean, Advanced detailed)
        liveBesCard = DeltaBoxChrome.card(
            this,
            "Active Baseline Scan (BES)",
            "Background & screen-off capable • live progress and protective resource status",
            badgeView = liveBesHeadline,
        ) {
            addView(liveBesSimpleBody)
            advancedOnlyViews += liveBesAdvBody
            addView(liveBesAdvBody)
            addView(liveBesStopBtn)
        }
        liveBesCard.visibility = View.GONE
        root.addView(liveBesCard)

        // Advanced-only: Rolling Dual-Receiver RF Chart (dBFS, bounded 120-sample ring, no gap/frequency interpolation)
        val rfChartCard = DeltaBoxChrome.card(
            this,
            "Rolling Dual-Receiver RF Monitor",
            "Observed monitor power in dBFS • discrete per-slot observations (never interpolated across retunes or frequencies)",
        ) {
            addView(rfChartView)
        }
        advancedOnlyViews += rfChartCard
        root.addView(rfChartCard)

        // Advanced-only: Individual RX-A and RX-B RF Measurement Cards
        val rxACard = DeltaBoxChrome.card(
            this,
            "RX-A Measurement",
            "Reference receiver (D1) • live monitor power in dBFS",
        ) {
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(DeltaBoxChrome.rxBadge(this@MainActivity, true, "RX-A  •  REFERENCE"))
            })
            addView(advRxACardBody)
        }
        advancedOnlyViews += rxACard
        root.addView(rxACard)

        val rxBCard = DeltaBoxChrome.card(
            this,
            "RX-B Measurement",
            "Surveillance receiver (D3) • live monitor power in dBFS",
        ) {
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(DeltaBoxChrome.rxBadge(this@MainActivity, false, "RX-B  •  SURVEILLANCE"))
            })
            addView(advRxBCardBody)
        }
        advancedOnlyViews += rxBCard
        root.addView(rxBCard)

        // Advanced-only: Comparative Power Difference & Shared-Window Validity
        val compCard = DeltaBoxChrome.card(
            this,
            "Cross-Receiver Comparison & Shared Window",
            "Δ(RX-A − RX-B) shown ONLY when both receivers hold valid observations on the same frequency and slot",
        ) {
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(advComparisonBadge)
            })
            addView(advComparisonBody)
        }
        advancedOnlyViews += compCard
        root.addView(compCard)

        // Advanced-only: Collapsible RF Observation Panel (explicit separation from calibrated VPR)
        val obsPanelCard = DeltaBoxChrome.card(
            this,
            "RF Observation Panel",
            "Raw live RF monitor observations (dBFS) — distinct from post-acquisition calibrated VPR analysis",
        ) {
            addView(advObsToggleBtn)
            addView(advObsDetailView)
        }
        advancedOnlyViews += obsPanelCard
        root.addView(obsPanelCard)

        // Receiver identity & health card (identity colors strictly separate from health colors)
        root.addView(DeltaBoxChrome.card(this, "Receiver Identity & Health", "Explicit receiver identities kept separate from health status") {
            val badgeRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(DeltaBoxChrome.rxBadge(this@MainActivity, true, "RX-A  •  D1"))
                addView(View(this@MainActivity).apply {
                    layoutParams = LinearLayout.LayoutParams(DeltaBoxChrome.dp(this@MainActivity, 8), 1)
                })
                addView(DeltaBoxChrome.rxBadge(this@MainActivity, false, "RX-B  •  D3"))
            }
            addView(badgeRow)
            addView(liveRxAStatus)
            addView(liveRxBStatus)
        })

        // Phase 4D Selectable Audio Monitoring card (Simple & Advanced; safe live switching during acquisition)
        root.addView(DeltaBoxChrome.card(
            this,
            "Audio Monitoring",
            "Live listening routing stays independent of recorded RX-A & RX-B evidence",
            badgeView = audioModeBadge,
        ) {
            addView(audioModeSummary)
            addView(audioChannelMap)
            addView(audioOutputDeviceView)
            addView(audioStereoTipView)

            addView(DeltaBoxChrome.overline(this@MainActivity, "Listening Mode (Switchable Live)", topMarginDp = 10))
            val row1 = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
                addView(audioModeButtons.getValue(AudioListeningMode.RX_A_ONLY))
                addView(audioModeButtons.getValue(AudioListeningMode.RX_B_ONLY))
            }
            val row2 = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                addView(audioModeButtons.getValue(AudioListeningMode.COMPARATIVE_STEREO))
                addView(audioModeButtons.getValue(AudioListeningMode.SILENT))
            }
            addView(row1)
            addView(row2)

            addView(audioVolumeLabel)
            addView(audioVolumeSeek)
            addView(DeltaBoxChrome.bodyText(
                this@MainActivity,
                "Both RX-A and RX-B continue independent PCM recording, VAD, and RF processing in every listening mode.",
                dim = true,
                topMarginDp = 6,
            ))
            advancedOnlyViews += audioAdvTelemetryView
            addView(audioAdvTelemetryView)
        })

        // Phase 4E Operator Event Marker (MARK EVENT) — large accessible one-tap timestamping
        root.addView(DeltaBoxChrome.card(
            this,
            "Operator Event Marker (MARK EVENT)",
            "One tap records monotonic timestamp, observed receiver frequencies, and listening mode without interrupting acquisition",
            badgeView = markEventBadge,
        ) {
            addView(markEventBtn)
            addView(markEventLastSummary)
            addView(markAnnotateLatestBtn)
            addView(markViewEventsBtn)
        })

        // Advanced-only live engineering telemetry
        val diagCard = DeltaBoxChrome.card(this, "Live Engineering Telemetry", "Live diagnostics updated at up to 8 Hz (Advanced mode)") {
            addView(liveDiagView)
        }
        advancedOnlyViews += diagCard
        root.addView(diagCard)
    }

    private fun buildBaselineWorkspace(root: LinearLayout) {
        root.addView(DeltaBoxChrome.sectionHeader(this, "Baseline Lab (BES)", "Interactive RF environmental inspection & gate/4 lifecycle"))

        root.addView(baselineOpBanner)

        root.addView(DeltaBoxChrome.card(this, "Extended Baseline Acquisition (BES)", "88.1–107.9 MHz • 200 kHz • configurable timed/continuous duration, dwell & silent monitoring") {
            addView(DeltaBoxChrome.overline(this@MainActivity, "Declared Setup Label (Part of Fingerprint)"))
            addView(setupLabel)
            addView(besConfigPanel.root)
            addView(besNotifStatusView)
            addView(startBes)
        })

        candidateCard = DeltaBoxChrome.card(
            this,
            "Pending Baseline Candidate",
            "Explicit operator approval required before activating for VPR",
            badgeText = "AWAITING REVIEW",
            badgeTone = StatusTone.WARN,
        ) {
            addView(activateCand)
            addView(rejectCand)
        }
        candidateCard.visibility = View.GONE
        root.addView(candidateCard)

        // 1. Authoritative Baseline Overview Card
        root.addView(DeltaBoxChrome.card(
            this,
            "Baseline Overview",
            "Authoritative identity, provenance, freshness, coverage & compatibility",
        ) {
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(baselineOverviewBadge)
            })
            addView(baselineOverviewBody)
            addView(baselineToggleShaBtn)
            addView(baselineShaDetailView)
        })

        // 2. Interactive N-Channel Occupancy Visualization Card
        root.addView(DeltaBoxChrome.card(
            this,
            "Channel Occupancy Strip",
            "Exact frequency-ordered BES model channels — tap or step to inspect",
        ) {
            addView(DeltaBoxChrome.overline(this@MainActivity, "Filter by Occupancy"))
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 4) }
                listOf(
                    ChannelOccupancyFilter.ALL,
                    ChannelOccupancyFilter.OCCUPIED,
                    ChannelOccupancyFilter.QUIET,
                ).forEach { addView(baselineOccFilterBtns.getValue(it)) }
            })
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
                listOf(
                    ChannelOccupancyFilter.UNCERTAIN,
                    ChannelOccupancyFilter.UNSTABLE,
                    ChannelOccupancyFilter.INSUFFICIENT,
                ).forEach { addView(baselineOccFilterBtns.getValue(it)) }
            })
            addView(DeltaBoxChrome.overline(this@MainActivity, "Filter by Coverage Quality"))
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                ChannelCoverageFilter.entries.forEach { addView(baselineCovFilterBtns.getValue(it)) }
            })
            // Accessible text + color legend
            addView(buildOccupancyLegendRow())
            addView(baselineStripCountView)
            addView(baselineOccupancyStrip)
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = android.view.Gravity.CENTER_VERTICAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 4) }
                addView(baselinePrevChBtn)
                addView(baselineStepLabel)
                addView(baselineNextChBtn)
            })
        })

        // 3. Detailed Channel Inspector Card (RX-A ice cyan / RX-B violet / Differential / VAD)
        root.addView(DeltaBoxChrome.card(
            this,
            "Detailed Channel Inspector",
            "Authoritative per-receiver BES measurements (dBFS, dBFS/bin, relative dB)",
        ) {
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                addView(baselineChannelBadge)
            })
            addView(baselineChannelHeaderView)
            addView(baselineQuantileView)

            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                background = DeltaBoxChrome.roundedRect(
                    DeltaBoxTokens.INSET,
                    DeltaBoxChrome.dp(this@MainActivity, 10).toFloat(),
                    DeltaBoxTokens.RX_A,
                    DeltaBoxChrome.dp(this@MainActivity, 1),
                )
                val p = DeltaBoxChrome.dp(this@MainActivity, 8)
                setPadding(p, p, p, p)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(TextView(this@MainActivity).apply {
                    text = "RX-A • REFERENCE RECEIVER"
                    textSize = 11f
                    setTypeface(null, android.graphics.Typeface.BOLD)
                    setTextColor(DeltaBoxTokens.RX_A)
                })
                addView(baselineRxAChannelBody)
            })

            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                background = DeltaBoxChrome.roundedRect(
                    DeltaBoxTokens.INSET,
                    DeltaBoxChrome.dp(this@MainActivity, 10).toFloat(),
                    DeltaBoxTokens.RX_B,
                    DeltaBoxChrome.dp(this@MainActivity, 1),
                )
                val p = DeltaBoxChrome.dp(this@MainActivity, 8)
                setPadding(p, p, p, p)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(TextView(this@MainActivity).apply {
                    text = "RX-B • SURVEILLANCE RECEIVER"
                    textSize = 11f
                    setTypeface(null, android.graphics.Typeface.BOLD)
                    setTextColor(DeltaBoxTokens.RX_B)
                })
                addView(baselineRxBChannelBody)
            })

            addView(DeltaBoxChrome.overline(this@MainActivity, "Differential, Coverage & Authenticated VAD History"))
            addView(baselineDiffVadBody)
        })

        // 4. Baseline History & Lifecycle Audit Card (read-only inspection, zero deletion)
        root.addView(DeltaBoxChrome.card(
            this,
            "Baseline History & Lifecycle",
            "Read-only inspection of active, candidate, superseded, rejected & invalid baselines (never auto-activates)",
        ) {
            addView(baselineHistoryListBox)
            addView(baselineToggleEventsBtn)
            addView(baselineEventsLogView)
        })

        // Advanced-only concise persisted gate/4 text summary
        val legacySummaryCard = DeltaBoxChrome.card(
            this,
            "Active Calibration & Gate/4 Summary",
            "Concise persisted calibration & audio-history diagnostic (Advanced mode)",
        ) {
            addView(baselineSummaryView)
        }
        advancedOnlyViews += legacySummaryCard
        root.addView(legacySummaryCard)
    }

    private fun buildOccupancyLegendRow(): LinearLayout = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 6) }
        val items = listOf(
            "OCC" to BaselineOccupancyStripView.colorForClass("OCCUPIED"),
            "QUIET" to BaselineOccupancyStripView.colorForClass("QUIET"),
            "UNCERT" to BaselineOccupancyStripView.colorForClass("UNCERTAIN"),
            "UNSTAB" to BaselineOccupancyStripView.colorForClass("UNSTABLE"),
            "INSUFF" to BaselineOccupancyStripView.colorForClass("INSUFFICIENT"),
        )
        items.forEach { (label, color) ->
            addView(TextView(this@MainActivity).apply {
                text = "■ $label"
                textSize = 10.5f
                setTextColor(color)
                setTypeface(null, android.graphics.Typeface.BOLD)
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            })
        }
    }

    private fun buildLabWorkspace(root: LinearLayout) {
        root.addView(DeltaBoxChrome.sectionHeader(this, "Playback Laboratory", "Comparative dual-receiver audio review"))

        root.addView(DeltaBoxChrome.placeholderCard(
            this,
            "Dual-Receiver Comparative Playback Engine",
            "PHASE 4G • UNAVAILABLE",
            "Independent RX-A and RX-B waveforms, synchronized playhead, muted retune shading, frequency/slot attribution ribbon, and comparative stereo playback are planned for Phase 4G. No playback engine is active yet.",
        ))

        root.addView(DeltaBoxChrome.card(this, "Last Session Dual-Audio Readiness", "Read-only summary from current app session") {
            addView(labSessionSummaryView)
        })
    }

    private fun buildEventsWorkspace(root: LinearLayout) {
        root.addView(DeltaBoxChrome.sectionHeader(this, "Events & Provenance", "Detector findings, evidence seals, and audit status"))

        root.addView(DeltaBoxChrome.card(this, "Latest Session Analysis & Provenance", "Raw VPR, calibrated VPR, seals, and R1 shadow-only log") {
            addView(eventsSummaryView)
        })

        root.addView(DeltaBoxChrome.card(
            this,
            "Operator Marked Events",
            "Timestamped marks survive finalization (covered by seal.json); post-seal notes keep sealed files immutable",
            badgeView = eventsMarksBadge,
        ) {
            val scopeRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }
                addView(eventsScopeLatestBtn)
                addView(eventsScopeAllBtn)
            }
            addView(scopeRow)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Filter by Category", topMarginDp = 8))
            addView(eventsCategoryFilter)
            addView(eventsLedgerSummary)
            addView(eventsMarksListBox)
        })
    }

    private fun buildSetupWorkspace(root: LinearLayout) {
        root.addView(DeltaBoxChrome.sectionHeader(this, "Setup & Diagnostics", "Hardware, removable storage, sweep config & tools"))

        // Hardware & USB permissions card
        root.addView(DeltaBoxChrome.card(this, "USB Receivers & Role Binding", "Roles bound by verified EEPROM serial; D2 remains retired") {
            addView(DeltaBoxChrome.secondaryButton(this@MainActivity, "Rescan USB") { SessionHub.usb.scan() })
            addView(permBox)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Persistent Role Assignment (RX-A / RX-B)"))
            addView(roleBindingSummaryView)
            addView(assignRolesBtn)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Attached USB Hardware"))
            addView(hardwareStatusView)
        })

        // Removable storage card
        root.addView(DeltaBoxChrome.card(this, "Removable Storage", "Fail-closed removable storage policy; zero internal fallback") {
            addView(DeltaBoxChrome.secondaryButton(this@MainActivity, "Choose removable storage folder (e.g. DeltaBox)…") {
                @Suppress("DEPRECATION")
                startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT_TREE), REQ_TREE)
            })
            addView(DeltaBoxChrome.primaryButton(this@MainActivity, "Verify storage (writes small check file; no receiver)") {
                SessionHub.verifyStorage(plan)
            })
            addView(DeltaBoxChrome.secondaryButton(this@MainActivity, "Use SD card app folder") {
                SessionHub.storage = AndroidStorage.removableAppDirs(this@MainActivity).firstOrNull()
                if (SessionHub.storage == null) SessionHub.report("no removable SD card volume found")
                else { SessionHub.refreshStorageAsync(plan); SessionHub.refreshBaselineHistoryAsync(); render() }
            })
            addView(storageStatusView)
        })

        // Background & Status Notifications card (Android 13+ POST_NOTIFICATIONS)
        root.addView(DeltaBoxChrome.card(
            this,
            "Background & Status Notifications",
            "Live acquisition progress & safe Stop button while backgrounded or screen-off (optional)",
            badgeView = notifStatusBadge,
        ) {
            addView(notifStatusBody)
            addView(notifActionBtn)
        })

        // Standalone Spirit-Box Sweep Configuration (SB-DS1)
        root.addView(DeltaBoxChrome.card(this, "Spirit-Box Sweep Config (SB-DS1)", "Standalone dual-RX sweep; no BES baseline required") {
            addView(DeltaBoxChrome.overline(this@MainActivity, "Sweep Preset"))
            addView(sbPreset)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Session Duration (seconds)"))
            addView(sbDurationSec)

            val advancedSbFields = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                addView(DeltaBoxChrome.overline(this@MainActivity, "Start Frequency (MHz)"))
                addView(sbStartMhz)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Stop Frequency (MHz)"))
                addView(sbStopMhz)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Frequency Step (kHz)"))
                addView(sbStepKhz)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Dwell Time (ms; min ${SpiritBoxLimits.MIN_DWELL_MS}, 200 validated)"))
                addView(sbDwellMs)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Sweep Direction"))
                addView(sbDirection)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Random Seed (used when Randomized)"))
                addView(sbSeed)
                addView(DeltaBoxChrome.overline(this@MainActivity, "RX-A Manual Tuner Gain (R820T)"))
                addView(sbGainA)
                addView(DeltaBoxChrome.overline(this@MainActivity, "RX-B Manual Tuner Gain (R820T)"))
                addView(sbGainB)
                addView(DeltaBoxChrome.overline(this@MainActivity, "Excluded Stations / Frequencies (MHz)"))
                addView(sbExclusions)
            }
            advancedOnlyViews += advancedSbFields
            addView(advancedSbFields)

            addView(sbStatus)
            addView(sbSetupStartBtn)
        })

        // Advanced-only Legacy Modes, DIAG-W1, Experimental Flags & Raw Log
        val legacyCard = DeltaBoxChrome.card(this, "Legacy Modes & DIAG-W1 Diagnostics", "Engineering controls (Advanced mode)") {
            addView(start)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Operating Mode"))
            addView(modeGroup)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Mode 2 Only: RX-B Fixed Frequency (MHz)"))
            addView(fixedMhz)
            addView(startM2)
            addView(DeltaBoxChrome.divider(this@MainActivity))
            addView(DeltaBoxChrome.overline(this@MainActivity, "DIAG-W1 Diagnostic (Phase 010W)"))
            addView(diagVariant)
            addView(diagLabelA)
            addView(diagLabelB)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Thermal Condition"))
            addView(diagThermal)
            addView(startDiag)
            addView(DeltaBoxChrome.divider(this@MainActivity))

            val flags = org.deltabox.android.m5.M5Flags(org.deltabox.android.m5.SharedPrefsFlagStore(this@MainActivity))
            val planner = DeltaBoxChrome.secondaryButton(this@MainActivity, "Open BES planner (PREVIEW ONLY)…") {
                startActivity(Intent(this@MainActivity, ScanPlannerActivity::class.java))
            }.apply {
                visibility = if (flags.enabled(org.deltabox.android.m5.M5Flags.BES_MODES)) View.VISIBLE else View.GONE
            }
            addView(CheckBox(this@MainActivity).apply {
                text = "Experimental: configurable BES planner (PREVIEW ONLY, no acquisition)"
                setTextColor(DeltaBoxTokens.TEXT)
                isChecked = flags.enabled(org.deltabox.android.m5.M5Flags.BES_MODES)
                setOnCheckedChangeListener { _, on ->
                    flags.set(org.deltabox.android.m5.M5Flags.BES_MODES, on)
                    planner.visibility = if (on) View.VISIBLE else View.GONE
                }
            })
            addView(planner)

            val r1Flags = org.deltabox.android.r1.R1Flags(org.deltabox.android.r1.R1SharedPrefsFlagStore(this@MainActivity))
            addView(CheckBox(this@MainActivity).apply {
                text = "Experimental: R1 receiver-health shadow log (observation only, no enforcement)"
                setTextColor(DeltaBoxTokens.TEXT)
                isChecked = r1Flags.shadowEnabled()
                setOnCheckedChangeListener { _, on -> r1Flags.setShadow(on) }
            })
            addView(DeltaBoxChrome.overline(this@MainActivity, "Session & Hardware Log"))
            addView(text)
        }
        advancedOnlyViews += legacyCard
        root.addView(legacyCard)
    }

    override fun onResume() {
        super.onResume()
        SessionHub.restoreSafStorageAsync(this, plan)
        SessionHub.refreshBaselineIfExpired()
        SessionHub.listen(refresh)
        audioDeviceCallbackReg = AndroidAudioDeviceProbe.registerCallback(this) { dev ->
            val activeDev = SessionHub.audioRouter?.currentDevice()?.takeIf { it != AudioOutputDeviceInfo.UNKNOWN }
            SessionHub.updateOutputDevice(activeDev ?: dev)
        }
        SessionHub.usb.scan()
        SessionHub.usb.onResumed()?.let(SessionHub::report)
        render()
        uiClockHandler.removeCallbacks(idleClockTick)
        uiClockHandler.postDelayed(idleClockTick, IDLE_CLOCK_REFRESH_MS)
    }

    /** a USB_DEVICE_ATTACHED launch while running: only refresh, never start anything */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        SessionHub.usb.scan()
    }

    override fun onPause() {
        uiClockHandler.removeCallbacks(idleClockTick)
        audioDeviceCallbackReg?.let { (am, cb) -> runCatching { am.unregisterAudioDeviceCallback(cb) } }
        audioDeviceCallbackReg = null
        SessionHub.unlisten(refresh)
        super.onPause()
    }

    override fun onDestroy() {
        SessionHub.baselineController?.invalidatePendingCallbacks()
        super.onDestroy()
    }

    private fun onPrimaryCircleTapped() {
        val phase = SessionHub.phase
        if (phase == SessionPhase.STARTING || phase == SessionPhase.RUNNING) {
            confirmStopSession()
            return
        }
        if (phase == SessionPhase.STOPPING || phase == SessionPhase.FINALIZING) return
        when (selectedLiveMode) {
            LiveAcquisitionMode.SB_DS1 -> confirmStartSpiritBox()
            LiveAcquisitionMode.VPR -> confirmM4("m4inv")
        }
    }

    /** Protects active acquisitions against accidental single-tap stopping while keeping stop fast and explicit. */
    private fun confirmStopSession() {
        val phase = SessionHub.phase
        if (phase != SessionPhase.STARTING && phase != SessionPhase.RUNNING) return
        val live = SessionHub.m2Live
        val isContinuousBes = live?.get("purpose") == "BASELINE" &&
            live["duration_mode"] == BesDurationMode.CONTINUOUS.name
        val title = if (isContinuousBes) "Stop continuous baseline scan?" else "Stop active session early?"
        val msg = if (isContinuousBes) {
            "Stopping now will cleanly drain both receivers, seal all recorded evidence as COMPLETE (continuous operator stop), " +
                "and evaluate Gate/4 baseline eligibility on the measured coverage. Continue?"
        } else {
            "Stopping now will drain both streams and seal all evidence recorded so far as INCOMPLETE. Continue?"
        }
        val posLabel = if (isContinuousBes) "Stop & Seal BES" else "Stop Session"
        AlertDialog.Builder(this)
            .setTitle(title)
            .setMessage(msg)
            .setPositiveButton(posLabel) { _, _ ->
                SessionHub.stopAny(
                    if (isContinuousBes) "operator stop (continuous)" else "operator stop",
                    operatorRequested = true,
                )
            }
            .setNegativeButton("Keep Running", null)
            .show()
    }

    private fun requestFor(key: String) {
        val refused = SessionHub.usb.requestPermission(key)
        if (refused != null) SessionHub.report("permission not requested for $key: $refused")
    }

    private fun confirmAssignRoles() {
        if (SessionHub.busy || SessionHub.registry.isRolesLocked()) {
            SessionHub.report("cannot change receiver role bindings during an active session")
            return
        }
        val a = SessionHub.registry.assess()
        val verified = a.attached.filter { it.permission == Permission.GRANTED && RoleBindings.isValidSerial(it.info.serial) }
        val uniqueSerials = verified.mapNotNull { it.info.serial?.trim() }.distinct()
        if (verified.size != 2 || uniqueSerials.size != 2 || a.attached.size != 2) {
            SessionHub.report("attach exactly two permitted receivers with unique readable serials before assigning roles")
            return
        }
        val s1 = uniqueSerials[0]
        val s2 = uniqueSerials[1]
        val d1 = verified.first { it.info.serial?.trim() == s1 }.id.deviceName
        val d2 = verified.first { it.info.serial?.trim() == s2 }.id.deviceName
        val sug = SessionHub.baselineReceiverSuggestion
        val opt1 = RoleBindings(s1, s2)
        val opt2 = RoleBindings(s2, s1)
        val cur = a.configuredBindings
        val opt1Tag = buildString {
            if (cur == opt1) append(" [current]")
            if (sug != null && sug.matches(opt1)) append(" [matches active baseline ${sug.baselineId} — suggestion only]")
        }
        val opt2Tag = buildString {
            if (cur == opt2) append(" [current]")
            if (sug != null && sug.matches(opt2)) append(" [matches active baseline ${sug.baselineId} — suggestion only]")
        }
        val labels = arrayOf(
            "RX-A (Reference) = $s1 ($d1)\nRX-B (Surveillance) = $s2 ($d2)$opt1Tag",
            "RX-A (Reference) = $s2 ($d2)\nRX-B (Surveillance) = $s1 ($d1)$opt2Tag",
        )
        var chosen = when {
            cur == opt2 -> 1
            cur == opt1 -> 0
            sug != null && sug.matches(opt2) -> 1
            else -> 0
        }
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val pad = DeltaBoxChrome.dp(this@MainActivity, 16)
            setPadding(pad, pad / 2, pad, 0)
            addView(TextView(this@MainActivity).apply {
                text = "Select verified EEPROM serial bindings for RX-A (Reference) and RX-B (Surveillance).\n\n" +
                    "WARNING: Changing physical receiver roles may invalidate compatibility with existing baselines."
                setTextColor(DeltaBoxTokens.WARN)
                textSize = 13f
            })
            val rg = RadioGroup(this@MainActivity).apply {
                labels.forEachIndexed { idx, txt ->
                    addView(RadioButton(this@MainActivity).apply {
                        id = 5000 + idx
                        text = txt
                        setTextColor(DeltaBoxTokens.TEXT)
                        textSize = 13f
                        setPadding(0, DeltaBoxChrome.dp(this@MainActivity, 8), 0, DeltaBoxChrome.dp(this@MainActivity, 8))
                    })
                }
                check(5000 + chosen)
                setOnCheckedChangeListener { _, id -> chosen = (id - 5000).coerceIn(0, 1) }
            }
            addView(rg)
        }
        AlertDialog.Builder(this)
            .setTitle("Confirm persistent receiver role bindings")
            .setView(container)
            .setPositiveButton("Confirm & Save") { _, _ ->
                val target = if (chosen == 0) opt1 else opt2
                val err = SessionHub.setRoleBindings(target)
                if (err != null) SessionHub.report(err)
                render()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun confirmStart() {
        AlertDialog.Builder(this).setTitle(StartButtons.RAW_STREAM_TITLE)
            .setMessage(
                "Legacy M1 raw stream test: NOT Mode 1. No sweep and no audio; both receivers stay on fixed frequencies. " +
                    "This opens both receivers and streams for ${plan.streamMs / 1000} s at ${plan.rate} S/s, recording " +
                    "${plan.recordBytes / 1_000_000} MB per receiver to the selected storage. Run only with operator authorisation.",
            )
            .setPositiveButton("Start") { _, _ -> startForegroundService(Intent(this, SessionService::class.java)) }
            .setNegativeButton("Cancel", null).show()
    }

    private fun confirmM4(mode: String) {
        val bes = mode == "m4bes"
        val snap = SessionHub.baselineSnapshot
        if (SessionHub.admissionGate.isRegistryMutationActive || snap.mutationInFlight) {
            SessionHub.report("cannot start ${if (bes) "BES" else "VPR"} while baseline activation/rejection is in progress")
            return
        }
        if (snap.hasUnresolvedPersistenceIssue) {
            SessionHub.report("cannot start ${if (bes) "BES" else "VPR"}: unresolved baseline registry issue (${snap.unresolvedIssueDetail})")
            return
        }
        val b = SessionHub.baseline
        val confirmedId = b?.get("baseline_id")?.toString()
        val confirmedSha = SessionHub.baselineSha
        val bh = SessionHub.baselineHistory
        val historyWarn = if (!bes && b != null && (bh.status == BaselineHistoryStatus.UNAVAILABLE || bh.status == BaselineHistoryStatus.MISMATCH)) {
            "\n\nWARNING — Baseline audio history ${bh.status.name.lowercase()}:\n${bh.detail}" +
                (bh.hint?.let { "\n$it" } ?: "") +
                "\nIf you proceed now, VPR will still record and run calibrated checks, but quiet-channel speech history will be marked unavailable."
        } else ""
        val sug = SessionHub.baselineReceiverSuggestion
        val curBind = SessionHub.registry.assess().configuredBindings
        val rxWarn = if (!bes && b != null && sug != null && curBind != null && !sug.matches(curBind)) {
            "\n\nWARNING — Bound receivers differ from active baseline (${sug.baselineId}):\n" +
                "  Baseline recorded: RX-A=${sug.rxASerial}, RX-B=${sug.rxBSerial}\n" +
                "  Current binding:   RX-A=${curBind.rxASerial}, RX-B=${curBind.rxBSerial}\n" +
                "Physical receiver changes or role swaps may invalidate baseline comparison; consider recording a fresh BES."
        } else ""
        val besCfg = if (bes) SessionHub.besConfig else null
        val besPlan = besCfg?.let { BesAcquisitionPlanner.plan(it) }
        if (bes && besPlan != null && !besPlan.ok) {
            SessionHub.report("BES refused: ${besPlan.errors.joinToString("; ")}")
            return
        }
        val msg = if (bes && besCfg != null && besPlan != null) {
            val durDesc = if (besCfg.durationMode == BesDurationMode.CONTINUOUS) {
                "CONTINUOUS until operator Stop (protective cap ${BesAcquisitionConfig.formatHms(besCfg.continuousMaxDurationSec)})"
            } else {
                "TIMED ${BesAcquisitionConfig.formatHms(besCfg.durationSec)} (~${"%.1f".format(besPlan.estimatedCompleteSweeps ?: 0.0)} sweeps, ${besPlan.estimatedVisitsPerChannelMin}–${besPlan.estimatedVisitsPerChannelMax} visits/ch)"
            }
            val covWarn = if (besPlan.hasInsufficientCoverageWarning) {
                "\n\nWARNING — INSUFFICIENT PLANNED COVERAGE: < 5 visits/ch. Gate/4 will mark this baseline INVALID/INELIGIBLE. Proceed only for diagnostic testing."
            } else ""
            val vprWarn = if (!besPlan.vpr200msCompatible) {
                "\n\nCOMPATIBILITY NOTICE: Dwell ${BesAcquisitionConfig.formatDwell(besCfg.dwellMs)} != 200 ms. Valid for environmental baseline inspection; incompatible with 200 ms VPR investigations (fail-closed)."
            } else ""
            val notifSnap = evaluateNotificationStatus()
            val notifNote = if (!notifSnap.isVisibleInShade) {
                "\n\nNOTIFICATION STATUS: ${notifSnap.summary}. Acquisition runs normally and safe in-app Stop remains available."
            } else ""
            val estMb = besPlan.storage.estimatedTotalBytes / (1024.0 * 1024.0)
            "Setup label: '${SessionHub.setupLabel}'. Confirm it describes the antennas, placement and cables now in use.\n" +
                "Mode: $durDesc\n" +
                "Dwell: ${BesAcquisitionConfig.formatDwell(besCfg.dwellMs)} • Silent monitoring: ${if (besCfg.silentMonitoring) "ON (recording active)" else "OFF"}\n" +
                "Est. storage: ~${"%.0f".format(estMb)} MiB (bounded 82 MiB IQ + continuous dual PCM/blocks/VAD).$covWarn$vprWarn$notifNote"
        } else "BOTH receivers sweep the FM plan for 60 s; afterwards VPR compares every slot with the baseline " +
            (if (b == null) "(REFUSED: ${SessionHub.baselineProblem ?: "no valid baseline"})" else "$confirmedId (${confirmedSha?.take(12)})") +
            ". Candidates are for review, not identifications.$historyWarn$rxWarn"
        val protoLabel = if (bes && besCfg != null) besCfg.protocol.ID else "M4-DS1"
        AlertDialog.Builder(this).setTitle(if (bes) "Run baseline scan ($protoLabel)?" else "Start investigation (VPR)?")
            .setMessage("$msg\n\nProtocol $protoLabel. A DSP throughput check runs first. Run only with operator authorisation.")
            .setPositiveButton("Start") { _, _ ->
                val curSnap = SessionHub.baselineSnapshot
                if (SessionHub.admissionGate.isRegistryMutationActive || curSnap.mutationInFlight) {
                    SessionHub.report("${if (bes) "BES" else "VPR"} cancelled: baseline mutation started since dialog opened")
                    render()
                    return@setPositiveButton
                }
                if (curSnap.hasUnresolvedPersistenceIssue) {
                    SessionHub.report("${if (bes) "BES" else "VPR"} cancelled: unresolved baseline registry issue")
                    render()
                    return@setPositiveButton
                }
                if (!bes && (confirmedSha == null || SessionHub.baselineSha != confirmedSha || SessionHub.baseline?.get("baseline_id")?.toString() != confirmedId)) {
                    SessionHub.report("VPR cancelled: active baseline changed since confirmation (confirmed ${confirmedId ?: "?"}/${confirmedSha?.take(12) ?: "?"}); review and confirm again")
                    render()
                    return@setPositiveButton
                }
                val intent = Intent(this, SessionService::class.java).putExtra(SessionService.EXTRA_MODE, mode)
                if (bes && besCfg != null) {
                    intent.putExtra(SessionService.EXTRA_BES_CONFIG_JSON, besCfg.toJson())
                }
                if (!bes && confirmedId != null && confirmedSha != null) {
                    intent.putExtra(SessionService.EXTRA_VPR_EXPECTED_BASELINE_ID, confirmedId)
                    intent.putExtra(SessionService.EXTRA_VPR_EXPECTED_BASELINE_SHA, confirmedSha)
                }
                startForegroundService(intent)
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun confirmActivateCandidate(
        candidateEntry: Map<String, Any?>? = SessionHub.pendingCandidate,
        candidateModel: Map<String, Any?>? = SessionHub.pendingCandidateModel,
    ) {
        val c = candidateEntry ?: return
        val snap = SessionHub.baselineSnapshot
        if (SessionHub.busy || SessionHub.admissionGate.isAcquisitionActive) {
            SessionHub.report("cannot activate baseline while an acquisition session is active")
            return
        }
        if (snap.mutationInFlight || SessionHub.admissionGate.isRegistryMutationActive) {
            SessionHub.report("baseline activation or rejection already in progress")
            return
        }
        if (snap.hasUnresolvedPersistenceIssue) {
            SessionHub.report("baseline activation blocked by unresolved registry issue: ${snap.unresolvedIssueDetail}")
            return
        }
        val id = c["baseline_id"]?.toString() ?: return
        val sha = c["sha256"]?.toString() ?: return
        val m = candidateModel ?: snap.inspectedVerifiedModel?.takeIf { snap.inspectedEntry?.get("sha256") == sha }
        val active = SessionHub.baseline
        val replaceNote = if (active != null) "\nThis will replace currently active baseline ${active["baseline_id"]} (${SessionHub.baselineSha?.take(12)})."
        else "\nNo baseline is currently active."
        val verdict = c["quality_verdict"]?.toString() ?: "ELIGIBLE"
        val warnings = (c["warnings"] as? List<*>)?.takeIf { it.isNotEmpty() }
            ?.let { "\nWarnings: ${it.joinToString("; ")}" } ?: ""
        val exclCount = (c["excluded_slot_count"] as? Number)?.toInt() ?: 0
        val cov = (c["coverage_summary"] as? Map<*, *>) ?: (m?.get("coverage_summary") as? Map<*, *>)
        val covLine = cov?.let { "\nCoverage: full=${it["full"]}, reduced=${it["reduced"]}, insufficient=${it["insufficient"]}/${it["frequencies_total"]} (excluded slots=$exclCount)" }
            ?: if (exclCount > 0) "\nExcluded slots: $exclCount" else ""
        val msg = "Candidate $id (${sha.take(12)})\n" +
            "Gate: ${c["gate"]}  Verdict: $verdict\n" +
            "Schema: ${m?.get("schema") ?: c["schema"]}  rules: ${(m?.get("rules") as? Map<*, *>)?.get("version") ?: c["rules_version"]}\n" +
            "Setup label: '${(m?.get("fingerprint") as? Map<*, *>)?.get("setup_label") ?: c["setup_label"]}'\n" +
            "Classes: ${m?.get("class_counts") ?: "unreadable"}$covLine$warnings$replaceNote\n" +
            "Activate this baseline for VPR investigations? (Journaled atomic fsync update off the UI thread.)"
        AlertDialog.Builder(this).setTitle("Activate candidate baseline?")
            .setMessage(msg)
            .setPositiveButton("Activate") { _, _ ->
                if (SessionHub.busy || SessionHub.admissionGate.isAcquisitionActive) {
                    SessionHub.report("activation cancelled: acquisition became active")
                    render()
                    return@setPositiveButton
                }
                ConfirmationIdentityGuard.verifyConfirmedCandidate(id, sha, SessionHub.baselineSnapshot)?.let { err ->
                    SessionHub.report("activation cancelled: $err")
                    render()
                    return@setPositiveButton
                }
                SessionHub.activateCandidateAsync(id, sha)
                render()
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun confirmRejectCandidate(candidateEntry: Map<String, Any?>? = SessionHub.pendingCandidate) {
        val c = candidateEntry ?: return
        val snap = SessionHub.baselineSnapshot
        if (SessionHub.busy || SessionHub.admissionGate.isAcquisitionActive) {
            SessionHub.report("cannot reject baseline while an acquisition session is active")
            return
        }
        if (snap.mutationInFlight || SessionHub.admissionGate.isRegistryMutationActive) {
            SessionHub.report("baseline activation or rejection already in progress")
            return
        }
        if (snap.hasUnresolvedPersistenceIssue) {
            SessionHub.report("baseline rejection blocked by unresolved registry issue: ${snap.unresolvedIssueDetail}")
            return
        }
        val id = c["baseline_id"]?.toString() ?: return
        val sha = c["sha256"]?.toString() ?: return
        AlertDialog.Builder(this).setTitle("Reject candidate baseline?")
            .setMessage("Reject candidate $id (${sha.take(12)})? It will be recorded as REJECTED and kept for audit; any currently active baseline stays unchanged.")
            .setPositiveButton("Reject") { _, _ ->
                if (SessionHub.busy || SessionHub.admissionGate.isAcquisitionActive) {
                    SessionHub.report("rejection cancelled: acquisition became active")
                    render()
                    return@setPositiveButton
                }
                ConfirmationIdentityGuard.verifyConfirmedCandidate(id, sha, SessionHub.baselineSnapshot)?.let { err ->
                    SessionHub.report("rejection cancelled: $err")
                    render()
                    return@setPositiveButton
                }
                SessionHub.rejectCandidateAsync(id, sha, "operator rejected after review")
                render()
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun diagChoice(): Triple<org.deltabox.android.diag.DiagW1Protocol.Variant, String, String> {
        val dw = org.deltabox.android.diag.DiagW1Protocol
        val v = dw.VARIANTS.values.toList()[(diagVariant.checkedRadioButtonId - 2000).coerceIn(0, dw.VARIANTS.size - 1)]
        val t = dw.THERMAL[(diagThermal.checkedRadioButtonId - 3000).coerceIn(0, dw.THERMAL.size - 1)]
        return Triple(v, t, v.id)
    }

    private fun confirmDiag() {
        val dw = org.deltabox.android.diag.DiagW1Protocol
        val (v, thermal, _) = diagChoice()
        val la = diagLabelA.text.toString().trim(); val lb = diagLabelB.text.toString().trim()
        dw.declarationProblem(la, lb, thermal)?.let { SessionHub.report("DIAG-W1 not started: $it"); return }
        val dev = SessionHub.registry.assess().attached.associate { (it.role ?: "?") to it.id.deviceName }
        val devA = dev["RX-A"]; val devB = dev["RX-B"]
        if (devA == null || devB == null) { SessionHub.report("DIAG-W1 not started: RX-A and RX-B must both be attached"); return }
        val cfg = dw.config(v.id)
        val seq = v.sequenceHz.joinToString(", ") { "%.1f".format(it / 1e6) }
        AlertDialog.Builder(this).setTitle("Start DIAG-W1 ${v.id}?")
            .setMessage(
                "Diagnostic only (Phase 010W), protocol ${dw.ID} (${dw.sha256.take(12)}). Variant ${v.id}: ${v.purpose}.\n" +
                    "Both receivers repeat [$seq] MHz, 200 ms per frequency, for ${v.streamMs / 1000} s; gain 37/37, AGC off, timing as Mode 1.\n" +
                    "Raw IQ of both receivers is recorded for the first ${(v.streamMs - dw.RECORD_END_MARGIN_MS) / 1000} s: " +
                    "${cfg.base.plannedRecordingBytes / 1_000_000} MB.\n" +
                    "Physical mapping (confirm by looking at the hub): RX-A = $devA = dongle '$la'; RX-B = $devB = dongle '$lb'. " +
                    "Thermal condition: $thermal.\nRun only the variant the operator approved.",
            )
            .setPositiveButton("Start") { _, _ ->
                startForegroundService(
                    Intent(this, SessionService::class.java).putExtra(SessionService.EXTRA_MODE, SessionService.MODE_DIAG_W1)
                        .putExtra(SessionService.EXTRA_DIAG_VARIANT, v.id).putExtra(SessionService.EXTRA_DIAG_LABEL_A, la)
                        .putExtra(SessionService.EXTRA_DIAG_LABEL_B, lb).putExtra(SessionService.EXTRA_DIAG_THERMAL, thermal)
                        .putExtra(SessionService.EXTRA_DIAG_DEVICE_A, devA).putExtra(SessionService.EXTRA_DIAG_DEVICE_B, devB),
                )
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun applySpiritBoxToUi(c: SpiritBoxConfig) {
        syncingSbUi = true
        try {
            sbPreset.setSelection(SweepPreset.entries.indexOf(c.preset).coerceAtLeast(0))
            sbStartMhz.setText("%.3f".format(c.startHz / 1e6).trimEnd('0').trimEnd('.'))
            sbStopMhz.setText("%.3f".format(c.stopHz / 1e6).trimEnd('0').trimEnd('.'))
            sbStepKhz.setText("${c.stepHz / 1_000}")
            sbDwellMs.setText("${c.dwellMs}")
            sbDurationSec.setText("${c.durationSec}")
            sbDirection.check(4000 + c.direction.ordinal)
            sbSeed.setText("${c.seed}")
            val gains = SpiritBoxLimits.SUPPORTED_GAINS_TENTH_DB
            sbGainA.setSelection(gains.indexOf(c.gainTenthDbA).let { if (it >= 0) it else gains.indexOf(SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB) })
            sbGainB.setSelection(gains.indexOf(c.gainTenthDbB).let { if (it >= 0) it else gains.indexOf(SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB) })
            sbExclusions.setText(SpiritBoxConfig.formatExclusionsMhz(c.normalizedExclusionsHz))
            sbParseError = null
        } finally {
            syncingSbUi = false
        }
    }

    private fun onSpiritBoxFieldEdited() {
        val parseErrors = ArrayList<String>()
        val startMhz = sbStartMhz.text.toString().trim().toDoubleOrNull()
        if (startMhz == null) parseErrors += "start frequency must be a number (MHz)"
        val stopMhz = sbStopMhz.text.toString().trim().toDoubleOrNull()
        if (stopMhz == null) parseErrors += "stop frequency must be a number (MHz)"
        val stepKhz = sbStepKhz.text.toString().trim().toIntOrNull()
        if (stepKhz == null) parseErrors += "step must be an integer (kHz)"
        val dwellMs = sbDwellMs.text.toString().trim().toIntOrNull()
        if (dwellMs == null) parseErrors += "dwell must be an integer (ms)"
        val durSec = sbDurationSec.text.toString().trim().toIntOrNull()
        if (durSec == null) parseErrors += "duration must be an integer (s)"
        val dirIdx = (sbDirection.checkedRadioButtonId - 4000).coerceIn(0, SweepDirection.entries.size - 1)
        val dir = SweepDirection.entries[dirIdx]
        val seed = sbSeed.text.toString().trim().toLongOrNull()
        if (dir == SweepDirection.RANDOMIZED && seed == null) parseErrors += "random seed must be an integer"
        val (exclusions, exclErr) = SpiritBoxConfig.parseExclusionsMhz(sbExclusions.text.toString())
        if (exclErr != null) parseErrors += exclErr
        val gains = SpiritBoxLimits.SUPPORTED_GAINS_TENTH_DB
        val gainA = gains.getOrElse(sbGainA.selectedItemPosition) { SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB }
        val gainB = gains.getOrElse(sbGainB.selectedItemPosition) { SpiritBoxLimits.DEFAULT_GAIN_TENTH_DB }

        sbParseError = if (parseErrors.isEmpty()) null else parseErrors.joinToString("; ")
        if (parseErrors.isEmpty()) {
            val prev = SessionHub.spiritBoxConfig
            val next = prev.copy(
                preset = SweepPreset.CUSTOM,
                startHz = Math.round(startMhz!! * 1e6).toInt(),
                stopHz = Math.round(stopMhz!! * 1e6).toInt(),
                stepHz = stepKhz!! * 1_000,
                dwellMs = dwellMs!!,
                direction = dir,
                durationSec = durSec!!,
                gainTenthDbA = gainA,
                gainTenthDbB = gainB,
                exclusionsHz = exclusions,
                seed = seed ?: prev.seed,
                setupLabel = SessionHub.setupLabel,
            )
            SessionHub.updateSpiritBoxConfig(next)
            syncingSbUi = true
            try { sbPreset.setSelection(SweepPreset.entries.indexOf(SweepPreset.CUSTOM)) } finally { syncingSbUi = false }
        }
        render()
    }

    private fun confirmStartSpiritBox() {
        if (sbParseError != null) { SessionHub.report("SB-DS1 not started: $sbParseError"); return }
        val cfg = SessionHub.spiritBoxConfig.copy(setupLabel = SessionHub.setupLabel)
        val v = cfg.validate()
        if (!v.ok) { SessionHub.report("SB-DS1 not started: ${v.errors.joinToString("; ")}"); return }
        val dualCfg = cfg.toDualConfig()
        val seedNote = if (cfg.direction == SweepDirection.RANDOMIZED) "\nRandom seed: ${cfg.seed}" else ""
        val exclNote = if (cfg.normalizedExclusionsHz.isNotEmpty()) "\nExclusions: ${cfg.normalizedExclusionsHz.size} channel(s)" else ""
        val warnNote = if (v.warnings.isNotEmpty()) "\nNotices: ${v.warnings.joinToString("; ")}" else ""
        AlertDialog.Builder(this).setTitle("Start configurable spirit-box sweep (${SpiritBoxProtocol.ID})?")
            .setMessage(
                "Standalone dual-receiver sweep — NO BES baseline required (baseline registry untouched).\n" +
                    "Range: %.3f–%.3f MHz, step %d kHz, %d active channels, %s, dwell %d ms, duration %d s (%d slots).%s%s\n".format(
                        cfg.startHz / 1e6, cfg.stopHz / 1e6, cfg.stepHz / 1_000, v.activeChannelsHz.size,
                        cfg.direction.label, cfg.dwellMs, cfg.durationSec, v.slots, seedNote, exclNote,
                    ) +
                    "Gains: RX-A ${SpiritBoxLimits.formatGain(cfg.gainTenthDbA)}, RX-B ${SpiritBoxLimits.formatGain(cfg.gainTenthDbB)}.\n" +
                    "Status: ${v.hardwareValidationStatus}.\n" +
                    "Raw IQ window: ${dualCfg.base.plannedRecordingBytes / 1_000_000} MB total + independent RX-A & RX-B audio/VAD.$warnNote\n" +
                    "Protocol ${SpiritBoxProtocol.ID} (${SpiritBoxProtocol.sha256.take(12)}). Run only with operator authorisation.",
            )
            .setPositiveButton("Start") { _, _ ->
                startForegroundService(
                    Intent(this, SessionService::class.java)
                        .putExtra(SessionService.EXTRA_MODE, SessionService.MODE_SPIRIT_BOX)
                        .putExtra(SessionService.EXTRA_SB_CONFIG_JSON, SpiritBoxProtocol.toJson(cfg)),
                )
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun confirmStartM2() {
        val dual = SessionHub.mode == OperatingMode.SYNCHRONISED_DUAL_SWEEP
        val f = SessionHub.fixedMonitorHz
        if (!dual) TunerRange.check(f)?.let { SessionHub.report("Mode 2 not started: $it"); return }
        val sweep = "${cfg2.sweep.channels.size} FM channels (${cfg2.sweep.channels.first() / 1e6}–${cfg2.sweep.channels.last() / 1e6} MHz, " +
            "${cfg2.sweep.dwellMs} ms each)"
        AlertDialog.Builder(this).setTitle(StartButtons.sweepTitle(SessionHub.mode))
            .setMessage(
                (if (dual) "BOTH receivers sweep $sweep following one plan; skew and shared valid time are measured. RX-A plays audio. " +
                    "Protocol ${M3Protocol.ID} (${M3Protocol.sha256.take(12)}, proposed criteria). "
                else "RX-A sweeps $sweep with audio; RX-B stays on %.3f MHz. Protocol M2.1. ".format(f / 1e6)) +
                    "${cfg2.streamMs / 1000} s, recording ${cfg2.recordBytes / 1_000_000} MB per receiver. A DSP throughput check runs " +
                    "first (about 1 s). Run only with operator authorisation.",
            )
            .setPositiveButton("Start") { _, _ ->
                startForegroundService(
                    Intent(this, SessionService::class.java).putExtra(SessionService.EXTRA_MODE, StartButtons.sweepServiceMode(SessionHub.mode))
                        .putExtra(SessionService.EXTRA_FIXED_HZ, f),
                )
            }
            .setNegativeButton("Cancel", null).show()
    }

    @Deprecated("platform API")
    override fun onActivityResult(req: Int, res: Int, data: Intent?) {
        super.onActivityResult(req, res, data)
        val uri: Uri = data?.data ?: return
        if (req == REQ_TREE && res == RESULT_OK) {
            contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            SessionHub.setSafStorage(this, uri, plan)
            render()
        }
    }

    private fun setTextIfChanged(view: TextView, value: CharSequence) {
        if (view.text.toString() != value.toString()) view.text = value
    }

    private fun setTextColorIfChanged(view: TextView, color: Int) {
        if (view.currentTextColor != color) view.setTextColor(color)
    }

    private fun mapLiveTone(tone: LiveStatusTone): StatusTone = when (tone) {
        LiveStatusTone.OK -> StatusTone.OK
        LiveStatusTone.WARN -> StatusTone.WARN
        LiveStatusTone.ERROR -> StatusTone.ERROR
        LiveStatusTone.MUTED -> StatusTone.MUTED
    }

    private fun updateHeaderStatusChip(nowMs: Long = System.currentTimeMillis()) {
        val phase = SessionHub.phase
        val badge = if (phase != SessionPhase.IDLE) {
            // Non-IDLE phases depend solely on SessionPhase; skip registry lock & storage evaluation.
            ShellStatusMapper.map(
                phase = phase,
                readiness = Readiness.READY,
                attachedCount = 2,
                storageVerified = true,
                storageChecking = false,
                storageSelected = true,
            )
        } else {
            val a = SessionHub.registry.assess()
            val storageState = StorageReadinessEvaluator.evaluate(
                storageSelected = SessionHub.storage != null,
                storageChecking = SessionHub.storageGate.isProbing() || SessionHub.storageGate.isVerifying(),
                verifiedSnapshot = SessionHub.verifiedSnapshot(),
                cachedDecision = SessionHub.planDecision(plan),
                nowMs = nowMs,
            )
            ShellStatusMapper.map(
                phase = phase,
                readiness = a.readiness,
                attachedCount = a.attached.size,
                storageVerified = storageState.isVerifiedFresh,
                storageChecking = SessionHub.storageGate.isProbing() || SessionHub.storageGate.isVerifying(),
                storageSelected = SessionHub.storage != null,
                serialStatus = a.serialStatus,
            )
        }
        setTextIfChanged(tvHeaderStatusChip, badge.label)
        setTextColorIfChanged(tvHeaderStatusChip, DeltaBoxChrome.toneColor(badge.tone))
    }

    /** Fast coalesced (~8 Hz) live update: touches ONLY visible live telemetry views; zero view rebuilds or SAF I/O. */
    private fun renderLiveOnly(recordTiming: Boolean = true) {
        val t0 = System.nanoTime()
        val nowMs = System.currentTimeMillis()
        val phase = SessionHub.phase
        val live = SessionHub.m2Live
        updateHeaderStatusChip(nowMs)

        // Skip updating off-screen Live tab views when another workspace tab is active.
        if (shell.activeTab != DeltaBoxTab.LIVE) {
            if (recordTiming) SessionHub.perfStats.recordRenderNs(System.nanoTime() - t0, structural = false)
            return
        }

        val snap = LiveRfEvaluator.evaluate(phase, live, SessionHub.lastLiveWallMs, nowMs)
        val display = SessionHub.displayStabilizer.stabilize(snap, nowMs)
        setTextIfChanged(liveFreqReadout, display.heroFrequencyText)
        setTextIfChanged(liveFreqSubtitle, display.heroSubtitleText)
        setTextIfChanged(liveRfStateBadge, display.statusBadgeText)
        setTextColorIfChanged(liveRfStateBadge, DeltaBoxChrome.toneColor(mapLiveTone(display.statusBadgeTone)))

        val timerStr = buildString {
            append(snap.formatElapsedTimer())
            val suffix = snap.formatPlannedSuffix()
            if (suffix.isNotEmpty()) append("  ").append(suffix)
        }
        setTextIfChanged(liveTimerReadout, timerStr)
        setTextIfChanged(liveRecordingStatus, snap.recordingStatus)

        val cardA = display.receivers["RX-A"]
        val cardB = display.receivers["RX-B"]
        setTextIfChanged(compactRxAPower, cardA?.compactText ?: "RX-A • IDLE\n-- dBFS\nIDLE")
        setTextIfChanged(compactRxBPower, cardB?.compactText ?: "RX-B • IDLE\n-- dBFS\nIDLE")

        val isBesLive = live != null && live["purpose"] == "BASELINE" && (phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING || phase == SessionPhase.FINALIZING)
        if (isBesLive) {
            liveBesCard.visibility = View.VISIBLE
            val freeNow = (live["free_bytes"] as? Number)?.toLong() ?: SessionHub.verifiedSnapshot()?.decision?.capacity?.freeBytes
            val fmt = BesLiveProgressFormatter.format(live, freeNow)
            DeltaBoxChrome.updateStatusPill(
                liveBesHeadline,
                fmt.headline,
                if (live["resource_warning"] != null) StatusTone.WARN else StatusTone.OK,
            )
            setTextIfChanged(liveBesSimpleBody, fmt.simpleLines)
            if (shell.isAdvanced) {
                setTextIfChanged(liveBesAdvBody, fmt.advancedLines)
            }
            liveBesStopBtn.isEnabled = phase == SessionPhase.RUNNING
            liveBesStopBtn.text = if (live["duration_mode"] == BesDurationMode.CONTINUOUS.name) "Stop & Seal Continuous BES…" else "Stop BES Safely…"
        } else if (liveBesCard.visibility != View.GONE) {
            liveBesCard.visibility = View.GONE
        }

        if (shell.isAdvanced) {
            updateAdvancedLiveViews(snap, display, live, phase, nowMs)
        }

        if (recordTiming) SessionHub.perfStats.recordRenderNs(System.nanoTime() - t0, structural = false)
    }

    private fun updateAdvancedLiveViews(
        snap: LiveInstrumentationSnapshot,
        display: StabilizedLiveDisplay,
        live: Map<String, Any?>?,
        phase: SessionPhase,
        nowMs: Long,
    ) {
        val obsA = snap.receivers["RX-A"]
        val obsB = snap.receivers["RX-B"]

        val banner = if (live != null) {
            val elMs = snap.elapsedMs
            val totMs = snap.plannedDurationMs
            val elapsedStr = if (elMs != null && totMs != null) {
                val elT = (maxOf(0L, elMs) + 50L) / 100L
                "Elapsed: ${elT / 10L}.${elT % 10L} / ${maxOf(0L, totMs) / 1000L} s"
            } else ""
            val freqLabel = if (phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING) {
                "Observed active frequency (dBFS monitor; not playback-compensated)"
            } else {
                "Last session observed frequency (${phase.label})"
            }
            "State: ${phase.label}\n$freqLabel:\n  RX-A: ${obsA?.formatFreqMhz() ?: "UNAVAILABLE"}   |   RX-B: ${obsB?.formatFreqMhz() ?: "UNAVAILABLE"}" +
                (if (elapsedStr.isNotEmpty()) "\n$elapsedStr" else "")
        } else {
            "State: ${phase.label}\n${SessionHub.status}"
        }
        setTextIfChanged(liveBanner, banner)

        setTextIfChanged(advRxACardBody, display.receivers["RX-A"]?.advancedText ?: "State: IDLE\nFrequency: IDLE\nRF Power:  -- dBFS\nObs age: --")
        setTextIfChanged(advRxBCardBody, display.receivers["RX-B"]?.advancedText ?: "State: IDLE\nFrequency: IDLE\nRF Power:  -- dBFS\nObs age: --")

        val cmp = snap.comparison
        val cmpTone = when {
            cmp.valid -> StatusTone.OK
            cmp.statusLabel == "RETUNING" || cmp.statusLabel == "FREQ MISMATCH" -> StatusTone.WARN
            cmp.statusLabel == "STALE" -> StatusTone.ERROR
            else -> StatusTone.MUTED
        }
        setTextIfChanged(advComparisonBadge, cmp.statusLabel)
        setTextColorIfChanged(advComparisonBadge, DeltaBoxChrome.toneColor(cmpTone))
        val cmpText = buildString {
            append("Δ(RX-A − RX-B): ${cmp.formatDelta()}")
            if (cmp.valid && cmp.sharedHz != null) {
                append("  at %.3f MHz".format(cmp.sharedHz / 1e6))
                cmp.sharedSlot?.let { append(" (slot #$it)") }
                cmp.skewMs?.let { append("\nShared-window obs skew: %.1f ms (independent clocks)".format(it)) }
            } else {
                append("\nReason: ${cmp.reason ?: "unavailable"}")
            }
            val totalLosses = (obsA?.ringDrops ?: 0L) + (obsA?.usbLost ?: 0L) + (obsA?.monitorDrops ?: 0L) + (obsA?.retuneFailures ?: 0L) +
                (obsB?.ringDrops ?: 0L) + (obsB?.usbLost ?: 0L) + (obsB?.monitorDrops ?: 0L) + (obsB?.retuneFailures ?: 0L)
            append("\nAcquisition health: ${if (totalLosses == 0L) "0 RF/USB/monitor/retune losses" else "$totalLosses total drop/fault count"}")
            append("\nNote: Live monitor power is raw dBFS; calibrated VPR runs post-acquisition.")
        }
        setTextIfChanged(advComparisonBody, cmpText)

        if (rfChartView.isShown) {
            rfChartView.refreshIfChanged()
        }

        if (rfObsExpanded) {
            val obsText = buildString {
                append("RAW LIVE MONITOR OBSERVATIONS (dBFS — not calibrated VPR):\n")
                append("  Phase: ${phase.label}   Swept: ${if (snap.sweptFrequency) "yes (discrete per-slot)" else "no"}\n")
                for ((role, o) in snap.receivers) {
                    append("  $role: ${o.state.badge} | ${o.formatFreqMhz()} | ${o.formatPowerDbfs()} | buf=${SessionHub.rfHistory.size(role)}/${SessionHub.rfHistory.capacity}\n")
                }
                append("  Simultaneous comparison: ${if (cmp.valid) "VALID (${cmp.formatDelta()})" else "NOT VALID (${cmp.reason})"}\n")
                val an = SessionHub.lastAnalysis
                val cal = an?.get("vpr_calibration") as? Map<*, *>
                append("\nLAST SESSION CALIBRATED VPR (post-acquisition, distinct from live raw RF):\n")
                if (cal != null) {
                    append("  Outcomes: ${cal["outcomes"]}   history: ${cal["audio_history"]}\n")
                    append("  Calibrated positives: ${cal["positive_slots"]}   explained: ${cal["explained_candidates"]}")
                } else {
                    append("  No calibrated VPR session recorded in this app process yet.")
                }
            }
            setTextIfChanged(advObsDetailView, obsText)
        }

        // Throttle verbose engineering diagnostics to 2 Hz during active sweeps to prevent UI thread layout churn.
        val activeRun = phase == SessionPhase.RUNNING || phase == SessionPhase.STOPPING
        if (!activeRun || nowMs - lastDiagUpdateMs >= DIAG_LIVE_INTERVAL_MS) {
            lastDiagUpdateMs = nowMs
            val diag = buildString {
                if (live != null) {
                    val a = live["rx_a"] as? StreamStats; val b = live["rx_b"] as? StreamStats
                    val sweepActive = live["sweep_active"] == true && activeRun
                    val monActive = live["monitor_active"] == true && activeRun
                    val elMs = (live["elapsed_ms"] as? Number)?.toLong()
                    val totMs = (live["planned_duration_ms"] as? Number)?.toLong()
                    val elText = if (elMs != null && totMs != null) {
                        val elT = (maxOf(0L, elMs) + 50L) / 100L
                        " ${elT / 10L}.${elT % 10L}/${maxOf(0L, totMs) / 1000L} s"
                    } else ""
                    append(
                        "${if (live["mode"] == "dual") "Dual sweep" else "Sweep + fixed"} [${phase.name}$elText]: " +
                            "sweep ${if (sweepActive) "ACTIVE" else "inactive"}, monitor ${if (monActive) "ACTIVE" else "inactive"}" +
                            (if (live["mode"] == "dual") ", missed ${live["missed_slots"]}" else "") + "\n",
                    )
                    val dspDropText = if (live["dual_audio"] == true) "dspDrop A/B ${live["dsp_drops"]}/${live["dsp_drops_b"]}"
                    else "dspDrop ${live["dsp_drops"]}"
                    append(
                        "RX-A drops ${a?.get("drop_chunks")} usb_lost ${a?.get("xfer_lost")} | " +
                            "RX-B drops ${b?.get("drop_chunks")} usb_lost ${b?.get("xfer_lost")}\n" +
                            "retuneFail ${live["retune_failures"]} spkDrop ${live["audio_dropped"]} underrun ${live["audio_underruns"]} " +
                            "audioMode ${SessionHub.listeningMode.badgeLabel} routeChg ${live["audio_routing_changes"] ?: 0} " +
                            "$dspDropText monDrop ${live["monitor_drops"]}\n",
                    )
                    append("RX-A monitor ${obsA?.formatPowerDbfs() ?: "-- dBFS"} (floor ${obsA?.noiseFloorDbfsPerBin?.let { "%.1f".format(it) } ?: "--"} dBFS/bin, ${obsA?.state?.badge ?: "IDLE"})\n")
                    append("RX-B monitor ${obsB?.formatPowerDbfs() ?: "-- dBFS"} (floor ${obsB?.noiseFloorDbfsPerBin?.let { "%.1f".format(it) } ?: "--"} dBFS/bin, ${obsB?.state?.badge ?: "IDLE"})\n")
                }
                append(SessionHub.perfStats.formatSummary(SessionHub.coalescer, SessionHub.configCache, SessionHub.storageGate))
            }
            setTextIfChanged(liveDiagView, diag)
            updateAudioMonitoringUi()
        }
    }

    private fun styleAudioModeButton(btn: MaterialButton, mode: AudioListeningMode, selected: Boolean) {
        if (selected) {
            val fill = when (mode) {
                AudioListeningMode.RX_A_ONLY -> DeltaBoxTokens.RX_A
                AudioListeningMode.RX_B_ONLY -> DeltaBoxTokens.RX_B
                AudioListeningMode.COMPARATIVE_STEREO -> DeltaBoxTokens.BRAND
                AudioListeningMode.SILENT -> DeltaBoxTokens.WARN
            }
            btn.backgroundTintList = ColorStateList.valueOf(fill)
            btn.setTextColor(DeltaBoxTokens.ON_BRAND)
            btn.strokeColor = ColorStateList.valueOf(fill)
        } else {
            btn.backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.MUTED)
            btn.setTextColor(DeltaBoxTokens.TEXT_DIM)
            btn.strokeColor = ColorStateList.valueOf(DeltaBoxTokens.DIVIDER)
        }
    }

    private fun updateAudioMonitoringUi(): org.deltabox.android.m2.AudioMonitoringUiState {
        val router = SessionHub.audioRouter
        val activeDev = router?.currentDevice()?.takeIf { it != AudioOutputDeviceInfo.UNKNOWN }
        val dev = activeDev ?: SessionHub.outputDevice
        val ui = AudioMonitoringUiMapper.map(
            mode = SessionHub.listeningMode,
            device = dev,
            volumePercent = Math.round(SessionHub.volume * 100f),
            hasRxBSource = router?.hasRxBSource ?: true,
            isSessionActive = SessionHub.busy,
            modeSwitches = router?.modeSwitches ?: 0,
            routingChanges = router?.routingChanges() ?: 0,
            playbackDrops = router?.totalPlaybackDrops() ?: 0L,
        )
        setTextIfChanged(audioModeBadge, ui.badgeText)
        val badgeColor = when (ui.mode) {
            AudioListeningMode.RX_B_ONLY -> DeltaBoxTokens.RX_B
            else -> DeltaBoxChrome.toneColor(ui.badgeTone)
        }
        setTextColorIfChanged(audioModeBadge, badgeColor)
        setTextIfChanged(audioModeSummary, ui.modeSummaryLine)
        setTextIfChanged(audioChannelMap, ui.channelMapLine)
        setTextIfChanged(audioOutputDeviceView, ui.outputDeviceLine)
        if (ui.stereoTipLine != null) {
            setTextIfChanged(audioStereoTipView, ui.stereoTipLine)
            if (audioStereoTipView.visibility != View.VISIBLE) audioStereoTipView.visibility = View.VISIBLE
        } else if (audioStereoTipView.visibility != View.GONE) {
            audioStereoTipView.visibility = View.GONE
        }
        setTextIfChanged(audioVolumeLabel, ui.volumeLabel)
        audioVolumeSeek.isEnabled = ui.volumeEnabled
        audioVolumeSeek.alpha = if (ui.volumeEnabled) 1.0f else 0.45f
        for ((m, btn) in audioModeButtons) {
            styleAudioModeButton(btn, m, selected = (m == ui.mode))
        }
        if (shell.isAdvanced) {
            setTextIfChanged(audioAdvTelemetryView, ui.advancedTelemetryLine)
        }
        return ui
    }

    /** Structural / state render: incremental updates only; zero blocking SAF I/O on the main thread. */
    private fun render() {
        val t0 = System.nanoTime()
        val a = SessionHub.registry.assess()
        val usb = SessionHub.usb
        val phase = SessionHub.phase

        // Per-receiver live health readouts (explicitly labeled RX-A / RX-B; configured serial vs attached match)
        updateNotificationUi()
        val rxAEntry = a.attached.firstOrNull { it.role == "RX-A" }
        val rxBEntry = a.attached.firstOrNull { it.role == "RX-B" }
        val cfgBind = a.configuredBindings
        setTextIfChanged(
            liveRxAStatus,
            rxAEntry?.let { "RX-A / Reference: ${it.permission}  (${it.id.deviceName}, serial ${it.info.serial ?: "unreadable"})" }
                ?: if (cfgBind != null) "RX-A / Reference: NOT MATCHED (bound serial ${cfgBind.rxASerial})"
                else "RX-A / Reference: NOT BOUND (assign in Setup)",
        )
        liveRxAStatus.setTextColor(
            when {
                rxAEntry != null && rxAEntry.permission == Permission.GRANTED -> DeltaBoxTokens.OK
                rxAEntry != null -> DeltaBoxTokens.WARN
                cfgBind != null -> DeltaBoxTokens.ERR
                else -> DeltaBoxTokens.WARN
            },
        )
        setTextIfChanged(
            liveRxBStatus,
            rxBEntry?.let { "RX-B / Surveillance: ${it.permission}  (${it.id.deviceName}, serial ${it.info.serial ?: "unreadable"})" }
                ?: if (cfgBind != null) "RX-B / Surveillance: NOT MATCHED (bound serial ${cfgBind.rxBSerial})"
                else "RX-B / Surveillance: NOT BOUND (assign in Setup)",
        )
        liveRxBStatus.setTextColor(
            when {
                rxBEntry != null && rxBEntry.permission == Permission.GRANTED -> DeltaBoxTokens.OK
                rxBEntry != null -> DeltaBoxTokens.WARN
                cfgBind != null -> DeltaBoxTokens.ERR
                else -> DeltaBoxTokens.WARN
            },
        )

        // Persistent role-binding summary in Setup (clearly separating configured serial from attached device)
        val bindSb = StringBuilder()
        bindSb.append("Binding state: ${a.bindingState}\n")
        bindSb.append("RX-A (Reference):\n")
        bindSb.append("  configured serial: ${cfgBind?.rxASerial ?: "NOT CONFIGURED"}\n")
        bindSb.append(
            "  matched receiver:  " + (rxAEntry?.let { "${it.id.deviceName} (id ${it.id.deviceId}, ${it.permission}, serial ${it.info.serial})" }
                ?: if (cfgBind != null) "NOT ATTACHED / UNVERIFIED" else "unassigned") + "\n",
        )
        bindSb.append("RX-B (Surveillance):\n")
        bindSb.append("  configured serial: ${cfgBind?.rxBSerial ?: "NOT CONFIGURED"}\n")
        bindSb.append(
            "  matched receiver:  " + (rxBEntry?.let { "${it.id.deviceName} (id ${it.id.deviceId}, ${it.permission}, serial ${it.info.serial})" }
                ?: if (cfgBind != null) "NOT ATTACHED / UNVERIFIED" else "unassigned") + "\n",
        )
        val br = SessionHub.registry.currentBindingResult()
        if (br is BindingLoadResult.Invalid) {
            bindSb.append("! Saved binding invalid: ${br.reason}\n")
        }
        a.bindingProblem?.let { bindSb.append("! $it\n") }
        SessionHub.baselineReceiverSuggestion?.let { sug ->
            if (cfgBind == null) {
                bindSb.append("Active baseline (${sug.baselineId}) recorded:\n  RX-A=${sug.rxASerial}, RX-B=${sug.rxBSerial} (suggestion only; requires operator confirmation)\n")
            } else if (!sug.matches(cfgBind)) {
                bindSb.append("! WARNING: Active baseline (${sug.baselineId}) recorded RX-A=${sug.rxASerial}, RX-B=${sug.rxBSerial}\n")
            }
        }
        setTextIfChanged(roleBindingSummaryView, bindSb)

        val verifiedUnique = a.attached.filter { it.permission == Permission.GRANTED && RoleBindings.isValidSerial(it.info.serial) }
            .mapNotNull { it.info.serial?.trim() }.distinct()
        val canAssign = !SessionHub.busy && !SessionHub.registry.isRolesLocked() && a.attached.size == 2 && verifiedUnique.size == 2
        assignRolesBtn.isEnabled = canAssign
        assignRolesBtn.text = when {
            SessionHub.busy || SessionHub.registry.isRolesLocked() -> "Receiver role assignment locked during active session"
            a.attached.size != 2 || verifiedUnique.size != 2 -> "Assign / Reassign Receiver Roles (needs 2 permitted unique-serial receivers)"
            cfgBind == null -> "Assign Receiver Roles (RX-A / RX-B)…"
            else -> "Reassign Receiver Roles (RX-A / RX-B)…"
        }

        // Hardware summary
        val hwSb = StringBuilder()
        hwSb.append("USB host: ${if (usb.hostSupported()) "supported" else "NOT SUPPORTED"}\n")
        hwSb.append("RTL-SDR receivers: ${a.attached.size} attached (other USB: ${usb.otherDeviceCount()})  ->  ${a.readiness}\n")
        for (r in a.attached) {
            hwSb.append("${r.role ?: "(no role)"}  ${r.id.deviceName}  id ${r.id.deviceId}  ")
            hwSb.append("%04x:%04x".format(r.info.vendorId, r.info.productId))
            hwSb.append("\n  permission ${r.permission}  serial ${r.info.serial ?: "unreadable"}\n")
        }
        a.notes.forEach { hwSb.append("! $it\n") }
        setTextIfChanged(hardwareStatusView, hwSb)

        // Storage summary (strictly non-blocking authoritative TTL-aware readiness + async baseline audio-history check)
        val nowMs = System.currentTimeMillis()
        val st = SessionHub.storage
        val v = SessionHub.verifiedSnapshot()
        val cachedDecision = SessionHub.planDecision(plan)
        if (st != null && cachedDecision == null && !SessionHub.busy) {
            SessionHub.refreshStorageAsync(plan)
        }
        val storageState = StorageReadinessEvaluator.evaluate(
            storageSelected = st != null,
            storageChecking = SessionHub.storageGate.isProbing() || SessionHub.storageGate.isVerifying(),
            verifiedSnapshot = v,
            cachedDecision = cachedDecision,
            nowMs = nowMs,
        )
        val stSb = StringBuilder()
        stSb.append("Selected folder: ${st?.selectedFolderLabel ?: "none selected"}\n")
        stSb.append("Storage target: ${st?.let { "${it.kind} — ${it.description}" } ?: "none selected"}\n")
        SessionHub.savedStorageNote?.let { stSb.append("Note: $it\n") }
        val capDecision = v?.decision ?: cachedDecision
        if (capDecision != null) {
            val c = capDecision.capacity
            stSb.append("Capacity ${c.status}: free ${c.freeBytes?.let { "$it B" } ?: "not established"}, required ${c.requiredBytes} B\n")
            val notes = if (c.reading.notes.isEmpty()) "" else " (" + c.reading.notes.joinToString("; ") + ")"
            stSb.append("Source: ${c.reading.source}$notes\n")
        }
        stSb.append(storageState.summaryLine).append("\n")
        val bh = SessionHub.baselineHistory
        stSb.append("Baseline audio history: ${bh.status} — ${bh.detail}")
        bh.hint?.let { stSb.append("\n  Hint: $it") }
        setTextIfChanged(storageStatusView, stSb)

        // Rebuild permission buttons ONLY when receiver/permission structure actually changed
        val pending = SessionHub.registry.pendingRequest()
        val acts = PermissionActions.of(a, pending).associateBy { it.key }
        val permSig = buildString {
            a.attached.forEach { r ->
                val act = acts[r.id.key]
                append("A:${r.id.key}:${r.role}:${r.attachSeq}:${r.permission}:${act?.label}:${act?.why}:${act?.enabled}|")
            }
            a.disconnected.forEach { r -> append("D:${r.id.key}:${r.role}:${r.attachSeq}|") }
            append("P:$pending|G:${acts.size >= 2 && pending == null}")
        }
        if (permSig != lastPermSignature) {
            lastPermSignature = permSig
            SessionHub.perfStats.permBoxRebuilds.incrementAndGet()
            permBox.removeAllViews()
            for (r in a.attached) {
                permBox.addView(DeltaBoxChrome.bodyText(
                    this,
                    "${r.role ?: "receiver"}  ${r.id.deviceName}  id ${r.id.deviceId}  #${r.attachSeq}:  ${r.permission}",
                    topMarginDp = 8,
                ))
                acts[r.id.key]?.let { act ->
                    permBox.addView(DeltaBoxChrome.secondaryButton(
                        this,
                        act.label + (act.why?.let { "\n($it)" } ?: ""),
                        topMarginDp = 4,
                    ) { requestFor(act.key) }.apply { isEnabled = act.enabled })
                }
            }
            for (r in a.disconnected) {
                permBox.addView(DeltaBoxChrome.bodyText(
                    this,
                    "${r.role ?: "receiver"}  ${r.id.deviceName}  id ${r.id.deviceId}  #${r.attachSeq}:  DISCONNECTED",
                    dim = true,
                    topMarginDp = 6,
                ))
            }
            if (acts.size >= 2 && pending == null) {
                permBox.addView(DeltaBoxChrome.primaryButton(
                    this,
                    "Grant USB permission to all ${acts.size} receivers (one dialog at a time)",
                    topMarginDp = 8,
                ) { SessionHub.usb.grantAll()?.let(SessionHub::report) })
            }
        }

        val whyRaw = StartGate.reasons(
            a.readiness == Readiness.READY && a.attached.size == 2,
            v?.decision,
            v?.let { nowMs - it.atMs },
            SessionHub.busy,
        )
        val why = AcquisitionRefusalFormatter.refineStartGateReasons(whyRaw, a.readiness, a.attached.size)
        start.isEnabled = why.isEmpty()
        start.text = StartButtons.label(StartButtons.RAW_STREAM, if (why.isEmpty()) null else why.first())

        // Diagnostic full log in Advanced Setup card
        val logSb = StringBuilder()
        logSb.append("Session [${phase.label}]: ${SessionHub.status}\n")
        logSb.append(if (why.isEmpty()) "Start gate: READY (confirmation required)\n" else "Start gate: ${why.joinToString("; ")}\n")
        logSb.append("\nRecent transitions:\n").append(SessionHub.registry.log.takeLast(12).joinToString("\n"))
        setTextIfChanged(text, logSb)

        // Stop button is prominent ONLY during active acquisition; muted while stopping/finalizing; hidden while idle/terminal
        val canStop = phase == SessionPhase.STARTING || phase == SessionPhase.RUNNING
        val inShutdown = phase == SessionPhase.STOPPING || phase == SessionPhase.FINALIZING
        stopBtn.isEnabled = canStop
        stopBtn.visibility = if (canStop || inShutdown) View.VISIBLE else View.GONE
        stopBtn.backgroundTintList = ColorStateList.valueOf(if (canStop) DeltaBoxTokens.ERR else DeltaBoxTokens.MUTED)
        stopBtn.setTextColor(if (canStop) DeltaBoxTokens.TEXT else DeltaBoxTokens.TEXT_DIM)
        stopBtn.text = when (phase) {
            SessionPhase.STOPPING -> "Stopping session (draining streams)…"
            SessionPhase.FINALIZING -> "Finalizing session (sealing & analysis)…"
            else -> "Stop session"
        }

        // Standalone configurable spirit-box sweep (SB-DS1)
        val cachedSb = SessionHub.configCache.get(SessionHub.spiritBoxConfig, SessionHub.setupLabel)
        val sbVal = cachedSb.validation
        sbSeed.isEnabled = cachedSb.config.direction == SweepDirection.RANDOMIZED && !SessionHub.busy
        val sbNeed = if (sbVal.ok && sbParseError == null) cachedSb.requiredStorageBytes else 0L
        val bSnapGate = SessionHub.baselineSnapshot
        val regBlockReasons = listOfNotNull(
            if (bSnapGate.mutationInFlight || SessionHub.admissionGate.isRegistryMutationActive)
                "baseline activation/rejection in progress" else null,
            if (bSnapGate.hasUnresolvedPersistenceIssue)
                "unresolved baseline registry issue: ${bSnapGate.unresolvedIssueDetail}" else null,
        )
        val whySb = why + regBlockReasons +
            listOfNotNull(sbParseError) +
            sbVal.errors +
            listOfNotNull(
                if (sbNeed > 0) v?.decision?.capacity?.freeBytes?.takeIf { it < sbNeed }
                    ?.let { "verified free $it B < spirit-box requirement $sbNeed B" } else null,
            )
        val sbBtnEnabled = whySb.isEmpty()
        val sbBtnLabel = if (sbBtnEnabled) "Start configurable spirit-box sweep (SB-DS1)…" else "Spirit-box sweep (unavailable: ${whySb.first()})"
        sbStart.isEnabled = sbBtnEnabled; sbStart.text = sbBtnLabel
        sbSetupStartBtn.isEnabled = sbBtnEnabled; sbSetupStartBtn.text = sbBtnLabel

        val sbStatusText = buildString {
            append("Config status: ${if (sbParseError != null) SpiritBoxValidation.STATUS_REJECTED else sbVal.hardwareValidationStatus}\n")
            if (sbParseError != null) append("ERRORS: $sbParseError\n")
            if (sbVal.errors.isNotEmpty()) append("ERRORS: ${sbVal.errors.joinToString("; ")}\n")
            if (sbVal.ok && sbParseError == null) {
                append(
                    "Active channels: ${sbVal.activeChannelsHz.size} | Planned slots: ${sbVal.slots} | " +
                        "Usable/slot: ~${"%.0f".format(sbVal.expectedUsableMsPerSlot)} ms p50 (~${"%.0f".format(sbVal.worstCaseUsableMsPerSlot)} ms worst)\n",
                )
                append("Fingerprint: ${cachedSb.fingerprintSha256?.take(12)} | Standalone (no BES required)\n")
            }
            if (sbVal.warnings.isNotEmpty()) append("Notices: ${sbVal.warnings.joinToString("; ")}\n")
        }
        setTextIfChanged(sbStatus, sbStatusText)

        // Legacy sweep & M4 BES/VPR gating
        val need2 = StoragePolicy.requiredBytes(cfg2.plannedRecordingBytes)
        val why2 = why +
            listOfNotNull(v?.decision?.capacity?.freeBytes?.takeIf { it < need2 }?.let { "verified free $it B < sweep requirement $need2 B" }) +
            listOfNotNull(if (SessionHub.mode == OperatingMode.SWEEP_PLUS_FIXED_MONITOR) TunerRange.check(SessionHub.fixedMonitorHz) else null)
        startM2.isEnabled = why2.isEmpty()
        fixedMhz.isEnabled = SessionHub.mode == OperatingMode.SWEEP_PLUS_FIXED_MONITOR
        startM2.text = StartButtons.label(StartButtons.sweep(SessionHub.mode), if (why2.isEmpty()) null else why2.lastOrNull())

        val dualMode = SessionHub.mode == OperatingMode.SYNCHRONISED_DUAL_SWEEP
        val setupProblem = org.deltabox.android.m4.SetupIdentity.problem(SessionHub.setupLabel)
        val besCfg = SessionHub.besConfig
        val besPlan = BesAcquisitionPlanner.plan(besCfg)
        val besNeedBytes = StoragePolicy.requiredBytes(besPlan.storage.preflightRequiredBytes)
        val freeBytesNow = v?.decision?.capacity?.freeBytes ?: capDecision?.capacity?.freeBytes
        besConfigPanel.syncFromConfig(besCfg, enabled = !SessionHub.busy, freeBytes = freeBytesNow)
        val whyBes = why2 + regBlockReasons + besPlan.errors +
            listOfNotNull(if (!dualMode) "select Mode 1 (synchronised dual sweep) in Setup" else null) +
            listOfNotNull(setupProblem) +
            listOfNotNull(v?.decision?.capacity?.freeBytes?.takeIf { it < besNeedBytes }?.let {
                "verified free ${it / (1024L * 1024L)} MiB < BES requirement ${besNeedBytes / (1024L * 1024L)} MiB"
            })
        val whyVpr = why2 + regBlockReasons +
            listOfNotNull(if (!dualMode) "select Mode 1 (synchronised dual sweep) in Setup" else null) +
            listOfNotNull(setupProblem) +
            listOfNotNull(if (SessionHub.baseline == null) (SessionHub.baselineProblem ?: "no usable baseline") else null)
        startBes.isEnabled = whyBes.isEmpty()
        startInv.isEnabled = whyVpr.isEmpty()

        // Simple/Live circular primary Start/Stop control + mode chips + essential status strip
        val sbSelected = selectedLiveMode == LiveAcquisitionMode.SB_DS1
        styleToggleButton(liveModeSbBtn, selected = sbSelected)
        styleToggleButton(liveModeVprBtn, selected = !sbSelected)
        liveModeSbBtn.isEnabled = !SessionHub.busy
        liveModeVprBtn.isEnabled = !SessionHub.busy

        val activeModeReasons = if (sbSelected) whySb else whyVpr
        val ctrl = PrimaryControlMapper.map(phase, selectedLiveMode, activeModeReasons)
        primaryCircleBtn.render(ctrl)
        setTextIfChanged(primaryControlHelper, ctrl.helperText)
        primaryControlHelper.setTextColor(DeltaBoxChrome.toneColor(ctrl.tone))

        val bLive = SessionHub.baseline
        val baselineCompact = if (bLive != null) {
            val ageText = BaselineAgeFormatter.formatAge(bLive["created"]?.toString(), nowMs)
            "ACTIVE ($ageText, hist ${bh.status.name})"
        } else {
            "UNAVAILABLE (${SessionHub.baselineProblem ?: "none"})"
        }
        val audioUi = updateAudioMonitoringUi()
        val essentialText = buildString {
            append("Receivers: ${a.readiness.name} (${a.bindingState})   Storage: ${storageState.compactBadge}\n")
            append("Baseline:  $baselineCompact\n")
            append(audioUi.compactLiveLine)
        }
        setTextIfChanged(liveEssentialStatus, essentialText)

        val cand = SessionHub.pendingCandidate
        val bSnap = SessionHub.baselineSnapshot
        val showCand = cand != null
        candidateCard.visibility = if (showCand) View.VISIBLE else View.GONE
        val candButtonsEnabled = showCand && !SessionHub.busy && !bSnap.mutationInFlight && !bSnap.hasUnresolvedPersistenceIssue
        activateCand.isEnabled = candButtonsEnabled
        rejectCand.isEnabled = candButtonsEnabled
        if (cand != null) {
            activateCand.text = if (bSnap.opKind == BaselineOpKind.ACTIVATING) "Activating ${cand["baseline_id"]}…"
            else "Activate candidate baseline ${cand["baseline_id"]}…"
            rejectCand.text = if (bSnap.opKind == BaselineOpKind.REJECTING) "Rejecting ${cand["baseline_id"]}…"
            else "Reject candidate baseline ${cand["baseline_id"]}…"
        }
        val besSummaryTag = if (besCfg.durationMode == BesDurationMode.CONTINUOUS) {
            "Continuous • ${BesAcquisitionConfig.formatDwell(besCfg.dwellMs)}${if (besCfg.silentMonitoring) " • Silent" else ""}"
        } else {
            "${BesAcquisitionConfig.formatHms(besCfg.durationSec)} • ${BesAcquisitionConfig.formatDwell(besCfg.dwellMs)}${if (besCfg.silentMonitoring) " • Silent" else ""}"
        }
        startBes.text = if (whyBes.isEmpty()) "Run BES ($besSummaryTag)…" else "Run baseline scan (not available: ${whyBes.first()})"
        startInv.text = if (whyVpr.isEmpty()) "Start investigation (VPR, 60 s)…" else "Start investigation (not available: ${whyVpr.first()})"

        setTextIfChanged(baselineSummaryView, baselineSummaryText(nowMs))
        if (shell.activeTab == DeltaBoxTab.BASELINE || lastBaselineLabSignature == null) {
            renderBaselineLab(force = false, nowMs = nowMs)
        }
        setTextIfChanged(eventsSummaryView, eventsSummaryText())
        updateMarkEventUi()
        updateEventsMarksUi(force = false)
        setTextIfChanged(labSessionSummaryView, labReadinessText())

        // DIAG-W1 gating
        run {
            val dw = org.deltabox.android.diag.DiagW1Protocol
            val (dv, thermal, _) = diagChoice()
            val needD = StoragePolicy.requiredBytes(dw.config(dv.id).base.plannedRecordingBytes)
            val whyD = why + listOfNotNull(
                v?.decision?.capacity?.freeBytes?.takeIf { it < needD }?.let { "verified free $it B < DIAG-W1 ${dv.id} requirement $needD B" },
                dw.declarationProblem(diagLabelA.text.toString(), diagLabelB.text.toString(), thermal),
            )
            startDiag.isEnabled = whyD.isEmpty()
            startDiag.text = if (whyD.isEmpty()) "DIAG-W1 ${dv.id} diagnostic run…" else "DIAG-W1 (not available: ${whyD.last()})"
        }

        renderLiveOnly(recordTiming = false)
        SessionHub.perfStats.recordRenderNs(System.nanoTime() - t0, structural = true)
    }

    private fun updateMarkEventUi() {
        val phase = SessionHub.phase
        val canMark = phase == SessionPhase.RUNNING && SessionHub.runningM3 != null
        val ledger = SessionHub.eventLedger
        val activeSid = SessionHub.activeSessionId
        val activeCount = if (activeSid != null && ledger != null) ledger.countForSession(activeSid) else 0
        val totalSaved = ledger?.savedCount() ?: 0
        val totalPending = ledger?.pendingCount() ?: 0
        val totalFailed = ledger?.failedCount() ?: 0
        val totalEvents = ledger?.allEvents()?.size ?: 0
        val errText = SessionHub.lastMarkError ?: ledger?.lastWriteError

        markEventBtn.isEnabled = canMark
        if (canMark) {
            markEventBtn.text = if (activeCount > 0) "MARK EVENT  (#${activeCount + 1})" else "MARK EVENT"
            markEventBtn.backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.OK)
            markEventBtn.setTextColor(DeltaBoxTokens.ON_BRAND)
            val badgeText = when {
                errText != null || totalFailed > 0 -> "WRITE ERROR ($totalFailed FAIL)"
                totalPending > 0 -> "LIVE • $activeCount ($totalPending PENDING)"
                activeCount > 0 -> "LIVE • $activeCount MARK${if (activeCount == 1) "" else "S"}"
                else -> "LIVE READY"
            }
            val badgeTone = when {
                errText != null || totalFailed > 0 -> StatusTone.ERROR
                totalPending > 0 -> StatusTone.WARN
                else -> StatusTone.OK
            }
            setTextIfChanged(markEventBadge, badgeText)
            setTextColorIfChanged(markEventBadge, DeltaBoxChrome.toneColor(badgeTone))
        } else {
            markEventBtn.text = when (phase) {
                SessionPhase.STARTING -> "MARK EVENT (starting…)"
                SessionPhase.STOPPING, SessionPhase.FINALIZING -> "MARK EVENT (sealing…)"
                else -> "MARK EVENT (active session required)"
            }
            markEventBtn.backgroundTintList = ColorStateList.valueOf(DeltaBoxTokens.MUTED)
            markEventBtn.setTextColor(DeltaBoxTokens.TEXT_DIM)
            val badgeText = when {
                totalFailed > 0 || errText != null -> "$totalFailed FAILED / $totalSaved SAVED"
                totalPending > 0 -> "$totalPending PENDING / $totalSaved SAVED"
                totalSaved > 0 -> "$totalSaved SAVED"
                else -> "IDLE"
            }
            val badgeTone = when {
                totalFailed > 0 || errText != null -> StatusTone.ERROR
                totalPending > 0 -> StatusTone.WARN
                else -> StatusTone.MUTED
            }
            setTextIfChanged(markEventBadge, badgeText)
            setTextColorIfChanged(markEventBadge, DeltaBoxChrome.toneColor(badgeTone))
        }

        val latest = SessionHub.lastMarkedEvent ?: ledger?.latestEvent()
        if (latest != null) {
            val rxA = latest.receivers["RX-A"]?.formatCompact() ?: "RX-A: UNAVAILABLE"
            val rxB = latest.receivers["RX-B"]?.formatCompact() ?: "RX-B: UNAVAILABLE"
            val notePart = if (latest.note.isNotBlank()) "\nNote: ${latest.note}" else ""
            val summary = buildString {
                if (errText != null) append("! ERROR: $errText\n")
                append("Last mark #${latest.seq} at ${latest.formatElapsed()} [${latest.category.label}] • ${latest.persistenceState.badge} (${latest.sessionId})\n")
                append("  $rxA\n  $rxB\n")
                append("  Audio: ${latest.listeningMode}")
                if (latest.uncertaintyPresent) append(" • Uncertainty preserved")
                if (latest.persistenceState == LedgerPersistenceState.FAILED && !latest.ledgerError.isNullOrBlank()) {
                    append("\n  ! Ledger save FAILED: ${latest.ledgerError}")
                }
                if (latest.sessionMarksSealedOk == false) {
                    append("\n  ! Session seal FAILED: ${latest.sessionMarksError ?: "operator_marks.jsonl not sealed"}")
                }
                append(notePart)
            }
            setTextIfChanged(markEventLastSummary, summary)
            markAnnotateLatestBtn.visibility = View.VISIBLE
            markAnnotateLatestBtn.text = if (latest.note.isNotBlank() || latest.category != OperatorEventCategory.UNCLASSIFIED) {
                "Edit Note / Category on Mark #${latest.seq}…"
            } else {
                "Add Note / Category to Mark #${latest.seq}…"
            }
        } else if (errText != null) {
            setTextIfChanged(markEventLastSummary, "! ERROR: $errText\nNo operator marks persisted yet.")
            markAnnotateLatestBtn.visibility = View.GONE
        } else {
            setTextIfChanged(markEventLastSummary, "No operator marks recorded yet. Tap MARK EVENT during an active acquisition.")
            markAnnotateLatestBtn.visibility = View.GONE
        }
        markViewEventsBtn.text = if (totalFailed > 0) {
            "Open Marked Events ($totalEvents • $totalFailed FAILED)…"
        } else {
            "Open Marked Events ($totalEvents)…"
        }
    }

    private fun updateEventsMarksUi(force: Boolean) {
        styleToggleButton(eventsScopeLatestBtn, selected = !eventsScopeAll)
        styleToggleButton(eventsScopeAllBtn, selected = eventsScopeAll)
        val ledger = SessionHub.eventLedger
        val all = ledger?.allEvents().orEmpty()
        val latestSid = SessionHub.activeSessionId
            ?: SessionHub.lastResult?.get("run_id")?.toString()
            ?: all.maxByOrNull { it.sessionId }?.sessionId
        val targetSid = if (eventsScopeAll) null else latestSid
        val shown = ledger?.filteredEvents(sessionId = targetSid, category = eventsSelectedCategory).orEmpty()
        val savedCount = all.count { it.persistenceState == LedgerPersistenceState.SAVED }
        val pendingCount = all.count { it.persistenceState == LedgerPersistenceState.PENDING }
        val failedCount = all.count { it.persistenceState == LedgerPersistenceState.FAILED }
        val errText = SessionHub.lastMarkError ?: ledger?.lastWriteError

        val sig = "${ledger?.version ?: 0L}|$eventsScopeAll|$targetSid|${eventsSelectedCategory?.name}|${shown.size}|$savedCount|$pendingCount|$failedCount|$errText"
        if (!force && sig == lastEventsRenderSignature) return
        lastEventsRenderSignature = sig

        val badgeLabel = when {
            failedCount > 0 -> "${shown.size} / ${all.size} • $failedCount FAIL"
            pendingCount > 0 -> "${shown.size} / ${all.size} • $pendingCount PEND"
            else -> "${shown.size} / ${all.size}"
        }
        val badgeTone = when {
            failedCount > 0 || errText != null -> StatusTone.ERROR
            pendingCount > 0 -> StatusTone.WARN
            shown.isNotEmpty() -> StatusTone.OK
            else -> StatusTone.MUTED
        }
        setTextIfChanged(eventsMarksBadge, badgeLabel)
        setTextColorIfChanged(eventsMarksBadge, DeltaBoxChrome.toneColor(badgeTone))

        val sessionsCount = all.map { it.sessionId }.distinct().size
        val scopeLabel = if (eventsScopeAll) "all $sessionsCount session(s)" else "session ${targetSid ?: "none"}"
        val statusSummary = buildString {
            append("Showing ${shown.size} mark(s) for $scopeLabel • Saved: $savedCount")
            if (pendingCount > 0) append(" | Pending: $pendingCount")
            if (failedCount > 0) append(" | FAILED: $failedCount")
            append(" • Tap Edit to set category or note (Phase 4G playback ready).")
            if (errText != null) append("\n! Persistence warning: $errText")
        }
        setTextIfChanged(eventsLedgerSummary, statusSummary)

        eventsMarksListBox.removeAllViews()
        if (shown.isEmpty()) {
            eventsMarksListBox.addView(
                DeltaBoxChrome.bodyText(
                    this,
                    if (all.isEmpty()) "No marked events recorded yet. Use MARK EVENT in the Live tab during an active acquisition."
                    else "No marked events match the current filter.",
                    dim = true,
                    topMarginDp = 6,
                ),
            )
            return
        }
        for (ev in shown.take(50)) {
            val rxA = ev.receivers["RX-A"]?.formatCompact() ?: "RX-A: UNAVAILABLE"
            val rxB = ev.receivers["RX-B"]?.formatCompact() ?: "RX-B: UNAVAILABLE"
            val sealTag = when {
                ev.sessionMarksSealedOk == false -> "SESSION SEAL FAILED"
                ev.sessionSealPrefix != null -> "SEALED (${ev.sessionSealPrefix})"
                else -> ev.sessionStatus
            }
            val persistTag = when (ev.persistenceState) {
                LedgerPersistenceState.SAVED -> "LEDGER SAVED"
                LedgerPersistenceState.PENDING -> "LEDGER PENDING"
                LedgerPersistenceState.FAILED -> "LEDGER FAILED"
            }
            val itemText = buildString {
                append("#${ev.seq}  •  ${ev.formatElapsed()}  •  ${ev.category.label}  •  $sealTag  •  $persistTag\n")
                append("Session: ${ev.sessionId}   ID: ${ev.eventId.take(8)}\n")
                append("  $rxA\n  $rxB\n")
                append("  Audio: ${ev.listeningMode} (${ev.outputDevice.ifBlank { "output" }})")
                if (ev.uncertaintyPresent) append("\n  Uncertainty: preserved (non-VALID receiver observation)")
                if (ev.persistenceState == LedgerPersistenceState.FAILED) {
                    append("\n  ! Ledger persistence FAILED: ${ev.ledgerError ?: "unknown I/O error"}")
                }
                if (ev.sessionMarksSealedOk == false) {
                    append("\n  ! Session operator_marks.jsonl NOT sealed: ${ev.sessionMarksError ?: "write/seal failure"}")
                }
                if (ev.note.isNotBlank()) {
                    val prov = if (ev.annotationPostSeal) "post-seal note; sealed files unchanged" else "sealed in session"
                    append("\n  Note ($prov): ${ev.note}")
                }
            }
            eventsMarksListBox.addView(
                DeltaBoxChrome.insetMono(this, sizeSp = 11.5f, selectable = true, topMarginDp = 8).apply {
                    text = itemText
                },
            )
            eventsMarksListBox.addView(
                DeltaBoxChrome.secondaryButton(this, "Edit Category / Note for Mark #${ev.seq}…", topMarginDp = 4) {
                    showEditMarkDialog(ev)
                }.apply { minHeight = DeltaBoxChrome.dp(this@MainActivity, 42) },
            )
        }
    }

    private fun showEditMarkDialog(ev: OperatorMarkRecord) {
        var selectedCat = ev.category
        val isLiveSameSession = ev.sessionId == SessionHub.activeSessionId && SessionHub.phase == SessionPhase.RUNNING
        val noteInput = DeltaBoxChrome.styledEditText(this, "Optional operator note…").apply {
            setText(ev.note)
        }
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val pad = DeltaBoxChrome.dp(this@MainActivity, 16)
            setPadding(pad, pad / 2, pad, 0)
            addView(TextView(this@MainActivity).apply {
                text = "Mark #${ev.seq} at ${ev.formatElapsed()} (${ev.sessionId})\n" +
                    if (isLiveSameSession) "Session active: annotation will be appended into live operator_marks.jsonl before sealing."
                    else "Session finalized: annotation is saved in app-private companion storage so sealed session files remain untouched."
                setTextColor(DeltaBoxTokens.TEXT_DIM)
                textSize = 12f
            })
            val rg = RadioGroup(this@MainActivity).apply {
                OperatorEventCategory.entries.forEachIndexed { idx, cat ->
                    addView(RadioButton(this@MainActivity).apply {
                        id = 6000 + idx
                        text = cat.label
                        setTextColor(DeltaBoxTokens.TEXT)
                        textSize = 13f
                    })
                }
                check(6000 + ev.category.ordinal)
                setOnCheckedChangeListener { _, id ->
                    selectedCat = OperatorEventCategory.entries[(id - 6000).coerceIn(0, OperatorEventCategory.entries.lastIndex)]
                }
            }
            addView(rg)
            addView(DeltaBoxChrome.overline(this@MainActivity, "Optional Note", topMarginDp = 8))
            addView(noteInput)
        }
        AlertDialog.Builder(this)
            .setTitle("Annotate Marked Event #${ev.seq}")
            .setView(container)
            .setPositiveButton("Save") { _, _ ->
                SessionHub.annotateOperatorEvent(
                    eventId = ev.eventId,
                    sessionId = ev.sessionId,
                    category = selectedCat,
                    note = noteInput.text.toString(),
                )
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun stepBaselineChannel(delta: Int) {
        val filtered = BaselineLabMapper.filterChannels(cachedBaselineChannels, baselineOccFilter, baselineCovFilter)
        val next = BaselineLabMapper.stepSelectedHz(filtered, baselineSelectedHz, delta)
        if (next != null && next != baselineSelectedHz) {
            baselineSelectedHz = next
            renderBaselineLab(force = true)
        }
    }

    private fun renderBaselineLab(force: Boolean = false, nowMs: Long = System.currentTimeMillis()) {
        val snap = SessionHub.baselineSnapshot
        val hist = SessionHub.inspectedBaselineHistory
        val rxSug = SessionHub.inspectedReceiverSuggestion
        val minuteBucket = nowMs / 60_000L
        val sig = "${snap.stateVersion}|${snap.opKind}|${snap.mutationInFlight}|${snap.lastError}|${snap.unresolvedIssueDetail}|${snap.auditIntegrityWarnings.size}|${snap.recoveryReport?.status}|${hist.status}|${hist.detail}|${rxSug?.rxASerial}|${rxSug?.rxBSerial}|${SessionHub.setupLabel}|$baselineOccFilter|$baselineCovFilter|$baselineSelectedHz|$baselineShaExpanded|$baselineEventsExpanded|${SessionHub.busy}|$minuteBucket"
        if (!force && sig == lastBaselineLabSignature) return
        lastBaselineLabSignature = sig

        // 0. Async registry operation / honest persistence & recovery status banner
        val bannerText: String?
        val bannerColor: Int
        val lastOut = snap.lastOutcome
        when {
            snap.opKind == BaselineOpKind.ACTIVATING -> {
                bannerText = "PERSISTING ACTIVATION… journaled atomic fsync update off main thread"
                bannerColor = DeltaBoxTokens.BRAND
            }
            snap.opKind == BaselineOpKind.REJECTING -> {
                bannerText = "PERSISTING REJECTION… journaled atomic fsync update off main thread"
                bannerColor = DeltaBoxTokens.WARN
            }
            snap.opKind == BaselineOpKind.INITIALIZING || snap.opKind == BaselineOpKind.REFRESHING || snap.opKind == BaselineOpKind.INSPECTING -> {
                bannerText = "LOADING BASELINE REGISTRY… (${snap.opKind.name})"
                bannerColor = DeltaBoxTokens.BRAND
            }
            snap.hasUnresolvedPersistenceIssue -> {
                bannerText = "BLOCKED (UNRESOLVED PERSISTENCE / RECOVERY): ${snap.unresolvedIssueDetail}\nFurther mutations and VPR investigations are blocked until resolved."
                bannerColor = DeltaBoxTokens.ERR
            }
            lastOut != null && lastOut.persistenceStatus == BaselinePersistenceStatus.INDETERMINATE -> {
                bannerText = "INDETERMINATE PERSISTENCE: ${lastOut.message}"
                bannerColor = DeltaBoxTokens.ERR
            }
            lastOut != null && lastOut.persistenceStatus == BaselinePersistenceStatus.COMMITTED_AUDIT_WARNING -> {
                bannerText = "COMMITTED WITH AUDIT / SYNC WARNING: ${lastOut.message}"
                bannerColor = DeltaBoxTokens.WARN
            }
            lastOut != null && lastOut.persistenceStatus == BaselinePersistenceStatus.FAILED_UNCOMMITTED -> {
                bannerText = "FAILED (UNCOMMITTED — DISK VERIFIED): ${lastOut.message}"
                bannerColor = DeltaBoxTokens.ERR
            }
            !snap.lastError.isNullOrBlank() -> {
                bannerText = "REFUSED / ERROR: ${snap.lastError}"
                bannerColor = DeltaBoxTokens.ERR
            }
            snap.auditIntegrityWarnings.isNotEmpty() -> {
                bannerText = "AUDIT LOG INTEGRITY WARNING (${snap.auditIntegrityWarnings.size}): ${snap.auditIntegrityWarnings.first()}"
                bannerColor = DeltaBoxTokens.WARN
            }
            snap.recoveryReport != null && (snap.recoveryReport.status == RecoveryStatus.RECOVERED_COMMITTED || snap.recoveryReport.status == RecoveryStatus.RECOVERED_ROLLED_BACK) -> {
                bannerText = "STARTUP RECOVERY (${snap.recoveryReport.status.name}): ${snap.recoveryReport.message}"
                bannerColor = DeltaBoxTokens.OK
            }
            lastOut != null && lastOut.persistenceStatus == BaselinePersistenceStatus.COMMITTED &&
                (lastOut.kind == BaselineOpKind.ACTIVATING || lastOut.kind == BaselineOpKind.REJECTING) -> {
                bannerText = "COMMITTED DURABLY: ${lastOut.message}"
                bannerColor = DeltaBoxTokens.OK
            }
            else -> {
                bannerText = null
                bannerColor = DeltaBoxTokens.TEXT_DIM
            }
        }
        if (bannerText != null) {
            baselineOpBanner.visibility = View.VISIBLE
            setTextIfChanged(baselineOpBanner, bannerText)
            setTextColorIfChanged(baselineOpBanner, bannerColor)
        } else {
            baselineOpBanner.visibility = View.GONE
        }

        // Parse & cache channels for the currently inspected model (re-parse only when model or VAD history changes)
        val modelKey = "${snap.inspectedKey}|${snap.inspectedModelResult?.hashCode()}|${hist.status}|${hist.perFrequencyVad?.size}"
        if (modelKey != cachedBaselineChannelsKey) {
            cachedBaselineChannelsKey = modelKey
            val vadMap = if (hist.status == BaselineHistoryStatus.AVAILABLE) hist.perFrequencyVad else null
            cachedBaselineChannels = BaselineLabMapper.parseChannels(
                model = snap.inspectedVerifiedModel,
                vadByHz = vadMap,
                vadStatusDetail = hist.detail,
            )
            // Keep selected channel if still present in newly selected model; otherwise select first channel
            baselineSelectedHz = cachedBaselineChannels.firstOrNull { it.hz == baselineSelectedHz }?.hz
                ?: cachedBaselineChannels.firstOrNull()?.hz
        }

        val overview = BaselineLabMapper.buildOverview(
            entry = snap.inspectedEntry,
            modelResult = snap.inspectedModelResult,
            channels = cachedBaselineChannels,
            cfg = SessionHub.defaultInvestigationConfig(),
            currentSetupLabel = SessionHub.setupLabel,
            historyState = hist,
            receiverSuggestion = rxSug,
            nowMs = nowMs,
        )

        // 1. Overview badge & body
        val (badgeLabel, badgeTone) = when {
            !snap.initialized -> "LOADING REGISTRY" to StatusTone.BRAND
            !overview.hasSelection -> "NO BASELINE" to StatusTone.MUTED
            overview.isActiveCalibration -> "ACTIVE CALIBRATION" to if (overview.isExpired || overview.compatibilityStatus == "INCOMPATIBLE") StatusTone.WARN else StatusTone.OK
            overview.lifecycleStatus == BaselineLifecycleStatus.CANDIDATE -> "READ-ONLY • CANDIDATE (NOT ACTIVE)" to StatusTone.WARN
            overview.lifecycleStatus == BaselineLifecycleStatus.SUPERSEDED -> "READ-ONLY • SUPERSEDED (NOT ACTIVE)" to StatusTone.MUTED
            overview.lifecycleStatus == BaselineLifecycleStatus.REJECTED -> "READ-ONLY • REJECTED (NOT ACTIVE)" to StatusTone.MUTED
            overview.lifecycleStatus == BaselineLifecycleStatus.INVALID -> "READ-ONLY • INVALID (NOT ACTIVE)" to StatusTone.ERROR
            else -> "READ-ONLY INSPECTION" to StatusTone.MUTED
        }
        DeltaBoxChrome.updateStatusPill(baselineOverviewBadge, badgeLabel, badgeTone)

        val overviewText = buildString {
            if (!snap.initialized) {
                append("Loading baseline registry off the main thread…")
            } else if (!overview.hasSelection) {
                append("No baseline has been recorded yet.\n")
                append("Run a 180 s BES scan above to build a candidate baseline.")
            } else {
                append("Role:            ${if (overview.isActiveCalibration) "ACTIVE CALIBRATION MODEL" else "READ-ONLY INSPECTION (${overview.lifecycleStatus.label})"}\n")
                if (!overview.isActiveCalibration) {
                    val activeId = snap.activeEntry?.get("baseline_id")?.toString() ?: "NONE"
                    val activeSha12 = snap.activeSha?.take(12) ?: "—"
                    append("Active model:    $activeId ($activeSha12)\n")
                }
                append("Baseline ID:     ${overview.baselineId}\n")
                append("Source session:  ${overview.sourceSession}\n")
                append("Model SHA-256:   ${overview.shortSha256} (tap button below for full 64-hex hash)\n")
                append("Created (UTC):   ${overview.createdIso}\n")
                append("Activated (UTC): ${overview.activationAtIso ?: "Not activated"}${overview.activationBy?.let { " by $it" } ?: ""}\n")
                append("Age / Freshness: ${overview.ageText}  •  ${overview.freshnessLabel}\n")
                append("Eligibility:     ${overview.eligibilityVerdict}  [registry ${overview.registryStatus}, ${overview.gateVersion}]\n")
                append("Compatibility:   ${overview.compatibilityStatus}  (setup '${overview.setupLabel}')\n")
                if (overview.incompatibilities.isNotEmpty()) {
                    append("  incompat:      ${overview.incompatibilities.joinToString("; ")}\n")
                }
                append("Audio history:   ${overview.audioHistoryStatus} — ${overview.audioHistoryDetail}\n")
                append("Receivers:       RX-A=${overview.rxASerial}   RX-B=${overview.rxBSerial}\n")
                append("Acquisition:     ${overview.acquisitionConfigSummary}\n")
                if (overview.classCounts.isNotEmpty()) {
                    val occ = overview.classCounts["OCCUPIED"] ?: 0
                    val qui = overview.classCounts["QUIET"] ?: 0
                    val unc = overview.classCounts["UNCERTAIN"] ?: 0
                    val uns = overview.classCounts["UNSTABLE"] ?: 0
                    val ins = overview.classCounts["INSUFFICIENT"] ?: 0
                    append("Channels (${overview.totalChannels}):  OCC=$occ  QUIET=$qui  UNCERT=$unc  UNSTAB=$uns  INSUFF=$ins\n")
                } else {
                    append("Channels:        ${BaselineLabMapper.UNAVAILABLE}\n")
                }
                if (overview.coverageFrequenciesTotal != null) {
                    append("Coverage:        FULL=${overview.coverageFull ?: 0}  REDUCED=${overview.coverageReduced ?: 0}  INSUFF=${overview.coverageInsufficient ?: 0} / ${overview.coverageFrequenciesTotal}\n")
                } else {
                    append("Coverage:        ${BaselineLabMapper.UNAVAILABLE} (BES v1 or incomplete)\n")
                }
                if (overview.excludedSlotsTotal != null) {
                    val scoredStr = overview.plannedScoredSlots?.let { " / $it planned scored" } ?: ""
                    append("Excluded slots:  ${overview.excludedSlotsTotal}$scoredStr\n")
                }
                if (overview.modelError != null) {
                    append("\nMODEL WARNING:   ${overview.modelError}\n")
                }
                if (overview.warnings.isNotEmpty()) {
                    append("Quality warns:   ${overview.warnings.joinToString("; ")}\n")
                }
                if (overview.reasons.isNotEmpty()) {
                    append("Gate reasons:    ${overview.reasons.joinToString("; ")}\n")
                }
                if (!overview.isActiveCalibration && overview.activationRefusalReasons.isNotEmpty()) {
                    append("Activation note: ${overview.activationRefusalReasons.joinToString("; ")}")
                }
            }
        }.trimEnd()
        setTextIfChanged(baselineOverviewBody, overviewText)

        baselineToggleShaBtn.text = if (baselineShaExpanded) "Hide Full SHA-256 & Provenance" else "Show Full SHA-256 & Provenance"
        baselineShaDetailView.visibility = if (baselineShaExpanded) View.VISIBLE else View.GONE
        if (baselineShaExpanded) {
            val provText = buildString {
                append("Full Model SHA-256:\n${overview.fullSha256}\n\n")
                append("Source Session: ${overview.sourceSession}\n")
                append("Source Seal:    ${overview.sourceSeal}\n")
                append("Schema:         ${overview.schemaVersion}\n")
                append("Rules Version:  ${overview.rulesVersion}\n")
                append("Gate Version:   ${overview.gateVersion}\n")
                append("Setup Label:    ${overview.setupLabel} (active setup: '${SessionHub.setupLabel}')")
            }
            setTextIfChanged(baselineShaDetailView, provText)
        }

        // 2. Filter button styles & occupancy strip
        baselineOccFilterBtns.forEach { (f, btn) -> styleToggleButton(btn, selected = f == baselineOccFilter) }
        baselineCovFilterBtns.forEach { (f, btn) -> styleToggleButton(btn, selected = f == baselineCovFilter) }

        val filtered = BaselineLabMapper.filterChannels(cachedBaselineChannels, baselineOccFilter, baselineCovFilter)
        baselineSelectedHz = BaselineLabMapper.resolveSelectedHz(filtered, baselineSelectedHz)
        baselineOccupancyStrip.updateData(cachedBaselineChannels, filtered, baselineSelectedHz)

        val stripText = if (cachedBaselineChannels.isEmpty()) {
            "No channel records available for this baseline."
        } else {
            "Showing ${filtered.size} / ${cachedBaselineChannels.size} channels " +
                "(${cachedBaselineChannels.first().mhzLabel}–${cachedBaselineChannels.last().mhzLabel}) • " +
                "Filter: ${baselineOccFilter.label} / ${baselineCovFilter.label}"
        }
        setTextIfChanged(baselineStripCountView, stripText)

        val selectedCh = filtered.firstOrNull { it.hz == baselineSelectedHz }
        val stepper = BaselineLabMapper.stepperState(filtered, baselineSelectedHz)
        baselinePrevChBtn.isEnabled = stepper.prevEnabled
        baselineNextChBtn.isEnabled = stepper.nextEnabled
        setTextIfChanged(baselineStepLabel, stepper.label)

        // 3. Detailed Channel Inspector
        if (selectedCh == null) {
            DeltaBoxChrome.updateStatusPill(baselineChannelBadge, "NO CHANNEL", StatusTone.MUTED)
            setTextIfChanged(
                baselineChannelHeaderView,
                if (cachedBaselineChannels.isEmpty()) "Select a baseline with a verified model to inspect per-channel statistics."
                else "No channels match the current occupancy & coverage filters.",
            )
            baselineQuantileView.updateQuantiles(null, null)
            setTextIfChanged(baselineRxAChannelBody, BaselineLabMapper.UNAVAILABLE)
            setTextIfChanged(baselineRxBChannelBody, BaselineLabMapper.UNAVAILABLE)
            setTextIfChanged(baselineDiffVadBody, BaselineLabMapper.UNAVAILABLE)
        } else {
            val chTone = when (selectedCh.classification) {
                "QUIET" -> StatusTone.OK
                "OCCUPIED" -> StatusTone.WARN
                "UNCERTAIN" -> StatusTone.BRAND
                "UNSTABLE" -> StatusTone.WARN
                "INSUFFICIENT" -> StatusTone.ERROR
                else -> StatusTone.MUTED
            }
            DeltaBoxChrome.updateStatusPill(baselineChannelBadge, "${selectedCh.mhzLabel} • ${selectedCh.classification}", chTone)
            val hdr = "Frequency: ${selectedCh.mhzLabel} (${selectedCh.hz} Hz)  •  Channel #${selectedCh.index + 1}/${cachedBaselineChannels.size}  •  Coverage: ${selectedCh.effectiveCoverageLabel}"
            setTextIfChanged(baselineChannelHeaderView, hdr)
            baselineQuantileView.updateQuantiles(selectedCh.rxA?.powerDbfs, selectedCh.rxB?.powerDbfs)
            setTextIfChanged(baselineRxAChannelBody, BaselineLabMapper.formatReceiverBlock(selectedCh.rxA))
            setTextIfChanged(baselineRxBChannelBody, BaselineLabMapper.formatReceiverBlock(selectedCh.rxB))
            setTextIfChanged(baselineDiffVadBody, BaselineLabMapper.formatDifferentialAndVad(selectedCh))
        }

        // 4. Historical Baseline List (read-only inspection + explicit candidate activation only; ZERO deletion)
        val ctrl = SessionHub.baselineController
        val historyItems = if (ctrl != null) {
            BaselineLabMapper.buildHistoryItems(
                entries = snap.entries,
                activeSha = snap.activeSha,
                inspectedKey = snap.inspectedKey,
                keyFn = ctrl::entryKey,
            )
        } else emptyList()

        baselineHistoryListBox.removeAllViews()
        if (historyItems.isEmpty()) {
            baselineHistoryListBox.addView(TextView(this).apply {
                text = "No baseline history recorded in this installation yet."
                textSize = 12f
                setTextColor(DeltaBoxTokens.TEXT_DIM)
                setPadding(0, DeltaBoxChrome.dp(this@MainActivity, 4), 0, DeltaBoxChrome.dp(this@MainActivity, 6))
            })
        } else {
            for (item in historyItems) {
                val entryMap = snap.entries.getOrNull(item.entryIndex)
                val row = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    val strokeColor = when {
                        item.isCurrentlyInspected -> DeltaBoxTokens.BRAND
                        item.isActiveCalibration -> DeltaBoxTokens.OK
                        else -> DeltaBoxTokens.DIVIDER
                    }
                    // Fixed 2 dp stroke thickness keeps card geometry identical when selection changes
                    background = DeltaBoxChrome.roundedRect(
                        DeltaBoxTokens.INSET,
                        DeltaBoxChrome.dp(this@MainActivity, 10).toFloat(),
                        strokeColor,
                        DeltaBoxChrome.dp(this@MainActivity, 2),
                    )
                    val p = DeltaBoxChrome.dp(this@MainActivity, 10)
                    setPadding(p, p, p, p)
                    layoutParams = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT,
                    ).apply { bottomMargin = DeltaBoxChrome.dp(this@MainActivity, 8) }

                    // Stable single-line header: baseline ID + fixed-height status badge (never wraps on inspect)
                    addView(LinearLayout(this@MainActivity).apply {
                        orientation = LinearLayout.HORIZONTAL
                        gravity = android.view.Gravity.CENTER_VERTICAL
                        layoutParams = LinearLayout.LayoutParams(
                            LinearLayout.LayoutParams.MATCH_PARENT,
                            LinearLayout.LayoutParams.WRAP_CONTENT,
                        )
                        addView(TextView(this@MainActivity).apply {
                            text = item.baselineId
                            typeface = android.graphics.Typeface.MONOSPACE
                            textSize = 12f
                            maxLines = 1
                            ellipsize = android.text.TextUtils.TruncateAt.MIDDLE
                            setTypeface(typeface, android.graphics.Typeface.BOLD)
                            setTextColor(if (item.isActiveCalibration) DeltaBoxTokens.OK else DeltaBoxTokens.TEXT)
                            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                                marginEnd = DeltaBoxChrome.dp(this@MainActivity, 6)
                            }
                        })
                        val (rowBadgeText, rowBadgeTone) = when {
                            item.isActiveCalibration -> "ACTIVE" to StatusTone.OK
                            item.isPendingCandidate -> "CANDIDATE" to StatusTone.WARN
                            item.lifecycleStatus == BaselineLifecycleStatus.INVALID -> "INVALID" to StatusTone.ERROR
                            item.lifecycleStatus == BaselineLifecycleStatus.REJECTED -> "REJECTED" to StatusTone.WARN
                            else -> "SUPERSEDED" to StatusTone.MUTED
                        }
                        addView(DeltaBoxChrome.statusPill(this@MainActivity, rowBadgeText, rowBadgeTone).apply {
                            maxLines = 1
                            textSize = 10f
                        })
                    })
                    addView(TextView(this@MainActivity).apply {
                        text = item.summaryLine + "\nRecorded: ${item.recordedIso}" +
                            (item.activationIso?.let { "  •  Activated: $it" } ?: "")
                        textSize = 11f
                        setTextColor(DeltaBoxTokens.TEXT_DIM)
                        setPadding(0, DeltaBoxChrome.dp(this@MainActivity, 4), 0, DeltaBoxChrome.dp(this@MainActivity, 6))
                    })
                    addView(LinearLayout(this@MainActivity).apply {
                        orientation = LinearLayout.HORIZONTAL
                        addView(DeltaBoxChrome.secondaryButton(
                            this@MainActivity,
                            if (item.isCurrentlyInspected) "Inspecting (read-only)" else "Inspect (read-only)",
                            topMarginDp = 0,
                        ) {
                            SessionHub.inspectBaselineEntryAsync(item.entryIndex)
                        }.apply {
                            isEnabled = !item.isCurrentlyInspected
                            textSize = 11.5f
                            maxLines = 1
                            minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 38)
                            minHeight = DeltaBoxChrome.dp(this@MainActivity, 38)
                            if (item.isCurrentlyInspected) {
                                this.strokeColor = ColorStateList.valueOf(DeltaBoxTokens.BRAND)
                                setTextColor(DeltaBoxTokens.BRAND)
                            }
                            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                                marginEnd = DeltaBoxChrome.dp(this@MainActivity, 6)
                            }
                        })
                        if (item.isPendingCandidate && entryMap != null) {
                            addView(DeltaBoxChrome.primaryButton(this@MainActivity, "Activate…", topMarginDp = 0) {
                                confirmActivateCandidate(entryMap, null)
                            }.apply {
                                isEnabled = !SessionHub.busy && !snap.mutationInFlight && !snap.hasUnresolvedPersistenceIssue
                                textSize = 11.5f
                                maxLines = 1
                                minimumHeight = DeltaBoxChrome.dp(this@MainActivity, 38)
                                minHeight = DeltaBoxChrome.dp(this@MainActivity, 38)
                                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                            })
                        }
                    })
                }
                baselineHistoryListBox.addView(row)
            }
        }

        // Expandable registry audit events
        val evCount = snap.events.size
        baselineToggleEventsBtn.text = if (baselineEventsExpanded) "Hide Registry Audit Event Log ($evCount)" else "Show Registry Audit Event Log ($evCount)"
        baselineEventsLogView.visibility = if (baselineEventsExpanded) View.VISIBLE else View.GONE
        if (baselineEventsExpanded) {
            val evText = if (snap.events.isEmpty()) {
                "No registry audit events recorded."
            } else {
                snap.events.asReversed().joinToString("\n") { ev ->
                    val seq = ev["seq"] ?: "?"
                    val kind = ev["event"] ?: "?"
                    val id = ev["baseline_id"] ?: "—"
                    val at = ev["at"] ?: "?"
                    val by = ev["by"] ?: "?"
                    val sha12 = (ev["sha256"] as? String)?.take(12) ?: "—"
                    "#$seq  $kind  $id ($sha12)  by $by  @ $at"
                }
            }
            setTextIfChanged(baselineEventsLogView, evText)
        }
    }

    private fun baselineSummaryText(nowMs: Long = System.currentTimeMillis()): String = buildString {
        val b = SessionHub.baseline
        if (b == null) {
            append("Active baseline: none usable (${SessionHub.baselineProblem ?: "none recorded"}); VPR is refused\n")
        } else {
            val fp = b["fingerprint"] as? Map<*, *>
            val ageText = BaselineAgeFormatter.formatAge(b["created"]?.toString(), nowMs)
            append(
                "Active baseline: ${b["baseline_id"]} (${SessionHub.baselineSha?.take(12)})\n" +
                    "  age: $ageText   setup: '${fp?.get("setup_label")}'\n" +
                    "  classes: ${b["class_counts"]}\n",
            )
            (b["coverage_summary"] as? Map<*, *>)?.let { cov ->
                append(
                    "  coverage: full=${cov["full"]}, reduced=${cov["reduced"]}, insufficient=${cov["insufficient"]}/${cov["frequencies_total"]}" +
                        " (excluded=${cov["excluded_slots_total"] ?: 0})\n",
                )
            }
            if (fp?.get("setup_label")?.toString() != SessionHub.setupLabel) {
                append("  SETUP MISMATCH: baseline '${fp?.get("setup_label")}' != current '${SessionHub.setupLabel}': VPR refused\n")
            }
            val bh = SessionHub.baselineHistory
            append("  audio history (${bh.storageFolder ?: "no folder"}): ${bh.status} — ${bh.detail}\n")
            bh.hint?.let { append("  hint: $it\n") }
        }
        SessionHub.pendingCandidate?.let { c ->
            val cm = SessionHub.pendingCandidateModel
            val verdict = c["quality_verdict"]?.toString() ?: "ELIGIBLE"
            append(
                "\nPending candidate: ${c["baseline_id"]} (${(c["sha256"] as? String)?.take(12)})\n" +
                    "  verdict: $verdict (${c["gate"]}) — NOT ACTIVE until operator activates\n" +
                    "  schema: ${cm?.get("schema") ?: c["schema"]}   setup: '${c["setup_label"]}'\n",
            )
            cm?.get("class_counts")?.let { append("  classes: $it\n") }
            val cov = (c["coverage_summary"] as? Map<*, *>) ?: (cm?.get("coverage_summary") as? Map<*, *>)
            cov?.let {
                append(
                    "  coverage: full=${it["full"]}, reduced=${it["reduced"]}, insufficient=${it["insufficient"]}/${it["frequencies_total"]}" +
                        " (excluded=${c["excluded_slot_count"] ?: it["excluded_slots_total"] ?: 0})\n",
                )
            }
            (c["warnings"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { w ->
                append("  warnings: ${w.joinToString("; ")}\n")
            }
        }
        SessionHub.latestBaselineOutcome?.let { last ->
            val st = last["status"]?.toString()
            val verdict = last["quality_verdict"]?.toString() ?: when (st) {
                "VALID", "CANDIDATE" -> "ELIGIBLE"
                "INVALID" -> "INELIGIBLE"
                else -> st ?: "UNKNOWN"
            }
            val id = last["baseline_id"]?.toString() ?: "?"
            val sha12 = (last["sha256"] as? String)?.take(12) ?: "?"
            val gate = last["gate"]?.toString() ?: "legacy"
            val isSameAsPending = SessionHub.pendingCandidate?.get("sha256") == last["sha256"] && st == "CANDIDATE"
            val isSameAsActive = SessionHub.baselineSha != null && SessionHub.baselineSha == last["sha256"] && st == "VALID"
            if (!isSameAsPending && !isSameAsActive) {
                append("\nLatest BES eligibility outcome (persisted): $id ($sha12)\n")
                append("  eligibility: $verdict [registry $st, $gate]\n")
                (last["source"] as? String)?.let { src ->
                    val sealPos = src.indexOf("seal ")
                    val sealTag = if (sealPos >= 0) "sealed (${src.substring(sealPos + 5).take(12)})" else src
                    append("  evidence integrity: $sealTag\n")
                }
                (last["reasons"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { r ->
                    append("  rejection reasons: ${r.joinToString("; ")}\n")
                }
                (last["warnings"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { w ->
                    append("  quality warnings: ${w.joinToString("; ")}\n")
                }
            }
        }
    }

    private fun eventsSummaryText(): String = buildString {
        val lastRes = SessionHub.lastResult
        val an = SessionHub.lastAnalysis
        if (lastRes == null && an == null) {
            append("No completed session in this app process yet.\n")
            append("Run a standalone SB-DS1 sweep, BES baseline, or VPR investigation to inspect sealed results here.")
            return@buildString
        }
        val runId = lastRes?.get("run_id")?.toString() ?: "?"
        val acqStatus = lastRes?.get("status")?.toString() ?: "?"
        val seal12 = (lastRes?.get("seal_sha256") as? String)?.take(12)
        append("Session: $runId\n")
        append("Acquisition: $acqStatus   Evidence: ${if (seal12 != null) "sealed ($seal12)" else "unsealed"}\n")
        an?.let { a ->
            append("Purpose: ${a["purpose"]}\n")
            (a["incompatibilities"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { append("Incompatible: $it\n") }
            (a["warnings"] as? List<*>)?.takeIf { it.isNotEmpty() }?.let { append("Warnings: $it\n") }
            (a["vpr"] as? Map<*, *>)?.let { v ->
                append("\nRaw VPR: ${v["outcomes"]}\n")
                append("  differential: ${v["differential"]}   common-mode: ${v["common_mode"]}\n")
                append("  positive slots (candidates for review): ${v["positive_slots"]}\n")
            }
            (a["vpr_calibration"] as? Map<*, *>)?.let { c ->
                append("\nCalibrated VPR (${c["version"]}): ${c["outcomes"]}\n")
                append("  explained: ${c["explained_candidates"]}   events: ${c["candidate_events"]}   history: ${c["audio_history"]}\n")
                append("  calibrated positive slots: ${c["positive_slots"]}\n")
            }
            (a["baseline"] as? Map<*, *>)?.let { bl ->
                append("\nBES artifact: ${bl["file"]} (${(bl["sha256"] as? String)?.take(12)})\n")
                append("  classes: ${bl["class_counts"]}\n")
            }
        }
        (lastRes?.get("r1_health_shadow") as? Map<*, *>)?.let { sh ->
            append(
                "\nR1 health shadow (${sh["mode"]}, enforcement ${sh["enforcement"]}):\n" +
                    "  would_decide=${sh["would_decide"]} faults=${sh["receiver_fault_count"]} review=${sh["review_required"]}\n",
            )
        }
    }

    private fun labReadinessText(): String = buildString {
        val lastRes = SessionHub.lastResult
        val da = lastRes?.get("dual_audio") as? Map<*, *>
        if (lastRes == null) {
            append("No dual-audio session recorded in this app process yet.\n")
            append("Phase 4G will also browse existing sealed sessions on removable SanDisk storage.")
            return@buildString
        }
        append("Last session: ${lastRes["run_id"]}\n")
        append("Status: ${lastRes["status"]}   Seal: ${(lastRes["seal_sha256"] as? String)?.take(12) ?: "unsealed"}\n")
        if (da != null) {
            val rxMap = da["receivers"] as? Map<*, *>
            val a = rxMap?.get("RX-A") as? Map<*, *>
            val b = rxMap?.get("RX-B") as? Map<*, *>
            append("Dual-audio schema: ${da["schema"]} (${da["sample_rate_hz"]} Hz, mixed=${da["mixed"]})\n")
            append("  RX-A: ${a?.get("audio_file")} (${a?.get("samples_recorded")} samples)\n")
            append("  RX-B: ${b?.get("audio_file")} (${b?.get("samples_recorded")} samples)\n")
        } else {
            append("Dual-audio metadata not present on last session.")
        }
    }

    private fun notifPrefs() = getSharedPreferences(PREFS_NOTIF, Context.MODE_PRIVATE)

    private fun markNotificationPermissionRequested() {
        notifPrefs().edit().putBoolean(KEY_NOTIF_REQUESTED, true).apply()
    }

    private fun evaluateNotificationStatus(): NotificationStatusSnapshot {
        val sdk = Build.VERSION.SDK_INT
        val permGranted = sdk < NotificationPermissionEvaluator.ANDROID_TIRAMISU_SDK ||
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED
        val nm = getSystemService(NotificationManager::class.java)
        val appEnabled = runCatching { nm.areNotificationsEnabled() }.getOrDefault(true)
        val chBlocked = runCatching {
            val ch = nm.getNotificationChannel(SessionService.CHANNEL)
            ch != null && ch.importance == NotificationManager.IMPORTANCE_NONE
        }.getOrDefault(false)
        val prevReq = notifPrefs().getBoolean(KEY_NOTIF_REQUESTED, false)
        val showRationale = sdk >= NotificationPermissionEvaluator.ANDROID_TIRAMISU_SDK &&
            shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)
        return NotificationPermissionEvaluator.evaluate(
            sdkInt = sdk,
            postNotificationsGranted = permGranted,
            appNotificationsEnabled = appEnabled,
            channelBlocked = chBlocked,
            previouslyRequested = prevReq,
            shouldShowRationale = showRationale,
        )
    }

    private fun updateNotificationUi() {
        val snap = evaluateNotificationStatus()
        DeltaBoxChrome.updateStatusPill(notifStatusBadge, snap.badgeLabel, snap.tone)
        setTextIfChanged(notifStatusBody, "${snap.summary}\n\n${snap.detail}")
        if (snap.actionLabel != null) {
            notifActionBtn.visibility = View.VISIBLE
            notifActionBtn.text = snap.actionLabel
        } else {
            notifActionBtn.visibility = View.GONE
        }
        val besLine = if (snap.isVisibleInShade) {
            "Foreground notifications: ENABLED (live status & shade Stop available)"
        } else {
            "Foreground notifications: ${snap.badgeLabel} (screen-off recording works; in-app Stop available)"
        }
        setTextIfChanged(besNotifStatusView, besLine)
        besNotifStatusView.setTextColor(if (snap.isVisibleInShade) DeltaBoxTokens.OK else DeltaBoxTokens.WARN)
    }

    private fun promptNotificationBeforeBesStart(proceedToConfirm: () -> Unit) {
        val snap = evaluateNotificationStatus()
        if (snap.availability == NotificationAvailability.NOT_REQUESTED ||
            snap.availability == NotificationAvailability.DENIED_CAN_RETRY
        ) {
            showNotificationRationaleDialog(
                positiveLabel = "Allow Notifications",
                negativeLabel = "Continue Without Notification",
                onContinue = proceedToConfirm,
            )
        } else {
            proceedToConfirm()
        }
    }

    private fun showNotificationRationaleDialog(
        positiveLabel: String,
        negativeLabel: String,
        onContinue: (() -> Unit)?,
    ) {
        AlertDialog.Builder(this)
            .setTitle("Enable background session notifications?")
            .setMessage(
                "DeltaBox uses a persistent foreground notification to show elapsed acquisition time, " +
                    "sweep progress, and a safe Stop button while running in the background or with the screen off.\n\n" +
                    "This permission is optional: denying it never blocks or invalidates scientific recording, " +
                    "and safe in-app Stop always remains available.",
            )
            .setPositiveButton(positiveLabel) { _, _ ->
                if (Build.VERSION.SDK_INT >= NotificationPermissionEvaluator.ANDROID_TIRAMISU_SDK) {
                    pendingAfterNotifPrompt = onContinue
                    notifPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                } else {
                    onContinue?.invoke()
                }
            }
            .setNegativeButton(negativeLabel) { _, _ ->
                onContinue?.invoke()
            }
            .setOnCancelListener {
                // Dismissing the rationale dialog still allows the operator to proceed or stay idle cleanly
            }
            .show()
    }

    private fun openAppNotificationSettings() {
        val intent = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
            putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
        }
        runCatching { startActivity(intent) }.onFailure {
            runCatching {
                startActivity(
                    Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                        data = Uri.fromParts("package", packageName, null)
                    },
                )
            }
        }
    }

    private class SharedPrefsKeyValueStore(ctx: Context, name: String) : KeyValueStore {
        private val sp = ctx.getSharedPreferences(name, Context.MODE_PRIVATE)
        override fun getString(key: String): String? = sp.getString(key, null)
        override fun putString(key: String, value: String) { sp.edit().putString(key, value).apply() }
    }

    companion object {
        const val REQ_TREE = 7
        private const val KEY_ACTIVE_TAB = "dbx_active_tab"
        private const val PREFS_NOTIF = "deltabox_notif_prefs"
        private const val KEY_NOTIF_REQUESTED = "post_notifications_requested"
        private const val IDLE_CLOCK_REFRESH_MS = 15_000L
        private const val DIAG_LIVE_INTERVAL_MS = 500L
    }
}
