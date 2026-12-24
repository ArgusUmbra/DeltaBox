# Phase 5 Task 005B: Validation Protocol v0.2, Amendment 1 (DRAFT, not approved, not applied)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Date:** 2026-10-24 · **Amendment id:** `deltabox.research.xdop.validation/0.2-A1`

**Amends:** `reports/phase5_task005b_validation_protocol_v02.md`, registered in commit `7c085d3`, sha256 `152817ae…6616`. The registered file is not edited; if approved, this amendment is committed as a separate, versioned document.

**Timing:**

- Drafted **before any v0.2 data exist**: no capture, no calibration session, no validation session.
- Its evidence is mathematical, plus synthetic data and the already-seen exploratory 005B-2 outputs from the 600 s run `20261018_000010`. Those outputs are excluded from v0.2 calibration and validation.
- No number in it is fitted to that run. The run is used only to show what the registered rules would do.

**005B result is unaffected:** NOT VALIDATED (A6, A7, A8 failed), NO-GO, final. Nothing here reinterprets a 005B result.

**Two open decisions.** They block real-data analysis in code (`PENDING_DECISIONS`) until the user decides.

---

## Item 1: A3 (noise-only false-alarm comparison)

**Registered text (§5, A3).** "The 200 §3.4 maps; maps with any positive-region Z ≥ z_x | x100 rate − f50 rate ≤ +0.02 (paired, exact one-sided McNemar at 0.05)."

### 1.1 The conflict

The criterion names a **margin** (+0.02) and a **test** (exact one-sided McNemar at 0.05).

- **McNemar's test** assumes the null hypothesis of **zero** paired difference: discordant pairs split 50/50. It has no margin parameter.
- **A test against a +0.02 margin** is a non-inferiority test with H0: p_x − p_f ≥ 0.02. That is a different statistic, for example a score or conditional exact test with a shifted null, and the text does not name one.

So the two halves cannot both be applied literally. There are two readings:

| Reading | Rule | Statistical meaning |
|---|---|---|
| R1 "point + McNemar" | Observed difference ≤ 0.02 **and** McNemar one-sided p(x100 > f50) ≥ 0.05 | Pass unless the data show an excess. Absence of evidence counts as a pass, so it leans toward passing |
| R2 "non-inferiority" | Upper one-sided 95 % bound of the difference ≤ 0.02 | Pass only if the data **show** the excess is below 0.02. Conservative |

### 1.2 What each reading would do

**Synthetic check.** I ran 200 white-noise 2 s maps, with seeds deliberately different from the registered ones.

| Quantity | Value |
|---|---|
| x100 rate / f50 rate | 0.020 / 0.020 |
| Discordant maps (x100 only / f50 only) | 3 / 3, plus 1 map exceeding in both |
| R1 outcome | **pass** (difference 0.000, McNemar p = 0.66) |
| R2 outcome at the registered 0.02 margin | **fail** (upper bound 0.0208) |

**Two equal detectors fail R2 at n = 200.** The table below is a Monte Carlo estimate of the probability that strict R2 at the registered margin passes. It assumes each mode has a 1.5 % chance of being the only one to exceed on a map, with an x100 excess e on top.

| Noise maps n | e = 0 (equal) | e = 0.01 | e = 0.02 (at the margin) | e = 0.03 |
|---|---|---|---|---|
| 200 (registered) | 0.56 | 0.23 | 0.07 | 0.02 |
| 500 | 0.84 | 0.33 | 0.05 | 0.01 |
| **1000** | **0.98** | 0.50 | **0.06** | 0.00 |
| 2000 | 1.00 | 0.75 | 0.06 | 0.00 |

- At n = 200, strict R2 fails equal detectors about 44 % of the time.
- At n = 1000 it behaves as a proper non-inferiority test:
  - power about 0.98 when the detectors are equal;
  - pass probability about 0.06 at the margin, close to the nominal α = 0.05.

### 1.3 Proposal

Keep the registered margin **+0.02** and the registered α = 0.05, one-sided. Read A3 as a **non-inferiority test (R2)**, and raise the **synthetic** noise-only baseline of §3.4 from **200 to 1000 maps**:

- pass if the one-sided 95 % upper bound of (p_x − p_f) is **≤ +0.02**, using the conditional exact Clopper-Pearson bound in `xdop_v02_stats.paired_diff_upper`;
- the absolute rates with 95 % CP intervals and the exact McNemar p are reported, as registered;
- the 1000 maps use the registered noise seed stream (`SEEDS["noise"]`). They are synthetic, cost about 1 h of compute, and touch no v0.2 data.

**Rationale.**

- It is the only reading that applies the registered margin with a test able to test a margin.
- It changes no threshold or margin. It changes only the number of synthetic maps, an input that carries no information about the receivers or the site.
- 200 was not chosen for A3 power. The §5 power table covers A6 and A7 only.

**Caveat.** The conditional bound treats the number of discordant maps as fixed, so it approximates an exact unconditional non-inferiority bound. The Monte Carlo above shows its size at the margin is about 0.06.

**Alternatives:**

- (a) R1, recorded explicitly as the operative reading. It leans toward passing.
- (b) R2 at n = 200. It fails equal detectors about 44 % of the time.
- (c) R2 with a 0.03 margin at n = 200. **Not recommended:** it changes a registered margin.

**Effect on GO/NO-GO.**

- Stricter than R1: an x100 excess near the margin, which R1 would pass, now fails.
- Looser than (b): about 98 % instead of 56 % pass probability for equal detectors.
- Must be decided before data. Until then the code refuses to evaluate A3.

---

## Item 2: A8b (near-zero excess not worsened)

**Registered text (§5, A8b).** "Per-cell exceedance rates in the slow and edge zones × both delay regions, x100 vs f50 on identical CPIs | The x100 ÷ f50 ratio has a 90 % CPI-bootstrap CI within [0.80, 1.25] in each of the four cells."

**Hypothesis it serves (§1, H-fa).** "Extending the search does not raise false-alarm or artefact behaviour **beyond** that of the frozen ±50 Hz detector." This is one-sided.

### 2.1 Null expectation of the registered ratio

On identical CPIs, the slow and edge cells (|f| ≤ 6 Hz) are the same CAF columns in both modes. Only two things differ:

- the per-delay background b, estimated over |f| ≥ 5 Hz across ±100 Hz versus ±50 Hz;
- the threshold.

The threshold difference is z_x = 14.2597 (11.541 dB) against z_f = 13.7613 (11.387 dB).

If x100 changes nothing ("not worsened" holds exactly) and the backgrounds agree, the expected ratio is

  **R0 = S(z_x) / S(z_f) ≤ 1**,

where S is the survival function of Z among that zone's exceedances. Two consequences:

- **The ratio cannot exceed 1** except through background differences. The upper limit of 1.25 is practically unreachable.
- **The ratio's level is set by the shape of S**, not by any worsening:
  - noise-like exceedances, where S(z) ∝ e^(−z): R0 = e^(−0.498) = **0.61**;
  - strong artefacts, where S falls slowly: R0 → 1.

### 2.2 Evidence (exploratory 005B-2 outputs, 600 s run, 174 CPIs; not v0.2 data)

| Cell | x100 | f50 | Ratio | f50 exceedances with Z_res ≥ z_x |
|---|---|---|---|---|
| neg slow | 267 | 276 | 0.967 | 266 / 276 |
| neg edge | 24 | 27 | 0.889 | 23 / 27 |
| pos slow | 310 | 323 | 0.960 | 308 / 323 |
| pos edge | 31 | 35 | 0.886 | 29 / 35 |
| Unrelated-reference controls (40 maps) | 0 | 0 | undefined | — |

The ratio almost exactly equals the fraction of f50 exceedances that also clear z_x (last column). It measures the **threshold gap**, not an effect of extending the search.

**Pass probability, at about 680 validation CPIs.** I resampled the 174 CPIs 400 times and bootstrapped each resample 1000 times.

| Cell | Typical 90 % CI | P(registered two-sided pass) | P(one-sided: upper ≤ 1.25) |
|---|---|---|---|
| neg slow | [0.945, 0.991] | 1.00 | 1.00 |
| neg edge | [0.839, 0.945] | 0.86 | 1.00 |
| pos slow | [0.942, 0.980] | 1.00 | 1.00 |
| pos edge | [0.826, 0.952] | 0.78 | 1.00 |

With nothing worsened, the registered rule passes all four cells only about **0.86 × 0.78 ≈ 0.67** of the time on data like this run. With noise-like exceedances it would essentially never pass, since R0 ≈ 0.61 < 0.80.

### 2.3 Internal inconsistency

1. **Different thresholds.** The two counts use different thresholds, so a ratio below 1 is expected under the null.
2. **The lower bound contradicts the hypothesis.** The 0.80 floor fails x100 for producing **fewer** exceedances, while H-fa is "not … beyond". The two-sided equivalence interval contradicts the one-sided hypothesis it is meant to test.
3. **Zero counts.** A cell with zero exceedances in both modes cannot be evaluated, although "not worsened" holds trivially. Under the approved Stage 2 choice 8 this fails. The controls above show such cells can occur.

### 2.4 Proposal

Each point is justified by H-fa and by the arithmetic above, independently of any v0.2 outcome.

**A8b′:**

- **Decisive.** In each of the four cells, the upper limit of the 90 % CPI-bootstrap CI of the x100 ÷ f50 ratio, each mode at its own operating threshold, must be **≤ 1.25**. This is the registered upper limit, one-sided, matching H-fa.
- **Zero counts:** if **both** counts in a cell are zero, the cell passes ("no artefact excess in either mode"). If only f50 is zero and x100 > 0, the cell fails.
- **Reported, not decisive:**
  - the registered two-sided result;
  - the ratio at a **common threshold** (both modes at z_x), which isolates the background effect of the extension;
  - absolute rates per cell, beside the §3.3 control rates.

**Effect on GO/NO-GO.**

- A8b′ removes a failure mode that does not indicate worsening. On data like the exploratory run, the A8b pass probability rises from about 0.67 to about 1.00 when nothing is worse.
- It still fails whenever x100 produces materially more near-zero exceedances than f50 (CI upper limit above 1.25).
- **It can change a v0.2 NOT VALIDATED into VALIDATED.** That is why it must be approved before data and committed as a versioned amendment.

**Alternative.** Keep the registered two-sided rule, recording that it can fail a detector that has not worsened, with an estimated 33 % chance on data like the exploratory run.

---

## What is NOT amended

- All other criteria, thresholds (z_x, z_f), every margin (including A3's 0.02 and A8b's 1.25), the real-data sample sizes, the echo set, levels, seeds and the assignment index 10 stay as registered. Item 1 changes only the count of synthetic noise maps.
- No change to A8a: its zero-count risk is low, with about 80 mid and 80 outer exceedances expected at v0.2 scale.
- Stage 2 choices 1–3, 5–11 are approved as implemented; they are listed in the Stage 2 addendum.

## If approved

Code changes:

- `A3_RULE = "noninferiority"` with `N_NOISE_MAPS = 1000` (margin unchanged at 0.02), or `"registered_point_and_mcnemar"`;
- `A8B_RULE = "one_sided_upper"` with the both-zero rule, or `"registered_two_sided"`;
- clear `PENDING_DECISIONS`;
- tests for the chosen rules.

Then regenerate the manifest, update the Stage 2 addendum's `manifest_sha256`, and commit, in this order:

1. this amendment, as `…_v02_amendment1.md`;
2. the addendum;
3. the manifest.

All of this happens before any v0.2 validation session is unsealed.

---

## Statistical verification (2026-10-24, synthetic data only; deterministic seeds)

The user approved the direction of items 1 and 2, subject to this verification. **Item 1 passes. Item 2, as approved, does not.** The amendment is therefore **not** committed.

### V1. A3: method change found during verification

The conditional Clopper-Pearson bound proposed above (`paired_diff_upper`) is **invalid**.

- When the paired outcomes are strongly correlated, it passes a detector sitting exactly at the margin far too often: 0.56 at n = 1000 (p_f 0.02, ρ 0.7). This is because it treats the number of discordant maps as fixed.
- It is replaced by an **exact unconditional non-inferiority test**, `xdop_v02_stats.ni_exact_p`:
  - statistic T = (b − c − n·0.02) / √(b + c + 1);
  - p-value = the largest P(T ≤ t_obs) over the discordance nuisance on the boundary p10 − p01 = 0.02, searched within its 99.9 % Clopper-Pearson interval, plus 0.001 (Berger–Boos);
  - **pass if p ≤ 0.05.** Equivalently, the inverted upper confidence limit (`ni_upper_bound`) is ≤ 0.02.
- The margin (0.02) and α (0.05, one-sided) are unchanged.

### V2. A3: pass rate of the exact test at n = 1000

2000–4000 Monte Carlo replicates per row, ± Monte Carlo SE. "Strong" pairing is ρ = 0.7, "weak" is ρ = 0.1. δ is the true difference p_x − p_f.

| Scenario | δ = −0.01 (better) | δ = 0 (equal) | δ = +0.01 (within margin) | δ = +0.02 (at margin: size) | δ = +0.04 (worse) |
|---|---|---|---|---|---|
| p_f 0.02, weak | 1.000 | 0.929 ± 0.006 | 0.393 | **0.040 ± 0.003** | 0.000 |
| p_f 0.02, strong | 1.000 | 1.000 | 0.715 | **0.043 ± 0.003** | 0.000 |
| p_f 0.05, weak | 0.953 | 0.695 ± 0.010 | 0.254 | **0.050 ± 0.003** | 0.000 |
| p_f 0.05, strong | 1.000 | 0.963 | 0.474 | **0.040 ± 0.003** | 0.000 |
| **Measured operating point:** p_f 0.03, ρ 0.3 | 0.998 | **0.902 ± 0.005** | 0.375 | **0.038 ± 0.003** | 0.000 |
| *For comparison, n = 200:* p_f 0.02, weak | 0.649 | 0.247 | 0.082 | 0.024 | 0.001 |

**Measured operating point.** It comes from 600 synthetic white-noise 2 s maps on non-registered seeds:

- x100 19/600 (3.2 %), f50 17/600 (2.8 %);
- discordant 13 + 11, both 6, giving ρ ≈ 0.31.

**Conclusions:**

- The size is at or below 0.05 in every scenario, within Monte Carlo error.
- A materially worse detector (δ = 0.04) never passes.
- At the measured operating point with n = 1000, equal detectors pass with probability 0.90. At n = 200 they would pass only about 0.25 of the time.
- Limitation: if the true noise rate were near 5 % with weak pairing, power for equal detectors would drop to about 0.70. That is not the measured operating point.

**1000 maps is the minimum that reaches about 0.90 power at the measured point. It is not increased further.**

### V3. A8b: one-sided upper limit ≤ 1.25

**Model.** Per-CPI counts are overdispersed (negative binomial, shape 0.5), with session factors lognormal(0.3), 4 × 170 CPIs. x100 = Binomial(f50, r0) + Poisson(extra), so R = r0 + extra/μ_f.

**Rule.** The upper limit of the 90 % stratified CPI-bootstrap interval of Σx / Σf must be ≤ 1.25, i.e. a one-sided 95 % bound. The CPI is the resampling unit, and each CPI's x100 and f50 counts are resampled together.

**False-pass rate at the boundary (R = 1.25, nominal 0.05),** 1500–2000 replicates:

| Regime (expected f50 total) | Percentile (as approved) | Bootstrap-t (log ratio, linearised stratified SE) |
|---|---|---|
| Slow-like, about 1090 | 0.057 ± 0.006 / 0.049 ± 0.005 (two runs) | 0.047 ± 0.005 |
| **Edge-like, about 109** | **0.062 ± 0.006 / 0.067 ± 0.006** | 0.058 ± 0.005 |
| **Sparse, about 14** | **0.083 ± 0.007 / 0.085 ± 0.006** | **0.042 ± 0.004** |

**Power and worsening (percentile; bootstrap-t similar):**

- **R ≤ 1 (not worse,** including R0 = 0.61 for noise-like exceedances): pass ≥ 0.996 in every regime.
- **R = 1.10:** pass 1.00 (slow), 0.87 (edge), 0.37 (sparse).
- **R ≥ 1.40:** pass ≤ 0.024.

**Zero counts.** No zero-count dataset occurred at these rates. The both-zero rule (pass) and the f50-zero rule (fail) are unit-tested.

**Effect of the different thresholds on interpretation.** A ratio below 1 is expected when nothing changes, because z_x > z_f. **A low ratio is not evidence of better physical clutter rejection;** the code labels it so. The common-threshold ratio (f50 counted at z_x) and the registered two-sided result are reported as secondary diagnostics only.

### Blocker (item 2)

The approved construction is the registered percentile bootstrap. Made one-sided, **its false-pass rate exceeds the nominal 5 % in the low-count regimes:** about 6.5 % at edge-cell counts, which is the expected v0.2 regime for the two edge cells, and about 8.5 % for sparse cells. Options, for the user to decide:

- **(a) Bootstrap-t.** Same registered CPI bootstrap (stratified, B = 4000), same 95 % one-sided level, studentized on the log ratio. Measured 4.7 / 5.8 / 4.2 %. The edge regime is 1.6 SE above nominal. Recommended.
- **(b) Keep the percentile bound,** with its documented inflation of about 1.5–3.5 percentage points in low-count cells.
- **(c) Raise the level of the percentile bound.** Not recommended: it changes the registered confidence level.

---

## A8b method study (2026-10-24; synthetic counts only; independent seeds 20261027, 20261028, 20261029)

**Hypotheses.** One-sided test of H0: R ≥ 1.25 against H1: R < 1.25. Pass = reject H0. The margin of 1.25 is unchanged.

**Data model:**

- The CPI is the independent unit. Resampling uses whole CPIs within each of 4 sessions × 170 CPIs.
- Each CPI's x100 and f50 counts are kept together.
- Clustered artefact intensity: Gamma with shape 0.5 (heavy clustering 0.2), times a lognormal(0.3) session factor.
- x100 = Binomial(f50, r0) + Poisson(extra), so E[x | intensity] = R · E[f | intensity] holds exactly for every CPI.

**Methods compared (all one-sided, nominal 0.05):**

| Method | Description |
|---|---|
| `pct` | Percentile CPI bootstrap (the registered construction) |
| `bt` | Bootstrap-t on the log ratio with a linearised stratified SE |
| `wald` | Cluster-robust Wald on the log ratio |
| `score` | Cluster-robust score test: u_i = x_i − 1.25 f_i, Z = Σu / √V_strat |
| `score_t` | The score test with a t(df) critical value, where df = contributing CPIs − strata |
| `pois` | Exact conditional binomial assuming independent Poisson counts. **Contrast only:** its assumption is violated, because x100 and f50 are positively dependent within a CPI. Its results are not interpretable as error rates |

**False-pass rate at the boundary R = 1.25.** 8000 replicates per regime (± Monte Carlo SE); coverage of the one-sided bound in brackets.

| Regime (expected f50 total) | pct | **bt** | wald | score | score_t |
|---|---|---|---|---|---|
| Slow (~1090) | 0.057 ± 0.003 | **0.054 ± 0.003** (0.946) | 0.058 | 0.055 | 0.054 |
| Edge (~109) | 0.065 ± 0.003 | **0.056 ± 0.003** (0.944) | 0.068 | 0.062 | 0.061 |
| Edge, heavy clustering | 0.062 | **0.054 ± 0.003** (0.946) | 0.067 | 0.060 | 0.058 |
| Sparse (~14) | 0.092 | **0.042 ± 0.002** (0.959) | 0.106 | 0.081 | 0.064 |

**Independent replication of bt** (seed 20261029, 6000 replicates):

- slow 0.047 ± 0.003, edge 0.059 ± 0.003, sparse 0.046 ± 0.003.
- **Pooled bt, edge regime (16 000 replicates): 0.058 ± 0.002.** This is a real excess of about 0.8 percentage points.
- Slow pooled: 0.050 ± 0.002.

**Worsening and power.** bt pass rates; the other methods are similar:

| Regime | R ≤ 1.0 (not worse) | R = 1.1 | R = 1.3 | R = 1.4 | R ≥ 1.6 |
|---|---|---|---|---|---|
| Slow | 1.000 | 1.000 | 0.000 | 0.000 | 0.000 |
| Edge | 1.000 | 0.871 | 0.009 | 0.000 | 0.000 |
| Sparse | ≥ 0.973 | 0.201 | 0.038 | 0.010 | ≤ 0.003 |

**Experiment level (all four cells must pass).** Cells share a CPI-level frailty, so their counts are correlated:

| Scenario | bt pass (experiment) |
|---|---|
| All cells R = 0.95 | 1.000 |
| All cells R = 0.61 (threshold gap only) | 1.000 |
| **One edge cell at 1.25, others 0.95** | **0.051 ± 0.003** (pct 0.060, wald 0.064, score 0.057) |
| **One slow cell at 1.25, others 0.95** | **0.052 ± 0.003** |
| All four at 1.25 | 0.000 (each cell about 0.056) |
| One edge cell at 1.40 | 0.000 |

The all-cells requirement does not inflate the experiment-level false-pass rate. The worst case is a single cell at the boundary, so the experiment-level rate equals that cell's rate.

**Zero counts.** No zero-total dataset occurred, even in the sparse regime. The rules are:

- both totals zero → pass;
- f50 total zero and x100 > 0 → fail;
- x100 total zero → ratio 0 → pass (bt, score); Wald is undefined there and fails.

**Computational cost.** Per cell per analysis: bt needs B = 4000 resamples of 680 CPIs plus per-replicate SEs, well under a second. The score methods are negligible. There is no material change to the confirmatory run time.

**Tighter level (explicit amendment option).** Bootstrap-t upper limit at tail quantile 4 % (a one-sided 96 % bound) instead of 5 %, 6000 replicates:

| Regime | False pass at 1.25 | Pass rate at R = 1.1 | Pass rate at R ≤ 1.0 |
|---|---|---|---|
| Slow | 0.038 ± 0.003 | 1.000 | 1.000 |
| Edge | **0.047 ± 0.003** | 0.836 (vs 0.864 at 5 %) | 1.000 |
| Sparse | 0.044 ± 0.003 | 0.174 | 1.000 |

A 4.5 % tail gives an edge false-pass rate of 0.053 ± 0.003, not enough.

### Finding

**No method tested holds the false-pass rate at or below 5 % in every regime at the registered 95 % one-sided level.**

- **Best is bootstrap-t:** nominal in the slow regime, conservative in the sparse regime, and about 0.8 points above nominal in the edge regime (about 100 counts). That edge regime is where v0.2's two edge cells are expected to fall.
- **The cause is the heavy-tailed, clustered counts.** Every studentized and score method shows the same direction of excess. It is not an implementation fault: the per-CPI estimand is exact by construction.
- **Only one tested variant meets ≤ 5 % in every regime:** bootstrap-t at a one-sided 96 % level. Its power cost is small.
- **Model dependence.** The 4 % tail was chosen against this synthetic null model, not against any recording. Heavier clustering than modelled could still exceed 5 %; at shape 0.2, bt at 5 % gave 0.054.

### Recommended final A8b text (for approval; not registered)

> **A8b′.** In each of the four cells (slow and edge zones × both delay regions), compute R̂ = Σ x100 / Σ f50 over the gate-valid validation CPIs, each mode at its own operating threshold. Its one-sided upper confidence limit U is obtained by a **studentized CPI bootstrap**:
>
> - B = 4000 stratified by session; preregistered seed;
> - whole CPIs resampled with both modes' counts together;
> - log ratio, linearised stratified standard error;
> - U = exp(log R̂ − t*₀.₀₄ · se), where t*₀.₀₄ is the 4 % quantile of the bootstrap t statistics; undefined replicates count as extreme.
>
> **The cell passes if U ≤ 1.25.**
>
> - If both totals are zero, the cell passes. If the f50 total is zero and the x100 total is positive, it fails. If the x100 total is zero and f50 is positive, U = 0.
> - **A8b passes only if all four cells pass.**
> - The registered two-sided interval, the percentile bound and the common-threshold ratio are reported as **secondary diagnostics with no pass role**.
> - A ratio below 1 reflects the higher x100 threshold, not improved physical clutter rejection.

**What this changes in the registered protocol:**

- the interval construction: percentile becomes studentized;
- the decision becomes one-sided;
- the confidence level moves from the registered 90 % two-sided (95 % one-sided) to **96 % one-sided**. This level change is **stricter** and is stated explicitly as part of the amendment.

**Alternative if the registered level must be kept.** The same text with t*₀.₀₅, accepting a documented false-pass rate of about 5.8 % in edge-count cells.
