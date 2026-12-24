# Phase 5 Task 005B v0.2: Stage 2 Registration Addendum (FINAL)

> **Public copy.** The reference station, session identifiers and some hashes are placeholders or were recalculated for this copy. The registered original is kept privately. This is not the registered file.

**Date:** 2026-10-24; finalised 2026-10-25 with Amendment 1.

**Stage 1:** `reports/phase5_task005b_validation_protocol_v02.md`, registered in commit `7c085d3`.

- sha256 `152817ae06a5f16793a827fc7e5176dc9d7d9dfc3daa134294fb66c1e6216616`
- assignment index 10: calibration = S4 and S5; validation = S1, S2, S3 and S6

This addendum does not change the registered text.

**Amendment 1:** `reports/phase5_task005b_validation_protocol_v02_amendment1.md`, id
`deltabox.research.xdop.validation/0.2-A1`, approved 2026-10-25, LF sha256
`add3b8a72f7dea43ce40e82a36cbe90de5405132033e2c71726d155dd0b3e59e` (bound in code as `AMENDMENT_SHA256` and recorded
in the manifest).  It resolves the two open decisions (A3, A8b) and adds the A8b′ minimum-information safeguard.

**Supersedes:** `phase5_task005b_validation_protocol_v02_stage2_addendum_draft.md`, which is kept for the record.

**Status:**

- **Approved.** It is registered by its commit together with the code manifest it cites and Amendment 1.
- **Fail-closed in code.** On real data, the analysis refuses to calibrate or validate unless the manifest, this addendum and Amendment 1 are committed, tracked and unmodified, and the rule constants equal those Amendment 1 states.
- **No v0.2 data exist.** No capture has been made, nothing has been unsealed, and no hardware has been touched.
- **005B result is unaffected:** NOT VALIDATED, NO-GO, final. No historical 005B failure is reinterpreted.

## 1. Code manifest (C3)

| Item | Value |
|---|---|
| Manifest file | `reports/phase5_task005b_validation_protocol_v02_stage2_manifest.json` |
| **manifest_sha256** | **`8c3f3c39642024e55fec54afabe91563d15cae5c6daf7df7205edb196e0098ae`** |
| Rule constants (recorded) | `A3_RULE` noninferiority_exact, `A3_MAX_EXCESS` 0.02, `A3_ALPHA` 0.05, `N_NOISE_MAPS` 1000 (registered 200), `A8B_RULE` bootstrap_t_one_sided, `A8B_UPPER` 1.25, `A8B_TAIL` 0.04, `A8B_MIN_F50_CPIS` 15, `A8B_MIN_F50_TOTAL` 1, `BOOT_B` 4000, `A6_LOC_FRACTION` 0.90 |
| Amendment | id, path and LF sha256 of Amendment 1 (above) |
| Stage 2 version | `xdop-v02-stage2-1.1` |
| Source files | 43 `deltabox` modules, determined in a fresh interpreter: <br>• the analysis and its dependencies, including the frozen detector (`dsp/discriminate`, `dsp/broadcast`, `dsp/cpi`, `analysis/broadcast_003b`); <br>• the capture path (`cli_dual`, `devices/*`, `capture/dualfile`, `streaming/*`, `benchmarks/trigger`, `analysis/deaf`, `analysis/live_monitor`, `cli_hybrid`) |
| Capture data | `configs/devices.json` (role-to-port registry) and `configs/control_003c_protocol_v2.json` (sample-validity limits) |
| Driver binary | `drivers/osmocom-2.0.3/x64/rtlsdr.dll`, sha256 `7f61e3b5e949781c19d6c82432ad35503fa2e9df5e5968ecf2fc339c0b4af3d3` (raw bytes) |
| Frozen pins | 26 recorder and detector files pinned to commit `6459ca5`. Checked by tests, by the capture gate before every recording, and by the analysis lockdown |
| Hash rule | Source and config files: sha256 with CRLF normalised to LF, which equals the git blob content. Driver: raw bytes |
| Environment | Python 3.11.5, numpy 2.0.2, scipy 1.15.2 |

**Re-approval rule.** Any change to a listed file, the environment, a rule constant or a pending decision makes `verify_manifest()` fail, and real-data analysis then refuses to run. A committed manifest cannot be rewritten in place: `manifest --rewrite` refuses once the manifest is tracked.

## 2. Interpretation decisions (`STAGE2_CHOICES`), as approved on 2026-10-24 (4 and 8 updated by Amendment 1)

| # | Decision implemented |
|---|---|
| 1 | **Seeds:** one preregistered seed per random step (`SEEDS`). |
| 2 | **C1 and A2 pairing:** <br>• gate-valid CPIs; <br>• session i's surveillance paired with session i+1's reference (cyclic); <br>• no surveillance or reference used twice. <br>**Allocation:** equal shares of the map total, each capped by min(valid_i, valid_i+1); any shortfall is moved in sorted order to pairs with spare capacity. <br>**Infeasible** (no reuse-free set of 200 maps): **not evaluable**. C1 stops the analysis; A2 fails. It never crashes and never passes. |
| 3 | **"z_f reproduced" (C2/A1):** every map array within 1e-9 (max abs difference / max abs value), and identical z_f classification. z_f is never re-estimated. |
| 4 | **A3 (Amendment 1):** decisive = exact paired non-inferiority test, margin +0.02, **pass iff p ≤ 0.05**, on 1000 synthetic noise maps (any other count fails). The registered point + McNemar reading and the conditional bound are diagnostics only. |
| 5 | **A5:** denominator = assessable validation CPIs. This is the stricter reading, since unassessable CPIs cannot carry DISTINCT. |
| 6 | **A6(iv):** at the first grid level at or above a point's pooled L90, **at least 90 %** of the CPIs detected there must have \|Δf\| ≤ 0.125 Hz. <br>• Denominator: the CPIs detected at that level; no detection fails. <br>• \|Δτ\| ≤ 1 is guaranteed by the detection window (rows τ−1 to τ+1), so it is reported, not tested. |
| 7 | **A8 conventions:** <br>• exceedance = classified feature with Z_res ≥ z (any label); <br>• **edge rows (\|τ\| > 45) and edge columns are excluded from both the cell counts and the exceedance counts**; <br>• a zone with no calibration exceedances gets a reference count of 0.5. <br>**Feature cap:** every map reaching the 200-feature cap is recorded. Its counts are lower bounds, so that map makes A4, A5, A7(ii), A8a–c and A9(2) **not evaluable (fail)**. For A8a this includes calibration maps used for the null. |
| 8 | **Zero counts:** an undefined ratio or interval (0/0, or a zero denominator) is **not evaluable and fails**. **A8b′ (Amendment 1):** a cell with fewer than 15 CPIs carrying an f50 count, a zero x100 total, a zero or non-finite standard error, or an invalid bootstrap bound is **not evaluable and fails**; all four cells are mandatory. A8a(i) with no exceedances is evaluable, with a maximum bin of 0. |
| 9 | **A9(1):** needs at least 20 CPIs in the < 0.012 stratum, otherwise it fails. |
| 10 | **A9(c) migration:** uses the band-limited FFT fractional delay `dsp.align.frac_shift`, per 4096-sample block, with 256 samples of padding. <br>• Tested against known fractional delays: interior RMS error ≤ 1e-3, about 3e-4 measured. <br>• Integer delays are exact. <br>• Reported only. |
| 11 | **Capture attempts:** <br>• every attempt and every gate refusal is logged with its kind; <br>• an operator interruption is a failed attempt; <br>• a failed attempt leaves the slot open; <br>• a broken day structure is logged as a schedule deviation; <br>• the log appears in the confirmatory report. |

## 3. Safeguards

- **Approval gate.** Calibrate and validate on real data require all of:
  - no `PENDING_DECISIONS`;
  - `A3_RULE` set;
  - Amendment 1 bound (`AMENDMENT_SHA256` equal to the text on disk) and every rule constant equal to the value it states;
  - the registered protocol text unchanged;
  - the frozen pins and driver intact;
  - the manifest matching the code;
  - this addendum, the manifest and Amendment 1 committed, tracked and unmodified, with the addendum citing `manifest_sha256`.
- **Unseal record.**
  - Before any validation data are read, `stage_validate` atomically creates `results/processed/phase5_task005b_v02/unseal_attempt.json` and appends the same record to the capture ledger.
  - An existing marker, or an existing `confirmatory.json`, blocks any further attempt.
  - Limitation: these are unsigned local files. They make an attempt visible but cannot prevent deletion or deliberate tampering. Every re-run would also have to defeat the ledger copy and the git history of the reports.
- **Capture gate.** It now also refuses when a frozen pin or the driver differs, and logs every refusal by kind:
  - `gate`, `schedule`, `schedule_deviation`, `frozen`, `setup`.

## 4. Decisions resolved by Amendment 1 (2026-10-25)

1. **A3:** exact paired non-inferiority test at margin +0.02, α 0.05, strict decision, 1000 synthetic noise maps.
2. **A8b′:** one-sided 96 % session-stratified paired CPI bootstrap-t upper limit ≤ 1.25 in each of the four cells,
   with at least 15 informative CPIs per cell; NOT EVALUABLE cells fail and block an overall GO.

`PENDING_DECISIONS` is empty.  Demonstrated performance is synthetic only and carries no universal guarantee; a ratio
below 1 reflects the higher x100 threshold, not improved physical clutter rejection (Amendment 1, §2–3).
