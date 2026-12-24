# Phase 5 Task 005B — Extended Doppler Validation Protocol v0.2 (FINAL TEXT, registration pending approval)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Date:** 2026-10-24 · **Protocol id:** `deltabox.research.xdop.validation/0.2`

**Status:** final text. It becomes **registered** when the user approves it. On approval:

- its sha256 is recorded;
- it is committed **before any v0.2 capture is made**.

No part of it has been run.

**Supersedes:** `reports/phase5_task005b_validation_protocol_v02_draft.md`, which is kept unchanged for the record. §9 lists the changes from the draft.

**Detector under test:** `xdop-research-0.1`, unchanged. It is the frozen `discriminate-1.0` code with `fmax = 100 Hz`, the only configuration difference (`config_sha256` as recorded in 005B), and threshold z_x = 14.259721 (11.541 dB).

**Comparator:** the frozen ±50 Hz detector (003B/003C, `discriminate-1.0`, z_f = 13.761342).

**Relation to 005B:**

- The 005B outcome (**NOT VALIDATED**: A6, A7 and A8 failed; **NO-GO** for production) is final.
- v0.2 does not reopen, reinterpret or replace it.
- v0.2 is a new, independent test of the same detector, on new data. Nothing is re-tuned.
- Whatever v0.2 concludes is reported as a v0.2 result, beside the 005B result.

**Planning inputs.** The planning numbers come from the exploratory 005B-2 analysis (`reports/phase5_task005b2_failure_analysis.md`). They are not evidence.

## 0. Principles

1. **Confirmatory and exploratory work are separate.** Only §5, computed exactly as written, decides the outcome. Everything else is exploratory and labelled as such.
2. **Two-stage registration, both before data:**
   - **Stage 1:** this document, registered and committed before any capture.
   - **Stage 2:** the confirmatory analysis code. It is written after Stage 1, tested on synthetic data only, and its sha256 is recorded in a registration addendum. Stage 2 must be complete **before any validation session is unsealed**.
3. **Sealing.** Validation sessions are hashed at capture. Before unsealing, only two operations are allowed on them:
   - RAW manifest verification;
   - the gate-yield count (§2.4), which uses the frozen quality gate only and no detection output.
4. **No tuning on historical evidence.**
   - Recording `20261023_000002` (T3 repeat, aircraft-consistent track) and the 003C-E1/E2 ADS-B work are not used for any threshold, criterion, sample size or parameter.
   - Neither are any other 003C candidates.
   - Every recording that exists today is excluded from calibration and validation. That covers all `results/raw/` runs up to and including 2026-10-24.
5. **No artefact is removed to improve a statistic.** The only cells left out are those the frozen detector already leaves out:
   - the near region, \|τ\| ≤ 3;
   - the edge guard, \|f\| > fmax − 2/T.

   The near-zero Doppler zones are separately tested strata (A8b/A8c), not exclusions.
6. **Frozen code stays frozen.** No change is made to:
   - the Phase 4 detector, gate, thresholds, labels or classifications;
   - capture, the live monitor or synchronisation.

   No predictive synchronisation is used.
7. **Privacy:**
   - No receiver coordinates, site names or site-identifying notes in any file, report or metadata.
   - Any track-like result (a feature persisting over several CPIs with delay/Doppler kinematics) goes in a **withheld annex**: kept locally and listed in `.gitignore` like the withheld Phase 4 reports. It is never put in a committed report.

## 1. Hypotheses

**Primary hypotheses** (both must hold):

- **H-sens:** sensitivity in the outer band (50 < \|f\| ≤ 98 Hz) is equivalent to the inner band (\|f\| ≤ 49 Hz), and there is no step at the old ±50 Hz boundary.
- **H-fa:** extending the search does not raise false-alarm or artefact behaviour beyond that of the frozen ±50 Hz detector, on fresh data.

**Secondary (reported):** A9 frequency-offset behaviour and range migration.

## 2. Data

### 2.1 Captures (each needs explicit operator approval at the time; this document launches none)

| ID | Content | Length | Role |
|---|---|---|---|
| S1–S6 | Normal dual capture | 6 × 600 s | 2 calibration + 4 validation sessions (§2.3) |
| S7 | Reserve, normal dual capture | 600 s | Used only under the §2.4 replacement rule |

**Settings.** Identical to `20261018_000010`:

- `dual-capture --rate 1024000 --freq 99800000 --station-hz 100000000`;
- `--ref-gain 77 --surv-gain 125 --buf-len 16384 --buf-num 32`;
- `--warmup-s 300 --live-monitor --record stream --seconds 600`;
- the same driver DLL (sha checked by `--expect-sha256`);
- the same receiver roles, hub ports and antennas.

**Schedule:**

- 3 different days, two sessions per day, at least 3 h apart;
- start times between 08:00 and 22:00 local.

003C-B showed that low-modulation programme periods leave no 2 s CPIs. The window is fixed here in advance and is not adjusted to outcomes.

**Antenna and setup record.** Before each session the operator records the antenna, cable and port identifiers, and confirms "unchanged since S1". This goes in the operator-local, gitignored setup file, as for 003C: identifiers only, no location. Any change must be declared, and the session is then analysed as a separate stratum.

**Preflight** (before each capture; a failure postpones the capture and is not a data exclusion):

- the receiver sample-validity checks of control protocol v2: unique values ≥ 2, clip fraction ≤ 0.001, mean 127.5 ± 2, full snapshot;
- a check that neither receiver is in the known "deaf" state;
- free disk space as in §2.2.

**Session metadata** (no location):

- UTC start time, from the host clock (NTP state recorded);
- a weather category: clear, cloud, precipitation or wind;
- the capture settings;
- the RAW manifest hashes;
- optionally, the hash of an ADS-B log file. That file is stored under `data/external/` (gitignored) and used only for exploratory work after unblinding.

**Not captured, with reasons:**

| Capture | Status | Reason |
|---|---|---|
| Real unrelated-programme reference (draft R1) | Removed | `dual-capture` tunes both receivers to one centre frequency, and the frozen sync cannot lock without a common direct path, so no assessable CPIs would exist. The unrelated-reference control is instead built by cross-session pairing (A2), the established 003B method. |
| Terminated surveillance input (draft T1–T2) | Removed | 003C-A showed a terminated input sits below 1 LSB (4 sample values). It would test ADC quantisation, not receiver noise, and the 003C protocol keeps terminated inputs out of the delay–Doppler classifier. |
| Antenna swap (draft W1) | Optional, exploratory only | It is not a clean negative control, since real targets remain visible after a swap. Capture it only with spare disk, after S1–S6. |

### 2.2 Storage

| Item | Size |
|---|---|
| One 600 s session (2 × 1.2298 GB IQ + about 17 MB metadata) | 2.48 GB |
| S1–S6 | 14.9 GB |
| With reserve S7 | 17.4 GB |
| Optional W1 (300 s) | 1.24 GB |
| Processed outputs | < 1 GB |

**Rules:**

- At least **5 GB must remain free during every capture.** The recorder already logs `disk_free_min_during`; the 600 s reference run had a minimum of 18.6 GB.
- RAW is never deleted, overwritten or moved without explicit approval.
- Every copy to secondary storage is verified by sha256 against the manifest before it counts as stored.
- If RAW is kept outside `results/raw/`, the analysis reaches it through a directory link: no code change and no copy without verification.

### 2.3 Calibration / validation assignment (blocked, preregistered)

**Constraints.** The two calibration sessions come from two **different** days, one session from each. The four validation sessions are the rest, so they cover all three days. There are 12 allowed assignments:

- 3 choices of the two calibration days;
- × 2 choices of session on the first of those days;
- × 2 choices on the second.

The allowed assignments are listed in a fixed order: by day pair (days 1+2, 1+3, 2+3), then by the session on the earlier day (earlier time first), then by the session on the later day (earlier time first).

**Choice:** assignment index = int(sha256 of this registered file, hex) mod 12. It is computed at registration and written in the Stage 1 record. It is therefore fixed before any session exists.

**Reserve.** If S7 replaces a session (§2.4), it takes that session's role.

### 2.4 Units, gate and yield

- **CPI:** T = 2 s, non-overlapping, batches L = 256, Hann window, pad 4 (unchanged).
- **Assessable:** the frozen quality gate passes (suppression ≥ 15 dB and the existing checks).
- **UNASSESSABLE CPIs** are counted per session and excluded only from the injection criteria (A6, A7, A9). They remain in A2, A5 and A8 as the frozen classifier labels them. This is the frozen detector's own rule, declared in advance.
- **Yield rule** (gate statistics only, computed on sealed data):
  - each validation session needs ≥ 30 assessable CPIs;
  - each calibration session needs ≥ 100.

  The 600 s reference run had 174 of 300.
- **Replacement.** At most **one** session failing the yield rule is replaced by the reserve S7, captured in the next scheduled slot. If any session still fails, the v0.2 test is reported as **NOT RUN (insufficient yield)**, and no criterion is evaluated.
- **Independent unit:** the CPI. All CIs use a CPI bootstrap stratified by session (B = 4,000, preregistered seed), or exact binomial intervals on CPI counts.

## 3. Thresholds and calibration

1. **Detection thresholds.** z_x and z_f are used as recorded. They are not recalibrated, re-tuned or replaced on any outcome.
2. **Calibration-transfer check C1** (calibration sessions only):
   - re-apply the 005B rule, `threshold(alpha = 0.01, fit_meff(max positive-region Z))`;
   - use 200 unrelated-reference maps. Each map pairs the surveillance of a CPI from one calibration session with the reference of a CPI from the other. Each CPI's surveillance and reference are each used at most once.

   **Requirement:** \|z_re − z_x\| ≤ 0.30 dB, and the same for f50 against z_f. In these units the threshold moves by about one unit per e-fold change of M_eff. 0.30 dB (about 1.0 in z) therefore corresponds to an M_eff off by about a factor of 2.7, which is a gross failure of transfer and not sampling noise: 005B obtained M_eff from 60 maps.

   **If C1 fails, the protocol stops** and is reported as "calibration did not transfer". z_x is not replaced.
3. **Whole-map false-alarm reference rates.** These are separate from the threshold. On the same 200 maps, measure the per-cell rate of Z ≥ z_x:
   - for both delay regions, τ < −3 and τ > 3;
   - in each Doppler zone: slow \|f\| ≤ 3; edge 3 < \|f\| ≤ 6; mid 6 < \|f\| ≤ 50; outer 50 < \|f\| ≤ fmax − 2/T.

   They are recorded in the Stage 2 addendum and are the null for A8a. They never change a threshold.
4. **Noise-only baseline.** 200 independent white-noise maps (s, r), preregistered seed, for both detectors (A3).

## 4. Pre-validation checks (recorded before unsealing)

| Check | Requirement | If it fails |
|---|---|---|
| C1 | Calibration transfer (§3.2) | Stop: "did not transfer" |
| C2 | Frozen maps and z_f reproduced from sliced ±100 Hz maps on calibration CPIs; relative difference ≤ 1e-9 | Stop: code fault |
| C3 | The Stage 2 analysis code, the `deltabox.research` modules it imports, and the frozen detector modules all match the recorded sha256 | Stop |
| C4 | Per-session residual-offset summary (`direct_gain`, diagnostic) and gate yield | Report only |

## 5. Confirmatory criteria (validation sessions only)

Every quantity is computed for **x100**, and the same quantity for **f50** on identical CPIs.

**Injection.** Analytic, one echo at a time, through the frozen residual operator (005B-2 `r_operator`, bit-identical to `apply_component`).

**Detection.** Z_res ≥ z within \|Δτ\| ≤ 1 and \|Δf\| ≤ 0.5 Hz of the truth; no label required (as in 005B).

**Echo set:**

| Group | Doppler points |
|---|---|
| Delays | τ ∈ {10, 20, 30} |
| Inner | −45, −30, −15, +15, +30, +45 Hz |
| Boundary | ±49, ±50, ±51 Hz |
| Outer | ±60.5, ±75, ±90, ±98 Hz |
| Half-bin | −49.0625, +75.0625 Hz (τ 10) |
| Near zero, reported | ±4, ±6 Hz |

**Levels.** −80 to −45 dB in 0.5 dB steps, and 0.25 dB steps over −70 … −56 dB.

**Crossing level per CPI × echo.** The lowest level from which Z ≥ z holds at all higher levels, linearly interpolated. "Never detected by −45 dB" is censored at −44.75 dB. "Detected at −80 dB" is censored at −80 dB.

**Trials.** n = **120** assessable validation CPIs (30 per validation session), selected at random with the preregistered seed. Every echo is injected into the same 120 CPIs.

| Planning quantity (SD from 005B-2, 171 CPIs) | n = 50 | n = 80 | n = 120 |
|---|---|---|---|
| A6 paired band-mean difference (SD 1.34–1.41 dB): TOST power at ±1.0 dB | ≈ 1.00 | ≈ 1.00 | ≈ 1.00 |
| Same, at ±0.5 dB | 0.59–0.68 | 0.87–0.90 | 0.97–0.99 |
| A7 single-point paired contrast (SD ≤ 2.8 dB): TOST power at ±1.0 dB | — | 0.88 | **0.98** |
| L90 band difference: TOST power at ±1.0 dB | 0.34–0.57 | 0.72–0.84 | 0.93–0.96 |
| 95 % CI half-width of a detection fraction near 0.9 | 0.083 | 0.066 | 0.054 |

n = 120 is the smallest value in the table at which every confirmatory comparison has power ≥ 0.93, well above the 50-trials-per-point requirement. The margins are fixed and are not relaxed if power turns out lower.

### Criteria

| ID | Criterion | Measurement | Pass rule |
|---|---|---|---|
| **A1** | Reproduction | Frozen maps and z_f reproduced from sliced ±100 Hz maps on validation CPIs | Relative difference ≤ 1e-9 on every map |
| **A2** | Unrelated-reference false alarms (real data) | 200 cross-session unrelated-reference maps from validation sessions. Surveillance and reference always from different sessions; each CPI's surveillance and reference each used at most once. Count of maps with positive-region max Z ≥ z_x | **≤ 5 of 200.** P(fail \| α = 0.01) = 0.016; P(fail \| α = 0.03) = 0.56 |
| **A3** | Noise-only (synthetic) | The 200 §3.4 maps; maps with any positive-region Z ≥ z_x | x100 rate − f50 rate ≤ +0.02 (paired, exact one-sided McNemar at 0.05). The absolute rates with 95 % CP intervals are reported. The 005B limit of 0.05 is not reused, because it measured a property shared with the frozen mode |
| **A4** | Stationary scenes (synthetic) | 005B H4 scenes (C01, C02, C08, C10b, C12; 25 maps), regenerated with new preregistered seeds | Maps with any DISTINCT_COMPONENT_CANDIDATE ≤ 1 of 25 |
| **A5** | Mirror-null | All assessable validation CPIs | Mirror-DISTINCT CPIs ≤ 5 %, and x100 vs f50 paired McNemar p ≥ 0.05 |
| **A6** | Outer vs inner sensitivity | Per τ: per-CPI D = mean crossing (outer points) − mean crossing (inner points) | (i) The 90 % CI of mean D lies within ±1.0 dB at every τ (TOST, α = 0.05 per side). (ii) The L90 difference (outer − inner, pooled) has a 95 % bootstrap CI within ±1.5 dB. (iii) The mean D of each validation session lies within ±1.5 dB. (iv) Localisation: \|Δτ\| ≤ 1 and \|Δf\| ≤ 0.125 Hz at L90 for every point |
| **A7** | Old ±50 Hz boundary | Per τ, paired per-CPI crossing differences −49 vs −51, +49 vs +51, −50 vs −51, +50 vs +51 | (i) Every contrast: 90 % CI of the mean within ±1.0 dB. (ii) Edge guard: 0 DISTINCT at \|f\| > fmax − 2/T over all validation CPIs. (iii) −49.0625 vs −49 and +75.0625 vs +75: 90 % CI within ±1.0 dB |
| **A8a** | Doppler uniformity outside near zero | Exceedances (Z ≥ z_x, any label) in both delay regions at 6 < \|f\| ≤ fmax − 2/T, in centred 1 Hz bins | (i) No bin exceeds the 99.9 % quantile of the max-bin count under a multinomial null, with per-bin probability proportional to cells × the §3.3 reference rate of that zone (10⁴ Monte Carlo draws). (ii) The per-cell rate ratio outer ÷ mid has a 90 % CI upper bound ≤ 2.0, using an exact Poisson bound if there are fewer than 10 exceedances |
| **A8b** | Near-zero excess not worsened | Per-cell exceedance rates in the slow and edge zones × both delay regions, x100 vs f50 on identical CPIs | The x100 ÷ f50 ratio has a 90 % CPI-bootstrap CI within [0.80, 1.25] in each of the four cells. Absolute rates are reported in full, alongside the §3.3 control rates |
| **A8c** | Near-zero labels | DISTINCT_COMPONENT_CANDIDATE counts in \|f\| ≤ 6 Hz, \|τ\| > 3, with the 3–6 Hz × τ 4–6 sub-zone reported separately | (i) No DISTINCT at \|f\| ≤ 3 Hz for x100. (ii) x100 count ≤ f50 count + 2 (exact, paired by CPI). The 3–6 Hz shoulder found in 005B-2 is a declared limitation of the frozen classifier, reported for both detectors; it is not a pass condition for the extended mode |
| **A9** | Frequency-offset behaviour and migration | (a) Per-CPI residual offset from `direct_gain` (diagnostic, never used for gating), stratified by \|δf\|·T into < 0.012, 0.012–0.05 and > 0.05. (b) Injected-offset sweep, 0–0.06 Hz in 0.005 Hz steps, on 20 validation CPIs at T = 2 s. (c) Migration arm: the A6/A7 echoes with delay walking at −λ·f over the CPI, with λ taken from the capture centre frequency | **Must hold:** (1) in the < 0.012 stratum, A6(i) and A7(i) give the same pass/fail as the full set. (2) In (b), x100 and f50 suppression agree within 0.5 dB, and agree with the sinc² law within 1.0 dB. No DISTINCT occurs in a gate-passing CPI for x100 unless also for f50. **Reported, not decisive:** (c), and the strata themselves |

### Decision rule

**Prerequisites.** The yield rule (§2.4) and C1–C3 must pass. Otherwise the result is NOT RUN, or stopped, with the reason given.

- **VALIDATED (v0.2)** if A1–A8c all pass and A9 (1)–(2) hold.
- Otherwise **NOT VALIDATED (v0.2)**, listing every failed criterion.

There are no re-runs, no post-hoc margins and no data substitution beyond §2.4. Any deviation is logged, and the affected criterion becomes exploratory.

**The 005B result is unaffected either way.** VALIDATED (v0.2) is not authorisation for production integration, which needs its own task and approval.

## 6. Exploratory analyses (pre-listed; never decisive)

- Psychometric curves (logistic fits), L50/L90 by τ, session and gate-suppression tercile.
- The near-zero mechanism: association with `ceiling_db`, `wander_3_db` and the residual offset.
- The exploratory slow-gain broadcast model (`slow_hz` 1 and 3 Hz), as a separate research mode on validation CPIs.
- CPI lengths T = 1 and 4 s. The threshold is uncalibrated at these lengths, so results are descriptive only.
- A self-reference pilot (s := r) as a candidate future negative control. It is not decisive, because its behaviour under the frozen pipeline has never been characterised.
- The optional W1 antenna swap, if captured.
- After unblinding only: retrospective application to the historical recordings, labelled EXPLORATORY. Any track-like output goes in the withheld annex (§0.7).

## 7. Execution order and approvals

| Step | Action | Approval needed |
|---|---|---|
| 1 | Approve this text. Record its sha256 and the §2.3 assignment index, and commit it | Yes: registration |
| 2 | Write the Stage 2 analysis code, run synthetic tests, record the addendum hashes | Implementation task |
| 3 | Run captures S1–S6 (and S7 if the §2.4 rule triggers) | Yes: hardware, per session |
| 4 | Verify RAW manifests, compute gate yield, apply the assignment | — |
| 5 | Run C1–C4 and the §3.3 rates on calibration sessions only; record them in the addendum | — |
| 6 | Unseal the validation sessions and run §5 once | — |
| 7 | Report: confirmatory section first, exploratory second, withheld annex if needed. The 005B result is restated unchanged | — |

## 8. Accepted limitations

- One site and one receiver pair. Transfer elsewhere is out of scope.
- Ideal injected echoes, with no amplitude fluctuation. Range migration is tested only in A9(c).
- The near-zero residual, the 3–6 Hz label shoulder and the constant-gain sensitivity to residual offset are inherited from the frozen detector. v0.2 tests that the extended mode does not worsen them; it does not test that they are absent.
- Real negative controls are limited to cross-session unrelated references (A2) and the mirror null (A5). The terminated-input and unrelated-programme captures are not feasible with the current hardware and gate (§2.1).

## 9. Changes from the draft (2026-10-24)

1. **R1 removed** (cannot produce assessable CPIs). **T1–T2 removed** (below 1 LSB; 003C rule). **W1 made optional and exploratory.** A2r is dropped, and A4 keeps synthetic scenes only.
2. **Exact capture settings, time window, preflight and setup record** added (§2.1).
3. **Storage requirements and rules** added (§2.2).
4. **Blocked, day-stratified assignment** (12 options) replaces the unconstrained C(6, 2) draw (§2.3).
5. **Yield rule and a single reserve session** added (§2.4).
6. **Two-stage registration** made explicit (§0.2). C3 now covers the frozen detector modules.
7. **C1 tolerance justified** (§3.2).
8. **Withheld-annex rule for track-like results** added (§0.7).
9. **005B outcome restated as final** and kept separate from any v0.2 outcome (header, §5).
