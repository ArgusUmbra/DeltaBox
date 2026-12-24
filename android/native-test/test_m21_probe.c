/* Delta Box Android M2.1 host test: the control-transfer probe of rtlsdr_sysdev.c (no device; the real
 * libusb_control_transfer is replaced through the DBX_HOST_TEST hook). */
#define _GNU_SOURCE
#include <libusb.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "rtlsdr_sysdev.h"

void dbx_test_set_control_transfer(int (*fn)(libusb_device_handle *, uint8_t, uint8_t, uint16_t, uint16_t,
                                             unsigned char *, uint16_t, unsigned int));
int dbx_test_control_transfer(void);
int dbx_test_control_transfer_args(uint8_t request_type, uint8_t request, uint16_t value, uint16_t index, unsigned char *data,
                                   uint16_t length);

static int failures, checks;
#define CHECK(c, ...)                                                                                                  \
    do {                                                                                                               \
        checks++;                                                                                                      \
        if (!(c)) {                                                                                                    \
            failures++;                                                                                                \
            printf("FAIL %s:%d: ", __FILE__, __LINE__);                                                                \
            printf(__VA_ARGS__);                                                                                       \
            printf("\n");                                                                                              \
        }                                                                                                              \
    } while (0)

static int calls, fail_on;
static long sleep_us[] = {100, 600, 1500, 3000, 9000};

static int fake_ctrl(libusb_device_handle *h, uint8_t rt, uint8_t rq, uint16_t v, uint16_t i, unsigned char *d, uint16_t l,
                     unsigned int t) {
    struct timespec ts = {0, sleep_us[calls % 5] * 1000L};
    nanosleep(&ts, NULL);
    calls++;
    return calls == fail_on ? LIBUSB_ERROR_PIPE : 0;
}

/* 010V: a fake tuner for the lock-check reads.  Byte 2 on the wire is the raw (not bit-reversed) status byte;
 * librtlsdr's lock bit (0x40 after reversal) is raw bit 0x02.  locks[] is consumed one read at a time. */
static int lock_reads, lock_seq[4], short_read;
static int fake_tuner(libusb_device_handle *h, uint8_t rt, uint8_t rq, uint16_t v, uint16_t i, unsigned char *d, uint16_t l,
                      unsigned int t) {
    if (rt == 0xc0 && l == 3 && d) {
        if (short_read)
            return 2;
        d[0] = 0x96; d[1] = 0x00;
        d[2] = lock_seq[lock_reads++ % 4] ? (0x02 | 0x50) : 0x50;    /* other bits set, to show only 0x02 decides */
        return 3;
    }
    return (int)l;
}

/* one simulated r82xx_set_pll as librtlsdr makes it on the wire: the 5-byte read, the PLL write, then the lock
 * check(s): read; if unlocked, the VCO-current write and a second read (tuner_r82xx.c lines 502, 560-579) */
static void simulated_set_pll(uint16_t addr, int retry) {
    unsigned char buf[8] = {0};
    dbx_test_control_transfer_args(0x40, 0, addr, 0x0610, buf, 2);   /* write register address (IICB, write) */
    dbx_test_control_transfer_args(0xc0, 0, addr, 0x0600, buf, 5);   /* 5-byte read: not a lock check */
    dbx_test_control_transfer_args(0x40, 0, addr, 0x0610, buf, 8);   /* PLL registers */
    dbx_test_control_transfer_args(0x40, 0, addr, 0x0610, buf, 1);
    dbx_test_control_transfer_args(0xc0, 0, addr, 0x0600, buf, 3);   /* lock check */
    if (retry) {
        dbx_test_control_transfer_args(0x40, 0, addr, 0x0610, buf, 2); /* VCO current */
        dbx_test_control_transfer_args(0x40, 0, addr, 0x0610, buf, 1);
        dbx_test_control_transfer_args(0xc0, 0, addr, 0x0600, buf, 3); /* second lock check */
    }
}

static void test_pll_lock_decoding(void) {
    dbx_test_set_control_transfer(fake_tuner);
    dbx_ctrl_probe p;
    /* locked at the first check */
    lock_reads = 0; lock_seq[0] = 1; short_read = 0;
    dbx_ctrl_probe_begin(&p); simulated_set_pll(0x34, 0); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 1 && p.pll_first == 1 && p.pll_final == 1, "locked first: checks %lld first %lld final %lld",
          (long long)p.pll_checks, (long long)p.pll_first, (long long)p.pll_final);
    CHECK(p.pll_raw_first == 0x52 && p.pll_raw_final == 0x52, "raw byte kept");
    CHECK(p.count == 5, "all control transfers still counted (%lld)", (long long)p.count);
    /* retry, then locked (the 90.3 MHz pattern of RX-B: 14 transfers on hardware) */
    lock_reads = 0; lock_seq[0] = 0; lock_seq[1] = 1;
    dbx_ctrl_probe_begin(&p); simulated_set_pll(0x34, 1); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 2 && p.pll_first == 0 && p.pll_final == 1, "retry then locked");
    CHECK(p.pll_raw_first == 0x50 && p.pll_raw_final == 0x52, "raw bytes of both checks");
    /* still unlocked after the retry: librtlsdr prints a warning and returns 0; the probe records it as observed */
    lock_reads = 0; lock_seq[0] = 0; lock_seq[1] = 0;
    dbx_ctrl_probe_begin(&p); simulated_set_pll(0x34, 1); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 2 && p.pll_first == 0 && p.pll_final == 0, "not locked after retry");
    /* an R828D address is recognised too; another I2C device (the EEPROM at 0xa0) is not */
    lock_reads = 0; lock_seq[0] = 1;
    dbx_ctrl_probe_begin(&p); simulated_set_pll(0x74, 0); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 1 && p.pll_final == 1, "R828D address");
    unsigned char e[3];
    dbx_ctrl_probe_begin(&p); dbx_test_control_transfer_args(0xc0, 0, 0xa0, 0x0600, e, 3); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 0 && p.pll_first == -1 && p.pll_final == -1 && p.pll_raw_first == -1, "not a tuner read: unobserved");
    /* a short read is an error, never a lock result */
    short_read = 1;
    dbx_ctrl_probe_begin(&p); simulated_set_pll(0x34, 0); dbx_ctrl_probe_end();
    CHECK(p.pll_checks == 0 && p.pll_read_errors == 1 && p.pll_final == -1, "short read: error, unknown lock");
    short_read = 0;
    /* no probe active: nothing is decoded (and nothing is changed: the bytes returned are the tuner's) */
    lock_reads = 0; lock_seq[0] = 1;
    unsigned char b[3] = {0};
    CHECK(dbx_test_control_transfer_args(0xc0, 0, 0x34, 0x0600, b, 3) == 3 && b[2] == 0x52, "pass-through unchanged");
    /* the classifier itself */
    CHECK(dbx_pll_check_read(0xc0, 0, 0x34, 0x0600, 3) && !dbx_pll_check_read(0xc0, 0, 0x34, 0x0600, 5) &&
          !dbx_pll_check_read(0x40, 0, 0x34, 0x0610, 3) && !dbx_pll_check_read(0xc0, 0, 0x34, 0x0100, 3), "classifier");
}

/* 010W: the tuner-state copy.  A fake tuner whose 5-byte status read returns fixed wire bytes; the simulated
 * r82xx_set_pll sends realistic buffers (register address in byte 0, as r82xx_write/r82xx_read put it). */
static const unsigned char STATUS5[5] = {0x69, 0x11, 0x0f, 0x22, 0x04};
static int status_short;
static int fake_tuner_w(libusb_device_handle *h, uint8_t rt, uint8_t rq, uint16_t v, uint16_t i, unsigned char *d, uint16_t l,
                        unsigned int t) {
    if (rt == 0xc0 && l == 5 && d) {
        if (status_short)
            return 4;
        memcpy(d, STATUS5, 5);
        return 5;
    }
    if (rt == 0xc0 && l == 3 && d) {
        d[0] = 0x96; d[1] = 0x00;
        d[2] = lock_seq[lock_reads++ % 4] ? 0x0f : 0x0d;
        return 3;
    }
    return (int)l;
}

static void realistic_set_pll(int retry, unsigned char pll_first_value) {
    unsigned char a[1] = {0x00}, st[5], w[8] = {0x10, pll_first_value, 0x40, 0x80, 0x00, 0x26, 0x34, 0x12}, rd[3];
    unsigned char vc[2] = {0x12, 0x60}, mux10[2] = {0x10, 0x6b};
    dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, mux10, 2);   /* set_mux's single write of register 0x10 */
    dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, a, 1);       /* status read: register address */
    dbx_test_control_transfer_args(0xc0, 0, 0x34, 0x0600, st, 5);      /* status read: 5 bytes */
    dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, w, 8);       /* PLL registers 0x10-0x16 */
    dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, a, 1);
    dbx_test_control_transfer_args(0xc0, 0, 0x34, 0x0600, rd, 3);      /* lock check */
    if (retry) {
        dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, vc, 2);  /* VCO current */
        dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, a, 1);
        dbx_test_control_transfer_args(0xc0, 0, 0x34, 0x0600, rd, 3);
    }
}

static void test_tuner_state(void) {
    dbx_test_set_control_transfer(fake_tuner_w);
    dbx_ctrl_probe p;
    lock_reads = 0; lock_seq[0] = 1; status_short = 0;
    dbx_ctrl_probe_begin(&p);
    CHECK(p.st_reads == 0 && p.st_raw[0] == -1 && p.st_raw[4] == -1 && p.pllw_writes == 0 && p.pllw_raw[6] == -1 &&
          p.vco_retry_writes == 0 && p.vco_retry_raw == -1, "tuner state reset on begin");
    realistic_set_pll(0, 0x80);
    dbx_ctrl_probe_end();
    CHECK(p.count == 6, "all transfers counted (%lld): nothing added", (long long)p.count);
    CHECK(p.st_reads == 1 && p.st_read_errors == 0, "one status read");
    int same = 1;
    for (int i = 0; i < 5; i++)
        same &= p.st_raw[i] == STATUS5[i];
    CHECK(same, "status bytes kept raw (not bit-reversed)");
    CHECK(p.pllw_writes == 1 && p.pllw_errors == 0 && p.pllw_raw[0] == 0x80 && p.pllw_raw[2] == 0x80 &&
          p.pllw_raw[5] == 0x34 && p.pllw_raw[6] == 0x12, "PLL write values kept (register 0x10 single write ignored)");
    CHECK(p.vco_retry_writes == 0 && p.vco_retry_raw == -1, "no retry write");
    CHECK(p.pll_checks == 1 && p.pll_final == 1, "010V lock decoding unchanged");
    /* retry: the VCO-current write is recorded */
    lock_reads = 0; lock_seq[0] = 0; lock_seq[1] = 1;
    dbx_ctrl_probe_begin(&p); realistic_set_pll(1, 0x60); dbx_ctrl_probe_end();
    CHECK(p.vco_retry_writes == 1 && p.vco_retry_raw == 0x60 && p.pll_checks == 2 && p.pll_first == 0 && p.pll_final == 1,
          "retry write and lock checks");
    CHECK(p.pllw_raw[0] == 0x60, "the divider field as sent");
    /* a short status read is an error; no bytes are taken from it */
    status_short = 1;
    dbx_ctrl_probe_begin(&p); realistic_set_pll(0, 0x80); dbx_ctrl_probe_end();
    CHECK(p.st_reads == 0 && p.st_read_errors == 1 && p.st_raw[0] == -1, "short status read: error, no bytes");
    status_short = 0;
    /* pass-through: the caller gets exactly the tuner's bytes and return code; an OUT buffer is not modified */
    unsigned char b[5] = {0}, w[8] = {0x10, 1, 2, 3, 4, 5, 6, 7};
    dbx_ctrl_probe_begin(&p);
    int r1 = dbx_test_control_transfer_args(0xc0, 0, 0x34, 0x0600, b, 5);
    int r2 = dbx_test_control_transfer_args(0x40, 0, 0x34, 0x0610, w, 8);
    dbx_ctrl_probe_end();
    CHECK(r1 == 5 && memcmp(b, STATUS5, 5) == 0 && r2 == 8 && w[0] == 0x10 && w[7] == 7, "pass-through unchanged");
    /* classifiers: other devices, lengths and registers are not tuner state */
    CHECK(dbx_tuner_status_read(0xc0, 0, 0x34, 0x0600, 5) && dbx_tuner_status_read(0xc0, 0, 0x74, 0x0600, 5) &&
          !dbx_tuner_status_read(0xc0, 0, 0x34, 0x0600, 3) && !dbx_tuner_status_read(0xc0, 0, 0xa0, 0x0600, 5) &&
          !dbx_tuner_status_read(0x40, 0, 0x34, 0x0610, 5), "status-read classifier");
    unsigned char r10[8] = {0x10}, r12[2] = {0x12, 0x60}, r05[8] = {0x05};
    CHECK(dbx_tuner_reg_write(0x40, 0, 0x34, 0x0610, 8, r10, 0x10, 8) && !dbx_tuner_reg_write(0x40, 0, 0x34, 0x0610, 8, r05, 0x10, 8) &&
          !dbx_tuner_reg_write(0x40, 0, 0x34, 0x0610, 2, r10, 0x10, 8) && !dbx_tuner_reg_write(0x40, 0, 0x34, 0x0600, 8, r10, 0x10, 8) &&
          dbx_tuner_reg_write(0x40, 0, 0x34, 0x0610, 2, r12, 0x12, 2) && !dbx_tuner_reg_write(0x40, 0, 0x34, 0x0610, 2, NULL, 0x12, 2),
          "write classifier");
}

static void *other_thread(void *arg) {
    for (int k = 0; k < 3; k++)
        dbx_test_control_transfer(); /* another thread: never counted by this thread's probe */
    return NULL;
}

int main(void) {
    dbx_test_set_control_transfer(fake_ctrl);
    dbx_ctrl_probe p;

    /* no probe active: the call passes through, nothing is measured */
    calls = 0;
    CHECK(dbx_test_control_transfer() == 0 && calls == 1, "pass-through");

    calls = 0;
    fail_on = 5;                                          /* overall call 5 = our second call */
    dbx_ctrl_probe_begin(&p);
    pthread_t th;
    pthread_create(&th, NULL, other_thread, NULL);
    pthread_join(th, NULL);                               /* 3 calls elsewhere, before ours */
    int rcs = 0;
    for (int k = 0; k < 5; k++)
        rcs += dbx_test_control_transfer() < 0;
    dbx_ctrl_probe_end();
    CHECK(p.count == 5, "count %lld (other thread excluded)", (long long)p.count);
    CHECK(p.errors == 1 && rcs == 1, "errors %lld", (long long)p.errors);
    /* calls 4..8 overall slept 3000, 9000, 100, 600, 1500 us */
    CHECK(p.min_ns >= 0 && p.min_ns <= p.max_ns, "min %lld", (long long)p.min_ns);   /* host sleep granularity varies */
    CHECK(p.max_ns >= 9000000, "max %lld", (long long)p.max_ns);
    CHECK(p.sum_ns >= p.max_ns && p.sum_ns >= 9000000, "sum %lld", (long long)p.sum_ns);
    int64_t h = 0;
    for (int b = 0; b < DBX_CTRL_BUCKETS; b++)
        h += p.hist[b];
    CHECK(h == 5, "histogram total %lld", (long long)h);
    CHECK(p.hist[DBX_CTRL_BUCKETS - 1] >= 1, "the 9 ms transfer is in the >8 ms bucket");

    /* after end: not counted */
    int64_t before = p.count;
    dbx_test_control_transfer();
    CHECK(p.count == before, "nothing counted after end");

    /* a fresh probe starts from zero */
    dbx_ctrl_probe_begin(&p);
    dbx_ctrl_probe_end();
    CHECK(p.count == 0 && p.min_ns == -1 && p.sum_ns == 0, "reset on begin");
    CHECK(p.pll_checks == 0 && p.pll_first == -1 && p.pll_final == -1 && p.pll_read_errors == 0, "pll reset on begin");
    test_pll_lock_decoding();
    test_tuner_state();
    printf("test_m21_probe: %d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
