# Delta Box Android native component (M1 stream, M2 retune, M2.1 clock, retune probe and DSP): libusb 1.0.30 + Osmocom librtlsdr v2.0.3 (both unmodified, local checkouts
# pinned in THIRD_PARTY.md, not vendored) + the Delta Box stream / fd-open / JNI layer.
cmake_minimum_required(VERSION 3.22.1)
project(deltabox_m1 C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)

if(NOT DBX_RTLSDR_SRC OR NOT DBX_LIBUSB_SRC)
    message(FATAL_ERROR "DBX_RTLSDR_SRC and DBX_LIBUSB_SRC must name the pinned checkouts (see THIRD_PARTY.md)")
endif()
foreach(f "${DBX_RTLSDR_SRC}/src/librtlsdr.c" "${DBX_LIBUSB_SRC}/libusb/core.c" "${DBX_LIBUSB_SRC}/android/config.h")
    if(NOT EXISTS "${f}")
        message(FATAL_ERROR "missing third-party source ${f}: re-create the checkouts as described in THIRD_PARTY.md")
    endif()
endforeach()

# provenance of the driver sources, compiled into the library and recorded in every session manifest
set(DBX_PINS "797f8143266d983c56d8f35d2d442527529dd8a5" "87a55632db62c9bdc58cd31d3ccfa673f1bb017f")
set(DBX_INFO "")
foreach(pair "rtlsdr;${DBX_RTLSDR_SRC};0" "libusb;${DBX_LIBUSB_SRC};1")
    list(GET pair 0 name)
    list(GET pair 1 dir)
    list(GET pair 2 idx)
    list(GET DBX_PINS ${idx} pin)
    execute_process(COMMAND git -C "${dir}" rev-parse HEAD OUTPUT_VARIABLE head OUTPUT_STRIP_TRAILING_WHITESPACE
                    RESULT_VARIABLE r1 ERROR_QUIET)
    execute_process(COMMAND git -C "${dir}" status --porcelain --untracked-files=no OUTPUT_VARIABLE dirty
                    OUTPUT_STRIP_TRAILING_WHITESPACE RESULT_VARIABLE r2 ERROR_QUIET)
    if(NOT r1 EQUAL 0)
        set(head "unknown")
    endif()
    if(NOT head STREQUAL pin)
        message(FATAL_ERROR "${name} checkout ${dir} is at ${head}, not the pinned ${pin} (THIRD_PARTY.md)")
    endif()
    if(NOT r2 EQUAL 0 OR NOT dirty STREQUAL "")
        message(FATAL_ERROR "${name} checkout ${dir} has local modifications; the build uses unmodified upstream")
    endif()
    string(APPEND DBX_INFO "${name}=${head};")
endforeach()
set(DBX_INFO "${DBX_INFO}rtlsdr_tag=v2.0.3;libusb_tag=v1.0.30;abi=${ANDROID_ABI};dbx_dsp=-O2")
configure_file(dbx_build_info.h.in "${CMAKE_CURRENT_BINARY_DIR}/dbx_build_info.h" @ONLY)

add_library(usb1 STATIC
    ${DBX_LIBUSB_SRC}/libusb/core.c
    ${DBX_LIBUSB_SRC}/libusb/descriptor.c
    ${DBX_LIBUSB_SRC}/libusb/hotplug.c
    ${DBX_LIBUSB_SRC}/libusb/io.c
    ${DBX_LIBUSB_SRC}/libusb/sync.c
    ${DBX_LIBUSB_SRC}/libusb/strerror.c
    ${DBX_LIBUSB_SRC}/libusb/os/linux_usbfs.c
    ${DBX_LIBUSB_SRC}/libusb/os/events_posix.c
    ${DBX_LIBUSB_SRC}/libusb/os/threads_posix.c
    ${DBX_LIBUSB_SRC}/libusb/os/linux_netlink.c)
target_include_directories(usb1 PRIVATE ${DBX_LIBUSB_SRC}/android ${DBX_LIBUSB_SRC}/libusb/os
                           PUBLIC ${DBX_LIBUSB_SRC}/libusb)
target_compile_options(usb1 PRIVATE -fvisibility=hidden -pthread -w)
target_link_libraries(usb1 PRIVATE log)

add_library(deltabox_m1 SHARED
    dbx_jni.c
    dbx_stream.c
    rtlsdr_sysdev.c
    dbx_m21_jni.c
    dbx_dsp.c
    dbx_dsp_jni.c
    ${DBX_RTLSDR_SRC}/src/tuner_e4k.c
    ${DBX_RTLSDR_SRC}/src/tuner_fc0012.c
    ${DBX_RTLSDR_SRC}/src/tuner_fc0013.c
    ${DBX_RTLSDR_SRC}/src/tuner_fc2580.c
    ${DBX_RTLSDR_SRC}/src/tuner_r82xx.c)
target_include_directories(deltabox_m1 PRIVATE ${CMAKE_CURRENT_SOURCE_DIR} ${CMAKE_CURRENT_BINARY_DIR}
                           ${DBX_RTLSDR_SRC}/include ${DBX_RTLSDR_SRC}/src)
target_compile_definitions(deltabox_m1 PRIVATE rtlsdr_STATIC)
target_compile_options(deltabox_m1 PRIVATE -Wall -fvisibility=hidden)
# M2.1 DSP hot paths: always optimised, also in debug builds (whose default is -O0); the device-side benchmark binary
# (native-test/build_device_dsp_check.sh) uses the same flag, and the build info records it
set_source_files_properties(dbx_dsp.c PROPERTIES COMPILE_OPTIONS "-O2")
target_link_libraries(deltabox_m1 PRIVATE usb1 log m)
target_link_options(deltabox_m1 PRIVATE "-Wl,-z,max-page-size=16384")
