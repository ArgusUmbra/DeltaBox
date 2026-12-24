# Testing

Ordinary tests need no receiver, phone, recording or private file.

## Python

Use Python 3.11.5 with the locked versions. Two tests compare the Python, NumPy and SciPy versions with a registered record, so newer versions make them fail.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-lock.txt -e .
.venv\Scripts\python -m pytest
```

A full run takes about 30 minutes. Set `OPENBLAS_NUM_THREADS=1` if you run several test processes at once.

Some tests check real-time scheduling and can fail on a busy computer. `test_mock_w0_transient_is_flagged_not_scored` can also fail now and then on an idle one. Rerun a timing failure on an idle one, and report both results.

### The registered driver

Some older Windows tools accept only one exact driver file, `drivers/osmocom-2.0.3/x64/rtlsdr.dll`. It was built locally from public source. A rebuild has a different hash, so the original can't be recreated, and it isn't included here.

Without it, tests use a small text file as a **synthetic stand-in**, `tests/unit/data/synthetic_driver/rtlsdr.dll`. The real checking code still runs on a real file and a real hash. The pytest header says which one is in use. The stand-in can't be loaded and is never used outside tests.

Tests that need the original driver or private recordings are skipped, and each gives its reason. Run `pytest -rs` to see them.

## Android

```powershell
cd android
.\gradlew.bat testDebugUnitTest
```

Some of these tests simulate receiver timing in real time, so the same advice about a busy computer applies.

Set `DELTABOX_HOST_DSP_LIB` to a desktop build of the signal-processing library to also compare the Kotlin and C code. Without it those tests are skipped. Set `DELTABOX_FIXTURE_OUT` to the full path of `android/.build-guard/p4f4a_m1_39/fixtures` before these tests to let the Python tests also check files written by the app code. In an MSYS2 UCRT64 environment with GCC:

```sh
bash android/native-test/build_host_dsp_jni.sh <output folder>
```

## Native C

These tests need MSYS2 UCRT64 with GCC and a static host build of libusb 1.0.30 in `drivers/_build/libusb-ucrt64`. [THIRD_PARTY.md](../THIRD_PARTY.md) has the commands. Then run:

```sh
bash android/native-test/run_host_tests.sh <output folder>
```

## What needs hardware

Tests marked `hardware` need connected receivers and don't run by default. A passing software test says nothing about reception, timing on a phone or USB reliability. See [hardware and limitations](HARDWARE_AND_LIMITATIONS.md).
