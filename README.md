# DeltaBox — Open-Source RF Research Instrument for Instrumental Transcommunication

**DeltaBox is an experimental Android platform that uses two software-defined radios for controlled RF acquisition, environmental characterization, independently verifiable analysis and the investigation of instrumental transcommunication (ITC) claims.**

It runs two low-cost RTL-SDR receivers from an Android phone. It sweeps the FM broadcast band, plays and records what each receiver hears, measures the signal at every step, and seals the results so others can check them.

> **Status: experimental research software.** Current app version: **0.12.9-p4f4a**. There is no stable release, and the interface and file formats can still change. See [Development status](#development-status).

<img src="docs/images/live-screen.png" alt="DeltaBox Live screen, idle, with both receivers ready" width="280">

*Live screen, from version 0.12.8.*

## Overview

DeltaBox began with the "spirit box", a radio that sweeps quickly through broadcast channels while investigators listen for speech they consider meaningful. Most spirit boxes give the listener audio and little else. Afterwards it is hard to tell which channel a sound came from, whether a station was already there, or whether the equipment was working properly.

DeltaBox treats the same idea as a measurement problem:

| Conventional spirit box | DeltaBox |
|---|---|
| One receiver | Two receivers following the same sweep plan |
| Sound only | Sound, signal level, timing and frequency for every step |
| No record of what is normally on air | A baseline scan of the local band, used for comparison |
| Hard to re-examine later | Sealed session files with SHA-256 hashes and independent verification scripts |

The same tools can support other work with inexpensive receivers, such as studying local interference, comparing antennas or testing receiver behavior.

DeltaBox's paranormal research origins are part of the project. **It does not establish that paranormal entities exist, and it does not by itself validate any anomalous interpretation of a recording.**

## Scientific philosophy

DeltaBox investigates whether ITC occurs, without assuming either answer.

- **Environmental neutrality:** the RF environment is what is measured. Interference, silence and broadcast speech are observations, not faults.
- **Hypothesis neutrality:** a broadcast explanation doesn't rule out further study, and an unexplained signal is not evidence of communication.
- **Evidence neutrality:** originals are preserved, separate from any later analysis or interpretation.

The [methodology](docs/METHODOLOGY.md) covers claims, controls and planned experiments.

## Development status

| Status | What it covers |
|---|---|
| **Hardware-tested, criteria met** (one phone, two RTL-SDR Blog V3) | Dual-receiver sweeps at the standard 200 ms dwell; three-minute baselines; the 60-second VPR with a three-minute baseline; session sealing and verification |
| **Provisional** (works, with limited or mixed hardware results) | Other sweep orders and dwell times; baselines up to 60 minutes, where late USB delivery caused a strict timing failure; continuous baselines up to 120 minutes (limit not tested) |
| **Experimental research** | Voice-like classification; VPR candidate rules; receiver-health checks, which report but never block; Python passive-radar research, whose extended-Doppler detector was **not validated** |
| **Proposed** | Everything in the [roadmap](docs/ROADMAP.md) |

Meeting the criteria means the acquisition worked as an instrument should. It says nothing about the cause of any signal.

## Features

### Acquisition and sweeps
- Runs entirely on the phone. No computer, internet connection or cloud service is needed.
- Both receivers follow one sweep plan, each with its own stream and recording.
- **SB-DS1 sweeps** let you set the range, step, dwell time, gain and duration, in ascending, descending or seeded random order.

### Live instrumentation and audio
- Signal level for each receiver, a rolling chart, and a comparison over the time both were validly tuned.
- Independent audio recording from both receivers.
- Listen to RX-A, to RX-B, or to both in **comparative stereo** (one in each ear). **Silent recording** mutes playback only.

### Baseline Environment Scan (BES) and Baseline Lab
- A BES describes the normal state of each channel at your location.
- **Baseline Lab** lists your scans, shows their quality and channel occupancy, and lets you choose which one is active. A scan never becomes active by itself.
- **Authenticated audio history:** voice-like activity from the baseline is used only after its file matches the hash sealed with that baseline.

### Voice Passive Radar (VPR)
- A 60-second scan compared with an active, matching baseline less than 24 hours old.
- The name is historical. VPR does not locate anything, and its candidates are items to review, not identifications.

### Event marking
- Mark a moment during a session and annotate it, without altering the recording.

### Evidence integrity and independent verification
- Audio, a bounded window of raw IQ, timing, settings and events are saved to removable storage.
- Finished sessions are sealed with SHA-256 hashes. These reveal later changes. They don't prove who recorded a session, where or when, and they are not a forensic certification.
- Separate Python scripts in [`scripts/`](scripts/) recompute key results from the saved files.

## Hardware requirements

| Item | Requirement | Tested |
|---|---|---|
| Phone | Android 10 or later, 64-bit ARM, USB host (OTG) | Pixel 8 Pro only |
| Receivers | Two RTL2832U receivers with USB ID `0bda:2838` or `0bda:2832` | RTL-SDR Blog V3 (R820T2 tuner) only |
| Serial numbers | **The two receivers need different EEPROM serials** | Yes |
| USB hub | Externally powered. Each V3 draws about 270–300 mA. | Yes |
| Storage | Removable drive or card. Internal phone storage is refused. | USB drive, exFAT |
| Antennas | One FM-band antenna per receiver | Telescopic dipoles |

Other phones and receivers may work but are untested. See [hardware, limitations and troubleshooting](docs/HARDWARE_AND_LIMITATIONS.md), including how to deal with identical serial numbers.

## Building and installing

There is no published APK yet, so you need to build the app. The build has been tested on Windows 11. Linux and macOS are untested.

**You need:** Git, JDK 21 (the one in Android Studio works), and the Android SDK with platform 35, NDK `27.3.13750724` and CMake `3.22.1`.

**1. Get the source and the two pinned libraries.** The build stops if either is at a different commit or has been modified.

```sh
git clone https://github.com/ArgusUmbra/DeltaBox.git
cd DeltaBox

git clone https://github.com/osmocom/rtl-sdr third_party/osmocom-rtl-sdr
git -C third_party/osmocom-rtl-sdr checkout --detach 797f8143266d983c56d8f35d2d442527529dd8a5

git clone https://github.com/libusb/libusb drivers/_src/libusb-1.0.30-git/libusb
git -C drivers/_src/libusb-1.0.30-git/libusb checkout --detach 87a55632db62c9bdc58cd31d3ccfa673f1bb017f
```

**2. Build and test.** Set `JAVA_HOME` and `ANDROID_HOME` first. In PowerShell:

```powershell
$env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
$env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk"
cd android
.\gradlew.bat testDebugUnitTest assembleDebug
```

**3. Install.** Turn on USB debugging on the phone, then from the `android` folder:

```powershell
adb install -r app\build\outputs\apk\debug\app-debug.apk
```

**4. First run.**
1. Connect the powered hub with both receivers and the storage drive.
2. Allow USB access for each receiver when Android asks.
3. In **Setup**, assign the receivers to RX-A and RX-B, choose a storage folder and tap **Verify storage**.
4. In **Live**, start a short SB-DS1 sweep. VPR also needs a baseline scan from the last 24 hours, made and activated in **Baseline**.

**Python tools (optional).** The verification scripts and research code are tested with Python 3.11.5:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-lock.txt -e .
.venv\Scripts\python -m pytest
```

[Testing](docs/TESTING.md) explains every test suite, and which tests need hardware or files that aren't included.

## Dual-receiver architecture

**The receivers are coordinated, not phase-coherent.** Each has its own clock. DeltaBox schedules both from one phone clock and measures how well their tuning overlapped. It does not provide sample-level alignment, direction finding or coherent processing.

```mermaid
flowchart LR
    A1[Antenna A] --> R1[RTL-SDR RX-A]
    A2[Antenna B] --> R2[RTL-SDR RX-B]
    R1 & R2 --> H[Powered USB hub]
    H --> N["Native layer (C)<br/>libusb + librtlsdr<br/>one stream per receiver"]
    P[Shared sweep plan] --> N
    N --> D["Processing<br/>FM demodulation, levels, timing"]
    D --> L[Live audio and charts]
    D --> E["Session files<br/>audio, IQ window, timelines"]
    E --> X["After the session<br/>BES, VPR and quality checks"]
    X --> S[SHA-256 seal on removable storage]
    S --> V["Optional: Python<br/>verification on a computer"]
    L --> U[Android interface]
    X --> U
```

| Path | Contents |
|---|---|
| [`android/`](android/) | The app (Kotlin and C) and its tests |
| [`scripts/`](scripts/) | Session verification and analysis tools |
| [`src/deltabox/`](src/deltabox/) | Python research code, including the earlier Windows bench ([guide](docs/WINDOWS_BENCH.md)) |
| [`docs/`](docs/) | Methodology, testing, hardware, privacy and roadmap |
| [`tests/`](tests/) | Python tests, which run without hardware |

## Limitations and uncertainty

- Tested on one phone model with one receiver model. Other hardware is unverified.
- Not verified on hardware: starting VPR with a long baseline, refusing to start with the drive unplugged, very large history files, and removing the drive while history loads.
- The detectors' sensitivity to real signals has not been established. A result of "no candidate" doesn't prove nothing was there.
- FM sweeps are full of real speech, so chance matches are common. In the project's own exploratory recordings, most ten-second windows contained voice-like audio. That rate depends on the setup and location.

The full list is in [hardware, limitations and troubleshooting](docs/HARDWARE_AND_LIMITATIONS.md).

## Roadmap

Planned work includes Investigation Workspaces, cumulative and continuous environmental baselines, location RF fingerprints, a broadcast reference library, a playback and review lab, AURAL exchange, controlled communication studies and a multidimensional Delta Index. **None of these is available yet.** See the [roadmap](docs/ROADMAP.md) and [changelog](CHANGELOG.md).

## Related projects

These are independent. DeltaBox works without either of the others.

- **Aural Umbra** is a standalone companion application for forensic audio and evidence analysis.
- **[AURAL Open Standard](https://github.com/ArgusUmbra/AuralOpenStandard)** is an application-agnostic draft format for preserving and exchanging audio evidence. DeltaBox does not read or write AURAL files yet.

## Contributing

Developers, SDR enthusiasts, researchers and paranormal investigators are all welcome. Reproducible bug reports, tests on other phones and receivers, and well-documented experiments are especially useful, including those that find nothing. Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and [SECURITY.md](SECURITY.md) to report a vulnerability.

This public source was adapted for privacy, and an app built from it has not been hardware tested. See [about this source release](docs/PUBLIC_SOURCE.md).

**Recordings and channel levels can reveal where you are.** Read [location privacy](docs/LOCATION_PRIVACY.md) before sharing any.

## License

Original DeltaBox code and documentation are licensed under the **GNU General Public License, version 3 or later** ([LICENSE](LICENSE)). Three native files are GPL-2.0-or-later. [REUSE.toml](REUSE.toml) lists the license of each path.

Third-party material keeps its own license. The app is built with Osmocom rtl-sdr (GPL-2.0-or-later), libusb (LGPL-2.1-or-later) and Apache-2.0 Android libraries, which are downloaded and not included here. See [THIRD_PARTY.md](THIRD_PARTY.md), including what applies if you distribute an APK.
