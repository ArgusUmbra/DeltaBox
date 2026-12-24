/* Delta Box Android M1: librtlsdr opened from an Android USB file descriptor (see rtlsdr_sysdev.c). */
#ifndef DBX_RTLSDR_SYSDEV_H
#define DBX_RTLSDR_SYSDEV_H

#include "dbx_stream.h"
#include "rtl-sdr.h"

/* 0 on success; *wrap_rc receives the libusb error of the no-discovery init or of libusb_wrap_sys_device
 * (LIBUSB_ERROR_NOT_SUPPORTED also for a device that is not a known RTL2832U), else 0 */
int dbx_rtlsdr_open_fd(rtlsdr_dev_t **out, int fd, int *wrap_rc);
int dbx_rtlsdr_device_lost(rtlsdr_dev_t *dev);
extern const dbx_driver_ops DBX_RTLSDR_OPS;

/* M2.1: bounded timing of the USB control transfers librtlsdr makes on the calling thread between begin and end
 * (an instrumented retune).  Histogram buckets: <=0.25, <=0.5, <=1, <=2, <=4, <=8, >8 ms. */
#define DBX_CTRL_BUCKETS 7
extern const int64_t DBX_CTRL_EDGES_NS[DBX_CTRL_BUCKETS - 1];
typedef struct dbx_ctrl_probe {
    int64_t longest_start, longest_ordinal, longest_direction, longest_rc;
    int64_t count, errors, sum_ns, min_ns, max_ns; /* min_ns -1 while count is 0 */
    int64_t hist[DBX_CTRL_BUCKETS];
    /* 010V: the R82xx PLL lock checks librtlsdr makes (tuner_r82xx.c r82xx_set_pll: a 3-byte read of tuner register
     * 0x00, lock = bit 6 of byte 2 after librtlsdr's bit reversal = raw bit 0x02), decoded from the bytes the tuner
     * returned in the probed control transfer.  first/final: -1 none observed, 0 not locked, 1 locked; raw: byte 2 as
     * returned on the wire, -1 none; read_errors: lock-check reads that did not return 3 bytes. */
    int64_t pll_checks, pll_first, pll_final, pll_raw_first, pll_raw_final, pll_read_errors;
    /* 010W: further tuner state from transfers librtlsdr already makes in r82xx_set_pll (nothing is added or changed):
     *  - st_*: the 5-byte status read of registers 0x00-0x04 made BEFORE programming (it carries the state the previous
     *    tune left, from which librtlsdr derives vco_fine_tune); the first one of the retune, bytes as on the wire
     *    (not bit-reversed), -1 when none; st_read_errors: such reads that did not return 5 bytes;
     *  - pllw_*: the 8-byte write of registers 0x10-0x16 (register address 0x10 + 7 values: divider, VCO current,
     *    nint/si, sdm); the last one of the retune, the 7 values as sent, -1 when none (librtlsdr skips it when the
     *    shadow registers already hold the values); pllw_errors: such writes that did not transfer 8 bytes;
     *  - vco_retry_*: 2-byte writes of register 0x12 (librtlsdr's "Didn't lock. Increase VCO current"), last value. */
    int64_t st_reads, st_raw[5], st_read_errors;
    int64_t pllw_writes, pllw_raw[7], pllw_errors;
    int64_t vco_retry_writes, vco_retry_raw;
} dbx_ctrl_probe;
#define DBX_TUNER_STATUS_LEN 5
#define DBX_TUNER_PLL_WRITE_LEN 8
#define DBX_TUNER_PLL_REG 0x10
#define DBX_TUNER_VCO_CUR_REG 0x12
/* the number of int64 fields of the 010W tuner-state part, in the order above (JNI layout) */
#define DBX_TUNER_STATE_FIELDS (1 + 5 + 1 + 1 + 7 + 1 + 1 + 1)
int dbx_tuner_status_read(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length);
int dbx_tuner_reg_write(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length,
                        const unsigned char *data, uint8_t reg, uint16_t want_length);
/* the lock-check read on the wire: vendor IN, request 0, value = tuner I2C address, index = IICB << 8, 3 bytes */
#define DBX_PLL_CHECK_LEN 3
#define DBX_PLL_LOCK_RAW_BIT 0x02
int dbx_pll_check_read(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, uint16_t length);
void dbx_ctrl_probe_begin(dbx_ctrl_probe *p);
void dbx_ctrl_probe_end(void);

#endif
