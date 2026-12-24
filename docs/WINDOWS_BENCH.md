# Windows bench: RTL-SDR hardware performance lab

> This was the project's original README (Phase 1). It describes the Python measurement tools for Windows, not the
> Android app. For the current project, start at the [main README](../README.md).

Measurement lab for an open-source, two-dongle (RTL-SDR Blog V3) sequential FM sweeper. Phase 1 measures what the hardware actually does. It is not the product.

The measured reports from this phase are kept in the maintainer's records and are not included in the public source.

## Requirements

- Windows 11, 64-bit Python 3.10+ (tested 3.11.5)
- Installed RTL-SDR tools folder containing `rtlsdr.dll` (set its path with `--tools` or `RTL_TOOLS`)
- Receivers bound to WinUSB. Delta Box never changes drivers, EEPROM or USB settings.
- Both receivers on the field hub (Phase 1 data: Hub A, 2× Realtek RTS5411)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e .[test]
```

All commands go through `deltabox-bench.cmd` (runs `python -m deltabox.cli` in the venv). Close SDR#, SDR++, rtl_tcp and any other receiver program first: a receiver can only be open in one program, and overlapping tests contaminate results.

## Running

| Task | Command |
|---|---|
| Device discovery (identify by USB port; writes `configs/devices.json` once) | `deltabox-bench discover` |
| Single-device retune benchmark, tests A–E, idle + streaming | `deltabox-bench retune --device RX-A --rate 2048000` |
| Same at another rate, quick | `deltabox-bench retune --device RX-B --rate 1024000 --tests C,D --cold-cycles 0` |
| RF settling (IQ capture + analysis) | `deltabox-bench settle --device RX-B --rate 2048000 [--gain 166]` |
| Re-analyse a settle capture (raw untouched) | `deltabox-bench analyze-settle <run_id>` |
| **Dual-device hybrid sweep** 88–108 MHz, 100 kHz, 50 ms | `deltabox-bench hybrid --arch hybrid --rate 1024000 --step-khz 100 --dwell 0.05` |
| Architecture A (alternating hardware retunes) | `deltabox-bench hybrid --arch alternate --dwell 0.05 --dc-guard-khz 150` |
| Single-receiver hardware stepping | `deltabox-bench hybrid --arch single --receivers RX-A --dwell 0.05 --dc-guard-khz 150` |
| Channelizer/full-band sweep at other steps | `... hybrid --step-khz 20 --passes 1 --direction ascending` |
| Re-render WAV + frequency-event log | `deltabox-bench render <run_id>` |
| USB control-transfer latency (direct) | `deltabox-bench ctrl-latency --device RX-A` |
| Deaf-receiver reproduction / recovery test | `deltabox-bench deaf-probe --device RX-A --sequence 88.0,108.0 --repeats 30 --recover` |
| Unit tests (no hardware) | `.venv\Scripts\python -m pytest` |

Options can also come from a JSON file: `--config configs/full_fm_50ms.json` (values in the file override the command line).

`hybrid` options: `--policy record|hold` (what happens when a receiver isn't ready: record the miss and play on time, or extend the previous dwell; positions are never skipped), `--direction ascending|descending|bounce`, `--start/--stop` (MHz, inclusive), `--ready-margin-ms`, `--usable-fraction`, `--dc-guard-khz`.

## Layout

```
src/deltabox/
  devices/    rtlsdr.py (ctypes binding + per-call driver-stderr capture), identity.py (USB-port identity probe), registry.py
  streaming/  stream.py (async IQ capture + per-callback arrival timeline)
  benchmarks/ retune.py (tests A–E, cold starts, gain selection)
  dsp/        settle.py (RF settling from IQ), fm.py (channelizer + WBFM mono demod)
  sweep/      plan.py (exact integer sweep plans), windows.py (window planning, lead times), engine.py (real-time multi-receiver scheduler)
  provenance/ runs.py (run dirs, manifests, sha256, read-only raw)
  analysis/   stats.py
  cli.py, cli_ext.py, cli_hybrid.py
tests/unit/   plan, windows, synthetic settle detector, synthetic FM DSP, mock engine (no hardware)
configs/      devices.json (role -> USB port), example sweep configs
results/raw/<run_id>/        IMMUTABLE (read-only after capture): manifest.json (+sha256 of every file), *.jsonl, iq*.u8, timelines
results/processed/<run_id>/  derived: summaries, settle.jsonl, sweep.wav, events.jsonl/.csv
reports/      the 005B protocol documents that tests check
third_party/  read-only clones of rtl-sdr-blog (matches installed DLL) and osmocom rtl-sdr, for source research (not tracked; pinned commits in THIRD_PARTY.md)
```

## Data conventions

- Frequencies are integer Hz everywhere. Plans are `start + k*step`; a malformed span (not a multiple of the step) is rejected rather than silently truncated.
- Every hardware run writes `manifest.json` with config, argv, DLL version, device role → USB port → index, gain, host and a code fingerprint (sha256 of `src/`), then marks the raw directory read-only.
- **Simulated data is used only in `tests/unit/*` and is never written to `results/`.**
- `events.jsonl` (per rendered sweep) answers "which RF frequency produced this audio sample?": audio sample range, RF frequency, receiver, window centre, digital offset, host-time span, RF sample span, IQ-verified validity, DSP delay compensated, boundary blur.

## Known hazards (read before trusting audio)

- **Deaf-receiver state** (Phase 1's main open problem): after some retunes a dongle delivers no RF while the driver reports success. Rendered slots at the ADC floor get the verdict `no_signal`. Never treat a slot as valid on schedule timing alone.
- **Gain**: `--gain auto` in `hybrid` picks the band worst-case gain (8 probe frequencies). A single gain for the whole band is a compromise: strong stations clip, quiet windows sink toward the ADC floor.
- **Disk**: each hybrid/settle run stores 50–220 MB of raw IQ. Drive C: ran out of space once during Phase 1.

## Safety

Read-only with respect to the system: no driver installs, no Zadig, no EEPROM writes (`rtl_eeprom` is never called), no firmware, no power or USB settings. The USB identity probe opens WinUSB interface handles without issuing transfers. RF is receive-only.
