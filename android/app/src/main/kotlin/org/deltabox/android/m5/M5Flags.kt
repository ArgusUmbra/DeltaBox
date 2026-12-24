package org.deltabox.android.m5

/**
 * Feature flags for the configurable-BES preview (011A-M1.5).  All default OFF.  They live in their own preferences
 * file ([FILE]), never in the app's main preferences, so the existing settings and the baseline registry are untouched
 * whether a flag is read or written.  No flag connects a configuration to acquisition: that path does not exist in
 * this build.
 */
interface FlagStore {
    fun get(key: String): Boolean?
    fun put(key: String, value: Boolean)
}

class M5Flags(private val store: FlagStore) {
    companion object {
        const val FILE = "deltabox_m5_flags"
        const val BES_MODES = "bes_modes_preview"           // show the configurable-BES planner (preview only)
        const val ALLOW_PROVISIONAL = "allow_provisional"   // reserved for the acquisition milestone; no effect here
        val ALL = listOf(BES_MODES, ALLOW_PROVISIONAL)
    }

    fun enabled(key: String): Boolean {
        require(key in ALL) { "unknown flag $key" }
        return store.get(key) ?: false
    }

    fun set(key: String, value: Boolean) {
        require(key in ALL) { "unknown flag $key" }
        store.put(key, value)
    }
}

class SharedPrefsFlagStore(context: android.content.Context) : FlagStore {
    private val prefs = context.getSharedPreferences(M5Flags.FILE, android.content.Context.MODE_PRIVATE)
    override fun get(key: String): Boolean? = if (prefs.contains(key)) prefs.getBoolean(key, false) else null
    override fun put(key: String, value: Boolean) { prefs.edit().putBoolean(key, value).apply() }
}
