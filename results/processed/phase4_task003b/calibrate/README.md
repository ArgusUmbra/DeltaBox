# Frozen 003B detection calibration (`calibration.json`)

`calibration.json` is the frozen whole-map detection threshold of the Phase 4 Task 003B broadcast-discrimination pipeline. It is committed as a documented calibration artifact because the frozen 003C protocols (`configs/control_003c_protocol.json`, `configs/control_003c_protocol_v2.json`) and `src/deltabox/analysis/broadcast_003b.py` (`load("calibrate", "calibration.json")`) use it. Without it, the frozen real-data classification cannot be reproduced.

**Public copy:** tuning, start time and the time in the session identifier were removed, so the hash and size below describe this copy. The thresholds and all other numbers are unchanged from the private original.

**Do not edit or regenerate this file.** A new calibration is a new protocol, not a change to this one.

| Field | Value |
|---|---|
| SHA-256 | `27f6500e0eac623084b6b6a5d4f31b7c33822c600da25a5e2ba8f9dc2977c7a1` |
| Size | 16 642 bytes |
| Written | 2026-10-19, by `broadcast_003b.py calibrate` |
| `code_fingerprint` / `config_hash` | `d4e69f8ccd9c63c8` / `d8467ffa07b1040c` |
| Data kind | measured |
| Training data | Historical 600 s dual capture `20261018_000010_dual_capture_600s_1024000`, training half only (stream time < 300 s). Surveillance of one CPI is paired against the reference of an unrelated CPI at least 10 s away (unrelated-reference control maps). |
| Method | Maximum-likelihood fit of the effective number of independent cells M_eff to the control-map maxima. The threshold z_map is set at α = 1 % per map (see `reports/phase4_task003b_broadcast_discrimination.md` §6). |

**Thresholds by CPI length:**

| CPI length | z_map | z_map (dB) | Control maps |
|---|---|---|---|
| 1 s | 12.537 | 10.98 dB | 60 |
| 2 s | 13.761 | 11.39 dB | 60 |
| 4 s | 14.168 | 11.51 dB | 40 |

**Contents:**
- the detector configuration and version strings;
- the capture settings of the training recording (rate, gains, USB port roles; tuning and start time are removed in this public copy);
- the verification flags of the raw files it read;
- the per-map maxima.

It contains no location, site or trajectory information. The raw IQ recording it was derived from is kept locally and is not published.
