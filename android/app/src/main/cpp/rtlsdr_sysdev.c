/* Delta Box Android M1: Osmocom librtlsdr on an Android-provided USB file descriptor.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 * (this file compiles Osmocom librtlsdr, GPL-2.0-or-later, into itself)
 *
 * Android apps cannot enumerate /dev/bus/usb; UsbManager hands the app an open file descriptor per permitted device.
 * librtlsdr only opens by enumeration index.  Instead of modifying it, this file compiles the UNMODIFIED upstream
 * librtlsdr.c (Osmocom rtl-sdr v2.0.3, see THIRD_PARTY.md) in its own translation unit with five libusb calls
 * redirected:
 *   libusb_init / libusb_get_device_list / libusb_free_device_list / libusb_open
 *       while dbx_rtlsdr_open_fd() is running on this thread: a libusb context without device discovery, and a
 *       one-device "list" holding the device wrapped from the fd (libusb_wrap_sys_device); otherwise the real calls;
 *   libusb_fill_bulk_transfer / libusb_submit_transfer
 *       count every transfer status per receiver and every failed (re)submission.  Upstream librtlsdr silently drops a
 *       transfer that ends in error (it is neither delivered nor resubmitted) and ignores a failed resubmission; these
 *       counts make both visible;
 *   libusb_control_transfer (M2.1)
 *       unchanged call; while a dbx_ctrl_probe is active on the calling thread (an instrumented retune), each control
 *       transfer is counted and timed on the stream clock into bounded summaries (count, errors, sum, min, max,
 *       fixed histogram).  No per-transfer log is kept.
 *       010V: the R82xx PLL lock checks inside that retune are decoded from the bytes the tuner returned (see
 *       dbx_pll_check_read); nothing is sent, changed or retried by Delta Box -- librtlsdr's own algorithm runs as is.
 *       010W: likewise the 5-byte status read, the PLL register write and the VCO-current retry write of that retune
 *       are copied (raw) into the probe (note_tuner_state); no transfer is added.
 * The fd stays owned by the Java UsbDeviceConnection: libusb_close() on a wrapped handle does not close it. */
#include <libusb.h>
#include <stdint.h>
#include <string.h>

#include "dbx_stream.h"
#include "rtlsdr_sysdev.h"

static void LIBUSB_CALL _libusb_callback(struct libusb_transfer *xfer);
static int dbx_usb_init(libusb_context **ctx);
static ssize_t dbx_usb_get_device_list(libusb_context *ctx, libusb_device ***list);
static void dbx_usb_free_device_list(libusb_device **list, int unref);
static int dbx_usb_open(libusb_device *dev, libusb_device_handle **h);
static int dbx_usb_submit_transfer(struct libusb_transfer *xfer);
static int dbx_usb_control_transfer(libusb_device_handle *h, uint8_t request_type, uint8_t request, uint16_t value,
                                    uint16_t index, unsigned char *data, uint16_t length, unsigned int timeout);
static void dbx_usb_fill_bulk_transfer(struct libusb_transfer *xfer, libusb_device_handle *h, unsigned char ep,
                                       unsigned char *buf, int len, libusb_transfer_cb_fn cb, void *user_data,
                                       unsigned int timeout);

#define libusb_init dbx_usb_init
#define libusb_get_device_list dbx_usb_get_device_list
#define libusb_free_device_list dbx_usb_free_device_list
#define libusb_open dbx_usb_open
#define libusb_submit_transfer dbx_usb_submit_transfer
#define libusb_fill_bulk_transfer dbx_usb_fill_bulk_transfer
#define libusb_control_transfer dbx_usb_control_transfer
#include "librtlsdr.c"
#undef libusb_control_transfer
#undef libusb_init
#undef libusb_get_device_list
#undef libusb_free_device_list
#undef libusb_open
#undef libusb_submit_transfer
#undef libusb_fill_bulk_transfer

static _Thread_local int pending_fd = -1;
static _Thread_local int pending_init_rc, pending_wrap_rc;
static _Thread_local libusb_device_handle *pending_h;
static _Thread_local libusb_device *one_list[2];

static int dbx_usb_init(libusb_context **ctx) {
    if (pending_fd >= 0) {
        struct libusb_init_option opt[1] = {{.option = LIBUSB_OPTION_NO_DEVICE_DISCOVERY}};
        return pending_init_rc = libusb_init_context(ctx, opt, 1); /* NOT_SUPPORTED on Windows hosts */
    }
    return libusb_init_context(ctx, NULL, 0);
}

static ssize_t dbx_usb_get_device_list(libusb_context *ctx, libusb_device ***list) {
    if (pending_fd < 0)
        return libusb_get_device_list(ctx, list);
    pending_wrap_rc = libusb_wrap_sys_device(ctx, (intptr_t)pending_fd, &pending_h);
    one_list[0] = pending_wrap_rc == 0 ? libusb_get_device(pending_h) : NULL;
    struct libusb_device_descriptor dd;
    if (one_list[0] && (libusb_get_device_descriptor(one_list[0], &dd) != 0 ||
                        !find_known_device(dd.idVendor, dd.idProduct))) {
        libusb_close(pending_h); /* not an RTL2832U: release it here, before librtlsdr exits the context */
        pending_h = NULL;
        one_list[0] = NULL;
        pending_wrap_rc = LIBUSB_ERROR_NOT_SUPPORTED;
    }
    one_list[1] = NULL;
    *list = one_list;
    return one_list[0] ? 1 : 0;
}

static void dbx_usb_free_device_list(libusb_device **list, int unref) {
    if (list != one_list)
        libusb_free_device_list(list, unref);
}

static int dbx_usb_open(libusb_device *dev, libusb_device_handle **h) {
    if (pending_h && dev == libusb_get_device(pending_h)) {
        *h = pending_h; /* librtlsdr now owns the handle and closes it on error or in rtlsdr_close() */
        pending_h = NULL;
        return 0;
    }
    return libusb_open(dev, h);
}

static dbx_usbstat *stat_of(struct libusb_transfer *xfer) {
    rtlsdr_dev_t *dev = xfer->user_data;
    return dev ? (dbx_usbstat *)dev->cb_ctx : NULL; /* dbx_rx, whose first member is its dbx_usbstat */
}

static void LIBUSB_CALL dbx_usb_counting_cb(struct libusb_transfer *xfer) {
    dbx_usbstat *s = stat_of(xfer);
    if (s) {
        _Atomic uint64_t *c;
        switch (xfer->status) {
        case LIBUSB_TRANSFER_COMPLETED: c = &s->xfer_completed; break;
        case LIBUSB_TRANSFER_ERROR: c = &s->xfer_error; break;
        case LIBUSB_TRANSFER_TIMED_OUT: c = &s->xfer_timed_out; break;
        case LIBUSB_TRANSFER_CANCELLED: c = &s->xfer_cancelled; break;
        case LIBUSB_TRANSFER_STALL: c = &s->xfer_stall; break;
        case LIBUSB_TRANSFER_NO_DEVICE: c = &s->xfer_no_device; break;
        case LIBUSB_TRANSFER_OVERFLOW: c = &s->xfer_overflow; break;
        default: c = &s->xfer_other; break;
        }
        atomic_fetch_add(c, 1);
        if (xfer->status != LIBUSB_TRANSFER_COMPLETED && xfer->status != LIBUSB_TRANSFER_CANCELLED) {
            atomic_fetch_add(&s->xfer_lost, 1);
            atomic_fetch_add(&s->xfer_lost_bytes_nominal, (uint64_t)xfer->length);
        }
    }
    _libusb_callback(xfer);
}

static void dbx_usb_fill_bulk_transfer(struct libusb_transfer *xfer, libusb_device_handle *h, unsigned char ep,
                                       unsigned char *buf, int len, libusb_transfer_cb_fn cb, void *user_data,
                                       unsigned int timeout) {
    libusb_fill_bulk_transfer(xfer, h, ep, buf, len, cb == _libusb_callback ? dbx_usb_counting_cb : cb, user_data,
                              timeout);
}

static int dbx_usb_submit_transfer(struct libusb_transfer *xfer) {
    dbx_rx *rx = (dbx_rx *)stat_of(xfer);
    int64_t start = dbx_clock_boottime_ns();
    int r = libusb_submit_transfer(xfer);
    if (rx) {
        rx->trace.submit_start = start;
        rx->trace.submit_end = dbx_clock_boottime_ns();
        rx->trace.submit_rc = r;
    }
    dbx_usbstat *s = r < 0 ? stat_of(xfer) : NULL;
    if (s) {
        atomic_fetch_add(&s->submit_failures, 1);
        atomic_store(&s->last_submit_error, r);
    }
    return r;
}

/* ------------------------------------------------------------------ M2.1 control-transfer probe */
const int64_t DBX_CTRL_EDGES_NS[DBX_CTRL_BUCKETS - 1] = {250000, 500000, 1000000, 2000000, 4000000, 8000000};
static _Thread_local dbx_ctrl_probe *ctrl_probe;
#ifdef DBX_HOST_TEST
static int (*real_control_transfer)(libusb_device_handle *, uint8_t, uint8_t, uint16_t, uint16_t, unsigned char *,
                                    uint16_t, unsigned int) = libusb_control_transfer;
#else
#define real_control_transfer libusb_control_transfer
#endif

void dbx_ctrl_probe_begin(dbx_ctrl_probe *p) {
    memset(p, 0, sizeof(*p));
    p->min_ns = -1;
    p->pll_first = p->pll_final = p->pll_raw_first = p->pll_raw_final = -1;
    for (int i = 0; i < DBX_TUNER_STATUS_LEN; i++)
        p->st_raw[i] = -1;
    for (int i = 0; i < DBX_TUNER_PLL_WRITE_LEN - 1; i++)
        p->pllw_raw[i] = -1;
    p->vco_retry_raw = -1;
    ctrl_probe = p;
}

/* 010W: 1 when a control transfer is librtlsdr's 5-byte tuner status read (r82xx_read(priv, 0x00, data, 5) in
 * r82xx_set_pll: vendor IN, value = tuner I2C address, index = IICB << 8, 5 bytes) */
int dbx_tuner_status_read(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length) {
    return request_type == (LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_ENDPOINT_IN) && request == 0 &&
           (value == R820T_I2C_ADDR || value == R828D_I2C_ADDR) && index == (uint16_t)(IICB << 8) && length == DBX_TUNER_STATUS_LEN;
}

/* 010W: 1 when a control transfer is a tuner register write starting at [reg] of exactly [want_length] bytes
 * (rtlsdr_write_array(dev, IICB, i2c_addr, buf, len): vendor OUT, index = IICB << 8 | 0x10, buf[0] = register) */
int dbx_tuner_reg_write(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length,
                        const unsigned char *data, uint8_t reg, uint16_t want_length) {
    return request_type == (LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_ENDPOINT_OUT) && request == 0 &&
           (value == R820T_I2C_ADDR || value == R828D_I2C_ADDR) && index == (uint16_t)((IICB << 8) | 0x10) &&
           length == want_length && data && data[0] == reg;
}

/* 010W: copy the tuner-state bytes of a probed transfer into the probe; never touches the transfer itself */
static void note_tuner_state(dbx_ctrl_probe *p, uint8_t request_type, uint8_t request, uint16_t value, uint16_t index,
                             const unsigned char *data, uint16_t length, int r) {
    if (dbx_tuner_status_read(request_type, request, value, index, length)) {
        if (r == DBX_TUNER_STATUS_LEN && data) {
            if (p->st_reads == 0)
                for (int i = 0; i < DBX_TUNER_STATUS_LEN; i++)
                    p->st_raw[i] = data[i];
            p->st_reads++;
        } else {
            p->st_read_errors++;
        }
    } else if (dbx_tuner_reg_write(request_type, request, value, index, length, data, DBX_TUNER_PLL_REG, DBX_TUNER_PLL_WRITE_LEN)) {
        for (int i = 0; i < DBX_TUNER_PLL_WRITE_LEN - 1; i++)
            p->pllw_raw[i] = data[1 + i];
        p->pllw_writes++;
        if (r != DBX_TUNER_PLL_WRITE_LEN)
            p->pllw_errors++;
    } else if (dbx_tuner_reg_write(request_type, request, value, index, length, data, DBX_TUNER_VCO_CUR_REG, 2)) {
        p->vco_retry_raw = data[1];
        p->vco_retry_writes++;
    }
}

/* 1 when a control transfer is librtlsdr's R82xx PLL lock-check read (rtlsdr_read_array(dev, IICB, i2c_addr, buf, 3)
 * from r82xx_read(priv, 0x00, data, 3) in r82xx_set_pll); the only 3-byte tuner read in the retune path */
int dbx_pll_check_read(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length) {
    return request_type == (LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_ENDPOINT_IN) && request == 0 &&
           (value == R820T_I2C_ADDR || value == R828D_I2C_ADDR) && index == (uint16_t)(IICB << 8) && length == DBX_PLL_CHECK_LEN;
}

void dbx_ctrl_probe_end(void) { ctrl_probe = NULL; }

static int dbx_usb_control_transfer(libusb_device_handle *h, uint8_t request_type, uint8_t request, uint16_t value,
                                    uint16_t index, unsigned char *data, uint16_t length, unsigned int timeout) {
    dbx_ctrl_probe *p = ctrl_probe;
    if (!p)
        return real_control_transfer(h, request_type, request, value, index, data, length, timeout);
    int64_t t0 = dbx_clock_boottime_ns();
    int r = real_control_transfer(h, request_type, request, value, index, data, length, timeout);
    int64_t d = dbx_clock_boottime_ns() - t0;
    p->count++;
    if (r < 0)
        p->errors++;
    p->sum_ns += d;
    if (p->min_ns < 0 || d < p->min_ns)
        p->min_ns = d;
    if (d > p->max_ns) {
        p->max_ns = d;
        p->longest_start = t0;
        p->longest_ordinal = p->count;
        p->longest_direction = request_type & 0x80;
        p->longest_rc = r;
    }
    int b = 0;
    while (b < DBX_CTRL_BUCKETS - 1 && d > DBX_CTRL_EDGES_NS[b])
        b++;
    p->hist[b]++;
    if (dbx_pll_check_read(request_type, request, value, index, length)) {
        if (r == DBX_PLL_CHECK_LEN && data) {
            int64_t locked = (data[2] & DBX_PLL_LOCK_RAW_BIT) ? 1 : 0;
            if (p->pll_checks == 0) {
                p->pll_first = locked;
                p->pll_raw_first = data[2];
            }
            p->pll_final = locked;
            p->pll_raw_final = data[2];
            p->pll_checks++;
        } else {
            p->pll_read_errors++;
        }
    }
    note_tuner_state(p, request_type, request, value, index, data, length, r);
    return r;
}

int dbx_rtlsdr_open_fd(rtlsdr_dev_t **out, int fd, int *wrap_rc) {
    pending_fd = fd;
    pending_init_rc = pending_wrap_rc = 0;
    int r = rtlsdr_open(out, 0);
    /* 0, or the libusb error of the no-discovery init, or of wrapping (NOT_SUPPORTED also: not a known RTL2832U) */
    *wrap_rc = pending_init_rc ? pending_init_rc : pending_wrap_rc;
    pending_h = NULL;           /* always consumed by librtlsdr or released above */
    pending_fd = -1;
    return r;
}

int dbx_rtlsdr_device_lost(rtlsdr_dev_t *dev) {
    return dev ? dev->dev_lost : 1;
}

/* driver ops for dbx_stream */
static int ops_read_async(void *dev, dbx_sample_cb cb, void *ctx, uint32_t buf_num, uint32_t buf_len) {
    return rtlsdr_read_async(dev, cb, ctx, buf_num, buf_len);
}
static int ops_cancel(void *dev) { return rtlsdr_cancel_async(dev); }
static int ops_lost(void *dev) { return dbx_rtlsdr_device_lost(dev); }

const dbx_driver_ops DBX_RTLSDR_OPS = {ops_read_async, ops_cancel, ops_lost};

#ifdef DBX_HOST_TEST
/* host test hooks: a bare device record whose callback context is ctx, and the counting wrapper itself */
void *dbx_test_new_dev(void *ctx) {
    rtlsdr_dev_t *d = calloc(1, sizeof(rtlsdr_dev_t));
    d->cb_ctx = ctx;
    d->xfer_buf_num = 4;
    return d;
}
void dbx_test_count_transfer(struct libusb_transfer *xfer) { dbx_usb_counting_cb(xfer); }
/* replace the real control transfer and call the probed wrapper as librtlsdr would */
void dbx_test_set_control_transfer(int (*fn)(libusb_device_handle *, uint8_t, uint8_t, uint16_t, uint16_t,
                                             unsigned char *, uint16_t, unsigned int)) {
    real_control_transfer = fn ? fn : libusb_control_transfer;
}
int dbx_test_control_transfer(void) { return dbx_usb_control_transfer(NULL, 0xc0, 0, 0, 0, NULL, 0, 300); }
/* 010V: a probed control transfer with explicit arguments, as librtlsdr's I2C read or write would make it */
int dbx_test_control_transfer_args(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, unsigned char *data,
                                   uint16_t length) {
    return dbx_usb_control_transfer(NULL, request_type, request, value, index, data, length, 300);
}
#endif
