package org.deltabox.android.m5

/**
 * Device preflight for a scan configuration (011A-M1.5; preview only, nothing is started).  [evaluate] is pure: the
 * snapshot is gathered separately ([AndroidPreflight] on the device, fakes in tests).  Each check states whether its
 * value was MEASURED now or in the last sealed session, is an ESTIMATE, or is NOT_MEASURED.
 */
enum class CheckStatus { PASS, WARN, FAIL, NOT_MEASURED }

data class Check(val name: String, val status: CheckStatus, val value: String, val limit: String, val basis: Basis)

data class DeviceSnapshot(
    /** serials of the two attached, permitted receivers (null: unreadable); empty when not two */
    val receiverSerials: List<String?>,
    val receiversReady: Boolean,
    /** documented receiver inventory: EEPROM serial -> physical receivers carrying it (a serial may be shared) */
    val inventory: Map<String, List<String>>,
    /** the physical receivers this setup is meant to use (D1 and D3 today) */
    val expectedReceivers: Set<String>,
    val freeStorageMb: Double?,
    val batteryPercent: Int?,
    val charging: Boolean?,
    /** PowerManager thermal status 0 NONE .. 6 SHUTDOWN; null when unavailable */
    val thermalStatus: Int?,
    /** from the last sealed session's manifest: late callbacks, dropped monitor chunks, worst per-second gap */
    val lastLateCallbacks: Int?, val lastDroppedChunks: Int?, val lastMaxGapMs: Double?,
    /** from the last session's DSP throughput preflight (x real time, minimum of monitor and FM) */
    val lastDspXRealtime: Double?,
)

data class PreflightResult(val checks: List<Check>) {
    val ok: Boolean get() = checks.none { it.status == CheckStatus.FAIL }
    /** true only when both receivers are identified by serials unique in the inventory: never on an ambiguous match */
    val verifiedPairing: Boolean get() = checks.any { it.name == IDENTIFICATION && it.status == CheckStatus.PASS }
}

const val IDENTIFICATION = "receiver identification (physical)"
const val ROLE_ASSIGNMENT = "receiver role assignment (this session)"

enum class IdentityStatus { IDENTIFIED_BY_UNIQUE_SERIAL, AMBIGUOUS, NOT_IN_INVENTORY, UNREADABLE }

/**
 * Receiver identification, kept apart from role assignment.  A serial identifies a physical receiver only when exactly
 * one receiver in the documented inventory carries it; a shared serial (D1 and the retired D2 both report 00000001) is
 * AMBIGUOUS and never a verified identity.  Undocumented tuner register signatures (R4) are not used.  An EEPROM serial
 * is reprogrammable, so even a unique match is identification by inventory, not authentication.
 */
object ReceiverIdentity {
    fun classify(serial: String?, inventory: Map<String, List<String>>): Pair<IdentityStatus, List<String>> = when {
        serial == null -> IdentityStatus.UNREADABLE to emptyList()
        serial !in inventory -> IdentityStatus.NOT_IN_INVENTORY to emptyList()
        inventory.getValue(serial).size == 1 -> IdentityStatus.IDENTIFIED_BY_UNIQUE_SERIAL to inventory.getValue(serial)
        else -> IdentityStatus.AMBIGUOUS to inventory.getValue(serial)
    }
}

object Preflight {
    const val MAX_THERMAL_STATUS = 1                 // LIGHT
    const val LONG_PLAN_MS = 600_000L                // plans longer than 10 min need more battery
    const val MIN_BATTERY = 20
    const val MIN_BATTERY_LONG = 50
    const val MAX_GAP_MS = 30.0                      // the existing late-callback limit

    fun evaluate(p: Preview, d: DeviceSnapshot): PreflightResult {
        val c = mutableListOf<Check>()
        c += Check("plan grade", when (p.grade) { Grade.BLOCKED -> CheckStatus.FAIL; Grade.PROVISIONAL -> CheckStatus.WARN; else -> CheckStatus.PASS },
            p.grade.name, "not BLOCKED; PROVISIONAL needs a validation session", Basis.MEASURED)
        val ids = d.receiverSerials
        val two = d.receiversReady && ids.size == 2
        c += Check(ROLE_ASSIGNMENT, if (two) CheckStatus.PASS else CheckStatus.FAIL, if (two) "two permitted receivers" else "${ids.size} ready",
            "roles RX-A / RX-B bound to USB bus and address for this session only; not a physical identity", Basis.MEASURED)
        val cls = ids.map { ReceiverIdentity.classify(it, d.inventory) }
        val named = cls.flatMap { it.second }.toSet()
        val desc = ids.zip(cls).joinToString("; ") { (s, c) -> "${s ?: "unreadable"}: ${c.first}${if (c.second.isEmpty()) "" else " ${c.second}"}" }
        c += when {
            !two -> Check(IDENTIFICATION, CheckStatus.FAIL, desc.ifEmpty { "no receivers" }, "two receivers", Basis.MEASURED)
            cls.any { it.first != IdentityStatus.IDENTIFIED_BY_UNIQUE_SERIAL } || named != d.expectedReceivers ->
                Check(IDENTIFICATION, CheckStatus.FAIL, desc, "both receivers identified by serials unique in the inventory as " +
                    "${d.expectedReceivers.sorted()}; an ambiguous serial is NOT a verified pairing (receiver-identity milestone: " +
                    "prerequisite for live configurable-BES acquisition)", Basis.MEASURED)
            else -> Check(IDENTIFICATION, CheckStatus.PASS, desc, "identified by inventory (EEPROM serials; not authentication)", Basis.MEASURED)
        }
        val need = p.storageMb.value!! * Envelope.STORAGE_MARGIN
        c += if (d.freeStorageMb == null) Check("storage", CheckStatus.NOT_MEASURED, "unknown", "%.0f MB free".format(need), Basis.NOT_MEASURED)
        else Check("storage", if (d.freeStorageMb >= need) CheckStatus.PASS else CheckStatus.FAIL, "%.0f MB free".format(d.freeStorageMb),
            ">= %.0f MB (2 x expected %.0f MB, expected from measured rates)".format(need, p.storageMb.value), Basis.MEASURED)
        c += Check("expected duration and size", CheckStatus.PASS, "%d s, %.0f MB".format(p.streamMs / 1000, p.storageMb.value),
            "information", Basis.ESTIMATE)
        val minBat = if (p.streamMs > LONG_PLAN_MS) MIN_BATTERY_LONG else MIN_BATTERY
        c += if (d.batteryPercent == null) Check("battery", CheckStatus.NOT_MEASURED, "unknown", ">= $minBat % or charging", Basis.NOT_MEASURED)
        else Check("battery", if (d.batteryPercent >= minBat || d.charging == true) CheckStatus.PASS else CheckStatus.FAIL,
            "${d.batteryPercent} %${if (d.charging == true) ", charging" else ""}", ">= $minBat % or charging", Basis.MEASURED)
        c += Check("power draw", CheckStatus.WARN, "about %.1f W for both receivers".format(p.receiverPowerW.value),
            "unmeasured on this hardware", Basis.ESTIMATE)
        c += if (d.thermalStatus == null) Check("thermal", CheckStatus.NOT_MEASURED, "unavailable", "<= LIGHT", Basis.NOT_MEASURED)
        else Check("thermal", if (d.thermalStatus <= MAX_THERMAL_STATUS) CheckStatus.PASS else CheckStatus.FAIL,
            "status ${d.thermalStatus}", "<= $MAX_THERMAL_STATUS (LIGHT); never measured beyond 180 s", Basis.MEASURED)
        c += if (d.lastLateCallbacks == null) Check("USB acquisition health", CheckStatus.NOT_MEASURED, "no sealed session yet",
            "no late callbacks, no drops, gaps <= 30 ms", Basis.NOT_MEASURED)
        else Check("USB acquisition health",
            if (d.lastLateCallbacks == 0 && (d.lastDroppedChunks ?: 0) == 0 && (d.lastMaxGapMs ?: 0.0) <= MAX_GAP_MS) CheckStatus.PASS else CheckStatus.WARN,
            "late ${d.lastLateCallbacks}, dropped ${d.lastDroppedChunks}, max gap ${d.lastMaxGapMs} ms (last session)",
            "no late callbacks, no drops, gaps <= 30 ms", Basis.MEASURED)
        c += if (d.lastDspXRealtime == null) Check("CPU headroom", CheckStatus.NOT_MEASURED, "no throughput preflight yet",
            "plan load <= 1/3 core", Basis.NOT_MEASURED)
        else {
            val load = p.dspLoadOneCore.value!! * Measured.MONITOR_X_REALTIME_MIN / d.lastDspXRealtime
            Check("CPU headroom", if (load <= 1 / Measured.REQUIRED_X_REALTIME) CheckStatus.PASS else CheckStatus.FAIL,
                "%.2f of one core (last throughput %.1fx real time)".format(load, d.lastDspXRealtime), "<= 0.33 core", Basis.MEASURED)
        }
        return PreflightResult(c)
    }
}
