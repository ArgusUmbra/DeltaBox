#!/usr/bin/env bash
# Desktop JNI build of the native DSP (dbx_dsp.c + dbx_dsp_jni.c) for the JVM unit tests (Kotlin <-> native
# equivalence through the real JNI bridge).  jni.h comes from the pinned NDK (platform-neutral header).
#   bash build_host_dsp_jni.sh <out_dir>     -> <out_dir>/dbx_dsp_host.dll
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
CPP="$HERE/../app/src/main/cpp"
OUT="$1"
CC="${CC:-/c/msys64/ucrt64/bin/gcc}"
NDK="${NDK:-$LOCALAPPDATA/Android/Sdk/ndk/27.3.13750724}"
mkdir -p "$OUT/jni"
cp "$NDK/toolchains/llvm/prebuilt/windows-x86_64/sysroot/usr/include/jni.h" "$OUT/jni/jni.h"
export PATH="$(dirname "$CC"):$PATH"
"$CC" -std=c11 -O2 -Wall -Wextra -Wno-unused-parameter -Wno-attributes -shared -static-libgcc -I"$OUT/jni" -I"$CPP" \
    "$CPP/dbx_dsp.c" "$CPP/dbx_dsp_jni.c" -Wl,--export-all-symbols -Wl,-Bstatic -lpthread -Wl,-Bdynamic -lm \
    -o "$OUT/dbx_dsp_host.dll"
echo "$OUT/dbx_dsp_host.dll"
