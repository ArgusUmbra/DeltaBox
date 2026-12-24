#!/usr/bin/env bash
# Host build + run of the M1 native tests (MSYS2 UCRT64 gcc, the local libusb 1.0.30 host build and the pinned
# Osmocom rtl-sdr checkout).  Build output goes to the operational drive, never into the repository.
#   bash run_host_tests.sh [out_dir]      (default build/native_test)
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OUT="${1:-build/native_test}"
CC="${CC:-/c/msys64/ucrt64/bin/gcc}"
RTL="$REPO/third_party/osmocom-rtl-sdr"
USB="$REPO/drivers/_build/libusb-ucrt64"
CPP="$REPO/android/app/src/main/cpp"
export PATH="$(dirname "$CC"):$PATH" # the toolchain's own DLLs
mkdir -p "$OUT"
printf '#define DBX_BUILD_INFO "host-test"\n' > "$OUT/dbx_build_info.h"
"$CC" -std=c11 -O1 -g -Wall -DDBX_HOST_TEST -Drtlsdr_STATIC -I"$CPP" -I"$OUT" -I"$RTL/include" -I"$RTL/src" \
    -I"$USB/include/libusb-1.0" \
    "$HERE/test_stream.c" "$CPP/dbx_stream.c" "$CPP/rtlsdr_sysdev.c" \
    "$RTL/src/tuner_e4k.c" "$RTL/src/tuner_fc0012.c" "$RTL/src/tuner_fc0013.c" "$RTL/src/tuner_fc2580.c" \
    "$RTL/src/tuner_r82xx.c" \
    "$USB/lib/libusb-1.0.a" -lpthread -o "$OUT/test_stream.exe"
"$OUT/test_stream.exe"

# M2.1: the control-transfer probe (same driver translation unit), the native DSP checks, and -- when a fixture
# directory exported by the Kotlin tests is given in DBX_DSP_FIXTURE -- equivalence with the Kotlin references
"$CC" -std=c11 -O1 -g -Wall -DDBX_HOST_TEST -Drtlsdr_STATIC -I"$CPP" -I"$OUT" -I"$RTL/include" -I"$RTL/src" \
    -I"$USB/include/libusb-1.0" \
    "$HERE/test_m21_probe.c" "$CPP/dbx_stream.c" "$CPP/rtlsdr_sysdev.c" \
    "$RTL/src/tuner_e4k.c" "$RTL/src/tuner_fc0012.c" "$RTL/src/tuner_fc0013.c" "$RTL/src/tuner_fc2580.c" \
    "$RTL/src/tuner_r82xx.c" \
    "$USB/lib/libusb-1.0.a" -lpthread -o "$OUT/test_m21_probe.exe"
"$OUT/test_m21_probe.exe"
"$CC" -std=c11 -O2 -Wall -Wextra -I"$CPP" "$HERE/dsp_check.c" "$CPP/dbx_dsp.c" -lpthread -lm -o "$OUT/dsp_check.exe"
"$OUT/dsp_check.exe" ${DBX_DSP_FIXTURE:+"$DBX_DSP_FIXTURE"}
