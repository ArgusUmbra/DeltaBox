# Phase 5 Task 005B: Validation Protocol v0.2, Amendment 1 (APPROVED)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Amendment id:** `deltabox.research.xdop.validation/0.2-A1` · **Approved:** 2026-10-25 · **Applies from:** the
first v0.2 calibration session.

**Amends:** `reports/phase5_task005b_validation_protocol_v02.md`, registered in commit `7c085d3`, LF sha256
`152817ae06a5f16793a827fc7e5176dc9d7d9dfc3daa134294fb66c1e6216616`.  The registered file is not edited.  This
amendment changes exactly two criteria, A3 and A8b, and the number of synthetic noise maps; everything else stays as
registered.  The draft and its verification record, `phase5_task005b_validation_protocol_v02_amendment1_draft.md`
(LF sha256 `e02040be4f898c3a53abee13db1ab37dbed0dff4fd4b12b55ae333318f4ecb97`), are kept unchanged.

## 0. State of the project at approval (2026-10-25)

- **No v0.2 data exist.**  No capture has been made under the v0.2 capture gate; no calibration or validation session
  exists; nothing has been unsealed.  No SDR hardware was accessed for this amendment, and no live preflight has run.
- Git HEAD before this amendment: `7c085d3` (protocol v0.2 registered).  The frozen Phase 4 detector and recorder
  files are pinned to `6459ca5` and unchanged.
- **The historical 005B result is unaffected:** NOT VALIDATED (A6, A7, A8 failed), NO-GO, final.  Nothing here
  reclassifies a historical result.
- **Evidence used:** mathematics; synthetic simulations with deterministic seeds; and, for the threshold-gap
  argument only, the already-seen exploratory 005B-2 outputs of the 600 s run `20261018_000010`, which are excluded
  from v0.2 calibration and validation.  No number in this amendment was fitted to that run or to any
  aircraft-candidate result.

## 1. A3 (noise-only false-alarm comparison)

**Original rule (§5, A3).** "The 200 §3.4 maps; maps with any positive-region Z ≥ z_x | x100 rate − f50 rate ≤ +0.02
(paired, exact one-sided McNemar at 0.05)."

**Problem.** The rule names a margin (+0.02) and a test (exact McNemar) that tests a zero difference and has no
margin.  Both cannot be applied as written.  At 200 maps, a strict margin test fails two equal detectors about 44 %
of the time.

**Amended rule (A3′).**
- Decisive test: the **exact unconditional paired non-inferiority test** `xdop_v02_stats.ni_exact_p`.  H0:
  p_x − p_f ≥ +0.02, H1: p_x − p_f < +0.02.  Statistic T = (b − c − n·0.02) / √(b + c + 1), with b the maps where
  only x100 exceeds and c those where only f50 exceeds.  p-value = the supremum of P(T ≤ t_obs) over the discordance
  nuisance on the boundary, within its 99.9 % Clopper-Pearson interval, plus γ = 0.001 (Berger–Boos).
- **Strict decision: A3 passes iff p ≤ 0.05.**  Margin +0.02 and α = 0.05 (one-sided) are the registered values.
- The §3.4 synthetic noise-only baseline is raised from **200 to 1000 maps**, on the registered noise seed stream.
  Any other map count fails.  These maps are synthetic; they carry no information about receivers or site.
- Reported, not decisive: the registered point-plus-McNemar reading, the conditional Clopper-Pearson bound, the
  absolute rates with 95 % intervals, and the inverted upper confidence limit of the difference.

**Justification and verification.**  The conditional Clopper-Pearson bound proposed in the draft was found invalid
(pass rate 0.56 at the margin under strong pairing) and is not used.  The exact test's size at the margin, at
n = 1000, was 0.038–0.050 across pairing strengths ρ 0.1–0.7 and false-alarm rates 2–5 % (2000–4000 replicates each);
a detector worse by 0.04 never passed; power for equal detectors at the measured synthetic operating point
(p_x 3.2 %, p_f 2.8 %, ρ ≈ 0.31) was 0.90.  Evidence (scratch files): `a3_verify.py` `ac048c92…1ff3`,
`a3_verify.json` `5688ec0e…de06`, `a3_noise_sim.py` `d359746d…4345`, `a3_noise_sim.json` `bc744e39…9bdf`.

## 2. A8b (near-zero excess not worsened)

**Original rule (§5, A8b).** "The x100 ÷ f50 ratio has a 90 % CPI-bootstrap CI within [0.80, 1.25] in each of the four
cells."

**Problems.**
1. **Different detector thresholds.**  x100 counts at z_x = 14.2597 (11.541 dB), f50 at z_f = 13.7613 (11.387 dB).
   With nothing worsened the expected ratio is S(z_x)/S(z_f) ≤ 1 (0.61 for noise-like exceedances; 0.89–0.97 in the
   exploratory run, matching the fraction of f50 exceedances that also clear z_x).  **A ratio below 1 therefore
   reflects the higher x100 threshold. A reduced exceedance rate is not evidence of improved physical clutter
   rejection.**
2. **The 0.80 floor contradicts the one-sided hypothesis H-fa** ("not … beyond" the frozen detector): it fails x100
   for producing fewer exceedances.
3. **The percentile bootstrap is too liberal for clustered counts**: one-sided false-pass rates of 0.062–0.067 at
   edge-cell counts and 0.083–0.092 at sparse counts (nominal 0.05).

**Amended rule (A8b′).**  In each of the four mandatory cells (slow and edge zones × negative and positive delay
regions), with each mode at its own operating threshold:
- R̂ = Σ x100 / Σ f50 over the gate-valid validation CPIs.
- U = exp(log R̂ − t*₀.₀₄ · se): a **one-sided 96 % session-stratified, paired CPI bootstrap-t upper limit** on the
  log ratio.  B = 4000, stratified by session, preregistered seed; whole CPIs resampled with both modes' counts
  together; se the linearised stratified standard error, recomputed in every replicate; undefined replicates count as
  extreme.  Implementation: `xdop_v02_stats.a8b_cell_decision`.
- **Minimum information (C15): at least 15 CPIs with a nonzero f50 count in the cell.**  The count of informative
  CPIs is the criterion; a total exceedance count is not a substitute.
- **NOT EVALUABLE, and the cell fails:** fewer than 15 informative CPIs (this includes both totals zero); x100 total
  zero (log ratio undefined); a zero or non-finite standard error (including identical paired counts in every CPI);
  a non-finite or otherwise invalid bootstrap bound.  Missing information is never evidence of non-worsening.
- **The cell passes iff it is evaluable and U ≤ 1.25** (the registered upper limit, unchanged).
- **A8b passes only if all four cells pass.**  There are no discretionary exclusions; one NOT EVALUABLE cell blocks
  an overall GO.
- Reported, not decisive: the registered two-sided 90 % percentile interval and its [0.80, 1.25] result, the
  percentile upper limit, the ratio at a common threshold (f50 counted at z_x), the per-cell rates and the status of
  each cell.

**What changes relative to the registered rule:** one-sided instead of two-sided; studentized instead of percentile;
the confidence level moves from 95 % one-sided (90 % two-sided) to **96 % one-sided, which is stricter**; the
minimum-information rule is new; the zero-count treatment is fail-closed.

### 2.1 How 96 % was selected (exploratory, then frozen)

The level was chosen **after exploratory simulation**, not fixed in advance.  Method comparison on synthetic counts
(seeds 20261027–20261029): bootstrap-t at the registered 95 % level gave 0.054–0.059 at edge counts (pooled 0.058 ±
0.002); no tested method stayed at or below 0.05 in every regime at 95 %.  Tail quantiles 5 %, 4.5 % and 4 % were then
compared: at 4 % (96 %), edge 0.047 ± 0.003, slow 0.038 ± 0.003, sparse 0.044 ± 0.003, power at R = 1.1 (edge) 0.84;
4.5 % gave 0.053 at edge, not enough.  96 % is the least strict of the levels tested that met the target.  The level
was then frozen and **not retuned** after any later result.  Evidence: `a8b_study.py` `d9e8b6b3…8f41`,
`a8b_study.json` `205e0abf…84f2d0`, `a8b_joint.py` `c1e4a5f2…83c4b1`, `a8b_joint.json` `94dc6f68…b51b`,
`a8b_level.py` `0b25cb63…b56e`, `a8b_level.json` `a568ecc9…60fe1`.

### 2.2 Failed independent stress test (retained unchanged)

The frozen 96 % procedure **without** a minimum-information rule (both totals zero → pass; x100 zero → U = 0) was
stress-tested once on new seeds (20261030, 20261031; script `bd56684aaa777e6fa1d495cbd5fae7d2ed2d7bebce176fd0769a393b8e7ac349`,
results `c30c3f767d424cf736e92ba8565d11caf58e57ee839ff969d4be7c32bfdfc494`).  Regimes with about 14 or more expected
f50 counts stayed at 0.039–0.046, and the joint four-cell rate was 0.038–0.039, but the near-zero regimes **failed
the prespecified criterion**: false pass 0.342 at about 3.4 expected counts and 0.720 at about 1.  That result stands
as a recorded failure; it is why the safeguard exists.

### 2.3 Minimum-information study (C15)

Plan frozen before execution: `reports/phase5_task005b_a8b_lowcount_study_plan.md` (LF sha256
`4aba8e289685e901043aa44f5fa5d4613b9011e012f481a4dd988c98f1aafb86`); results:
`reports/phase5_task005b_a8b_lowcount_study_results.md` (LF sha256
`71385cabc829a37847a81322a4f6aadc41421b0b1d1567f56a0cfca35b1bda8d`).
- **Development** (seed 20261101): no minimum on the f50 total (4–20) met the criterion; when counts arrive in bursts
  on few CPIs, false passes reached 0.064–0.091 even at totals of 20 or more.  The informative-CPI count did: C15 was
  the smallest robust candidate under the prespecified selection rule.
- **Independent final validation** (seeds 20261102, 20261103; run once, no retuning; seven models including three not
  used in development): no violation of the prespecified criterion (fail if a false-pass rate ≥ 0.060 or its Wilson
  95 % lower limit > 0.055).  Worst single-cell boundary rate 0.0425 (95 % 0.037–0.049); joint, one edge cell at
  1.25: 0.041; one slow cell: 0.040; near-zero regimes 0–0.003.  Power at the expected operating point (edge about
  109, slow about 1088 expected counts): 0.97–1.00 per cell at ratios 0.6–0.95; all four cells together 0.978 at 0.95.
- **Costs accepted:** cells with few informative CPIs fail closed (about half at 15 expected counts); a cell whose
  paired counts are identical in every CPI fails closed even though its ratio is exactly 1.

## 3. Limits of the synthetic calibration

- C15, the 96 % level and the A3 map count have **demonstrated acceptable error behaviour in the synthetic regimes
  tested; they carry no universal mathematical guarantee.**  Bootstrap-t is approximately, not exactly, valid.
- Untested: bursts larger than 8 counts per CPI, fewer than 4 sessions, dependence structures other than gamma
  frailty, AR(1) intensity and clustered arrivals, and real-data artefacts outside these models.
- The A3 power figure depends on the synthetic false-alarm rate and pairing; at a 5 % rate with weak pairing, power for
  equal detectors falls to about 0.70.
- Rates binned by realised information are diagnostics; they condition on an outcome correlated with the estimate.

## 4. Not amended

All other criteria, thresholds (z_x, z_f), margins (A3 +0.02, A8b 1.25), real-data sample sizes, the echo set,
levels, seeds, the assignment (index 10: calibration S4 and S5; validation S1, S2, S3 and S6), the capture gate, the
validation sealing and the frozen Phase 4 protections stay as registered or as approved in the Stage 2 addendum.

## 5. Rule constants (machine-checked)

`xdop_v02_analysis.lockdown()` refuses real-data calibration and validation unless each constant below equals the
value in `xdop_v02_protocol` and each line appears verbatim in this file, whose LF sha256 is bound in code as
`AMENDMENT_SHA256`.

```
A3_RULE = 'noninferiority_exact'
A3_MAX_EXCESS = 0.02
A3_ALPHA = 0.05
N_NOISE_MAPS = 1000
A8B_RULE = 'bootstrap_t_one_sided'
A8B_UPPER = 1.25
A8B_TAIL = 0.04
A8B_MIN_F50_CPIS = 15
A8B_MIN_F50_TOTAL = 1
BOOT_B = 4000
```

`A8B_MIN_F50_TOTAL = 1` only requires a nonzero f50 total; it is implied by the CPI minimum and is not an information
threshold.
