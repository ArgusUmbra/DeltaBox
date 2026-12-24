package org.deltabox.android.m5

/**
 * Per-channel baseline/VPR comparability (port of bes_plan/1 compatibility()).  Never silent: every VPR channel is
 * COMPARABLE or NOT COMPARABLE with a reason; calibrated questions answer INSUFFICIENT DATA on NOT COMPARABLE channels,
 * and a VPR with fewer than [REFUSE_BELOW] comparable channels is REFUSED.  The observations come from a plan preview
 * or from an execution's actual record ([ExecutionReport.observations]).  The legacy M4 baseline/VPR pairing keeps
 * its own existing rules (m4/Baselines.kt) and does not use this.
 */
object Compatibility {
    const val REFUSE_BELOW = 0.5

    /** what a session observed (or plans to observe) on one channel; separated visits use the provisional 1 s rule */
    data class ChannelObs(val hz: Int, val visits: Int, val separatedVisits: Int)
    data class Channel(val status: String, val reason: String)
    data class Result(val verdict: String, val comparable: Int, val channels: Int, val perChannel: Map<Int, Channel>)

    fun observations(p: Preview): Map<Int, ChannelObs> = p.perChannel.mapValues { (hz, c) -> ChannelObs(hz, c.visits, c.separatedVisits) }

    fun check(baseline: Preview, vpr: Preview, baselineKeys: Map<String, Any?>, vprKeys: Map<String, Any?>): Result =
        check(observations(baseline), observations(vpr), baselineKeys, vprKeys)

    fun check(baseline: Map<Int, ChannelObs>, vpr: Map<Int, ChannelObs>, baselineKeys: Map<String, Any?>, vprKeys: Map<String, Any?>): Result {
        val mism = (baselineKeys.keys + vprKeys.keys).filter { baselineKeys[it] != vprKeys[it] }.sorted()
        val per = vpr.values.filter { it.visits > 0 }.associate { v ->
            val b = baseline[v.hz]
            v.hz to when {
                mism.isNotEmpty() -> Channel("NOT COMPARABLE", "acquisition settings differ: ${mism.joinToString()}")
                b == null || b.visits == 0 -> Channel("NOT COMPARABLE", "the baseline never observed this channel")
                b.separatedVisits < Envelope.MIN_VISITS_BASELINE ->
                    Channel("NOT COMPARABLE", "the baseline has ${b.separatedVisits} separated visits (< ${Envelope.MIN_VISITS_BASELINE})")
                else -> Channel("COMPARABLE", "")
            }
        }
        val ok = per.values.count { it.status == "COMPARABLE" }
        val frac = ok.toDouble() / maxOf(per.size, 1)
        val verdict = if (per.isNotEmpty() && ok == per.size) "COMPATIBLE" else if (frac < REFUSE_BELOW) "REFUSED" else "PARTIAL"
        return Result(verdict, ok, per.size, per)
    }
}
