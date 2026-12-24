/* Host tests of the M1 native stream (dbx_stream.c) with a fake driver, and of the librtlsdr fd-open / USB status
 * counting wrapper (rtlsdr_sysdev.c) against the host libusb.  No receiver is opened.  Run: run_host_tests.sh */
#include <libusb.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "dbx_stream.h"
#include "rtlsdr_sysdev.h"

static int failures, checks;
#define CHECK(c)                                                                                                       \
    do {                                                                                                               \
        checks++;                                                                                                      \
        if (!(c)) {                                                                                                    \
            failures++;                                                                                                \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #c);                                               \
        }                                                                                                              \
    } while (0)

static void ms(int n) {
    struct timespec ts = {n / 1000, (long)(n % 1000) * 1000000L};
    nanosleep(&ts, NULL);
}

/* ------------------------------------------------------------------ fake driver: a non-periodic byte stream */
static uint8_t pat(uint64_t i) { return (uint8_t)((i * 0x9E3779B97F4A7C15ULL) >> 56); } /* no short period */
typedef struct fake {
    _Atomic int cancel, lost_at_chunk, chunks_sent, ignore_cancel;
    uint32_t short_every; /* every Nth chunk is half length (0 = never) */
    int pace_us;
    uint64_t next_byte; /* pattern position */
    _Atomic int lost;
} fake;

static int fake_read_async(void *dev, dbx_sample_cb cb, void *ctx, uint32_t buf_num, uint32_t buf_len) {
    fake *f = dev;
    uint8_t *b = malloc(buf_len);
    for (;;) {
        if (f->cancel && !f->ignore_cancel)
            break;
        if (f->lost_at_chunk && f->chunks_sent == f->lost_at_chunk) {
            f->lost = 1;
            free(b);
            return -1;
        }
        uint32_t len = f->short_every && (f->chunks_sent + 1) % f->short_every == 0 ? buf_len / 2 : buf_len;
        for (uint32_t i = 0; i < len; i++)
            b[i] = pat(f->next_byte++);
        cb(b, len, ctx);
        f->chunks_sent++;
        if (f->pace_us) {
            struct timespec ts = {0, f->pace_us * 1000L};
            nanosleep(&ts, NULL);
        }
    }
    free(b);
    return 0;
}
static int fake_cancel(void *dev) {
    ((fake *)dev)->cancel = 1;
    return 0;
}
static int fake_lost(void *dev) { return ((fake *)dev)->lost; }
static const dbx_driver_ops FAKE = {fake_read_async, fake_cancel, fake_lost};

/* ------------------------------------------------------------------ ring */
static void test_ring_wraps_byte_exactly(void) {
    dbx_ring r;
    CHECK(dbx_ring_init(&r, 10) == 0);
    uint8_t in[7], out[10];
    uint64_t pat = 0, got = 0;
    for (int round = 0; round < 50; round++) {
        uint32_t n = 1 + round % 7;
        for (uint32_t i = 0; i < n; i++)
            in[i] = (uint8_t)(pat + i);
        if (dbx_ring_push(&r, in, n))
            pat += n;
        uint32_t m = dbx_ring_pop(&r, out, 1 + round % 4);
        for (uint32_t i = 0; i < m; i++)
            CHECK(out[i] == (uint8_t)(got + i));
        got += m;
    }
    uint8_t big[11] = {0};
    CHECK(!dbx_ring_push(&r, big, 11)); /* larger than the ring: refused, nothing written */
    dbx_ring_free(&r);
}

static void test_ring_refuses_when_full_and_writes_nothing(void) {
    dbx_ring r;
    dbx_ring_init(&r, 8);
    uint8_t a[6] = {1, 2, 3, 4, 5, 6}, b[3] = {9, 9, 9}, o[8];
    CHECK(dbx_ring_push(&r, a, 6));
    CHECK(!dbx_ring_push(&r, b, 3));
    CHECK(atomic_load(&r.wr) == 6);
    CHECK(dbx_ring_pop(&r, o, 8) == 6 && memcmp(o, a, 6) == 0);
    dbx_ring_free(&r);
}

/* ------------------------------------------------------------------ stream */
static int64_t fake_now;
static int64_t fake_clock(void) { return fake_now; }

static void test_callback_accounting_drops_and_events(void) {
    fake f = {0};
    dbx_rx rx;
    dbx_rx_init(&rx, &FAKE, &f, 1000);
    rx.buf_len = 400;
    rx.clock_ns = fake_clock;
    uint8_t buf[400] = {0};
    int64_t gaps_ms[] = {0, 3, 8, 15, 25, 40, 80, 500, 2000};
    for (int i = 0; i < 9; i++) {
        fake_now += gaps_ms[i] * 1000000LL;
        dbx_rx_on_samples(buf, i == 4 ? 200 : 400, &rx); /* one short callback */
    }
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(&rx, s);
    CHECK(s[DBX_S_CALLBACKS] == 9 && s[DBX_S_BYTES_DELIVERED] == 8 * 400 + 200 && s[DBX_S_SHORT_CALLBACKS] == 1);
    /* ring 1000: chunks 1,2 fit (800); 3 dropped; 4 dropped; 5 (200) fits = 1000; the rest dropped */
    CHECK(s[DBX_S_BYTES_ACCEPTED] == 1000 && s[DBX_S_DROP_CHUNKS] == 6 && s[DBX_S_DROP_BYTES] == 2400);
    CHECK(s[DBX_S_BYTES_ACCEPTED] + s[DBX_S_DROP_BYTES] == s[DBX_S_BYTES_DELIVERED]);
    CHECK(s[DBX_S_RING_HIGH_WATER] == 1000 && s[DBX_S_N_EVENTS] == 6);
    dbx_drop_event ev[8];
    CHECK(dbx_rx_events(&rx, ev, 8) == 6);
    CHECK(ev[0].at_accepted == 800 && ev[0].at_delivered == 800 && ev[0].bytes == 400);
    CHECK(ev[2].at_accepted == 1000 && ev[2].at_delivered == 1800);
    CHECK(s[DBX_S_MAX_GAP_NS] == 2000 * 1000000LL);
    /* gap histogram edges 5,10,20,30,50,100,1000 ms: 3,8,15,25,40,80,500,2000 -> one per bucket */
    for (int b = 0; b < DBX_GAP_BUCKETS; b++)
        CHECK(s[DBX_S_GAP_HIST0 + b] == 1);
    dbx_rx_destroy(&rx);
}

/* 010Q: a 16 ms delivery cadence with one late callback (32.2 ms, as RX-B in 010P) and its early follower: the
 * per-second rows and the largest-interval table locate it in time, with the ring fill at that moment */
static void test_per_second_delivery_timing_locates_a_late_callback(void) {
    fake f = {0};
    dbx_rx *rx = calloc(1, sizeof(*rx));
    CHECK(rx != NULL);
    dbx_rx_init(rx, &FAKE, &f, 1 << 20);
    rx->buf_len = 32768;
    rx->clock_ns = fake_clock;
    fake_now = 5000000000LL;
    uint8_t buf[32768] = {0};
    int64_t late_at = 0;
    for (int i = 0; i < 250; i++) { /* 4 s at 16 ms */
        int64_t step = 16000000LL;
        if (i == 150)
            step = 32217977LL; /* late: in second 2 */
        if (i == 151)
            step = 1000000LL; /* the next one follows at once */
        fake_now += i == 0 ? 0 : step;
        if (i == 150)
            late_at = fake_now;
        dbx_rx_on_samples(buf, 32768, rx);
        if (i < 147 || i > 149) { /* the consumer drains the ring, except for three callbacks before the late one */
            uint8_t o[32768];
            while (dbx_rx_read(rx, o, sizeof o, 0) > 0) {
            }
        }
    }
    int64_t *sec = calloc((size_t)DBX_SEC_SLOTS * DBX_SEC_FIELDS, sizeof(int64_t));
    CHECK(sec != NULL);
    uint32_t n = dbx_rx_seconds(rx, sec, DBX_SEC_SLOTS);
    CHECK(n == 4);
    int64_t total = 0, late = 0;
    for (uint32_t k = 0; k < n; k++) {
        total += sec[k * DBX_SEC_FIELDS];
        late += sec[k * DBX_SEC_FIELDS + 3];
    }
    CHECK(total == 250 && late == 1);
    CHECK(sec[2 * DBX_SEC_FIELDS + 1] == 32217977LL && sec[2 * DBX_SEC_FIELDS + 3] == 1); /* the late one, in second 2 */
    CHECK(sec[2 * DBX_SEC_FIELDS + 2] == 1000000LL);                                      /* and its early follower */
    CHECK(sec[0 * DBX_SEC_FIELDS + 1] == 16000000LL && sec[0 * DBX_SEC_FIELDS + 2] == 16000000LL && sec[0 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sec[0 * DBX_SEC_FIELDS + 4] == 0 && sec[2 * DBX_SEC_FIELDS + 4] == 3 * 32768); /* buffer depth seen by the callback */
    int64_t top[DBX_TOP_GAPS * DBX_GAP_FIELDS];
    uint32_t t = dbx_rx_top_gaps(rx, top);
    CHECK(t == DBX_TOP_GAPS);
    CHECK(top[0] == late_at && top[1] == 32217977LL && top[2] == 150LL * 32768 && top[3] == 3 * 32768); /* time, interval, bytes before, depth */
    for (uint32_t i = 1; i < t; i++)
        CHECK(top[i * DBX_GAP_FIELDS + 1] == 16000000LL && top[(i - 1) * DBX_GAP_FIELDS + 1] >= top[i * DBX_GAP_FIELDS + 1]);
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(rx, s);
    CHECK(s[DBX_S_MAX_GAP_NS] == 32217977LL && s[DBX_S_GAP_HIST0 + 4] == 1); /* the existing counters agree */
    int64_t ov[DBX_SEC_OVERFLOW_FIELDS];
    dbx_rx_seconds_overflow(rx, ov);
    CHECK(ov[0] == DBX_SEC_SLOTS && ov[1] == 3 && ov[2] == 0 && ov[3] == 0);
    /* Phase 4F.3 Option B: seconds past the table end are NEVER silently folded into the final bin; reported via explicit overflow */
    fake_now += (int64_t)(DBX_SEC_SLOTS + 5) * 1000000000LL;
    dbx_rx_on_samples(buf, 32768, rx);
    CHECK(dbx_rx_seconds(rx, sec, DBX_SEC_SLOTS) == 4 && sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS] == 0);
    dbx_rx_seconds_overflow(rx, ov);
    CHECK(ov[0] == DBX_SEC_SLOTS && ov[1] >= DBX_SEC_SLOTS + 5 && ov[2] == 1 && ov[3] == 1);
    free(sec);
    dbx_rx_destroy(rx);
    free(rx);
}

/* Phase 4F.3 Option B: full-resolution extended telemetry across 1199/1200/1201 s, 7200 s (120 min), and 7499 s boundaries */
static void test_extended_per_second_boundaries_and_post_20min_late(void) {
    fake f = {0};
    dbx_rx *rx = calloc(1, sizeof(*rx));
    int64_t *sec = calloc((size_t)DBX_SEC_SLOTS * DBX_SEC_FIELDS, sizeof(int64_t));
    CHECK(rx != NULL && sec != NULL);
    dbx_rx_init(rx, &FAKE, &f, 1 << 20);
    rx->buf_len = 32768;
    rx->clock_ns = fake_clock;
    uint8_t buf[32768] = {0};
    uint8_t drain_buf[32768];
    const int64_t t0 = 10000000000LL;
    /* Place clean and late callbacks across critical boundary seconds: 0, 1199, 1200, 1201 (late), 3600 (late), 7199, 7200 (late), 7201, 7499 */
    const int64_t targets[] = {0, 1199, 1200, 1201, 3600, 7199, 7200, 7201, DBX_SEC_SLOTS - 1};
    const int n_targets = (int)(sizeof(targets) / sizeof(targets[0]));
    int64_t total_cb = 0;
    for (int ti = 0; ti < n_targets; ti++) {
        int64_t sec_idx = targets[ti];
        /* First callback in this second establishes local baseline (gap from previous target is large, so handle explicitly):
         * instead step cleanly via an anchor callback 16 ms earlier if sec_idx > 0 so ONLY intended seconds have > 30 ms gaps! */
        if (sec_idx == 0) {
            fake_now = t0;
            dbx_rx_on_samples(buf, 32768, rx);
            total_cb++;
            while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}
            fake_now = t0 + 16000000LL;
            dbx_rx_on_samples(buf, 32768, rx);
            total_cb++;
            while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}
            continue;
        }
        /* Reset last_cb_ns to 16 ms before this second to simulate continuous 16 ms cadence without emitting 450,000 callbacks */
        int64_t base_ns = t0 + sec_idx * 1000000000LL + 100000000LL;
        atomic_store(&rx->last_cb_ns, base_ns - 16000000LL);
        /* Leave 2 chunks in the ring on sec 1201 and 4 chunks on sec 7200 to verify per-second max_fill */
        if (sec_idx == 1201 || sec_idx == 7200) {
            int preload = (sec_idx == 1201) ? 2 : 4;
            for (int p = 0; p < preload; p++) {
                fake_now = base_ns - (int64_t)(preload - p) * 16000000LL;
                atomic_store(&rx->last_cb_ns, fake_now - 16000000LL);
                dbx_rx_on_samples(buf, 32768, rx);
                total_cb++;
            }
            /* Now inject a late callback (> 30 ms) inside sec_idx with exact ring fill */
            fake_now = base_ns + (sec_idx == 1201 ? 35500000LL : 42000000LL);
            atomic_store(&rx->last_cb_ns, base_ns);
            dbx_rx_on_samples(buf, 32768, rx);
            total_cb++;
            while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}
        } else if (sec_idx == 3600) {
            /* Late callback at 60 min (sec 3600) with empty ring */
            fake_now = base_ns + 38000000LL;
            atomic_store(&rx->last_cb_ns, base_ns);
            dbx_rx_on_samples(buf, 32768, rx);
            total_cb++;
            while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}
        } else {
            /* Normal 16 ms callback in boundary second (1199, 1200, 7199, 7201, 7499) */
            fake_now = base_ns;
            dbx_rx_on_samples(buf, 32768, rx);
            total_cb++;
            while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}
        }
    }
    uint32_t n = dbx_rx_seconds(rx, sec, DBX_SEC_SLOTS);
    CHECK(n == DBX_SEC_SLOTS);
    /* Verify 1199, 1200, 1201 are distinct full-resolution bins (no folding at 1200!) */
    CHECK(sec[1199 * DBX_SEC_FIELDS + 0] == 1 && sec[1199 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sec[1200 * DBX_SEC_FIELDS + 0] == 1 && sec[1200 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sec[1201 * DBX_SEC_FIELDS + 0] == 3 && sec[1201 * DBX_SEC_FIELDS + 3] == 1);
    CHECK(sec[1201 * DBX_SEC_FIELDS + 1] == 35500000LL && sec[1201 * DBX_SEC_FIELDS + 4] == 2 * 32768);
    /* Verify 3600 (60 min) and 7199/7200/7201 (120 min boundary) and 7499 (capacity - 1) */
    CHECK(sec[3600 * DBX_SEC_FIELDS + 0] == 1 && sec[3600 * DBX_SEC_FIELDS + 3] == 1 && sec[3600 * DBX_SEC_FIELDS + 1] == 38000000LL);
    CHECK(sec[7199 * DBX_SEC_FIELDS + 0] == 1 && sec[7199 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sec[7200 * DBX_SEC_FIELDS + 0] == 5 && sec[7200 * DBX_SEC_FIELDS + 3] == 1);
    CHECK(sec[7200 * DBX_SEC_FIELDS + 1] == 42000000LL && sec[7200 * DBX_SEC_FIELDS + 4] == 4 * 32768);
    CHECK(sec[7201 * DBX_SEC_FIELDS + 0] == 1 && sec[7201 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS + 0] == 1 && sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS + 3] == 0);
    /* Exact callback & late sum across all bins == total_cb, zero overflow */
    int64_t sum_cb = 0, sum_late = 0;
    for (uint32_t k = 0; k < n; k++) {
        sum_cb += sec[k * DBX_SEC_FIELDS + 0];
        sum_late += sec[k * DBX_SEC_FIELDS + 3];
    }
    CHECK(sum_cb == total_cb && sum_late == 3);
    int64_t ov[DBX_SEC_OVERFLOW_FIELDS];
    dbx_rx_seconds_overflow(rx, ov);
    CHECK(ov[0] == DBX_SEC_SLOTS && ov[1] == DBX_SEC_SLOTS - 1 && ov[2] == 0 && ov[3] == 0 && ov[4] == 0 && ov[5] == 0);
    int64_t le[DBX_MAX_LATE_EVENTS * DBX_LATE_FIELDS];
    uint32_t le_total = 0;
    uint32_t le_n = dbx_rx_late_events(rx, le, DBX_MAX_LATE_EVENTS, &le_total);
    CHECK(le_total == 3 && le_n == 3);
    CHECK(le[0 * DBX_LATE_FIELDS + 1] == 35500000LL && le[0 * DBX_LATE_FIELDS + 4] == 2 * 32768);
    CHECK(le[1 * DBX_LATE_FIELDS + 1] == 38000000LL);
    CHECK(le[2 * DBX_LATE_FIELDS + 1] == 42000000LL && le[2 * DBX_LATE_FIELDS + 4] == 4 * 32768);
    free(sec);
    dbx_rx_destroy(rx);
    free(rx);
}

/* Phase 4F.3 Option B: terminal boundary & overflow past DBX_SEC_SLOTS never folds into final bin */
static void test_per_second_overflow_explicit_no_folding(void) {
    fake f = {0};
    dbx_rx *rx = calloc(1, sizeof(*rx));
    int64_t *sec = calloc((size_t)DBX_SEC_SLOTS * DBX_SEC_FIELDS, sizeof(int64_t));
    CHECK(rx != NULL && sec != NULL);
    dbx_rx_init(rx, &FAKE, &f, 1 << 20);
    rx->buf_len = 32768;
    rx->clock_ns = fake_clock;
    uint8_t buf[32768] = {0};
    uint8_t drain_buf[32768];
    const int64_t t0 = 20000000000LL;
    fake_now = t0;
    dbx_rx_on_samples(buf, 32768, rx); /* sec 0 */
    while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}

    /* Terminal in-bounds bin k = DBX_SEC_SLOTS - 1 (7499): 2 clean 16 ms callbacks */
    int64_t t_last = t0 + (int64_t)(DBX_SEC_SLOTS - 1) * 1000000000LL + 100000000LL;
    atomic_store(&rx->last_cb_ns, t_last - 16000000LL);
    fake_now = t_last;
    dbx_rx_on_samples(buf, 32768, rx);
    fake_now = t_last + 16000000LL;
    dbx_rx_on_samples(buf, 32768, rx);
    while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}

    /* First overflow second k = DBX_SEC_SLOTS (7500): 1 clean 16 ms callback */
    int64_t t_ov0 = t0 + (int64_t)DBX_SEC_SLOTS * 1000000000LL + 100000000LL;
    atomic_store(&rx->last_cb_ns, t_ov0 - 16000000LL);
    fake_now = t_ov0;
    dbx_rx_on_samples(buf, 32768, rx); /* kept in ring -> fill = 32768 for next cb */

    /* Second overflow second k = DBX_SEC_SLOTS + 1 (7501): 1 late 55 ms callback with ring fill = 32768 */
    int64_t t_ov1 = t0 + (int64_t)(DBX_SEC_SLOTS + 1) * 1000000000LL + 100000000LL;
    atomic_store(&rx->last_cb_ns, t_ov1 - 55000000LL);
    fake_now = t_ov1;
    dbx_rx_on_samples(buf, 32768, rx);
    while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}

    /* Far overflow k = 9000: 1 clean 16 ms callback */
    int64_t t_far = t0 + 9000LL * 1000000000LL + 100000000LL;
    atomic_store(&rx->last_cb_ns, t_far - 16000000LL);
    fake_now = t_far;
    dbx_rx_on_samples(buf, 32768, rx);
    while (dbx_rx_read(rx, drain_buf, sizeof drain_buf, 0) > 0) {}

    uint32_t n = dbx_rx_seconds(rx, sec, DBX_SEC_SLOTS);
    CHECK(n == DBX_SEC_SLOTS);
    /* Final in-bounds bin 7499 MUST have ONLY its 2 clean callbacks (ZERO folding from 7500/7501/9000!) */
    CHECK(sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS + 0] == 2);
    CHECK(sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS + 1] == 16000000LL);
    CHECK(sec[(DBX_SEC_SLOTS - 1) * DBX_SEC_FIELDS + 3] == 0);
    /* Explicit overflow counters account for all 3 overflow callbacks, 1 late, max_gap=55ms, max_fill=32768, max_index=9000 */
    int64_t ov[DBX_SEC_OVERFLOW_FIELDS];
    dbx_rx_seconds_overflow(rx, ov);
    CHECK(ov[0] == DBX_SEC_SLOTS && ov[1] == 9000 && ov[2] == 3 && ov[3] == 1 && ov[4] == 55000000LL && ov[5] == 32768);
    /* Total callbacks across in-bounds bins + overflow == exact DBX_S_CALLBACKS (6) */
    int64_t stats[DBX_S_COUNT];
    dbx_rx_stats(rx, stats);
    int64_t in_bounds_cb = 0;
    for (uint32_t k = 0; k < n; k++)
        in_bounds_cb += sec[k * DBX_SEC_FIELDS + 0];
    CHECK(in_bounds_cb + ov[2] == stats[DBX_S_CALLBACKS] && stats[DBX_S_CALLBACKS] == 6);
    /* Late event & top gap STILL recorded even when k >= DBX_SEC_SLOTS */
    int64_t le[DBX_MAX_LATE_EVENTS * DBX_LATE_FIELDS];
    uint32_t le_total = 0;
    CHECK(dbx_rx_late_events(rx, le, DBX_MAX_LATE_EVENTS, &le_total) == 1 && le_total == 1);
    CHECK(le[0] == t_ov1 && le[1] == 55000000LL && le[4] == 32768);
    int64_t top[DBX_TOP_GAPS * DBX_GAP_FIELDS];
    CHECK(dbx_rx_top_gaps(rx, top) >= 1 && top[0] == t_ov1 && top[1] == 55000000LL);
    free(sec);
    dbx_rx_destroy(rx);
    free(rx);
}

/* Phase 4F.3 Option B: both receiver streams maintain completely isolated extended telemetry */
static void test_dual_receiver_extended_telemetry_isolation(void) {
    fake fa = {0}, fb = {0};
    dbx_rx *a = calloc(1, sizeof(*a));
    dbx_rx *b = calloc(1, sizeof(*b));
    int64_t *sa = calloc((size_t)DBX_SEC_SLOTS * DBX_SEC_FIELDS, sizeof(int64_t));
    int64_t *sb = calloc((size_t)DBX_SEC_SLOTS * DBX_SEC_FIELDS, sizeof(int64_t));
    CHECK(a != NULL && b != NULL && sa != NULL && sb != NULL);
    dbx_rx_init(a, &FAKE, &fa, 1 << 20);
    dbx_rx_init(b, &FAKE, &fb, 1 << 20);
    a->buf_len = b->buf_len = 32768;
    a->clock_ns = b->clock_ns = fake_clock;
    uint8_t buf[32768] = {0}, out[32768];
    const int64_t t0 = 30000000000LL;
    fake_now = t0;
    dbx_rx_on_samples(buf, 32768, a);
    dbx_rx_on_samples(buf, 32768, b);
    while (dbx_rx_read(a, out, sizeof out, 0) > 0) {}
    while (dbx_rx_read(b, out, sizeof out, 0) > 0) {}

    /* RX-A gets a 36 ms late callback at sec 1201; RX-B is clean (16 ms) at sec 1201 */
    int64_t t1 = t0 + 1201LL * 1000000000LL + 100000000LL;
    atomic_store(&a->last_cb_ns, t1 - 36000000LL);
    atomic_store(&b->last_cb_ns, t1 - 16000000LL);
    fake_now = t1;
    dbx_rx_on_samples(buf, 32768, a);
    dbx_rx_on_samples(buf, 32768, b);
    while (dbx_rx_read(a, out, sizeof out, 0) > 0) {}
    while (dbx_rx_read(b, out, sizeof out, 0) > 0) {}

    /* RX-B gets a 44 ms late callback at sec 7200; RX-A is clean (16 ms) at sec 7200 */
    int64_t t2 = t0 + 7200LL * 1000000000LL + 100000000LL;
    atomic_store(&a->last_cb_ns, t2 - 16000000LL);
    atomic_store(&b->last_cb_ns, t2 - 44000000LL);
    fake_now = t2;
    dbx_rx_on_samples(buf, 32768, a);
    dbx_rx_on_samples(buf, 32768, b);

    CHECK(dbx_rx_seconds(a, sa, DBX_SEC_SLOTS) == 7201);
    CHECK(dbx_rx_seconds(b, sb, DBX_SEC_SLOTS) == 7201);
    CHECK(sa[1201 * DBX_SEC_FIELDS + 3] == 1 && sb[1201 * DBX_SEC_FIELDS + 3] == 0);
    CHECK(sa[7200 * DBX_SEC_FIELDS + 3] == 0 && sb[7200 * DBX_SEC_FIELDS + 3] == 1);
    int64_t ova[DBX_SEC_OVERFLOW_FIELDS], ovb[DBX_SEC_OVERFLOW_FIELDS];
    dbx_rx_seconds_overflow(a, ova);
    dbx_rx_seconds_overflow(b, ovb);
    CHECK(ova[2] == 0 && ovb[2] == 0 && ova[1] == 7200 && ovb[1] == 7200);
    free(sa);
    free(sb);
    dbx_rx_destroy(a);
    dbx_rx_destroy(b);
    free(a);
    free(b);
}

static void test_threaded_stream_is_byte_exact_and_stops(void) {
    fake f = {0};
    f.pace_us = 1000; /* ~4 MB/s, twice the M1 rate of one receiver */
    dbx_rx rx;
    dbx_rx_init(&rx, &FAKE, &f, 8 << 20);
    CHECK(dbx_rx_start(&rx, 8, 4096) == 0);
    CHECK(dbx_rx_start(&rx, 8, 4096) != 0); /* no double start */
    uint8_t *out = malloc(1 << 16);
    uint64_t pos = 0;
    int bad = 0;
    while (pos < 4u << 20) {
        uint32_t n = dbx_rx_read(&rx, out, 1 << 16, 100);
        for (uint32_t i = 0; i < n; i++)
            bad += out[i] != pat(pos + i);
        pos += n;
    }
    CHECK(bad == 0);
    uint64_t read_while_running = pos;
    CHECK(atomic_load(&rx.drop_chunks) == 0); /* a consumer that keeps up loses nothing */
    CHECK(dbx_rx_stop(&rx, 2000) == 0); /* the producer ran on while nobody read: later chunks may be dropped */
    for (uint32_t n; (n = dbx_rx_read(&rx, out, 1 << 16, 0)) > 0; pos += n) {
    }
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(&rx, s);
    CHECK(s[DBX_S_STATE] == DBX_STOPPED);
    CHECK((uint64_t)s[DBX_S_BYTES_CONSUMED] == pos && s[DBX_S_BYTES_ACCEPTED] == s[DBX_S_BYTES_CONSUMED]);
    CHECK(s[DBX_S_BYTES_ACCEPTED] + s[DBX_S_DROP_BYTES] == s[DBX_S_BYTES_DELIVERED]);
    dbx_drop_event ev[1];
    CHECK(dbx_rx_events(&rx, ev, 1) == 0 || ev[0].at_accepted >= read_while_running); /* none in what was read */
    CHECK(s[DBX_S_BUF_LEN] == 4096 && s[DBX_S_BUF_NUM] == 8);
    free(out);
    dbx_rx_destroy(&rx);
}

static void test_slow_consumer_overruns_are_counted_never_blocking(void) {
    fake f = {0};
    dbx_rx rx;
    dbx_rx_init(&rx, &FAKE, &f, 64 * 1024);
    dbx_rx_start(&rx, 4, 8192);
    ms(200); /* nobody reads: the producer must not block */
    int sent = f.chunks_sent;
    ms(50);
    CHECK(f.chunks_sent > sent);
    dbx_rx_stop(&rx, 2000);
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(&rx, s);
    CHECK(s[DBX_S_BYTES_ACCEPTED] == 64 * 1024 && s[DBX_S_DROP_CHUNKS] > 0);
    CHECK(s[DBX_S_BYTES_ACCEPTED] + s[DBX_S_DROP_BYTES] == s[DBX_S_BYTES_DELIVERED]);
    dbx_rx_destroy(&rx);
}

static void test_device_lost_ends_in_lost_and_other_receiver_continues(void) {
    fake fa = {0}, fb = {0};
    fa.lost_at_chunk = 50;
    fa.pace_us = fb.pace_us = 300;
    dbx_rx *a = calloc(1, sizeof(*a));
    dbx_rx *b = calloc(1, sizeof(*b));
    CHECK(a != NULL && b != NULL);
    dbx_rx_init(a, &FAKE, &fa, 1 << 20);
    dbx_rx_init(b, &FAKE, &fb, 1 << 20);
    dbx_rx_start(a, 4, 1024);
    dbx_rx_start(b, 4, 1024);
    uint8_t out[4096];
    for (int i = 0; i < 400; i++) {
        dbx_rx_read(a, out, sizeof out, 0);
        dbx_rx_read(b, out, sizeof out, 0);
        ms(1);
    }
    int64_t sa[DBX_S_COUNT], sb[DBX_S_COUNT];
    dbx_rx_stats(a, sa);
    CHECK(sa[DBX_S_STATE] == DBX_LOST && sa[DBX_S_RC] == -1 && sa[DBX_S_CALLBACKS] == 50);
    dbx_rx_stats(b, sb);
    CHECK(sb[DBX_S_STATE] == DBX_RUNNING && sb[DBX_S_CALLBACKS] > 50);
    CHECK(dbx_rx_stop(a, 100) == 0); /* already exited: joins at once */
    CHECK(dbx_rx_stop(b, 2000) == 0);
    dbx_rx_stats(b, sb);
    CHECK(sb[DBX_S_STATE] == DBX_STOPPED);
    dbx_rx_destroy(a);
    dbx_rx_destroy(b);
    free(a);
    free(b);
}

static void test_stop_timeout_is_reported_not_joined(void) {
    fake f = {0};
    f.ignore_cancel = 1;
    f.pace_us = 500;
    dbx_rx rx;
    dbx_rx_init(&rx, &FAKE, &f, 1 << 16);
    dbx_rx_start(&rx, 4, 512);
    CHECK(dbx_rx_stop(&rx, 50) == -1);
    CHECK(rx.thread != NULL);
    f.ignore_cancel = 0; /* let the test thread end */
    CHECK(dbx_rx_stop(&rx, 2000) == 0);
    dbx_rx_destroy(&rx);
}

static void test_short_callbacks_counted(void) {
    fake f = {0};
    f.short_every = 4;
    dbx_rx rx;
    dbx_rx_init(&rx, &FAKE, &f, 1 << 20);
    dbx_rx_start(&rx, 4, 1024);
    ms(30);
    dbx_rx_stop(&rx, 2000);
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(&rx, s);
    CHECK(s[DBX_S_SHORT_CALLBACKS] == s[DBX_S_CALLBACKS] / 4);
    dbx_rx_destroy(&rx);
}

/* ------------------------------------------------------------------ the librtlsdr wrapper (host libusb) */
void *dbx_test_new_dev(void *ctx);
void dbx_test_count_transfer(struct libusb_transfer *xfer);

static void test_transfer_status_counting(void) {
    dbx_rx rx;
    memset(&rx, 0, sizeof rx);
    void *dev = dbx_test_new_dev(&rx);
    struct libusb_transfer *x = libusb_alloc_transfer(0);
    x->user_data = dev;
    x->length = 32768;
    enum libusb_transfer_status st[] = {LIBUSB_TRANSFER_ERROR, LIBUSB_TRANSFER_TIMED_OUT, LIBUSB_TRANSFER_STALL,
                                        LIBUSB_TRANSFER_OVERFLOW, LIBUSB_TRANSFER_CANCELLED};
    for (int i = 0; i < 5; i++) {
        x->status = st[i];
        dbx_test_count_transfer(x); /* none of these is resubmitted by librtlsdr */
    }
    CHECK(rx.usb.xfer_error == 1 && rx.usb.xfer_timed_out == 1 && rx.usb.xfer_stall == 1 && rx.usb.xfer_overflow == 1);
    CHECK(rx.usb.xfer_cancelled == 1 && rx.usb.xfer_lost == 4 && rx.usb.xfer_lost_bytes_nominal == 4 * 32768);
#ifdef _WIN32
    CHECK(dbx_rtlsdr_device_lost(dev)); /* upstream on Windows: any failed transfer declares the device lost */
#else
    CHECK(!dbx_rtlsdr_device_lost(dev)); /* elsewhere (Android): only NO_DEVICE or xfer_buf_num consecutive errors */
#endif
    x->status = LIBUSB_TRANSFER_NO_DEVICE;
    dbx_test_count_transfer(x);
    CHECK(rx.usb.xfer_no_device == 1 && rx.usb.xfer_lost == 5 && dbx_rtlsdr_device_lost(dev));
    libusb_free_transfer(x);
    free(dev);
}

static void test_open_fd_fails_cleanly_when_wrapping_is_unsupported(void) {
    rtlsdr_dev_t *d = (rtlsdr_dev_t *)0x1;
    int wrap_rc = 0;
    int r = dbx_rtlsdr_open_fd(&d, 12345, &wrap_rc); /* Windows libusb: no-discovery init is not supported */
    CHECK(r < 0 && wrap_rc == LIBUSB_ERROR_NOT_SUPPORTED);
    wrap_rc = 0;
    r = dbx_rtlsdr_open_fd(&d, 12345, &wrap_rc); /* repeatable: no state left behind */
    CHECK(r < 0 && wrap_rc == LIBUSB_ERROR_NOT_SUPPORTED);
}

static void test_diagnostic_windows(void) {
    fake f = {0};
    dbx_rx *r = calloc(1, sizeof(*r));
    CHECK(r && dbx_rx_init(r, &FAKE, &f, 65536) == 0);
    r->clock_ns = fake_clock;
    r->buf_len = 8;
    uint8_t buf[8] = {0};
    fake_now = 1000000000LL;
    for (int i = 0; i < 96; i++) {
        fake_now += i < 10 ? 30000000LL : 30000001LL;
        dbx_rx_on_samples(buf, 8, r);
    }
    CHECK(r->n_late_events == 86);
    CHECK(r->trace.used == DBX_MAX_LATE_EVENTS);
    for (int i = 0; i < 17; ++i) {
        CHECK(r->trace.windows[0][i].col[0] == 3 + i);
        CHECK(r->trace.windows[63][i].col[0] == 66 + i);
    }
    CHECK(r->trace.windows[0][8].col[4] == 80 && r->trace.windows[0][8].col[6] == 80);
    CHECK(r->bytes_delivered == 768 && r->drop_bytes == 0);
    dbx_rx_destroy(r);
    free(r);
}

int main(void) {
    test_diagnostic_windows();
    test_ring_wraps_byte_exactly();
    test_ring_refuses_when_full_and_writes_nothing();
    test_callback_accounting_drops_and_events();
    test_per_second_delivery_timing_locates_a_late_callback();
    test_extended_per_second_boundaries_and_post_20min_late();
    test_per_second_overflow_explicit_no_folding();
    test_dual_receiver_extended_telemetry_isolation();
    test_threaded_stream_is_byte_exact_and_stops();
    test_slow_consumer_overruns_are_counted_never_blocking();
    test_device_lost_ends_in_lost_and_other_receiver_continues();
    test_stop_timeout_is_reported_not_joined();
    test_short_callbacks_counted();
    test_transfer_status_counting();
    test_open_fd_fails_cleanly_when_wrapping_is_unsupported();
    printf("%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
