"""Gain policy (Phases 009G/009H): ONE decision, decide(), used by the receiver start gate and by the evaluator.

Phase 009F: the start gate allowed the gain picked by pick_gain_band to be one tuner step from the predeclared
value while the frozen evaluator required an exact match; P1 picked 7.7 dB instead of 3.7 dB.  009G part 3: the
adaptive pick is marginal (decisive probe within ~1 dB of rms 30) and moved with a measured ~2 dB band-level change.

gain_policy/2 FIXED_PREDECLARED (operator decision 009H: P1 3.7 dB, OUTER-P2 8.7 dB):
  - each receiver is set to its predeclared gain; NOTHING picks or changes a gain.  The applied gain is the tuner's
    readback after setting it and must equal the predeclared value exactly (0 steps)
  - clipping / level preflight at the applied gain BEFORE streaming: clip_stats (benchmarks.retune, the measure
    pick_gain_band uses) at every policy probe; at each: clip_frac <= max_clip and rms <= max_rms
  - the readback after the preflight must still equal the applied gain (no silent change)
  - the preflight is bounded: it must finish within preflight_max_s_per_receiver; its RF reads are fixed by the
    policy (len(probe_hz) x 2 x 262144 bytes per receiver, about 2.1 s at 1.024 MS/s) and are recorded per probe
  - adaptive selection: not performed (diagnostic_adaptive_pick must be false).  The per-probe preflight record IS
    the drift log: the same probes, at the same fixed gains, in every run
gate() raises; evaluate() re-decides from acquisition_start.json["gain_policy"]; both call decide()."""

VERSION = "gain_policy/2"
MODE = "FIXED_PREDECLARED"
PROBE_HZ = (89_000_000, 92_000_000, 95_000_000, 98_000_000, 100_000_000, 102_000_000, 105_000_000, 107_000_000)
BYTES_PER_PROBE = 2 * 262144                         # clip_stats: two read_sync calls of 262144 bytes
DEFAULT = {"version": VERSION, "mode": MODE, "tolerance_steps": 0, "max_clip": 1e-4, "max_rms": 30.0,
           "probe_hz": list(PROBE_HZ), "preflight_max_s_per_receiver": 5.0, "diagnostic_adaptive_pick": False}


class GainPolicyError(Exception):
    pass


def validate_policy(policy):
    if not isinstance(policy, dict) or policy.get("version") != VERSION or policy.get("mode") != MODE:
        raise GainPolicyError(f"unknown gain policy {policy!r}")
    if policy.get("tolerance_steps") != 0:
        raise GainPolicyError("FIXED_PREDECLARED requires tolerance_steps 0")
    if not policy.get("probe_hz") or set(policy["probe_hz"]) != set(PROBE_HZ):
        raise GainPolicyError("probe frequencies differ from the policy definition")
    if policy.get("diagnostic_adaptive_pick") is not False:
        raise GainPolicyError("adaptive gain selection is not part of FIXED_PREDECLARED")
    t = policy.get("preflight_max_s_per_receiver")
    if not isinstance(t, (int, float)) or not 0 < t <= 10:
        raise GainPolicyError("preflight_max_s_per_receiver must be in (0, 10] s")
    if set(policy) != set(DEFAULT):
        raise GainPolicyError(f"unexpected policy fields {sorted(set(policy) ^ set(DEFAULT))}")
    return policy


def preflight_rf_bytes(policy=DEFAULT):
    return len(policy["probe_hz"]) * BYTES_PER_PROBE


def decide(role, applied, table, expected, safety_scan, policy=DEFAULT, applied_after=None, preflight_s=None):
    """-> {"ok", "reasons", ...}.  applied / applied_after: tuner readback (0.1 dB) before / after the preflight;
    table: the tuner's gain table; expected: {role: gain}; safety_scan: {probe_hz: {"rms", "clip_frac"}} at the
    applied gain; preflight_s: its duration."""
    validate_policy(policy)
    reasons = []
    exp = (expected or {}).get(role)
    if exp is None:
        reasons.append("no predeclared gain for this role")
    elif not table or exp not in table:
        reasons.append(f"predeclared gain {exp} is not in the tuner gain table")
    if applied is None or applied != exp:
        reasons.append(f"applied gain {applied} != predeclared {exp}")
    if applied_after is None or applied_after != applied:
        reasons.append(f"gain readback after the preflight {applied_after} != applied {applied}")
    if preflight_s is None or preflight_s > policy["preflight_max_s_per_receiver"]:
        reasons.append(f"preflight duration {preflight_s} s outside its bound {policy['preflight_max_s_per_receiver']} s")
    scan = {int(k): v for k, v in (safety_scan or {}).items()}
    missing = [f for f in policy["probe_hz"] if f not in scan]
    if missing:
        reasons.append(f"safety scan missing probes {missing}")
    over = {f: v for f, v in scan.items() if not (v.get("clip_frac", 1.0) <= policy["max_clip"]
                                                  and v.get("rms", float("inf")) <= policy["max_rms"])}
    if over:
        reasons.append(f"safety limits exceeded at {sorted(over)}")
    return {"role": role, "policy": VERSION, "applied": applied, "applied_after": applied_after, "expected": exp,
            "preflight_s": preflight_s, "ok": not reasons, "reasons": reasons,
            "worst_rms": max((v.get("rms", 0.0) for v in scan.values()), default=None),
            "worst_clip": max((v.get("clip_frac", 0.0) for v in scan.values()), default=None)}


def gate(role, applied, table, expected, safety_scan, policy=DEFAULT, err=GainPolicyError, applied_after=None,
         preflight_s=None):
    d = decide(role, applied, table, expected, safety_scan, policy, applied_after, preflight_s)
    if not d["ok"]:
        raise err(f"gain gate ({VERSION}): {role}: {'; '.join(d['reasons'])}")
    return d


def evaluate(acquisition_start, expected, policy=DEFAULT):
    """Evaluator side: re-decide from the recorded acquisition_start.json["gain_policy"] block."""
    rec = (acquisition_start or {}).get("gain_policy")
    if not rec or rec.get("version") != VERSION:
        return {"ok": False, "reasons": [f"no {VERSION} record in acquisition_start.json"], "per_role": {}}
    per = {r: decide(r, v.get("applied"), v.get("table"), expected, v.get("safety_scan"), policy, v.get("applied_after"),
                     v.get("preflight_s")) for r, v in (rec.get("roles") or {}).items()}
    missing = sorted(set(expected or {}) - set(per))
    reasons = [f"no record for {missing}"] if missing else []
    if rec.get("policy") != policy:
        reasons.append("recorded policy differs from the protocol's policy")
    reasons += [f"{r}: {x}" for r, d in per.items() for x in d["reasons"]]
    return {"ok": not reasons and bool(per), "reasons": reasons, "per_role": per}
