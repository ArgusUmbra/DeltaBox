# Phase 5 Task 005B v0.2: Stage 2 Registration Addendum (DRAFT, not registered)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Date:** 2026-10-24.

**Governs:** `reports/phase5_task005b_validation_protocol_v02.md`. That is Stage 1, registered in commit `7c085d3`, sha256 `152817ae…6616`, assignment index 10. This draft does not change any of it.

**Status:**

- **Draft.** It becomes the Stage 2 record only when the user approves it and it is committed, together with the code manifest, before any validation session is unsealed.
- **Not yet run on real data.** No v0.2 capture exists, and nothing here has touched the receivers.
- **005B result is unaffected:** NOT VALIDATED, NO-GO, final.

## 1. Code manifest (C3)

| Item | Value |
|---|---|
| Manifest file | `reports/phase5_task005b_validation_protocol_v02_stage2_manifest.json` |
| `manifest_sha256` (canonical content) | `c9a17e35d972fcdce9c5ecbd2d1b89ca1131887a1672891d4cb57efac42868ef` |
| Files | 31: every `deltabox` module the analysis imports, found in a fresh interpreter. It includes the frozen detector (`dsp/discriminate.py`, `dsp/broadcast.py`, `dsp/cpi.py`, `analysis/broadcast_003b.py`) and the research modules |
| Hash rule | sha256 of each file with CRLF normalised to LF, which is the git blob content |
| Environment | Python 3.11.5, numpy 2.0.2, scipy 1.15.2 |
| Stage 2 version | `xdop-v02-stage2-1.0` |

**How C3 is enforced.** `verify_manifest()` compares the current code with this file before two stages:

- `calibrate` records the result as C3;
- `validate` refuses to run if anything differs.

**Re-approval rule.** Any later change to a listed file, or to the environment, makes C3 fail. The manifest must then be regenerated and approved again before unsealing.

**Frozen code is unchanged.** `git diff 6459ca5 --` over `dsp/`, `capture/`, `devices/`, `streaming/`, `cli_dual.py`, `analysis/broadcast_003b.py`, `control/` and `configs/` is empty.

## 2. What is implemented, by protocol section

| Protocol | Implementation | Status |
|---|---|---|
| §2.1 preflight | `xdop_v02_capture preflight`. Uses the recorder's own snapshot and evaluation functions. Checks unique ≥ 2, clip ≤ 0.001, mean 127.5 ± 2, full 163 840-byte snapshot, ADC floor, station ≥ 20 dB, readbacks, PLL lock, driver, ports and disk | Simulated hardware only |
| §2.1 settings, schedule, setup record | Wrapper `capture` around the unmodified `cli_dual.cmd_dual_capture`. Enforces the time window, the 3 h spacing, day structure, slot order, S7 rule, and the ≥ 5 GB disk rule. The setup record is `configs/xdop_v02_setup.local.json` (gitignored) | Simulated hardware only |
| §0.4 historical exclusion, §0.3 sealing | `admissible()`. Only gated ledger sessions with a verified preflight binding are admitted; runs dated before 2026-10-25 are refused. Stage guards keep validation sessions sealed until C1–C3 pass | Tested |
| §2.3 assignment | `xdop_v02_protocol.assignments()` and `roles()`. The index is recomputed from the registered text: 10, giving calibration = S4, S5 | Tested |
| §2.4 yield and replacement | `stage_yield` uses the frozen gate only: validity gate, reference coverage, and model suppression from the fit alone. No delay–Doppler map is formed. `evaluate_yield()` applies the yield rule and the single-replacement rule | Tested; gate suppression equals the `explain()` value exactly |
| §3.2 C1 | `stage_calibrate`: 200 cross-session calibration maps, then `fit_meff` and `threshold(0.01)` for x100 and f50, each within 0.30 dB | Tested on synthetic data (C1 cannot transfer to 0.26 s test maps, so it is overridden in the test) |
| §3.3, §3.4 | Per-cell exceedance rates by region and zone; 200 white-noise maps | Tested |
| C2 / A1 | Frozen `explain()` against sliced ±100 Hz maps: every map array within relative 1e-9, and z_f labels identical | Tested (relative difference 0 on synthetic data) |
| A2–A5 | Cross-session unrelated references (≤ 5 of 200); noise rate difference with McNemar; the five H4 scenes on new seeds; mirror null | Tested |
| A6–A7 | Crossing levels on the registered 99-level grid. Censoring at −44.75 and −80 dB. Stratified CPI bootstrap (B = 4000), TOST margins, L90, per-session check, localisation, edge guard, half-bin contrasts | Tested |
| A8a–A8c | Centred 1 Hz bins against a multinomial null (10⁴ Monte Carlo draws); outer ÷ mid ratio (Poisson below 10 events); slow and edge ratios x100 ÷ f50 against [0.80, 1.25]; near-zero DISTINCT counts | Tested |
| A9 | Offset strata from `direct_gain`; injected sweep 0–0.06 Hz on 20 CPIs, against the sinc² law and x100–f50 agreement; migration arm, reported only | Tested |
| Decision rule | VALIDATED only if A1–A8c pass and A9(1)–(2) hold; NOT RUN or STOPPED when prerequisites fail; runs only once | Tested |

## 3. Interpretation choices that need approval (`STAGE2_CHOICES`)

The protocol leaves these points open. They are fixed in code now, before any data exist:

1. **Seeds.** One preregistered seed per random step (`SEEDS`).
2. **C1 and A2 pairing.**
   - C1: 100 gate-valid CPIs per calibration session.
   - A2: 50 gate-valid CPIs per validation session.
   - Cyclic cross-session pairing under a seeded permutation, so each CPI's surveillance and reference are each used exactly once.
3. **"z_f reproduced" (C2, A1).** Read as identical z_f classification together with maps matching within 1e-9. z_f itself is never re-estimated. C2 uses 20 calibration CPIs; A1 uses the 120 injection CPIs.
4. **A3.** Passes if the excess rate is ≤ 0.02 **and** the exact one-sided McNemar test of x100 > f50 gives p ≥ 0.05.
5. **A5 denominator.** Assessable CPIs only, as the measurement column says.
6. **A6(iv).** Uses the median |Δτ| and |Δf| of the CPIs detected at the first grid level at or above that point's L90.
7. **A8 conventions.**
   - An exceedance is a classified feature with Z_res ≥ z (any label), as in 005B-2.
   - Edge rows and columns are excluded from the cell counts.
   - A zone with no calibration exceedances is given a reference count of 0.5.
8. **A8a(ii) and A8b with zero counts.** If both counts are zero, the condition passes; if only the denominator is zero, it fails.
9. **A9(1).** Needs at least 20 CPIs in the < 0.012 stratum; with fewer, it counts as failed.
10. **A9(c).** The migrating echo is built by linear interpolation between integer-delay copies (reported only).
11. **Capture attempts.** An attempt that the recorder refuses, or that stops early, leaves the slot open for a later permitted window. No recorded content is examined to make this decision.

## 4. Enforcement assessment

**What is enforced:** the wrapper refuses to call the recorder unless all of the following hold:

- a passing preflight exists for this slot and is intact (record hash);
- it was made within the last 10 minutes;
- it has not been used before;
- it is bound to the protocol hash, the registered settings, the driver sha, the two USB port paths and the current setup-record hash;
- immediately before capture, the driver and port mapping are re-checked, along with the schedule and the disk.

After recording, the run's own `capture.json` and `manifest.json` must match that binding, including a start time inside the validity window. Otherwise the slot is not filled.

**Limits, stated plainly:**

- **The recorder itself can still be run directly.** The frozen `dual-capture` command is unchanged, so it cannot be blocked without modifying frozen code. Such a run is, however, **never admissible**: the analysis accepts sessions only through the gated ledger. The gate is therefore enforced where it matters for the result, but it does not physically prevent a recording.
- **Records are tamper-evident, not tamper-proof.** They are hashed but not signed, so they catch accidental change, not deliberate forgery.
- **Receiver identity is bound to role and USB port.** Both dongles report serial `00000001`, so a dongle swapped between ports cannot be detected from the hardware. The dongle labels in the setup record are the operator's control for this.
- **Two separate checks, at different times.** The preflight snapshot is taken cold, before the 300 s warm-up. The recorder's own precheck after the warm-up then still applies its rules: settings, PLL, ADC floor and station. These are gating. The four sample-validity values are recorded but not gating there.

## 5. Not yet run and resource estimate

- **None of the stages has run on real data.**
- **Estimated wall time with 4 workers:**
  - Injection stage: about 17–20 h. This is 120 CPIs × 74 echoes plus 74 migrating echoes, from the 005B-2 timing of about 15 s per echo-operator at 2 s.
  - Full classification of the gate-valid validation CPIs (about 700): about 2–3 h.
  - Calibration: under 1 h.
- **Processed outputs** go under `results/processed/phase5_task005b_v02/` (gitignored) and are expected to stay under 1 GB.
