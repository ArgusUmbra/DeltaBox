package org.deltabox.android.usb

/**
 * Receiver discovery, session identity and per-receiver permission state.  Pure Kotlin (no Android types), so the
 * whole lifecycle is unit-tested with mocks; AndroidUsb feeds it from UsbManager and its broadcasts.
 *
 * Identity.  Stock RTL-SDR Blog V3 receivers usually carry the same EEPROM serial ("00000001"), and this app never
 * writes the EEPROM.  The only topology an app can see is the bus number and device address in UsbDevice.deviceName
 * (/dev/bus/usb/BBB/DDD) plus the kernel device id; the hub port path is not exposed.  Those identify a receiver for
 * as long as it stays attached: a re-plug gets a new address and id and is a NEW receiver, never silently rebound to
 * an old role.  Which physical dongle is RX-A is therefore unverified unless the serials are unique (or the operator
 * identifies them physically); [Assessment] reports this ambiguity explicitly.
 */
data class UsbDeviceInfo(
    val deviceName: String,
    val deviceId: Int,
    val vendorId: Int,
    val productId: Int,
    val serial: String?,          // null: not readable (no permission yet) or absent
    val manufacturer: String? = null,
    val product: String? = null,
)

object RtlSdrIds {
    /** RTL2832U ids handled by librtlsdr that a Blog V3 presents (0bda:2838; 0bda:2832 for some stock dongles). */
    val KNOWN = setOf(0x0bda to 0x2838, 0x0bda to 0x2832)
    fun isRtlSdr(d: UsbDeviceInfo) = (d.vendorId to d.productId) in KNOWN
}

data class SessionIdentity(val deviceName: String, val deviceId: Int, val bus: Int?, val address: Int?) {
    val key: String get() = "$deviceName#$deviceId"

    companion object {
        private val NAME = Regex("""^/dev/bus/usb/(\d{3})/(\d{3})$""")
        fun of(d: UsbDeviceInfo): SessionIdentity {
            val m = NAME.matchEntire(d.deviceName)
            return SessionIdentity(d.deviceName, d.deviceId, m?.groupValues?.get(1)?.toInt(), m?.groupValues?.get(2)?.toInt())
        }
    }
}

/**
 * Per attached device.  PENDING: our request's system dialog is outstanding.  NO_ANSWER: the dialog closed without a
 * result for this device (dropped or dismissed); ask again.  The source of truth for GRANTED is always
 * UsbManager.hasPermission(device) for the device as it is attached NOW: it is re-checked on every scan, attach,
 * permission callback and resume.  (A detached receiver shows as DISCONNECTED: Link.DETACHED.)
 */
enum class Permission { NOT_REQUESTED, PENDING, NO_ANSWER, GRANTED, DENIED }
enum class Link { ATTACHED, DETACHED }

data class Receiver(
    val id: SessionIdentity,
    val info: UsbDeviceInfo,
    val permission: Permission,
    val link: Link,
    val role: String?,
    /** generation of this attachment: Android may reuse the same path and id after a replug, this never repeats */
    val attachSeq: Long = 0,
    val pendingSince: Long? = null,
)

enum class Readiness {
    NO_RECEIVERS,
    ONE_RECEIVER,
    TOO_MANY_RECEIVERS,
    PERMISSION_PENDING,
    PERMISSION_DENIED,
    ROLE_BINDING_REQUIRED,
    ROLE_BINDING_MISMATCH,
    READY,
}
enum class SerialStatus { UNREADABLE, DUPLICATE, UNIQUE }

data class Assessment(
    val readiness: Readiness,
    val attached: List<Receiver>,
    val serialStatus: SerialStatus,
    val notes: List<String>,
    /** receivers seen earlier in this app run and now DISCONNECTED, newest first (at most 4) */
    val disconnected: List<Receiver> = emptyList(),
    val bindingState: BindingState = BindingState.LEGACY_UNBOUND,
    val configuredBindings: RoleBindings? = null,
    val bindingProblem: String? = null,
)

/** [clock] is last so a trailing lambda (`ReceiverRegistry { t }`) is always the clock, never the log sink */
class ReceiverRegistry(private val logSink: (String) -> Unit = {},
                       private val requireBindings: Boolean = false,
                       private val clock: () -> Long = System::currentTimeMillis) {
    private val receivers = LinkedHashMap<String, Receiver>()   // key -> receiver, attached or detached
    private val _log = ArrayList<String>()
    private var lockedRoles: Map<String, String>? = null          // role -> key, fixed for a session
    private var bindingResult: BindingLoadResult = BindingLoadResult.Unconfigured
    private var lastRtlDetachAt: Long? = null
    private var reenumerations = 0                                 // RTL attach within REENUM_MS of an RTL detach
    private var seq = 0L
    val log: List<String> get() = synchronized(this) { _log.toList() }

    private fun usesPersistentBindings(): Boolean = requireBindings || bindingResult !is BindingLoadResult.Unconfigured

    @Synchronized
    fun isRolesLocked(): Boolean = lockedRoles != null

    @Synchronized
    fun currentBindingResult(): BindingLoadResult = bindingResult

    /** Apply or update persisted serial-role bindings; refused while active session roles are locked. */
    @Synchronized
    fun applyBindings(result: BindingLoadResult): String? {
        if (lockedRoles != null) return "cannot modify receiver role bindings while a session is active"
        bindingResult = when (result) {
            is BindingLoadResult.Configured -> BindingLoadResult.Configured(result.bindings.normalized())
            else -> result
        }
        assignRoles()
        note("receiver role bindings state -> ${bindingResult::class.simpleName}")
        return null
    }

    @Synchronized
    fun setBindings(bindings: RoleBindings?): String? =
        applyBindings(bindings?.let { BindingLoadResult.Configured(it.normalized()) } ?: BindingLoadResult.Unconfigured)

    /** transitions only: device path, kernel id, attachment generation, states; never serials */
    private fun note(s: String) { _log += "${clock()} $s"; logSink(s) }

    /** A full enumeration: devices missing from it are detached. */
    @Synchronized
    fun onScan(devices: List<UsbDeviceInfo>, hasPermission: (UsbDeviceInfo) -> Boolean) {
        val now = devices.filter(RtlSdrIds::isRtlSdr).associateBy { SessionIdentity.of(it).key }
        for ((k, r) in receivers) if (r.link == Link.ATTACHED && k !in now) detach(k)
        for ((k, d) in now) attach(k, d)
        reconcile { r -> now[r.id.key]?.let(hasPermission) }
        assignRoles()
    }

    @Synchronized
    fun onAttached(d: UsbDeviceInfo, hasPermission: Boolean) {
        if (!RtlSdrIds.isRtlSdr(d)) return
        val key = SessionIdentity.of(d).key
        attach(key, d)
        reconcile { r -> if (r.id.key == key) hasPermission else null }
        assignRoles()
    }

    @Synchronized
    fun onDetached(deviceName: String) {
        receivers.filter { it.value.info.deviceName == deviceName && it.value.link == Link.ATTACHED }.keys.forEach(::detach)
        assignRoles()
    }

    /** the receiver whose system permission dialog is outstanding (Android shows one at a time), if any */
    @Synchronized
    fun pendingRequest(): String? =
        receivers.entries.firstOrNull { it.value.permission == Permission.PENDING && it.value.link == Link.ATTACHED }?.key

    /** for "grant all": the next attached receiver to ask (role order), none while a dialog is outstanding */
    @Synchronized
    fun nextToRequest(): String? = if (pendingRequest() != null) null else receivers.values
        .filter { it.link == Link.ATTACHED && (it.permission == Permission.NOT_REQUESTED || it.permission == Permission.NO_ANSWER) }
        .sortedWith(ORDER).firstOrNull()?.id?.key

    /**
     * Android's answer is the truth: for each attached receiver [truth] returns hasPermission(device) or null (unknown,
     * leave as is).  A grant appears as GRANTED; a GRANTED receiver Android no longer reports becomes NOT_REQUESTED
     * (permission LOST, e.g. a replug the app did not see).  PENDING, DENIED and NO_ANSWER otherwise stay.
     * When [infoOf] is provided, newly readable metadata (e.g. EEPROM serial after permission is granted) refreshes the
     * attached entry in place without changing its attachment generation or locked role.
     */
    @Synchronized
    fun reconcile(truth: (Receiver) -> Boolean?) = reconcile(truth, null)

    @Synchronized
    fun reconcile(truth: (Receiver) -> Boolean?, infoOf: ((Receiver) -> UsbDeviceInfo?)?) {
        for ((k, r) in receivers) {
            if (r.link != Link.ATTACHED) continue
            val has = truth(r) ?: continue
            if (has) {
                val refreshedInfo = infoOf?.invoke(r)?.let { mergeInfo(r.info, it) } ?: r.info
                if (r.permission != Permission.GRANTED) {
                    receivers[k] = r.copy(permission = Permission.GRANTED, pendingSince = null, info = refreshedInfo)
                    note("${r.id.deviceName} id ${r.id.deviceId} #${r.attachSeq}: ${r.permission} -> GRANTED (UsbManager reports permission)")
                } else if (refreshedInfo != r.info) {
                    receivers[k] = r.copy(info = refreshedInfo)
                }
            } else if (r.permission == Permission.GRANTED) {
                receivers[k] = r.copy(permission = Permission.NOT_REQUESTED, info = r.info.copy(serial = null))
                note("${r.id.deviceName} id ${r.id.deviceId} #${r.attachSeq}: GRANTED -> NOT_REQUESTED (permission LOST: UsbManager no longer reports it)")
            }
        }
        assignRoles()
    }

    /** the permission dialog closed (activity resumed): a request still unanswered becomes NO_ANSWER, never stays pending */
    @Synchronized
    fun onPermissionDialogClosed(hasPermission: (String) -> Boolean) = onPermissionDialogClosed(hasPermission, null)

    @Synchronized
    fun onPermissionDialogClosed(hasPermission: (String) -> Boolean, infoOf: ((Receiver) -> UsbDeviceInfo?)?) {
        val now = clock()
        for ((k, r) in receivers) if (r.permission == Permission.PENDING && r.link == Link.ATTACHED &&
                                      now - (r.pendingSince ?: now) >= DIALOG_SETTLE_MS) {   // a request just made is still opening
            val ok = hasPermission(r.id.deviceName)
            val refreshedInfo = if (ok) infoOf?.invoke(r)?.let { mergeInfo(r.info, it) } ?: r.info else r.info
            receivers[k] = r.copy(permission = if (ok) Permission.GRANTED else Permission.NO_ANSWER, pendingSince = null, info = refreshedInfo)
            note("${r.id.deviceName} id ${r.id.deviceId} #${r.attachSeq}: PENDING -> ${if (ok) "GRANTED (seen on resume)" else "NO_ANSWER"}")
        }
        assignRoles()
    }

    @Synchronized
    fun onPermissionRequested(key: String): Long? {
        val r = receivers[key] ?: return null
        if (r.link != Link.ATTACHED || r.permission == Permission.GRANTED) return null
        receivers[key] = r.copy(permission = Permission.PENDING, pendingSince = clock())
        note("${r.id.deviceName} id ${r.id.deviceId} #${r.attachSeq}: ${r.permission} -> PENDING (request sent)")
        return r.attachSeq
    }

    fun onPermissionResult(deviceName: String, deviceId: Int, granted: Boolean, serial: String?) =
        onPermissionResult(deviceName, deviceId, null, granted, serial, null)

    /**
     * The callback for ONE request.  It applies only to the device it names AND to the same attachment generation the
     * request was made for ([requestSeq]; Android may reuse the path and id after a replug).  Anything else is stale and
     * ignored.  Afterwards every attached receiver is re-checked against [truth] (UsbManager.hasPermission).
     */
    @Synchronized
    fun onPermissionResult(deviceName: String, deviceId: Int, requestSeq: Long?, granted: Boolean, serial: String?,
                           truth: ((Receiver) -> Boolean?)?, infoOf: ((Receiver) -> UsbDeviceInfo?)? = null) {
        val key = SessionIdentity(deviceName, deviceId, null, null).key
        val r = receivers[key]
        when {
            r == null || r.link != Link.ATTACHED -> note("$deviceName id $deviceId: permission result for a device not attached now: ignored")
            requestSeq != null && requestSeq != r.attachSeq ->
                note("$deviceName id $deviceId: stale permission result (request for attachment #$requestSeq, attached now #${r.attachSeq}): ignored")
            else -> {
                val cleanSerial = serial?.takeIf { it.isNotEmpty() }
                receivers[key] = r.copy(permission = if (granted) Permission.GRANTED else Permission.DENIED, pendingSince = null,
                                        info = if (granted && cleanSerial != null) r.info.copy(serial = cleanSerial) else r.info)
                note("$deviceName id $deviceId #${r.attachSeq}: ${r.permission} -> ${if (granted) "GRANTED" else "DENIED"} (permission callback)")
            }
        }
        truth?.let { reconcile(it, infoOf) }
        assignRoles()
    }

    /** Fix the roles for a session (exactly two attached, permitted, and verified for RX-A/RX-B). Returns role -> key. */
    @Synchronized
    fun lockRoles(): Map<String, String> {
        val a = assess()
        check(a.readiness == Readiness.READY) { "cannot lock roles: ${a.readiness}${a.bindingProblem?.let { " ($it)" } ?: ""}" }
        val map = a.attached.mapNotNull { r -> r.role?.let { it to r.id.key } }.toMap()
        check(map.size == 2 && map.containsKey(RoleBindings.ROLE_RX_A) && map.containsKey(RoleBindings.ROLE_RX_B)) {
            "cannot lock roles: RX-A and RX-B must both be uniquely resolved"
        }
        lockedRoles = map
        note("roles locked $lockedRoles")
        return lockedRoles!!
    }

    @Synchronized
    fun unlockRoles() { lockedRoles = null; assignRoles() }

    /** Roles whose locked receiver is no longer attached (lost during the session). */
    @Synchronized
    fun lostRoles(): List<String> = lockedRoles.orEmpty().filter { (_, k) -> receivers[k]?.link != Link.ATTACHED }.keys.sorted()

    @Synchronized
    fun receiver(key: String): Receiver? = receivers[key]

    @Synchronized
    fun assess(): Assessment {
        val roleOrder = compareBy<Receiver>(
            { when (it.role) { RoleBindings.ROLE_RX_A -> 0; RoleBindings.ROLE_RX_B -> 1; else -> 2 } },
            { it.id.bus ?: Int.MAX_VALUE },
            { it.id.address ?: Int.MAX_VALUE },
            { it.id.deviceId },
        )
        val att = receivers.values.filter { it.link == Link.ATTACHED }.sortedWith(roleOrder)
        val notes = ArrayList<String>()
        val serials = att.map { it.info.serial }
        val serialStatus = when {
            att.isEmpty() || serials.any { it.isNullOrEmpty() } -> SerialStatus.UNREADABLE
            serials.toSet().size < serials.size -> SerialStatus.DUPLICATE
            else -> SerialStatus.UNIQUE
        }
        when (serialStatus) {
            SerialStatus.UNREADABLE -> notes += "EEPROM serials not readable before permission: identity is USB topology only"
            SerialStatus.DUPLICATE -> notes += "receivers share the EEPROM serial ${serials.first()}: roles are bound to " +
                "USB bus/address for this attachment only; the physical dongle behind each role is UNVERIFIED"
            SerialStatus.UNIQUE -> notes += "unique EEPROM serials: each role can be tied to a physical dongle by serial"
        }
        if (att.size == 2 && att[0].id.bus != att[1].id.bus) notes += "receivers are on different USB buses"

        val persistent = usesPersistentBindings()
        val configured = (bindingResult as? BindingLoadResult.Configured)?.bindings
        var bindingState = BindingState.LEGACY_UNBOUND
        var bindingProblem: String? = null

        if (persistent) {
            when (val br = bindingResult) {
                is BindingLoadResult.Unconfigured -> {
                    bindingState = BindingState.UNCONFIGURED
                    bindingProblem = "receiver role bindings not configured; explicitly assign RX-A and RX-B by verified serial in Setup"
                }
                is BindingLoadResult.Invalid -> {
                    bindingState = BindingState.INVALID
                    bindingProblem = "saved receiver role binding is invalid (${br.reason}); reconfigure in Setup"
                }
                is BindingLoadResult.Configured -> {
                    val hasA = att.any { it.role == RoleBindings.ROLE_RX_A }
                    val hasB = att.any { it.role == RoleBindings.ROLE_RX_B }
                    when {
                        att.size > 2 -> {
                            bindingState = BindingState.AMBIGUOUS
                            bindingProblem = "${att.size} receivers attached; disconnect extra receiver so only bound RX-A and RX-B remain"
                        }
                        serialStatus == SerialStatus.DUPLICATE -> {
                            bindingState = BindingState.AMBIGUOUS
                            bindingProblem = "duplicate EEPROM serial detected; bound RX-A/RX-B roles cannot be verified"
                        }
                        att.any { it.permission == Permission.GRANTED && it.info.serial.isNullOrEmpty() } -> {
                            bindingState = BindingState.AMBIGUOUS
                            bindingProblem = "permitted receiver has unreadable EEPROM serial; bound roles cannot be verified"
                        }
                        hasA && hasB && att.size == 2 -> {
                            bindingState = BindingState.MATCHED
                        }
                        else -> {
                            bindingState = BindingState.INCOMPLETE
                            val missing = ArrayList<String>()
                            if (!hasA) missing += "RX-A (${br.bindings.rxASerial})"
                            if (!hasB) missing += "RX-B (${br.bindings.rxBSerial})"
                            val unexpected = att.filter { it.permission == Permission.GRANTED && it.role == null && !it.info.serial.isNullOrEmpty() }
                                .mapNotNull { it.info.serial }
                            bindingProblem = "missing bound ${missing.joinToString(" and ")}" +
                                (if (unexpected.isNotEmpty()) "; unexpected receiver serial(s) ${unexpected.joinToString(", ")} attached" else "")
                        }
                    }
                }
            }
            bindingProblem?.let { notes += it }
        }

        val readiness = when {
            att.isEmpty() -> Readiness.NO_RECEIVERS
            att.size == 1 -> Readiness.ONE_RECEIVER
            att.size > 2 -> Readiness.TOO_MANY_RECEIVERS
            att.any { it.permission == Permission.DENIED } -> Readiness.PERMISSION_DENIED
            att.any { it.permission != Permission.GRANTED } -> Readiness.PERMISSION_PENDING
            persistent && (bindingState == BindingState.UNCONFIGURED || bindingState == BindingState.INVALID) ->
                Readiness.ROLE_BINDING_REQUIRED
            persistent && bindingState != BindingState.MATCHED ->
                Readiness.ROLE_BINDING_MISMATCH
            else -> Readiness.READY
        }
        if (att.size > 2) notes += "${att.size} RTL-SDR receivers attached: exactly two are required; none is chosen"
        if (reenumerations > 0) notes += "$reenumerations receiver re-enumeration(s) seen (detach then attach within " +
            "${REENUM_MS / 1000} s; check hub power): a re-enumerated receiver is new and needs permission again"
        att.filter { it.permission == Permission.NO_ANSWER }
            .forEach { notes += "${it.role ?: it.id.deviceName}: permission request got no answer; request again" }
        lostRoles().forEach { notes += "role $it LOST: its receiver detached during the session" }
        val gone = receivers.values.filter { it.link == Link.DETACHED && receivers.values.none { a -> a.link == Link.ATTACHED && a.id.key == it.id.key } }
            .sortedByDescending { it.attachSeq }.take(4)
        return Assessment(readiness, att, serialStatus, notes, gone, bindingState, configured, bindingProblem)
    }

    /** Refresh newly readable metadata (e.g. EEPROM serial once permission is granted) without losing existing fields. */
    private fun mergeInfo(old: UsbDeviceInfo, fresh: UsbDeviceInfo): UsbDeviceInfo {
        val serial = fresh.serial?.takeIf { it.isNotEmpty() } ?: old.serial
        val manufacturer = fresh.manufacturer ?: old.manufacturer
        val product = fresh.product ?: old.product
        return if (serial == old.serial && manufacturer == old.manufacturer && product == old.product) old
        else old.copy(serial = serial, manufacturer = manufacturer, product = product)
    }

    /** a device not attached under this key gets a NEW attachment generation, starting NOT_REQUESTED (then reconciled) */
    private fun attach(key: String, d: UsbDeviceInfo) {
        val old = receivers[key]
        if (old != null && old.link == Link.ATTACHED) {            // same attachment: refresh newly readable metadata only
            val updated = mergeInfo(old.info, d)
            if (updated != old.info) receivers[key] = old.copy(info = updated)
            return
        }
        receivers[key] = Receiver(SessionIdentity.of(d), d, Permission.NOT_REQUESTED, Link.ATTACHED, null, attachSeq = ++seq)
        val t = clock()
        val since = lastRtlDetachAt?.let { t - it }
        val re = since != null && since in 0..REENUM_MS
        if (re) reenumerations++
        note("attached ${d.deviceName} id ${d.deviceId} #$seq" + if (re) " (RE-ENUMERATION? an RTL receiver detached $since ms ago)" else "")
    }

    private fun detach(key: String) {
        val r = receivers[key] ?: return
        receivers[key] = r.copy(link = Link.DETACHED, pendingSince = null)
        lastRtlDetachAt = clock()
        note("${r.id.deviceName} id ${r.id.deviceId} #${r.attachSeq}: ${r.permission} -> DISCONNECTED (role ${r.role})")
    }

    private fun assignRoles() {
        val locked = lockedRoles
        if (locked != null) {                                    // a session keeps its roles; lost stays lost
            val byKey = locked.entries.associate { (role, k) -> k to role }
            for ((k, r) in receivers) receivers[k] = r.copy(role = byKey[k])
            return
        }
        if (usesPersistentBindings()) {
            val att = receivers.values.filter { it.link == Link.ATTACHED }
            val configured = (bindingResult as? BindingLoadResult.Configured)?.bindings
            val readableSerials = att.mapNotNull { it.info.serial?.takeIf(String::isNotEmpty) }
            val hasDuplicateSerial = readableSerials.toSet().size < readableSerials.size
            val roles = LinkedHashMap<String, String>()
            if (configured != null && att.size <= 2 && !hasDuplicateSerial) {
                for (r in att) {
                    if (r.permission == Permission.GRANTED) {
                        configured.roleFor(r.info.serial)?.let { role ->
                            if (role !in roles.values) roles[r.id.key] = role
                        }
                    }
                }
            }
            for ((k, r) in receivers) receivers[k] = r.copy(role = roles[k])
            return
        }
        val att = receivers.values.filter { it.link == Link.ATTACHED }.sortedWith(ORDER)
        val roles = if (att.size == 2) mapOf(att[0].id.key to "RX-A", att[1].id.key to "RX-B") else emptyMap()
        for ((k, r) in receivers) receivers[k] = r.copy(role = roles[k])
    }

    companion object {
        const val REENUM_MS = 5_000L
        /** a PENDING request younger than this is still opening its dialog when the activity resumes */
        const val DIALOG_SETTLE_MS = 1_500L
        /** deterministic order for the session: bus, then address, then kernel id */
        val ORDER = compareBy<Receiver>({ it.id.bus ?: Int.MAX_VALUE }, { it.id.address ?: Int.MAX_VALUE }, { it.id.deviceId })
    }
}

/** One permission button: always tied to one attached device (its session key), never to a role slot. */
data class PermissionAction(val key: String, val label: String, val enabled: Boolean, val why: String?)

object PermissionActions {
    /**
     * A button for EVERY attached receiver that is not GRANTED, whether or not it has a role (one, two or three
     * attached).  While one receiver's system dialog is outstanding the others are disabled (Android shows one dialog
     * at a time); the receiver whose dialog is open keeps its button so a lost dialog can be re-raised.
     */
    fun of(a: Assessment, pendingKey: String?): List<PermissionAction> = a.attached.filter { it.permission != Permission.GRANTED }.map { r ->
        val who = "${r.role ?: "receiver"} (${r.id.deviceName})"
        val label = when (r.permission) {
            Permission.NOT_REQUESTED -> "Grant USB permission: $who"
            else -> "Grant USB permission again: $who - ${r.permission}"
        }
        val blocked = pendingKey != null && pendingKey != r.id.key
        PermissionAction(r.id.key, label, !blocked, if (blocked) "another receiver's permission dialog is open" else null)
    }
}
