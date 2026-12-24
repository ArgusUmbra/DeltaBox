/* Delta Box Android: the native receiver handle shared by the JNI bridges (dbx_jni.c, dbx_m21_jni.c). */
#ifndef DBX_HANDLE_H
#define DBX_HANDLE_H

#include <stdint.h>

#include "dbx_stream.h"
#include "rtlsdr_sysdev.h"

typedef struct dbx_handle {
    dbx_rx rx; /* first: the driver's callback context is &rx */
    rtlsdr_dev_t *dev;
    int stop_failed; /* the stream thread did not exit: never close the device */
} dbx_handle;

#define H(p) ((dbx_handle *)(intptr_t)(p))

#endif
