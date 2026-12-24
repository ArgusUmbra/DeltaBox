# Phase 5 Task 005B — Extended Doppler Validation Protocol v0.2 (DRAFT, not preregistered)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Date:** 2026-10-24 · **Status:** DRAFT for review. This is not yet a preregistration, and nothing in it has been run.

**Detector under test:** `xdop-research-0.1`, unchanged. It is the frozen `discriminate-1.0` code with `fmax = 100 Hz`, the only configuration difference (`config_sha256` as recorded in 005B).

**Comparator:** the frozen ±50 Hz detector (003B/003C, `discriminate-1.0`, z_f = 13.761342).

**Relation to 005B:**

- The 005B verdict (NOT VALIDATED, NO-GO) stands.
- v0.2 is a new, independent test of the **same detector**. Nothing is re-tuned.
- Its design follows the 005B-2 failure analysis (`reports/phase5_task005b2_failure_analysis.md`).
- All 005B-2 numbers used here are exploratory planning inputs, not evidence.

## 0. Principles

1. **Confirmatory and exploratory work are separate.** Only the criteria in §5, computed exactly as specified, decide the outcome. All other analyses are exploratory and labelled as such.
2. **Preregistration before data.** The protocol, analysis code (sha256) and preregistration record (sha256) are frozen before any fresh recording is opened. Validation sessions are hashed at capture and stay **sealed** until the calibration-stage checks (§4) have passed and been recorded.
3. **No tuning on historical evidence.**
   - The aircraft-consistent recording `20261023_000002` and its ADS-B correlation (003C-E1/E2) are not used for any threshold, criterion, sample size or parameter.
   - Neither are any other 003C-E candidates.
   - The 600 s run `20261018_000010` has been fully seen. It is used only for the planning numbers below.
4. **No artefact is removed to improve a statistic.** The near-zero Doppler region is a pre-declared, separately tested stratum (A8b/A8c), not an exclusion. The only cells left out are those the frozen detector already leaves out (\|τ\| ≤ 3 near region; edge guard \|f\| > fmax − 2/T).
5. **Frozen code stays frozen.** Production sync, gate, thresholds and labels are not modified, and no predictive synchronisation is used.
6. **Privacy.** No receiver coordinates in any file, report or metadata.

## 1. Hypotheses

**Primary hypotheses** (both must hold):

- **H-sens:** extending the search to ±100 Hz gives sensitivity in the outer band (50 < \|f\| ≤ 98 Hz) equivalent to the inner band (\|f\| ≤ 49 Hz), and there is no step at the old ±50 Hz boundary.
- **H-fa:** extending the search does not raise the false-alarm or artefact behaviour beyond that of the frozen ±50 Hz detector, on fresh data.

**Secondary (reported, not decisive):** A9 frequency-offset behaviour and range migration (§5).

## 2. Data

### 2.1 Fresh-data collection plan (plan only — no capture is launched by this document)

This plan requires separate, explicit approval before any hardware is used.

**Equipment and sync:**

- the hardware and capture configuration of `20261018_000010`: dual RTL-SDR, 1.024 Msps, the same tuning and gains;
- production live sync, unchanged;
- the RAW + manifest format used today, with sha256 written at capture.

**Captures:**

| ID | Content | Count × length | Purpose |
|---|---|---|---|
| S1–S6 | Normal dual capture, ≥ 3 different days, spread over different times of day | 6 × 600 s | Calibration and validation sessions |
| T1–T2 | Surveillance input terminated (50 Ω), reference normal | 2 × 120 s | Negative control: no surveillance signal |
| W1 | Reference and surveillance antennas swapped | 1 × 300 s | Negative control: geometry inverted |
| R1 | Reference tuned to an unrelated FM programme, surveillance normal | 1 × 300 s | Negative control: real unrelated reference (complements cross-session pairing) |

**Session metadata** (no location): date and time (UTC), weather class, a note of known local activity, the ADS-B log file hash (logged for exploratory use only), the receiver temperature where available, and the capture settings.

**Assignment.** After all captures exist and are hashed, sessions S1–S6 are split into two calibration sessions and four validation sessions:

- the split uses a preregistered seed: the sha256 of the preregistration file, taken mod C(6, 2);
- the split is recorded before any session is opened;
- T, W and R captures are validation-only negative controls.

**Expected yield.** About 290 non-overlapping 2 s CPIs per 600 s session, i.e. about 1,150 validation CPIs. The gate rate is unknown on fresh data; in 005B it was 174 of 300.

### 2.2 Units of analysis

- **CPI:** T = 2 s, non-overlapping, batches L = 256, Hann window, pad 4 (unchanged).
- **Gate:** a CPI is assessable if the frozen quality gate passes (suppression ≥ 15 dB and the existing checks). UNASSESSABLE CPIs are counted and reported per session, and excluded from A6/A7 only. They are **not** dropped from A2–A5 or A8. That exclusion is the frozen detector's own rule, declared here in advance.
- **Trial:** one CPI × one injected echo × one level. The independent unit is the **CPI**. All CIs use a CPI bootstrap stratified by session (B = 4,000), or exact binomial intervals on CPI counts.

## 3. Thresholds and calibration

1. **Detection threshold.** z_x = 14.259721 (11.541 dB) is used as is. It was calibrated in 005B on data that share nothing with the fresh sessions, and it is **not recalibrated or tuned**. The frozen z_f is also used as is.
2. **Calibration transfer check** (calibration sessions only). The 005B rule is re-applied:
   - fit `threshold(alpha = 0.01, fit_meff(max positive-region Z))`;
   - use 200 unrelated-reference maps built by cross-pairing CPIs from the two calibration sessions.

   The re-estimated z must lie within ±0.30 dB of z_x, and the same check is made for f50 against z_f. **If either fails, the protocol stops before validation** and is reported as "calibration did not transfer". z_x is not replaced.
3. **Whole-map false-alarm calibration** (separate from the threshold; calibration sessions only). On the same 200 maps, the per-cell exceedance rate at z_x is measured:
   - for both delay regions (τ < −3, τ > 3);
   - in each Doppler zone: slow \|f\| ≤ 3; edge 3 < \|f\| ≤ 6; mid 6 < \|f\| ≤ 50; outer 50 < \|f\| ≤ fmax − 2/T.

   These rates are recorded in the preregistration addendum before validation is unsealed. They are the reference rates for A8a. They are **not** used to alter thresholds.
4. **Synthetic calibration of the noise-only population.** 200 independent white-noise maps (s, r) are generated with a preregistered seed. The rate is recorded for both detectors, which gives a baseline for A3 (005B sat at its limit, 2/40).

## 4. Pre-validation checks (calibration sessions; recorded before unsealing)

| Check | Requirement | If it fails |
|---|---|---|
| C1 calibration transfer | \|z_re − z_x\| ≤ 0.30 dB, and the same for f50 | Stop. Report "did not transfer" |
| C2 reproduction | Frozen z_f reproduced from sliced ±100 Hz maps; relative difference ≤ 1e-9 | Stop. Code fault |
| C3 analysis-code freeze | sha256 of `deltabox.research.*` analysis modules equals the preregistered value | Stop |
| C4 sync health | Median \|residual offset\| per session reported (diagnostic `direct_gain`) | Report only |

## 5. Confirmatory criteria (validation sessions only)

All criteria are evaluated for **x100**. The same quantities are evaluated and reported for **f50** on identical CPIs, which is the comparison with the frozen ±50 Hz system.

**Injection design** (A6, A7, A9c). Echoes are injected analytically through the frozen residual operator, one echo at a time (005B-2 `r_operator`; bit-identical to `apply_component`).

**Detection** is defined as in 005B: Z_res ≥ z within \|Δτ\| ≤ 1 and \|Δf\| ≤ 0.5 Hz of the truth. No label is required.

**Echo set:**

| Group | Doppler points |
|---|---|
| Delays | τ ∈ {10, 20, 30} |
| Inner | −45, −30, −15, +15, +30, +45 Hz |
| Boundary | ±49, ±50, ±51 Hz |
| Outer | ±60.5, ±75, ±90, ±98 Hz |
| Half-bin | −49.0625, +75.0625 Hz (τ 10) |
| Near-zero, reported | ±4, ±6 Hz |

**Levels.** −80 to −45 dB in 0.5 dB steps, and in **0.25 dB steps over −70 … −56 dB**, the transition region measured in 005B-2 (L50 ≈ −66, L90 ≈ −61). Injection is analytic, so the finer grid costs nothing in captures.

**Crossing level per CPI × echo.** The lowest level from which Z ≥ z holds at all higher levels, linearly interpolated. "Never detected by −45 dB" is censored at −44.75 dB. "Detected at −80 dB" is censored at −80.

**Number of trials.** The sample size is **n = 120 assessable validation CPIs per sensitivity point**, drawn equally from the four validation sessions (30 each, randomly selected with the preregistered seed from each session's assessable CPIs). It is justified as follows:

| Quantity (planning SD from 005B-2, 171 CPIs) | n = 50 | n = 80 | n = 120 |
|---|---|---|---|
| A6 paired band-mean difference (SD 1.34–1.41 dB): TOST power, margin ±1.0 dB | ≈ 1.00 | ≈ 1.00 | ≈ 1.00 |
| Same, margin ±0.5 dB | 0.59–0.68 | 0.87–0.90 | **0.97–0.99** |
| A7 paired single-point contrast (SD up to 2.8 dB): TOST power, margin ±1.0 dB | — | 0.88 | **0.98** |
| L90 band difference (SD of bootstrap): TOST power, margin ±1.0 dB | 0.34–0.57 | 0.72–0.84 | 0.93–0.96 |
| Half-width of 95 % CI for a detection fraction near 0.9 | 0.083 | 0.066 | **0.054** |

n = 120 is the smallest value in the table at which every confirmatory comparison has power ≥ 0.93, meeting the ≥ 50 trials-per-point requirement with margin. If fewer than 120 assessable CPIs exist in the validation sessions, the protocol is reported as **underpowered and not run**; the margins are not relaxed.

### Criteria

| ID | Criterion | Measurement | Pass rule |
|---|---|---|---|
| **A1** | Reproduction | Frozen z_f and maps reproduced from sliced ±100 Hz maps on validation CPIs | Relative difference ≤ 1e-9 on all maps |
| **A2** | Unrelated-reference false alarms | 200 cross-session unrelated-reference maps from validation sessions (pairs never sharing a session); count of maps whose positive-region max Z ≥ z_x | **≤ 5 of 200.** P(fail \| true α = 0.01) = 0.016; power against α = 0.03 is 0.56 |
| **A2r** | Real unrelated reference (R1) | Same statistic on R1 CPIs | Count ≤ the 99 % binomial bound at α = 0.01 for the realised n |
| **A3** | Noise-only | 200 synthetic white-noise maps, preregistered seed; maps with any positive-region Z ≥ z_x | x100 rate − f50 rate ≤ +0.02 (paired exact one-sided McNemar at 0.05). The absolute rate with 95 % CP interval is reported. The 0.05 limit from 005B is **not** reused, because 005B showed it is not a property of the extended mode |
| **A4** | Stationary and no-signal scenes | 005B H4 synthetic scenes (25 maps), plus all CPIs of T1–T2 (terminated input) | Maps with any DISTINCT_COMPONENT_CANDIDATE: ≤ 1 of 25 synthetic, and **0** in T1–T2 |
| **A5** | Mirror-null | All assessable validation CPIs (and W1) | Mirror-DISTINCT CPIs ≤ 5 %, and x100 vs f50 paired McNemar p ≥ 0.05 |
| **A6** | Outer vs inner sensitivity | Per τ: per-CPI paired difference D = mean crossing (outer points) − mean crossing (inner points) | **Primary:** the 90 % CI of mean D lies within ±1.0 dB (TOST, α = 0.05 per side) at every τ. **Secondary** (must also hold): the L90 difference (outer − inner, pooled points) has a 95 % bootstrap CI within ±1.5 dB. **Session consistency:** the point estimate of mean D is within ±1.5 dB in each validation session. **Localisation:** \|Δτ\| ≤ 1 and \|Δf\| ≤ 0.125 Hz at L90 for every point |
| **A7** | Old ±50 Hz boundary | Per τ, paired per-CPI crossing differences for −49 vs −51, +49 vs +51, −50 vs −51 and +50 vs +51 | **Every contrast:** 90 % CI of the mean difference within ±1.0 dB. **Edge guard:** 0 DISTINCT at \|f\| > fmax − 2/T over all validation CPIs. **Bin placement:** −49.0625 vs −49 and +75.0625 vs +75 within ±1.0 dB (90 % CI) |
| **A8a** | Doppler-uniformity outside near zero | Exceedances (Z ≥ z_x, any label) in both delay regions at 6 < \|f\| ≤ fmax − 2/T, binned in centred 1 Hz bins | (i) No bin holds more exceedances than the 99.9 % quantile of the max-bin count under a multinomial null with per-bin probability proportional to cells × the §3.3 reference rate (10⁴ Monte Carlo draws). (ii) The ratio of per-cell rates, outer zone ÷ mid zone, has a 90 % CI with upper bound ≤ 2.0. If there are fewer than 10 exceedances in total, only (ii) is evaluated, using an exact Poisson bound |
| **A8b** | Near-zero excess not worsened | Per-cell exceedance rates in slow and edge zones at τ < −3 and τ > 3, x100 vs f50 on identical CPIs | The ratio x100 ÷ f50 has a 90 % CPI-bootstrap CI within [0.80, 1.25] in each of the four zone × region cells. The absolute rates are **reported in full**, alongside the unrelated-reference control rates; nothing is excluded |
| **A8c** | Near-zero labels | DISTINCT_COMPONENT_CANDIDATE count in the near-zero strata (\|f\| ≤ 6 Hz, \|τ\| > 3), with the 3–6 Hz × τ 4–6 sub-zone reported separately | (i) No DISTINCT at \|f\| ≤ 3 Hz. (ii) x100 count ≤ f50 count + 2 (exact paired, per CPI). The 3–6 Hz shoulder weakness found in 005B-2 applies to both detectors. It is a declared, reported limitation of the frozen classifier and is not a pass condition for the extended mode |
| **A9** | Frequency-offset behaviour | (a) Per-CPI residual offset from `direct_gain` (diagnostic only, never used for gating), stratified by \|δf\|·T: low < 0.012, mid 0.012–0.05, high > 0.05. (b) Injected-offset sweep, 0–0.06 Hz in 0.005 Hz steps, on 20 validation CPIs at T = 2 s. (c) Range-migration arm: A6/A7 echoes injected with delay walking at the bistatic rate −λ·f over the CPI | **Reported, with two must-hold conditions:** (1) in the low stratum, A6 primary and A7 reach the same pass/fail as the full set; (2) in (b), suppression of x100 and f50 agrees within 0.5 dB and with sinc² theory within 1.0 dB, and no DISTINCT occurs in a gate-passing CPI for x100 unless also for f50. (c) is reported against (A6) and is not decisive, because the frozen detector has the same limitation inside ±50 Hz |

### Decision rule

- **VALIDATED** if C1–C3 pass and A1–A8c all pass and A9 conditions (1)–(2) hold.
- Otherwise **NOT VALIDATED**, naming every failed criterion.

There are no re-runs, no post-hoc margins and no substitution of data. Any deviation from this protocol is logged with its reason and makes the affected criterion exploratory.

**VALIDATED would still not mean production integration.** Integration requires its own approval and task.

## 6. Exploratory analyses (pre-listed; never decisive)

- Per-Doppler psychometric curves (logistic fits) and L50/L90 by τ, by session, and by gate-suppression tercile.
- The A8 near-zero mechanism: association with `ceiling_db`, `wander_3_db` and the residual offset. Comparison with the T1–T2, W1 and R1 controls.
- Exploratory slow-gain broadcast model (`slow_hz` 1 and 3 Hz) on validation CPIs, reported as a separate research mode. It has no influence on any confirmatory number.
- CPI-length variants (T = 1, 4 s). The threshold is uncalibrated at these lengths, so any detection result is descriptive only.
- After unblinding, and only then: retrospective application to the historical RETRO recordings, including `20261023_000002`, labelled EXPLORATORY.

## 7. Execution order

1. Review and approve this draft, then write the preregistration JSON (criteria, seeds, code sha, numbers above) and record its sha256.
2. Obtain separate approval for the §2.1 captures, then run them, writing RAW manifests and hashes. Validation sessions stay sealed.
3. Assign sessions using the preregistered seed.
4. Run C1–C4 and the §3.3 whole-map calibration on calibration sessions only, and record the addendum hash.
5. Unseal the validation sessions and run A1–A9 exactly once.
6. Write the report: confirmatory section first, exploratory section second.

## 8. Known limitations accepted in advance

- One site and one receiver pair. Transfer to other sites is out of scope.
- Ideal injected echoes: no amplitude fluctuation. Migration is tested only in the A9c arm.
- The near-zero residual and the 3–6 Hz label shoulder are inherited properties of the frozen detector. v0.2 tests that the extended mode does not worsen them; it does not test that they are absent.
- The constant-gain model's sensitivity to residual offset (about 3 dB at 0.014 Hz for T = 2 s) is inherited. v0.2 measures it but does not fix it.
