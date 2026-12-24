# Third-party sources

Delta Box does not vendor or redistribute upstream code or binaries. The upstream
trees below are kept as local, unmodified git clones under `third_party/` (and
`drivers/_src/` for libusb), which are excluded from this repository. This file
pins exactly which revisions were used so they can be re-created.

All upstream projects keep their own licences (rtl-sdr: GPL-2.0-or-later;
libusb: LGPL-2.1-or-later). See `COPYING` in each checkout.

| Local path | Project | Repository (local `origin`) | Ref | Commit |
|---|---|---|---|---|
| `third_party/osmocom-rtl-sdr` | Osmocom rtl-sdr | https://github.com/osmocom/rtl-sdr (mirror of official https://gitea.osmocom.org/sdr/rtl-sdr) | tag `v2.0.3` | `797f8143266d983c56d8f35d2d442527529dd8a5` ("Release 2.0.3", 2026-08-12) |
| `third_party/rtl-sdr-blog` | RTL-SDR Blog rtl-sdr fork | https://github.com/rtlsdrblog/rtl-sdr-blog | tag `V1.4.0` | `aed0ea19f3a273370a13c9009b96313c75d54c7b` ("fix declaration warning", 2026-03-22) |
| `drivers/_src/libusb-1.0.30-git/libusb` | libusb | https://github.com/libusb/libusb | tag `v1.0.30` | `87a55632db62c9bdc58cd31d3ccfa673f1bb017f` |

Both rtl-sdr clones were verified clean (no local changes) against these commits on
2026-10-17. The URLs above are the `origin` remotes of the local clones.

## Role in the project

- **rtl-sdr-blog** is the source of the reference driver (A arm): the prebuilt
  `rtlsdr.dll` from the RTL-SDR Blog Windows release, version string
  `v0.6.0-131-gaed0`, sha256
  `0fa7f8bf4b7e07918a0a9e98228007cccac3109dbaac7497e116e416135d58a5`. It was not
  rebuilt locally. The clone is used for source research only.
- **Osmocom rtl-sdr v2.0.3** was built locally as the B-arm test driver for Phase 2
  Task 6B. Build provenance and the output hash are in
  [`drivers/osmocom-2.0.3/PROVENANCE.txt`](drivers/osmocom-2.0.3/PROVENANCE.txt);
  the DLL itself is not committed.

## Re-creating the checkouts

```sh
git clone https://github.com/osmocom/rtl-sdr third_party/osmocom-rtl-sdr
git -C third_party/osmocom-rtl-sdr checkout --detach 797f8143266d983c56d8f35d2d442527529dd8a5

git clone https://github.com/rtlsdrblog/rtl-sdr-blog third_party/rtl-sdr-blog
git -C third_party/rtl-sdr-blog checkout --detach aed0ea19f3a273370a13c9009b96313c75d54c7b
```

Confirm with `git -C <path> describe --tags` (expect `v2.0.3` and `V1.4.0`).

## Rebuilding the Osmocom v2.0.3 test DLL

Toolchain used: MSYS2 UCRT64, gcc 15.2.0, cmake 4.2.3, Ninja. Run from an MSYS2
UCRT64 shell.

1. libusb 1.0.30, static. Use the release tarball
   https://github.com/libusb/libusb/releases/download/v1.0.30/libusb-1.0.30.tar.bz2
   (sha256 `fea36f34f9156400209595e300840767ab1a385ede1dc7ee893015aea9c6dbaf`):

   ```sh
   tar xjf libusb-1.0.30.tar.bz2 && cd libusb-1.0.30
   ./configure --prefix="$LIBUSB_PREFIX" --enable-static --disable-shared \
       --disable-examples-build --disable-tests-build
   make RC="windres --use-temp-file" && make install
   ```

   (`--use-temp-file` works around a windres pipe failure; it only affects the
   version resource.)

2. rtl-sdr, linked against that libusb only:

   ```sh
   export PKG_CONFIG_LIBDIR="$LIBUSB_PREFIX/lib/pkgconfig"
   cmake -S third_party/osmocom-rtl-sdr -B build-osmocom -G Ninja \
       -DCMAKE_BUILD_TYPE=Release \
       -DCMAKE_SHARED_LINKER_FLAGS="-static-libgcc -static"
   cmake --build build-osmocom --target rtlsdr
   ```

   CMake should report `Building for version: 2.0.3 / 2.0.3`. Copy the resulting
   `librtlsdr.dll` to `drivers/osmocom-2.0.3/x64/rtlsdr.dll`. The binary embeds
   debug sections and build paths, so a rebuild may not be byte-identical to the
   recorded sha256. Check that it imports only `KERNEL32.dll` and `api-ms-win-crt-*`.

The harness loads it explicitly with `--tools drivers/osmocom-2.0.3/x64`. It is never
installed as a system or USB driver.

## Android (M1)

The Android native library `libdeltabox_m1.so` (`android/app/src/main/cpp`) is compiled from the same local checkouts:
- **Osmocom rtl-sdr** `v2.0.3` (`797f8143…`): `librtlsdr.c` and the tuner sources, **unmodified**. They are compiled
  in `rtlsdr_sysdev.c`, which redirects librtlsdr's libusb enumeration and open calls to an Android USB file
  descriptor and counts transfer statuses.
- **libusb** `v1.0.30` (`87a55632…`): the linux usbfs backend, **unmodified**.

The CMake build refuses a checkout at another commit or with local modifications, and records both commits in the
library (`host.native_build` in every session manifest). Nothing is vendored into this repository.

An APK that contains this library includes GPL-2.0-or-later (rtl-sdr) and LGPL-2.1-or-later (libusb) code. The debug
APK is for local testing only and has not been distributed. Distributing one requires the corresponding source and
licence texts (see `android/README.md`).

### Libraries fetched by Gradle

These are downloaded at build time and are not in this repository.

| Library | Version | Licence | In the APK |
|---|---|---|---|
| AndroidX Core KTX | 1.13.1 | Apache-2.0 | Yes |
| AndroidX AppCompat | 1.7.0 | Apache-2.0 | Yes |
| Material Components for Android | 1.12.0 | Apache-2.0 | Yes |
| Kotlin standard library | 2.0.21 | Apache-2.0 | Yes |
| JUnit | 4.13.2 | EPL-1.0 | No (tests only) |

The Gradle wrapper (`android/gradle/wrapper/gradle-wrapper.jar`, Apache-2.0) is the only third-party binary in this
repository.

**Combined licence of an APK.** Apache-2.0 code can be combined with GPL version 3 code, but not with code that is only
under GPL version 2. rtl-sdr allows version 2 *or later*, so an APK containing both would be distributed under GPL-3.0
terms, with the complete corresponding source and all licence texts.

## Python libraries

Installed separately by the user, not redistributed: NumPy, SciPy and psutil (BSD-3-Clause), Matplotlib (Matplotlib
licence, BSD-style) and pytest (MIT).

## Material included in this repository

| Files | Origin | Licence |
|---|---|---|
| `android/gradlew`, `gradlew.bat`, `gradle/wrapper/` | Gradle 8.13, unmodified | Apache-2.0 |
| `android/app/src/main/res/drawable/ic_nav_*.xml` | Shapes match Google's Material icons | Apache-2.0 |
| Three native files that compile or link librtlsdr (listed in `REUSE.toml`) | Original DeltaBox code | GPL-2.0-or-later |
| Everything else | Original DeltaBox code and documentation | GPL-3.0-or-later |

No fonts or third-party recordings are included. Test fixtures are synthetic. Licence texts are in `LICENSE` and `LICENSES/`.

One rtl-sdr source file, `tuner_fc2580.c`, has no licence header upstream and says it came from a kernel driver. rtl-sdr
distributes it under the project's GPL. DeltaBox compiles it unmodified and doesn't include it in this repository.

## Distributing source or an APK

- **Source:** this repository contains no rtl-sdr or libusb code. Each user downloads those from their own projects.
- **APK:** an APK contains rtl-sdr, libusb and the Android libraries, so its distributor must offer the complete
  corresponding source for the exact build, include every licence text and notice, and let users replace libusb. No APK
  has been published. The current debug build is not suitable for distribution.
