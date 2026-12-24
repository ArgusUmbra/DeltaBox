# DeltaBox Android

This is the DeltaBox app, a separate Gradle project from the Python code in this repository. The current version is
**0.12.9-p4f4a**, tested on a Pixel 8 Pro with two RTL-SDR Blog V3 receivers. Start with the
[main README](../README.md) for features, hardware and build steps. This file covers native-layer design and the
maintainer's build workflow. The structure listing below dates from milestone M1 and does not show later packages.

## Structure

```text
android/
  deltabox-android.cmd        maintainer's guarded build entry (Windows)
  settings.gradle.kts, build.gradle.kts, gradle.properties, gradlew(.bat), gradle/wrapper/  (Gradle 8.13, pinned sha256)
  app/
    build.gradle.kts          AGP 8.11.2, Kotlin 2.0.21, compile/target SDK 35, min SDK 29, NDK 27.3, arm64-v8a only
    src/main/AndroidManifest.xml   USB host required; foreground service type connectedDevice; device_filter
    src/main/kotlin/org/deltabox/android/
      usb/Receivers.kt        discovery, session identity, per-receiver permission state machine (pure Kotlin)
      usb/AndroidUsb.kt       UsbManager adapter: enumeration, attach/detach/permission broadcasts, fd hand-off
      stream/Stream.kt        stats layout (mirrors dbx_stream.h), ReceiverDriver interface, JNI driver
      stream/M1Session.kt     the M1 run: fixed settings, two independent streams, byte-exact recording windows
      record/Evidence.kt      JSON, storage policy (removable only), preflight, SHA-256 recording sinks
      record/AndroidStorage.kt  SAF trees (USB drives) and removable app folders (SD cards)
      ui/Session.kt           SessionHub + foreground SessionService (explicit start only)
      ui/MainActivity.kt      status screen; Start needs a confirmation dialog
    src/main/cpp/
      CMakeLists.txt          builds libusb 1.0.30 + Osmocom librtlsdr v2.0.3 from the pinned local checkouts
      rtlsdr_sysdev.c         librtlsdr on an Android USB fd + USB transfer status counting (see below)
      dbx_stream.[ch]         per-receiver bounded ring, counters, drop events, stream thread
      dbx_jni.c               JNI bridge
    src/test/kotlin/...       JVM unit tests (USB lifecycle, session engine with fake drivers, evidence)
  native-test/                host tests of the native layer (MSYS2 UCRT64 gcc + host libusb)
```

The Windows-side verifier of an Android session is `scripts/verify_android_m1_session.py`, with its tests in
`tests/unit/test_android_m1_verifier.py`.

## Building (Windows workstation)

```bat
android\deltabox-android.cmd testDebugUnitTest assembleDebug
bash android/native-test/run_host_tests.sh <out dir>
```

- **Wrapper:** `deltabox-android.cmd` runs `tools/guarded_build.py`.
- **Storage roles:** recording and backup drives are never used for builds. The build runs on C: and changes no system-wide setting (TEMP/TMP are inherited).
- **Reuse:** the build uses the project's Gradle 8.13 wrapper and the default Gradle user home
  (`%USERPROFILE%\.gradle`), reusing the installed distribution and cached dependencies. The build output is
  project-local and git-ignored (`app/build`, `app/.cxx`, `.gradle`, `.kotlin`).
- **Guard:**
  - the build starts only with at least floor (2 GiB) + estimated need (1.5 GiB) free on C:;
  - C: is sampled every second, and the Gradle process tree is stopped before C: drops below the floor;
  - the console log is bounded, and each build writes a summary to `.build-guard/`;
  - it never runs `clean`;
  - successful APKs are copied to `apk_archive/` under a new name and never overwritten.
- **Toolchain:** JDK 21 (Android Studio JBR), the SDK in `%LOCALAPPDATA%\Android\Sdk` (platform 35, NDK
  27.3.13750724, CMake 3.22.1).
- **Signing:** debug APKs are signed with the workstation's debug key (`%USERPROFILE%\.android\debug.keystore`).
- **Third-party sources:** the native build needs the local checkouts named in `THIRD_PARTY.md`:
  - `third_party/osmocom-rtl-sdr` at `797f8143…` (v2.0.3);
  - `drivers/_src/libusb-1.0.30-git/libusb` at `87a55632…` (v1.0.30).

  CMake **refuses** a checkout at another commit or with local modifications, and records both commits in every
  session manifest (`host.native_build`).

## Driver approach (feasibility review)

| question | finding |
|---|---|
| Android USB host API | Apps cannot enumerate `/dev/bus/usb`. `UsbManager` grants permission per device and `openDevice()` returns a connection whose file descriptor the app may use. |
| libusb on that fd | libusb 1.0.30: `libusb_init_context` with `LIBUSB_OPTION_NO_DEVICE_DISCOVERY`, then `libusb_wrap_sys_device(fd)` (linux usbfs backend). The fd stays owned by the Java connection. |
| librtlsdr | Osmocom librtlsdr opens only by enumeration index. `rtlsdr_sysdev.c` compiles the **unmodified** `librtlsdr.c` in its own translation unit, with the libusb init, list and open calls redirected to the wrapped fd during `dbx_rtlsdr_open_fd()`. All tuner and baseband initialisation is upstream code, unchanged. |
| two devices at once | Each receiver has its own libusb context, `rtlsdr_dev_t`, async thread, ring and counters. Nothing is shared on the data path. |
| buffer ownership | librtlsdr's transfer buffers are valid only during the callback. The callback copies into the receiver's fixed ring (default 16 MiB) and returns, and the Kotlin drain thread copies out. The ring never grows and never blocks the USB thread: a chunk that does not fit is dropped whole and logged with its stream position. |
| cancellation | `rtlsdr_cancel_async` is cooperative. Stop waits up to a timeout; if the stream thread has not exited, the device **and its USB fd are deliberately left open** (never closed under a live thread) and the session records it. |
| USB errors | Upstream librtlsdr neither delivers nor resubmits a transfer that ends in error, and ignores a failed resubmission. The wrapper counts every transfer status (completed, error, timed out, stall, no device, overflow, cancelled) and every failed submission per receiver. Upstream differs by platform: on Android and Linux the device is declared lost on `NO_DEVICE` or after `xfer_buf_num` consecutive errors; on Windows on any error. |
| usbfs memory | The default Android usbfs limit is 16 MB for all URBs. M1 uses 32 × 32 KiB per receiver, 2 MiB in total. |
| ARM64 | NDK 27.3 clang, arm64-v8a, 16 KB page-aligned `libdeltabox_m1.so`. The M1 sources compile warning-free with `-Wall -Wextra`. |

**What the counters cannot establish:** the RTL2832U stream has no sequence numbers. Loss that the driver does not
report is visible only as a byte deficit against the phone clock. Equal byte counts are not proof of zero RF sample
loss. Every manifest states this (`limits_of_evidence`).

## Identity of the two receivers

EEPROM serials are not assumed unique: stock V3s usually share `00000001`, and M1 writes nothing to the EEPROM.

- **Session identity:** the usbfs bus and address from `deviceName`, plus the kernel device id.
- **Roles:** RX-A and RX-B, assigned in bus and address order and locked for the session.
- **Re-plug:** gives a new identity and is never rebound to a lost role.
- **Ambiguity:** the app reports `serial_status` (UNREADABLE, DUPLICATE or UNIQUE). With duplicate serials, which
  physical dongle carries which role is **unverified**.

## Licensing

Original app code is GPL-3.0-or-later, except three native files that are GPL-2.0-or-later. Nobody has distributed an
APK of this app through the project. Anyone who distributes one must meet the conditions in
[THIRD_PARTY.md](../THIRD_PARTY.md).
