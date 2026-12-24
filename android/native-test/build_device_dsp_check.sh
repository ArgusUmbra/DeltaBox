#!/usr/bin/env bash
# Device build of dsp_check (arm64, Android 29+, the pinned NDK): the same dbx_dsp.c as the app library, for the
# device-side equivalence check and throughput measurement through `adb shell` (no APK, no USB, no receiver).
#   bash build_device_dsp_check.sh <out_dir>  -> <out_dir>/dsp_check_arm64
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
CPP="$HERE/../app/src/main/cpp"
OUT="$1"
NDK="${NDK:-$LOCALAPPDATA/Android/Sdk/ndk/27.3.13750724}"
CLANG="$NDK/toolchains/llvm/prebuilt/windows-x86_64/bin/aarch64-linux-android29-clang.cmd"
mkdir -p "$OUT"
# dbx_dsp.c with -O2, exactly as the app library compiles it (CMakeLists.txt: set_source_files_properties)
"$CLANG" -std=c11 -O2 -Wall -Wextra -fPIE -pie -I"$CPP" "$HERE/dsp_check.c" "$CPP/dbx_dsp.c" -lm -o "$OUT/dsp_check_arm64"
echo "$OUT/dsp_check_arm64"
