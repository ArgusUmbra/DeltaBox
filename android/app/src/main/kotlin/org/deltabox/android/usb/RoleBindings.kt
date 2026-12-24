package org.deltabox.android.usb

import org.deltabox.android.record.JsonRead
import org.deltabox.android.record.StorageTarget
import org.deltabox.android.ui.shell.KeyValueStore

/**
 * Operator-confirmed persistent mapping from physical RTL-SDR EEPROM serials to DeltaBox logical roles.
 * Never hardcoded to specific dongles; must be explicitly confirmed by the operator on each installation.
 */
data class RoleBindings(
    val rxASerial: String,
    val rxBSerial: String,
) {
    init {
        require(isValidSerial(rxASerial)) { "RX-A serial must be non-blank and printable" }
        require(isValidSerial(rxBSerial)) { "RX-B serial must be non-blank and printable" }
        require(rxASerial.trim() != rxBSerial.trim()) { "RX-A and RX-B cannot bind to the same serial ($rxASerial)" }
    }

    fun normalized(): RoleBindings = RoleBindings(rxASerial.trim(), rxBSerial.trim())

    fun roleFor(serial: String?): String? = when (serial?.trim()) {
        rxASerial.trim() -> ROLE_RX_A
        rxBSerial.trim() -> ROLE_RX_B
        else -> null
    }

    companion object {
        const val ROLE_RX_A = "RX-A"
        const val ROLE_RX_B = "RX-B"
        const val SCHEMA = "deltabox.receiver_role_bindings/1"

        fun isValidSerial(s: String?): Boolean {
            val t = s?.trim().orEmpty()
            return t.isNotEmpty() && t.length <= 128 && t.none { it < ' ' }
        }
    }
}

sealed class BindingLoadResult {
    object Unconfigured : BindingLoadResult()
    data class Configured(val bindings: RoleBindings) : BindingLoadResult()
    data class Invalid(val reason: String) : BindingLoadResult()
}

enum class BindingState {
    /** Test-only backward-compatible mode when persistent role binding is not enabled on ReceiverRegistry. */
    LEGACY_UNBOUND,
    /** Production fail-closed state: operator has not yet confirmed RX-A/RX-B serial bindings. */
    UNCONFIGURED,
    /** Persisted role binding configuration is corrupted, incomplete, or assigns duplicate serials. */
    INVALID,
    /** Both configured RX-A and RX-B serials are uniquely matched to attached, permitted receivers. */
    MATCHED,
    /** One or both configured receivers are absent, disconnected, or unmatched. */
    INCOMPLETE,
    /** Attached receivers cannot be unambiguously verified (unreadable serials, duplicates, or >2 attached). */
    AMBIGUOUS,
}

/**
 * Pure-JVM persistent store for [RoleBindings] backed by [KeyValueStore] (SharedPreferences on Android).
 * Fails closed on partial, duplicate, unknown-schema, or corrupted persisted state.
 */
class RoleBindingStore(private val store: KeyValueStore) {
    fun load(): BindingLoadResult {
        val schema = store.getString(KEY_SCHEMA)
        val rawA = store.getString(KEY_RX_A_SERIAL)
        val rawB = store.getString(KEY_RX_B_SERIAL)
        if (schema == null && rawA == null && rawB == null) return BindingLoadResult.Unconfigured
        if (schema != RoleBindings.SCHEMA) {
            return BindingLoadResult.Invalid("unsupported or corrupted binding schema '$schema'")
        }
        if (!RoleBindings.isValidSerial(rawA) || !RoleBindings.isValidSerial(rawB)) {
            return BindingLoadResult.Invalid("missing or invalid RX-A/RX-B serial in saved binding")
        }
        val a = rawA!!.trim()
        val b = rawB!!.trim()
        if (a == b) {
            return BindingLoadResult.Invalid("saved binding assigns identical serial '$a' to both RX-A and RX-B")
        }
        return BindingLoadResult.Configured(RoleBindings(a, b))
    }

    fun save(bindings: RoleBindings): RoleBindings {
        val clean = bindings.normalized()
        store.putString(KEY_SCHEMA, RoleBindings.SCHEMA)
        store.putString(KEY_RX_A_SERIAL, clean.rxASerial)
        store.putString(KEY_RX_B_SERIAL, clean.rxBSerial)
        return clean
    }

    companion object {
        const val PREFS_NAME = "deltabox_receiver_roles"
        const val KEY_SCHEMA = "schema"
        const val KEY_RX_A_SERIAL = "rx_a_serial"
        const val KEY_RX_B_SERIAL = "rx_b_serial"
    }
}

/**
 * Read-only informational suggestion extracted from an active baseline's sealed manifest.json.
 * Never automatically applied or treated as operator authorization.
 */
data class BaselineReceiverSuggestion(
    val baselineId: String,
    val rxASerial: String,
    val rxBSerial: String,
) {
    fun matches(bindings: RoleBindings?): Boolean =
        bindings != null && bindings.rxASerial == rxASerial && bindings.rxBSerial == rxBSerial

    companion object {
        fun fromStorage(storage: StorageTarget?, baseline: Map<String, Any?>?): BaselineReceiverSuggestion? {
            val id = baseline?.get("baseline_id")?.toString()?.takeIf { it.isNotBlank() } ?: return null
            if (storage == null) return null
            val bytes = runCatching { storage.readSessionFile(id, "manifest.json", maxBytes = 2 shl 20) }.getOrNull() ?: return null
            return fromManifestBytes(id, bytes)
        }

        fun fromManifestBytes(baselineId: String, bytes: ByteArray): BaselineReceiverSuggestion? = runCatching {
            val m = JsonRead.parse(bytes.toString(Charsets.UTF_8)) as? Map<*, *> ?: return null
            val rx = m["receivers"] as? Map<*, *> ?: return null
            val sa = ((rx["RX-A"] as? Map<*, *>)?.get("identity") as? Map<*, *>)?.get("serial")?.toString()?.trim()
            val sb = ((rx["RX-B"] as? Map<*, *>)?.get("identity") as? Map<*, *>)?.get("serial")?.toString()?.trim()
            if (RoleBindings.isValidSerial(sa) && RoleBindings.isValidSerial(sb) && sa != sb) {
                BaselineReceiverSuggestion(baselineId, sa!!, sb!!)
            } else null
        }.getOrNull()
    }
}
