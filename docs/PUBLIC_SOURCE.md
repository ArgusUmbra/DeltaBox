# About this source release

DeltaBox is developed in a private repository that also holds real recordings. This public source is made from it with a tool that removes or replaces anything that could point to where the recordings were made.

## Relation to the tested app

- The source comes from **0.12.9-p4f4a (build 39)**, which was accepted on a Pixel 8 Pro with two RTL-SDR receivers, with notes.
- **An app you build from this source has not been hardware tested.** It is not byte-identical to build 39, because some text in the code was replaced.
- The replaced text in the app is limited to an example receiver serial, a session identifier in a protocol note and comments. Receiver selection, tuning, signal processing and thresholds are unchanged.

## What was changed

| Item | In this copy |
|---|---|
| Reference FM station used in the desktop research | 100.0 MHz, a placeholder that isn't a US FM channel. Set your own station with `--station-hz` and `--freq`. |
| Session identifiers | The date is kept. The time of day is replaced by a sequence number such as `20261110_000001`. |
| USB port paths, drive letters, serials | Examples |
| Recording catalog | Two invented entries |
| Occupied-channel labels in one test | Other channels |

## What this means for the research files

- Some frozen protocols record hashes of other files. Where such a file was changed for this copy, **the hash was recalculated for this copy**. These are not the registered hashes, and the files say so.
- `calibration.json` holds real measured numbers. Its tuning and start time were removed. No number was replaced.
- Test data made by the test code is synthetic. It is never hardware evidence.
- Published conclusions are unchanged, including the negative ones, such as the 005B detector: **NOT VALIDATED**.
