"""RESEARCH ONLY (Phase 5 Task 005B v0.2): the registered constants of validation protocol v0.2, in one place.

Source: reports/phase5_task005b_validation_protocol_v02.md, registered in commit 7c085d3 (Stage 1).  Every number
here is copied from that text or from the frozen artefacts it cites; nothing is tuned.  Values the protocol leaves to
Stage 2 (seeds, pairing order, the exact reading of a few rules) are marked STAGE 2 and listed in STAGE2_CHOICES so
that the Stage 2 addendum can record them before any validation session is unsealed.

Nothing in this module touches hardware or data.  It is imported by the capture gate (xdop_v02_capture) and by the
confirmatory analysis (xdop_v02_analysis); production code imports neither.
"""
import hashlib
import os

import numpy as np

from ..provenance.runs import ROOT

PROTOCOL_ID = "deltabox.research.xdop.validation/0.2"
PROTOCOL_PATH = os.path.join(ROOT, "reports", "phase5_task005b_validation_protocol_v02.md")
PROTOCOL_SHA256 = "152817ae06a5f16793a827fc7e5176dc9d7d9dfc3daa134294fb66c1e6216616"     # committed (LF) content
REGISTRATION_COMMIT = "7c085d3"
RESULT_005B = "NOT VALIDATED (A6, A7, A8 failed); NO-GO for production - final, unaffected by v0.2"

# ===================================================================== detectors (protocol header)
Z_X = 14.259721236628996           # xdop-research-0.1 threshold (005B calibration_x.json), 11.541 dB
Z_F = 13.761342175297683           # frozen discriminate-1.0 2 s z_map (003B calibration.json)
XDOP_CONFIG_SHA256 = "03f1bd9fcb93ea1f349de854d37c92b7ef25552341dc26b84e7048585d182aae"   # xdop.config_record()

# ===================================================================== capture (protocol section 2.1)
CAPTURE = {"rate": 1_024_000, "freq": 99_800_000, "station_hz": 100_000_000, "ref_gain": 77, "surv_gain": 125,
           "buf_len": 16384, "buf_num": 32, "warmup_s": 300.0, "live_monitor": True, "record": "stream",
           "seconds": 600.0, "ref_role": "USB-HUBA-P1", "surv_role": "USB-HUBA-OUTER-P2"}
DRIVER_SHA256 = "7f61e3b5e949781c19d6c82432ad35503fa2e9df5e5968ecf2fc339c0b4af3d3"
REFERENCE_RUN = "20261018_000010_dual_capture_600s_1024000"
LABELS = ("ref", "surv")
ROLE_OF = {"ref": CAPTURE["ref_role"], "surv": CAPTURE["surv_role"]}
GAIN_OF = {"ref": CAPTURE["ref_gain"], "surv": CAPTURE["surv_gain"]}
# sample-validity conditions of control protocol v2 (configs/control_003c_protocol_v2.json,
# control_gate.terminated_input_low_level), applied here to the antenna inputs as protocol v0.2 section 2.1 requires
SAMPLE_VALIDITY = {"midscale_lsb": 127.5, "max_mean_offset_lsb": 2.0, "min_unique_values": 2,
                   "max_clip_fraction": 0.001, "require_full_snapshot": True}
MIN_FREE_DURING_BYTES = 5 * 10 ** 9                # section 2.2: >= 5 GB free during every capture
WINDOW_LOCAL_H = (8, 22)                           # section 2.1: start times between 08:00 and 22:00 local
MIN_SPACING_S = 3 * 3600                           # section 2.1: two sessions a day, >= 3 h apart
FIRST_ADMISSIBLE_DATE = "20261025"                 # section 0.4: every recording up to 2026-10-24 is excluded
SLOTS = ("S1", "S2", "S3", "S4", "S5", "S6")
RESERVE = "S7"
DAY_OF_SLOT = {"S1": 1, "S2": 1, "S3": 2, "S4": 2, "S5": 3, "S6": 3}
WEATHER = ("clear", "cloud", "precipitation", "wind")

# ===================================================================== assignment (section 2.3)
DAY_PAIRS = ((1, 2), (1, 3), (2, 3))


def assignments():
    """The 12 allowed calibration choices in the registered order: day pair, then the session (0 = earlier) on the
    earlier day, then the session on the later day.  Each item: ((day, session), (day, session))."""
    return [((d1, a), (d2, b)) for d1, d2 in DAY_PAIRS for a in (0, 1) for b in (0, 1)]


def assignment_index(sha256_hex=PROTOCOL_SHA256):
    return int(sha256_hex, 16) % 12


def roles(sha256_hex=PROTOCOL_SHA256):
    """{slot: 'calibration' | 'validation'} for S1-S6 (slots are day-major, earlier session first)."""
    cal = set(assignments()[assignment_index(sha256_hex)])
    out = {}
    for s in SLOTS:
        day = DAY_OF_SLOT[s]
        sess = SLOTS.index(s) % 2
        out[s] = "calibration" if (day, sess) in cal else "validation"
    return out


def lf_sha256(path):
    """sha256 of a text file with CRLF normalised to LF (the committed blob content; git autocrlf on checkout)."""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest()


def verify_protocol(path=PROTOCOL_PATH):
    """(ok, sha256) of the registered protocol text as it is on disk."""
    sha = lf_sha256(path)
    return sha == PROTOCOL_SHA256, sha


# ===================================================================== units and yield (section 2.4)
T_S = 2.0
YIELD_MIN = {"validation": 30, "calibration": 100}
BOOT_B = 4000

# ===================================================================== calibration (section 3)
C1_TOL_DB = 0.30
N_CAL_MAPS = 200
N_NOISE_MAPS_REGISTERED = 200     # section 3.4 as registered
N_NOISE_MAPS = 1000               # amendment 1 item 1: synthetic noise-only maps for A3 (margin unchanged)
ALPHA = 0.01
ZONES = (("slow", 0.0, 3.0), ("edge", 3.0, 6.0), ("mid", 6.0, 50.0), ("outer", 50.0, None))   # None: fmax - 2/T
C2_REL_TOL = 1e-9

# ===================================================================== confirmatory (section 5)
DELAYS = (10, 20, 30)
INNER = (-45.0, -30.0, -15.0, 15.0, 30.0, 45.0)
BOUNDARY = (-49.0, 49.0, -50.0, 50.0, -51.0, 51.0)
OUTER = (-60.5, 60.5, -75.0, 75.0, -90.0, 90.0, -98.0, 98.0)
HALF_BIN = ((10, -49.0625), (10, 75.0625))
NEAR_ZERO = (-4.0, 4.0, -6.0, 6.0)


def echoes():
    """The registered echo set: (group, tau, f_hz)."""
    out = [(g, t, f) for t in DELAYS for g, fs in (("inner", INNER), ("boundary", BOUNDARY), ("outer", OUTER),
                                                   ("near_zero", NEAR_ZERO)) for f in fs]
    return out + [("half_bin", t, f) for t, f in HALF_BIN]


def levels():
    """-80 ... -45 dB in 0.5 dB steps plus 0.25 dB steps over -70 ... -56 dB (sorted, unique)."""
    a = np.arange(-80.0, -45.0 + 1e-9, 0.5)
    b = np.arange(-70.0, -56.0 + 1e-9, 0.25)
    return np.unique(np.round(np.concatenate([a, b]), 4))


CENSOR_HIGH = -44.75               # never detected by -45 dB
CENSOR_LOW = -80.0                 # detected at -80 dB
MATCH_TOL = {"tau": 1, "f_hz": 0.5}
N_INJ = 120
N_INJ_PER_SESSION = 30
A2_MAPS, A2_MAX = 200, 5
A3_MAX_EXCESS = 0.02
A4_SCENES = ("C01_direct_only", "C02_static_multipath", "C08_low_modulation", "C10b_moderate_residual_sync",
             "C12_unrelated_reference")
A4_SEEDS_PER_SCENE, A4_MAX = 5, 1
A5_MAX_FRAC = 0.05
A6_MARGIN, A6_L90_MARGIN, A6_SESSION_MARGIN = 1.0, 1.5, 1.5
A6_LOC = {"tau": 1, "f_hz": 0.125}
A7_CONTRASTS = ((-49.0, -51.0), (49.0, 51.0), (-50.0, -51.0), (50.0, 51.0))
A7_HALF_BIN = (((10, -49.0625), (10, -49.0)), ((10, 75.0625), (10, 75.0)))
A7_MARGIN = 1.0
A8A_QUANTILE, A8A_MC, A8A_RATIO_MAX = 0.999, 10_000, 2.0
A8B_RANGE = (0.80, 1.25)          # registered two-sided interval (amendment 1: secondary diagnostic only)
A8B_UPPER = 1.25                   # registered upper margin, kept by amendment 1
A8B_TAIL = 0.04                    # amendment 1: one-sided 96 % bootstrap-t upper limit (t* quantile 4 %)
A8B_MIN_F50_TOTAL = 1              # amendment 1: f50 total > 0 (implied by A8B_MIN_F50_CPIS; not an information threshold)
A8B_MIN_F50_CPIS = 15              # amendment 1 safeguard C15: >= 15 CPIs with a nonzero f50 count in each cell
A8C_SLACK = 2
A9_STRATA = (0.012, 0.05)          # |delta f| * T
A9_SWEEP_HZ = tuple(np.round(np.arange(0.0, 0.06 + 1e-9, 0.005), 4))
A9_SWEEP_CPIS = 20
A9_AGREE_DB, A9_SINC_DB = 0.5, 1.0
C_LIGHT = 299_792_458.0
LAMBDA_M = C_LIGHT / CAPTURE["freq"]               # section 5 A9(c): lambda from the capture centre frequency

# ===================================================================== frozen Phase 4 code pinned to commit 6459ca5
FROZEN_REF_COMMIT = "6459ca5"
# sha256 of the git blob content (CRLF -> LF) of every recorder / detector file the v0.2 capture and analysis rely on
FROZEN_PINS = {
    "src/deltabox/cli_dual.py": "6765713a649da4acd6e99ad3fa62316a20b69a8b87d2516985e5693ecf3608eb",
    "src/deltabox/cli_hybrid.py": "a2764fd3d5c6d42dabca33888b21c71cb7d119d6a47fe010f22adbab1a009278",
    "src/deltabox/provenance/runs.py": "6a928f28579db0a98441438a37f75f2b99bb822dc4af0ba59841351b013a295e",
    "src/deltabox/benchmarks/trigger.py": "8ee498765dfcb97c7321a291707023210ba50d2934ae95da8de055019a5798d4",
    "src/deltabox/analysis/deaf.py": "46baacaae3749e3630557ef37052f11deb51ac2050d6de79aa6ee21fb645c528",
    "src/deltabox/analysis/live_monitor.py": "3e6a55596ddb32f01b46d5edba827c5b7c0189c9b3c1a52b538384e98ae12c5d",
    "src/deltabox/dsp/live.py": "495a150326e508a7ffd5d439e72726fffadb597f047db97f2579dac6e20f8aa1",
    "src/deltabox/dsp/causal.py": "63a1618ccdbf260b077ecb4779ca9803364b8fa5a7f160d3b86edd2337cb37c4",
    "src/deltabox/capture/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "src/deltabox/capture/dualfile.py": "52bb45de3bcf74fbed870a9abd2aa332ed559f33dda2ea8025e786cce3bf3508",
    "src/deltabox/devices/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "src/deltabox/devices/identity.py": "a9bfd1aba09db7aa757027cb86173fe46c9daedad90b067192dfcf2b4fff1bf8",
    "src/deltabox/devices/registry.py": "655ead85920a1fdb1a100a0cf522290dcbcf91fd52ebbe8e235d32fbbc7f165a",
    "src/deltabox/devices/rtlsdr.py": "880a4ec4a7a88dab530994a576b0f298a65754370847b96f4f669fdb615d7c06",
    "src/deltabox/streaming/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "src/deltabox/streaming/recorder.py": "98628371e8dd96606bce55608579f1e7ac332df4f53fc86bb8ae7842a7866b41",
    "src/deltabox/streaming/stream.py": "31597a73022cac787bccfde51d1f553a8753321562864b10529bd04cfef7c9e2",
    "src/deltabox/dsp/discriminate.py": "5f9fba4499f349d39fb735d859f932940d1122e0ab6cc8fb93e797984e64043c",
    "src/deltabox/dsp/broadcast.py": "2a9d11a9cf63267dea5785ef4a7d1dab424906c4de02b9f9a2da34cf66f2dbdb",
    "src/deltabox/dsp/cpi.py": "8b397a5d01ab2f17dc82411c6d61f0259dc93dcc28e8f4cd8498fa85235fefa9",
    "src/deltabox/dsp/caf.py": "d51599504fe2864d4ffe5dc530184c49de7ff2372f4777181fa4af33d71951a9",
    "src/deltabox/dsp/align.py": "655f7871adc76c13039f6d36795c39e417f1a4240291fd58d53ec0912b2bd415",
    "src/deltabox/analysis/broadcast_003b.py": "0c6f7d458ad480a33676d2a6273b464e1bf447f032da3d075739ff50e299faff",
    "src/deltabox/analysis/radar_input.py": "e4a2a049cecef3d7adbc3892239c3770ca0388a36e42ad090d05f631e0c609f9",
    "configs/devices.json": "3145a5d4dfee403f8ad7fbae787cc37cbf5be51e284fba4aa7f00297de9782ff",
    "configs/control_003c_protocol_v2.json": "c3152757d881d7bad1876c114f2ec9aeea48b00a2e4c57ef32a8b77c0c9641de",
}
DRIVER_PATH = "drivers/osmocom-2.0.3/x64/rtlsdr.dll"          # untracked binary: raw-byte sha256 = DRIVER_SHA256


def verify_frozen(root=ROOT):
    """Problems (empty = every pinned file and the driver binary are byte-identical to the approved reference)."""
    probs = []
    for rel, sha in FROZEN_PINS.items():
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            probs.append(f"missing: {rel}")
        elif lf_sha256(p) != sha:
            probs.append(f"changed since {FROZEN_REF_COMMIT}: {rel}")
    p = os.path.join(root, DRIVER_PATH)
    if not os.path.exists(p):
        probs.append(f"missing: {DRIVER_PATH}")
    else:
        with open(p, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() != DRIVER_SHA256:
                probs.append(f"driver binary differs: {DRIVER_PATH}")
    return probs


# ===================================================================== amendment 1 (approved 2026-10-25)
# The decisions that were open are resolved by reports/phase5_task005b_validation_protocol_v02_amendment1.md, bound
# below by its hash.  AMENDMENT_RULES lists the rule constants the amendment states; lockdown() refuses real data
# unless every constant here equals it and each "NAME = value" line appears verbatim in the bound amendment text.
A3_RULE = "noninferiority_exact"   # registered reading unresolved; amendment 1: exact paired non-inferiority test
A8B_RULE = "bootstrap_t_one_sided" # registered: two-sided [0.80, 1.25] (now a secondary diagnostic only)
A3_ALPHA = 0.05                    # registered (one-sided)
AMENDMENT_ID = "deltabox.research.xdop.validation/0.2-A1"
AMENDMENT_PATH = os.path.join(ROOT, "reports", "phase5_task005b_validation_protocol_v02_amendment1.md")
AMENDMENT_SHA256 = "add3b8a72f7dea43ce40e82a36cbe90de5405132033e2c71726d155dd0b3e59e"  # LF sha256 of the approved amendment text, bound before the manifest is generated
AMENDMENT_RULES = (("A3_RULE", "noninferiority_exact"), ("A3_MAX_EXCESS", 0.02), ("A3_ALPHA", 0.05),
                   ("N_NOISE_MAPS", 1000), ("A8B_RULE", "bootstrap_t_one_sided"), ("A8B_UPPER", 1.25),
                   ("A8B_TAIL", 0.04), ("A8B_MIN_F50_CPIS", 15), ("A8B_MIN_F50_TOTAL", 1), ("BOOT_B", 4000))
PENDING_DECISIONS = ()


def amendment_rule_problems(text=None):
    """Differences between the rule constants in force and those amendment 1 states (empty = they match)."""
    probs = []
    if text is None:
        text = open(AMENDMENT_PATH, encoding="utf-8").read() if os.path.exists(AMENDMENT_PATH) else ""
    for name, val in AMENDMENT_RULES:
        if globals()[name] != val:
            probs.append(f"{name} = {globals()[name]!r}, amendment 1 states {val!r}")
        if f"{name} = {val!r}" not in text:
            probs.append(f"amendment 1 text lacks the rule line: {name} = {val!r}")
    return probs
A6_LOC_FRACTION = 0.90             # Stage 2 decision (approved 2026-10-24): >= 90 % of detections within tolerance
TAU_MAX = 48                       # discriminate DEFAULT taus [-48, 48]; edge rows |tau| > TAU_MAX - 3 are excluded
ADDENDUM_PATH = os.path.join(ROOT, "reports", "phase5_task005b_validation_protocol_v02_stage2_addendum.md")

# ===================================================================== STAGE 2 choices (fixed here, before any data)
SEEDS = {"yield_order": 2026102501, "cal_select": 2026102502, "cal_pair": 2026102503, "noise": 2026102504,
         "a2_select": 2026102505, "a2_pair": 2026102506, "a4": 2026102507, "inj_select": 2026102508,
         "a9_sweep": 2026102509, "boot": 2026102510, "a8a_mc": 2026102511, "c2_select": 2026102512}
N_C2_CPIS = 20
STAGE2_CHOICES = [
    "1 Seeds: SEEDS (one per random step); numpy default_rng; fixed before any v0.2 data exist.",
    "2 C1 and A2 maps: gate-valid CPIs; session i's surveillance paired with session i+1's reference (cyclic, sorted "
    "session order) under seeded selections and permutations; every CPI's surveillance and reference used at most "
    "once.  Allocation: equal shares of the map total, capped per session pair by min(valid_i, valid_i+1); a "
    "shortfall is moved deterministically (sorted order) to pairs with spare capacity.  If the total cannot be formed "
    "without reuse, the comparison is NOT EVALUABLE and fails (C1: stop; A2: fail).",
    "3 C2 / A1: frozen explain() against the +-100 Hz explain() sliced to +-50 Hz; every map array (O, R, Pred, b, "
    "b_obs, retention) within relative 1e-9 (max abs difference / max abs value per array), and the z_f "
    "classification (features, labels) identical.  'z_f reproduced' is read as this identity; z_f is never "
    "re-estimated.  C2 on N_C2_CPIS calibration CPIs; A1 on the 120 injection CPIs.",
    "4 A3: amendment 1 item 1.  Decisive: the exact paired non-inferiority test (ni_exact_p, margin +0.02, pass iff "
    "p <= 0.05) on N_NOISE_MAPS = 1000 synthetic noise maps; any other map count fails.  The registered point + "
    "McNemar reading and the conditional bound are reported as diagnostics only.",
    "5 A5: denominator = assessable validation CPIs (the measurement column); unassessable CPIs carry no DISTINCT.",
    "6 A6(iv): per echo point, at the first grid level at or above that point's pooled L90, at least 90 % of the CPIs "
    "detected there have |df| <= 0.125 Hz (peak cell inside the detection window).  Denominator: the CPIs detected "
    "at that level; no detection fails.  |dtau| <= 1 is guaranteed by the detection window (rows tau-1..tau+1); it "
    "is reported, not tested.",
    "7 A8: exceedance = a classified feature with Z_res >= z (any label), as in 005B-2.  Edge rows (|tau| > 45) and "
    "edge columns are excluded from both the cell counts and the exceedance counts.  A zone with no calibration "
    "exceedances gets a reference count of 0.5.  Every map whose classification reaches the 200-feature cap is "
    "recorded; its counts are lower bounds, so a capped map makes every criterion that counts its features "
    "(A4, A5, A7(ii), A8a-c, A9(2); and the section 3.3 rates) NOT EVALUABLE (fail).",
    "8 Zero counts: an undefined ratio or interval (both counts zero, or a zero denominator) is NOT EVALUABLE and "
    "fails.  A8b' (amendment 1 item 2): a cell with fewer than 15 CPIs carrying an f50 count, a zero x100 total, a "
    "zero or non-finite standard error or a non-finite bound is NOT EVALUABLE and fails.  A8a(i) with no exceedances "
    "is evaluable (max bin 0).",
    "9 A9(1): needs >= 20 CPIs in the < 0.012 stratum, otherwise A9(1) fails (cannot be shown to hold).",
    "10 A9(c): migrating echo by the band-limited FFT fractional delay dsp.align.frac_shift, applied per 4096-sample "
    "block (delay constant within a block; < 0.005 samples change per block at 100 Hz), 256 samples of padding (zero "
    "outside the CPI's reference extent).  Reported only.",
    "11 Capture attempts: every attempt and every gate refusal is logged; an operator interruption is a failed "
    "attempt; a failed attempt leaves the slot open for a later permitted window; a schedule that can no longer be "
    "met is a logged deviation.  No recorded content is examined to decide any of this.",
]
