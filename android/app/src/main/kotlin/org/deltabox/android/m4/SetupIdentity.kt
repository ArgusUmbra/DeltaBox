package org.deltabox.android.m4

/**
 * 010Q: the operator's setup label (antennas, placement, cables) is part of the baseline fingerprint, so it must be a
 * deliberate declaration.  010P ran with the in-memory default "default-setup" because the label was not kept across
 * the app update; a blank label or a placeholder now refuses BES and VPR before anything is touched.  Two different
 * labels are never compatible (BaselineRegistry.forInvestigation, the verifier's compatibility layer).
 */
object SetupIdentity {
    const val MAX_LENGTH = 64
    /** labels that declare nothing; "default-setup" is the pre-010Q in-memory default */
    val PLACEHOLDERS = setOf("default-setup", "default", "setup", "test", "none", "unknown")
    private val ALLOWED = Regex("[A-Za-z0-9][A-Za-z0-9._ -]*")

    /** why [label] cannot identify a setup, or null when it can */
    fun problem(label: String?): String? {
        val l = label?.trim().orEmpty()
        return when {
            l.isEmpty() -> "no setup label declared"
            l.lowercase() in PLACEHOLDERS -> "'$l' is a placeholder, not a declared setup"
            l.length > MAX_LENGTH -> "setup label longer than $MAX_LENGTH characters"
            !ALLOWED.matches(l) -> "setup label may contain only letters, digits, space, '.', '_' and '-'"
            else -> null
        }
    }
}
