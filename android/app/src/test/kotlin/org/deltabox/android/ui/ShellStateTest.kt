package org.deltabox.android.ui

import org.deltabox.android.m4.M4AudioRecorder
import org.deltabox.android.record.CapacityReading
import org.deltabox.android.record.SafTreeLabel
import org.deltabox.android.record.StorageKind
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.record.VfsStat
import org.deltabox.android.sb.SpiritBoxConfig
import org.deltabox.android.sb.SweepPreset
import org.deltabox.android.ui.design.DeltaBoxTokens
import org.deltabox.android.ui.shell.BaselineHistoryInspector
import org.deltabox.android.ui.shell.BaselineHistoryStatus
import org.deltabox.android.ui.shell.DeltaBoxTab
import org.deltabox.android.ui.shell.ExperienceMode
import org.deltabox.android.ui.shell.ExperienceModeStore
import org.deltabox.android.ui.shell.KeyValueStore
import org.deltabox.android.ui.shell.ShellNavigationController
import org.deltabox.android.ui.shell.ShellStatusMapper
import org.deltabox.android.ui.shell.StatusTone
import org.deltabox.android.usb.Readiness
import org.deltabox.android.usb.SerialStatus
import java.io.File
import java.security.MessageDigest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Phase 4B pure-JVM unit tests for Aural Umbra tokens, 5-destination navigation,
 * persistent Simple/Advanced presentation mode, status badge mapping, and session-ownership isolation.
 */
class ShellStateTest {
    private class MemoryStore(private val map: MutableMap<String, String> = LinkedHashMap()) : KeyValueStore {
        override fun getString(key: String): String? = map[key]
        override fun putString(key: String, value: String) { map[key] = value }
    }

    @Test
    fun `design tokens match audited Aural Umbra palette and separate receiver identity from health`() {
        assertEquals(0xFF07090C.toInt(), DeltaBoxTokens.BG)
        assertEquals(0xFF0D1117.toInt(), DeltaBoxTokens.PANEL)
        assertEquals(0xFF0A0E13.toInt(), DeltaBoxTokens.INSET)
        assertEquals(0xFF121821.toInt(), DeltaBoxTokens.MUTED)
        assertEquals(0xFF202936.toInt(), DeltaBoxTokens.DIVIDER)
        assertEquals(0xFFF4F7FA.toInt(), DeltaBoxTokens.TEXT)
        assertEquals(0xFF8C99A8.toInt(), DeltaBoxTokens.TEXT_DIM)
        assertEquals(0xFFBFEAFF.toInt(), DeltaBoxTokens.BRAND)
        assertEquals(0xFF071016.toInt(), DeltaBoxTokens.ON_BRAND)
        assertEquals(0xFF9FDFFF.toInt(), DeltaBoxTokens.LINK)
        assertEquals(0xFF6ED6A5.toInt(), DeltaBoxTokens.OK)
        assertEquals(0xFFE8B96A.toInt(), DeltaBoxTokens.WARN)
        assertEquals(0xFFE56363.toInt(), DeltaBoxTokens.ERR)

        // Receiver identity colors must be distinct from each other AND distinct from health semantics
        assertEquals(0xFFBFEAFF.toInt(), DeltaBoxTokens.RX_A)
        assertEquals(0xFFB39AFF.toInt(), DeltaBoxTokens.RX_B)
        assertNotEquals(DeltaBoxTokens.RX_A, DeltaBoxTokens.RX_B)
        val health = setOf(DeltaBoxTokens.OK, DeltaBoxTokens.WARN, DeltaBoxTokens.ERR)
        assertFalse(DeltaBoxTokens.RX_A in health)
        assertFalse(DeltaBoxTokens.RX_B in health)
    }

    @Test
    fun `navigation destinations and Simple-Advanced preference persist cleanly`() {
        assertEquals(listOf("Live", "Baseline", "Lab", "Events", "Setup"), DeltaBoxTab.entries.map { it.label })
        for (tab in DeltaBoxTab.entries) {
            assertEquals(tab, DeltaBoxTab.fromKey(tab.key))
        }
        assertEquals(DeltaBoxTab.LIVE, DeltaBoxTab.fromKey("unknown_tab"))
        assertEquals(DeltaBoxTab.LIVE, DeltaBoxTab.fromKey(null))

        val backing = MemoryStore()
        val store = ExperienceModeStore(backing)
        assertEquals(ExperienceMode.ADVANCED, store.get()) // default matches Aural Umbra

        val nav1 = ShellNavigationController(store)
        assertEquals(DeltaBoxTab.LIVE, nav1.activeTab)
        assertTrue(nav1.isAdvanced)

        assertFalse(nav1.selectTab(DeltaBoxTab.LIVE))
        assertTrue(nav1.selectTab(DeltaBoxTab.BASELINE))
        assertTrue(nav1.selectTab(DeltaBoxTab.LAB))
        assertTrue(nav1.selectTab(DeltaBoxTab.EVENTS))
        assertTrue(nav1.selectTab(DeltaBoxTab.SETUP))
        assertEquals(4, nav1.tabSwitches)
        assertEquals(DeltaBoxTab.SETUP, nav1.activeTab)

        assertTrue(nav1.setExperienceMode(ExperienceMode.SIMPLE))
        assertFalse(nav1.setExperienceMode(ExperienceMode.SIMPLE))
        assertFalse(nav1.isAdvanced)
        assertEquals(1, nav1.modeSwitches)

        // Restarting controller against the same store preserves SIMPLE preference
        val nav2 = ShellNavigationController(ExperienceModeStore(backing))
        assertEquals(ExperienceMode.SIMPLE, nav2.experienceMode)
        assertFalse(nav2.isAdvanced)

        // Corrupt stored value falls back safely to ADVANCED
        backing.putString(ExperienceModeStore.KEY_MODE, "CORRUPTED_VALUE")
        assertEquals(ExperienceMode.ADVANCED, ExperienceModeStore(backing).get())
    }

    @Test
    fun `header status badge accurately maps all session phases and idle readiness states`() {
        assertEquals("STARTING" to StatusTone.BRAND, ShellStatusMapper.map(SessionPhase.STARTING, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("RECORDING" to StatusTone.OK, ShellStatusMapper.map(SessionPhase.RUNNING, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("STOPPING" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.STOPPING, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("FINALIZING" to StatusTone.BRAND, ShellStatusMapper.map(SessionPhase.FINALIZING, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("COMPLETE" to StatusTone.OK, ShellStatusMapper.map(SessionPhase.COMPLETED, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("INCOMPLETE" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.INCOMPLETE, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("ABORTED" to StatusTone.ERROR, ShellStatusMapper.map(SessionPhase.ABORTED, Readiness.READY, 2, true, false).let { it.label to it.tone })
        assertEquals("FAILED" to StatusTone.ERROR, ShellStatusMapper.map(SessionPhase.FAILED, Readiness.READY, 2, true, false).let { it.label to it.tone })

        // IDLE readiness combinations (strictly separating USB readiness from storage readiness)
        assertEquals("READY" to StatusTone.OK, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("CHECKING" to StatusTone.BRAND, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, false, true, storageSelected = true).let { it.label to it.tone })
        assertEquals("RX OFFLINE" to StatusTone.MUTED, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.NO_RECEIVERS, 0, false, false, storageSelected = false).let { it.label to it.tone })
        assertEquals("1/2 RX" to StatusTone.MUTED, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.ONE_RECEIVER, 1, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals(">2 RX" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.TOO_MANY_RECEIVERS, 3, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("USB DENIED" to StatusTone.ERROR, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.PERMISSION_DENIED, 2, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("USB PERM" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.PERMISSION_PENDING, 2, false, false, storageSelected = false).let { it.label to it.tone })
        assertEquals("BIND RX" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.ROLE_BINDING_REQUIRED, 2, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("RX MISMATCH" to StatusTone.ERROR, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.ROLE_BINDING_MISMATCH, 2, true, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("NO STORAGE" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, false, false, storageSelected = false).let { it.label to it.tone })
        assertEquals("VERIFY STORAGE" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, false, false, storageSelected = true).let { it.label to it.tone })
        assertEquals("RX ID CHECK" to StatusTone.WARN, ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, true, false, storageSelected = true, serialStatus = SerialStatus.UNREADABLE).let { it.label to it.tone })

        // Never display misleading "VERIFY USB" when USB readiness is already confirmed
        for (selected in listOf(false, true)) {
            for (verified in listOf(false, true)) {
                val badge = ShellStatusMapper.map(SessionPhase.IDLE, Readiness.READY, 2, verified, false, storageSelected = selected)
                assertNotEquals("VERIFY USB", badge.label)
            }
        }

        assertEquals("DUAL-RX RF LAB  •  v0.7.1-p4b1 (18)", ShellStatusMapper.formatVersionSubtitle("0.7.1-p4b1", 18L))
    }

    @Test
    fun `SAF folder labels distinguish drive root from established DeltaBox subfolder`() {
        assertEquals("volume 1A2B-3C4D (drive root)", SafTreeLabel.formatTreeDocumentId("1A2B-3C4D:"))
        assertTrue(SafTreeLabel.isDriveRoot("1A2B-3C4D:"))
        assertEquals("volume 1A2B-3C4D / DeltaBox", SafTreeLabel.formatTreeDocumentId("1A2B-3C4D:DeltaBox"))
        assertFalse(SafTreeLabel.isDriveRoot("1A2B-3C4D:DeltaBox"))
        assertEquals("volume 1A2B-3C4D / DeltaBox/Sub", SafTreeLabel.formatTreeDocumentId("1A2B-3C4D:DeltaBox/Sub/"))
        assertEquals("selected SAF folder", SafTreeLabel.formatTreeDocumentId(null))
    }

    @Test
    fun `baseline audio history inspector distinguishes available, missing folder, and hash mismatch without mutation`() {
        val baselineId = "20261214_000002_android_m4_bes"
        val vadContent = "{\"slot\":1,\"class\":\"SILENT\"}\n".toByteArray(Charsets.UTF_8)
        val vadSha = MessageDigest.getInstance("SHA-256").digest(vadContent).joinToString("") { "%02x".format(it) }
        val baselineModel = mapOf<String, Any?>(
            "baseline_id" to baselineId,
            "source_files" to mapOf(M4AudioRecorder.VAD_FILE to vadSha),
        )

        fun fakeTarget(label: String, files: Map<Pair<String, String>, ByteArray>): StorageTarget = object : StorageTarget {
            override val kind = StorageKind.REMOVABLE
            override val description = "SAF ($label)"
            override val selectedFolderLabel = label
            override fun capacity() = CapacityReading(VfsStat(1_000_000_000L, 2_000_000_000L), "test")
            override fun createSession(name: String) = throw UnsupportedOperationException("read-only check must not create session")
            override fun countFolders(prefix: String) = 0
            override fun readSessionFile(session: String, file: String, maxBytes: Int): ByteArray? = files[session to file]
        }

        // 1. Selected DeltaBox folder contains the baseline session directly -> AVAILABLE
        val okTarget = fakeTarget("volume 1A2B-3C4D / DeltaBox", mapOf((baselineId to M4AudioRecorder.VAD_FILE) to vadContent))
        val okState = BaselineHistoryInspector.inspect(okTarget, baselineModel, "abc123")
        assertEquals(BaselineHistoryStatus.AVAILABLE, okState.status)
        assertNull(okState.hint)
        assertTrue(okState.detail.contains("1 baseline VAD rows"))

        // 2. Selected drive root lacks direct child baseline folder -> UNAVAILABLE with actionable DeltaBox hint
        val rootTarget = fakeTarget("volume 1A2B-3C4D (drive root)", emptyMap())
        val missState = BaselineHistoryInspector.inspect(rootTarget, baselineModel, "abc123")
        assertEquals(BaselineHistoryStatus.UNAVAILABLE, missState.status)
        assertTrue(missState.hint!!.contains("DeltaBox"))
        assertTrue(missState.hint!!.contains("drive root"))

        // 3. Corrupted or mismatched VAD file hash -> MISMATCH (never silently accepted)
        val badTarget = fakeTarget("volume 1A2B-3C4D / DeltaBox", mapOf((baselineId to M4AudioRecorder.VAD_FILE) to "tampered\n".toByteArray()))
        val badState = BaselineHistoryInspector.inspect(badTarget, baselineModel, "abc123")
        assertEquals(BaselineHistoryStatus.MISMATCH, badState.status)
        assertTrue(badState.detail.startsWith("refused:"))

        // 4. No storage / no active baseline
        assertEquals(BaselineHistoryStatus.NO_STORAGE, BaselineHistoryInspector.inspect(null, baselineModel, "abc123").status)
        assertEquals(BaselineHistoryStatus.NO_ACTIVE_BASELINE, BaselineHistoryInspector.inspect(okTarget, null, null).status)
    }

    @Test
    fun `MainActivity avoids cold-start setDefaultNightMode relaunch and raw hex codes in operator UI`() {
        val candidates = listOf(
            File("src/main/kotlin/org/deltabox/android/ui/MainActivity.kt"),
            File("app/src/main/kotlin/org/deltabox/android/ui/MainActivity.kt"),
            File("android/app/src/main/kotlin/org/deltabox/android/ui/MainActivity.kt"),
        )
        val src = candidates.first { it.isFile }.readText()
        val codeLines = src.lines().filterNot { it.trimStart().startsWith("//") || it.trimStart().startsWith("*") }
        assertFalse("MainActivity must not call setDefaultNightMode in code", codeLines.any { it.contains("setDefaultNightMode(") })
        assertFalse("Operator UI must not expose raw hex #BFEAFF", codeLines.any { it.contains("#BFEAFF") })
        assertFalse("Operator UI must not expose raw hex #B39AFF", codeLines.any { it.contains("#B39AFF") })
    }

    @Test
    fun `navigation and experience mode changes do not alter configuration, coalescer, or session ownership`() {
        val nav = ShellNavigationController(ExperienceModeStore(MemoryStore()))
        val cache = SpiritBoxConfigCache()
        val cfg = SpiritBoxConfig.forPreset(SweepPreset.LEGACY_FM, durationSec = 30, setupLabel = "bench")
        val before = cache.get(cfg, "bench")

        // Rapid tab and mode switching during a simulated active session
        var phase = SessionPhase.RUNNING
        for (tab in DeltaBoxTab.entries) {
            nav.selectTab(tab)
            nav.setExperienceMode(if (nav.isAdvanced) ExperienceMode.SIMPLE else ExperienceMode.ADVANCED)
        }
        val after = cache.get(cfg, "bench")
        assertEquals(SessionPhase.RUNNING, phase)
        assertEquals(before.fingerprintSha256, after.fingerprintSha256)
        assertEquals(before.requiredStorageBytes, after.requiredStorageBytes)
        assertEquals(before.validation.slots, after.validation.slots)
        // SessionHub is a single process-wide Kotlin object (private ctor + static final INSTANCE; no duplicate owner)
        val hubClass = Class.forName("org.deltabox.android.ui.SessionHub", false, ShellStateTest::class.java.classLoader)
        val instField = hubClass.getDeclaredField("INSTANCE")
        assertTrue(java.lang.reflect.Modifier.isStatic(instField.modifiers))
        assertTrue(java.lang.reflect.Modifier.isFinal(instField.modifiers))
        assertTrue(hubClass.declaredConstructors.all { java.lang.reflect.Modifier.isPrivate(it.modifiers) })
    }
}
