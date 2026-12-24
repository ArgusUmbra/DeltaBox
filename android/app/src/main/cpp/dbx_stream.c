/* Delta Box Android M1: bounded per-receiver stream (see dbx_stream.h). */
#define _GNU_SOURCE
#include "dbx_stream.h"

#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifdef __ANDROID__
#include <unistd.h>
#endif

const int64_t DBX_GAP_EDGES_MS[DBX_GAP_BUCKETS - 1] = {5, 10, 20, 30, 50, 100, 1000};

int64_t dbx_clock_boottime_ns(void) {
    struct timespec ts;
#ifdef CLOCK_BOOTTIME
    clock_gettime(CLOCK_BOOTTIME, &ts);
#else
    clock_gettime(CLOCK_MONOTONIC, &ts);
#endif
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

int dbx_ring_init(dbx_ring *r, uint64_t cap) {
    memset(r, 0, sizeof(*r));
    if (cap == 0)
        return -EINVAL;
    r->buf = malloc(cap);
    if (!r->buf)
        return -ENOMEM;
    r->cap = cap;
    return 0;
}

void dbx_ring_free(dbx_ring *r) {
    free(r->buf);
    r->buf = NULL;
    r->cap = 0;
}

int dbx_ring_push(dbx_ring *r, const uint8_t *src, uint32_t len) {
    uint64_t wr = atomic_load_explicit(&r->wr, memory_order_relaxed);
    uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    if (r->cap - (wr - rd) < len)
        return 0;
    uint64_t at = wr % r->cap, first = r->cap - at < len ? r->cap - at : len;
    memcpy(r->buf + at, src, first);
    memcpy(r->buf, src + first, len - first);
    atomic_store_explicit(&r->wr, wr + len, memory_order_release);
    return 1;
}

uint32_t dbx_ring_pop(dbx_ring *r, uint8_t *dst, uint32_t max) {
    uint64_t rd = atomic_load_explicit(&r->rd, memory_order_relaxed);
    uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    uint64_t n = wr - rd < max ? wr - rd : max;
    if (n == 0)
        return 0;
    uint64_t at = rd % r->cap, first = r->cap - at < n ? r->cap - at : n;
    memcpy(dst, r->buf + at, first);
    memcpy(dst + first, r->buf, n - first);
    atomic_store_explicit(&r->rd, rd + n, memory_order_release);
    return (uint32_t)n;
}

static void max_store(_Atomic int64_t *a, int64_t v) {
    int64_t cur = atomic_load_explicit(a, memory_order_relaxed);
    while (v > cur && !atomic_compare_exchange_weak_explicit(a, &cur, v, memory_order_relaxed, memory_order_relaxed)) {
    }
}

/* 010Q / Phase 4F.3 Option B: one callback's interval into its per-second bin (or explicit overflow counters when
 * k >= DBX_SEC_SLOTS, never silently folding into the final bin) and into late_events / largest-interval tables.
 * Only the callback thread writes these. */
static void timing_note(dbx_rx *rx, int64_t now, int64_t gap, int64_t fill) {
    int64_t k = (now - atomic_load_explicit(&rx->first_cb_ns, memory_order_relaxed)) / 1000000000LL;
    if (k < 0)
        k = 0;
    max_store(&rx->sec_max_index, k);
    if (k < DBX_SEC_SLOTS) {
        dbx_sec_stat *s = &rx->sec[k];
        if ((uint32_t)k + 1 > atomic_load_explicit(&rx->sec_used, memory_order_relaxed))
            atomic_store_explicit(&rx->sec_used, (uint32_t)k + 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&s->callbacks, 1, memory_order_relaxed);
        max_store(&s->max_fill, fill);
        if (gap >= 0) {
            max_store(&s->max_gap_ns, gap);
            int64_t mn = atomic_load_explicit(&s->min_gap_ns, memory_order_relaxed);
            if (mn == 0 || gap < mn)
                atomic_store_explicit(&s->min_gap_ns, gap, memory_order_relaxed);
            if (gap > DBX_LATE_GAP_MS * 1000000LL)
                atomic_fetch_add_explicit(&s->late, 1, memory_order_relaxed);
        }
    } else {
        atomic_fetch_add_explicit(&rx->sec_overflow_callbacks, 1, memory_order_relaxed);
        max_store(&rx->sec_overflow_max_fill, fill);
        if (gap >= 0) {
            max_store(&rx->sec_overflow_max_gap_ns, gap);
            if (gap > DBX_LATE_GAP_MS * 1000000LL)
                atomic_fetch_add_explicit(&rx->sec_overflow_late, 1, memory_order_relaxed);
        }
    }
    if (gap < 0)
        return; /* the first callback has no interval */
    if (gap > DBX_LATE_GAP_MS * 1000000LL) {
        uint32_t le = atomic_fetch_add_explicit(&rx->n_late_events, 1, memory_order_relaxed);
        if (le < DBX_MAX_LATE_EVENTS) {
            rx->late_events[le].t_ns = now;
            rx->late_events[le].gap_ns = gap;
            rx->late_events[le].at_accepted = (int64_t)atomic_load_explicit(&rx->ring.wr, memory_order_relaxed);
            rx->late_events[le].at_delivered = (int64_t)atomic_load_explicit(&rx->bytes_delivered, memory_order_relaxed);
            rx->late_events[le].fill = fill;
        }
    }
    int lo = 0;
    for (int i = 1; i < DBX_TOP_GAPS; i++)
        if (atomic_load_explicit(&rx->top[i].gap_ns, memory_order_relaxed) <
            atomic_load_explicit(&rx->top[lo].gap_ns, memory_order_relaxed))
            lo = i;
    if (gap > atomic_load_explicit(&rx->top[lo].gap_ns, memory_order_relaxed)) {
        atomic_store_explicit(&rx->top[lo].t_ns, now, memory_order_relaxed);
        atomic_store_explicit(&rx->top[lo].at_delivered, (int64_t)atomic_load_explicit(&rx->bytes_delivered, memory_order_relaxed),
                              memory_order_relaxed);
        atomic_store_explicit(&rx->top[lo].fill, fill, memory_order_relaxed);
        atomic_store_explicit(&rx->top[lo].gap_ns, gap, memory_order_relaxed);
    }
}

#ifndef DBX_NO_TRACE
static inline void trace_callback(dbx_rx *rx, uint64_t n, int64_t now, int64_t gap,
                                  uint32_t len, uint64_t delivered, int64_t wr, int64_t fill) {
    dbx_trace *t = &rx->trace;
#ifdef __ANDROID__
    int64_t tid = gettid();
#else
    int64_t tid = (int64_t)(uintptr_t)pthread_self();
#endif
    dbx_trace_row row = {{(int64_t)n + 1, now, dbx_clock_boottime_ns(), tid,
                          delivered, wr, fill, len, t->submit_start, t->submit_end, t->submit_rc}};
    while (t->first_pending < t->used &&
           row.col[0] - t->windows[t->first_pending][DBX_CONTEXT].col[0] > DBX_CONTEXT)
        ++t->first_pending;
    /* At most eight overlapping pending windows, even in a sustained burst. */
    for (uint32_t i = t->first_pending; i < t->used; ++i) {
        dbx_trace_row *w = t->windows[i];
        w[DBX_CONTEXT + row.col[0] - w[DBX_CONTEXT].col[0]] = row;
    }
    if (gap > DBX_LATE_GAP_MS * 1000000LL && t->used < DBX_MAX_LATE_EVENTS) {
        dbx_trace_row *w = t->windows[t->used++];
        for (unsigned i = 0; i < DBX_CONTEXT; ++i) w[i] = t->prior[(n+i) % DBX_CONTEXT];
        w[DBX_CONTEXT] = row;
    }
    t->prior[n % DBX_CONTEXT] = row;
}
#endif

void dbx_rx_on_samples(unsigned char *buf, uint32_t len, void *ctx) {
    dbx_rx *rx = ctx;
    int64_t now = rx->clock_ns();
    uint64_t n = atomic_fetch_add_explicit(&rx->callbacks, 1, memory_order_relaxed);
    int64_t gap = -1;
    if (n == 0) {
        atomic_store_explicit(&rx->first_cb_ns, now, memory_order_relaxed);
    } else {
        gap = now - atomic_load_explicit(&rx->last_cb_ns, memory_order_relaxed);
        max_store(&rx->max_gap_ns, gap);
        int b = 0;
        while (b < DBX_GAP_BUCKETS - 1 && gap > DBX_GAP_EDGES_MS[b] * 1000000LL)
            b++;
        atomic_fetch_add_explicit(&rx->gap_hist[b], 1, memory_order_relaxed);
    }
    atomic_store_explicit(&rx->last_cb_ns, now, memory_order_relaxed);
    /* ring fill when the callback arrives: how much the consumer had not yet taken (the buffer depth at a late delivery) */
    int64_t wr = atomic_load_explicit(&rx->ring.wr, memory_order_relaxed);
    int64_t before = wr - (int64_t)atomic_load_explicit(&rx->ring.rd, memory_order_acquire);
    timing_note(rx, now, gap, before);
    uint64_t delivered = atomic_fetch_add_explicit(&rx->bytes_delivered, len, memory_order_relaxed);
    if (len != rx->buf_len)
        atomic_fetch_add_explicit(&rx->short_callbacks, 1, memory_order_relaxed);
    if (len == 0)
        goto done;
    if (!dbx_ring_push(&rx->ring, buf, len)) {
        atomic_fetch_add_explicit(&rx->drop_chunks, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&rx->drop_bytes, len, memory_order_relaxed);
        uint32_t e = atomic_fetch_add_explicit(&rx->n_events, 1, memory_order_relaxed);
        if (e < DBX_MAX_EVENTS) {
            rx->events[e].at_accepted = atomic_load_explicit(&rx->ring.wr, memory_order_relaxed);
            rx->events[e].at_delivered = delivered;
            rx->events[e].bytes = len;
            rx->events[e].t_ns = now;
        }
        goto done;
    }
    uint64_t fill = atomic_load_explicit(&rx->ring.wr, memory_order_relaxed) -
                    atomic_load_explicit(&rx->ring.rd, memory_order_acquire);
    uint64_t hw = atomic_load_explicit(&rx->ring_high_water, memory_order_relaxed);
    while (fill > hw && !atomic_compare_exchange_weak_explicit(&rx->ring_high_water, &hw, fill, memory_order_relaxed,
                                                               memory_order_relaxed)) {
    }
done:
#ifndef DBX_NO_TRACE
    trace_callback(rx, n, now, gap, len, delivered, wr, before);
#endif
    return;
}

int dbx_rx_init(dbx_rx *rx, const dbx_driver_ops *ops, void *dev, uint64_t ring_bytes) {
    memset(rx, 0, sizeof(*rx));
    atomic_store_explicit(&rx->sec_max_index, -1, memory_order_relaxed);
    rx->ops = ops;
    rx->dev = dev;
    rx->clock_ns = dbx_clock_boottime_ns;
    return dbx_ring_init(&rx->ring, ring_bytes);
}

static void *rx_thread(void *arg) {
    dbx_rx *rx = arg;
    int rc = rx->ops->read_async(rx->dev, dbx_rx_on_samples, rx, rx->buf_num, rx->buf_len);
    rx->read_async_rc = rc;
    atomic_store(&rx->stop_ns, rx->clock_ns());
    int lost = rx->ops->device_lost(rx->dev);
    int prev = atomic_load(&rx->state);
    atomic_store(&rx->state, lost ? DBX_LOST : (prev == DBX_STOPPING && rc == 0 ? DBX_STOPPED : DBX_FAILED));
    atomic_store(&rx->exited, 1);
    return NULL;
}

int dbx_rx_start(dbx_rx *rx, uint32_t buf_num, uint32_t buf_len) {
    if (atomic_load(&rx->state) != DBX_IDLE)
        return -EBUSY;
    rx->buf_num = buf_num;
    rx->buf_len = buf_len;
    pthread_t *t = malloc(sizeof(pthread_t));
    if (!t)
        return -ENOMEM;
    atomic_store(&rx->start_ns, rx->clock_ns());
    atomic_store(&rx->state, DBX_RUNNING);
    int r = pthread_create(t, NULL, rx_thread, rx);
    if (r != 0) {
        free(t);
        atomic_store(&rx->state, DBX_FAILED);
        return -r;
    }
    rx->thread = t;
    return 0;
}

static void sleep_ms(int ms) {
    struct timespec ts = {ms / 1000, (long)(ms % 1000) * 1000000L};
    while (nanosleep(&ts, &ts) != 0 && errno == EINTR) {
    }
}

uint32_t dbx_rx_read(dbx_rx *rx, uint8_t *dst, uint32_t max, int timeout_ms) {
    for (int waited = 0;; waited++) {
        uint32_t n = dbx_ring_pop(&rx->ring, dst, max);
        if (n || waited >= timeout_ms || atomic_load(&rx->exited))
            return n ? n : dbx_ring_pop(&rx->ring, dst, max); /* drain what the exiting thread left */
        sleep_ms(1);
    }
}

int dbx_rx_stop(dbx_rx *rx, int timeout_ms) {
    if (!rx->thread)
        return 0;
    int st = DBX_RUNNING;
    atomic_compare_exchange_strong(&rx->state, &st, DBX_STOPPING);
    if (!atomic_load(&rx->exited))
        rx->ops->cancel_async(rx->dev);
    for (int w = 0; !atomic_load(&rx->exited) && w < timeout_ms; w++)
        sleep_ms(1);
    if (!atomic_load(&rx->exited))
        return -1; /* never join a thread that may still touch the device: the caller must not close it */
    pthread_join(*(pthread_t *)rx->thread, NULL);
    free(rx->thread);
    rx->thread = NULL;
    return 0;
}

void dbx_rx_stats(const dbx_rx *rx, int64_t o[DBX_S_COUNT]) {
    dbx_rx *x = (dbx_rx *)rx;
    o[DBX_S_STATE] = atomic_load(&x->state);
    o[DBX_S_RC] = x->read_async_rc;
    o[DBX_S_CALLBACKS] = (int64_t)atomic_load(&x->callbacks);
    o[DBX_S_BYTES_DELIVERED] = (int64_t)atomic_load(&x->bytes_delivered);
    o[DBX_S_BYTES_ACCEPTED] = (int64_t)atomic_load(&x->ring.wr);
    o[DBX_S_BYTES_CONSUMED] = (int64_t)atomic_load(&x->ring.rd);
    o[DBX_S_SHORT_CALLBACKS] = (int64_t)atomic_load(&x->short_callbacks);
    o[DBX_S_DROP_CHUNKS] = (int64_t)atomic_load(&x->drop_chunks);
    o[DBX_S_DROP_BYTES] = (int64_t)atomic_load(&x->drop_bytes);
    o[DBX_S_RING_CAP] = (int64_t)x->ring.cap;
    o[DBX_S_RING_HIGH_WATER] = (int64_t)atomic_load(&x->ring_high_water);
    o[DBX_S_FIRST_CB_NS] = atomic_load(&x->first_cb_ns);
    o[DBX_S_LAST_CB_NS] = atomic_load(&x->last_cb_ns);
    o[DBX_S_MAX_GAP_NS] = atomic_load(&x->max_gap_ns);
    o[DBX_S_START_NS] = atomic_load(&x->start_ns);
    o[DBX_S_STOP_NS] = atomic_load(&x->stop_ns);
    o[DBX_S_N_EVENTS] = atomic_load(&x->n_events);
    o[DBX_S_XFER_COMPLETED] = (int64_t)atomic_load(&x->usb.xfer_completed);
    o[DBX_S_XFER_ERROR] = (int64_t)atomic_load(&x->usb.xfer_error);
    o[DBX_S_XFER_TIMED_OUT] = (int64_t)atomic_load(&x->usb.xfer_timed_out);
    o[DBX_S_XFER_CANCELLED] = (int64_t)atomic_load(&x->usb.xfer_cancelled);
    o[DBX_S_XFER_STALL] = (int64_t)atomic_load(&x->usb.xfer_stall);
    o[DBX_S_XFER_NO_DEVICE] = (int64_t)atomic_load(&x->usb.xfer_no_device);
    o[DBX_S_XFER_OVERFLOW] = (int64_t)atomic_load(&x->usb.xfer_overflow);
    o[DBX_S_XFER_OTHER] = (int64_t)atomic_load(&x->usb.xfer_other);
    o[DBX_S_XFER_LOST] = (int64_t)atomic_load(&x->usb.xfer_lost);
    o[DBX_S_XFER_LOST_BYTES] = (int64_t)atomic_load(&x->usb.xfer_lost_bytes_nominal);
    o[DBX_S_SUBMIT_FAILURES] = (int64_t)atomic_load(&x->usb.submit_failures);
    o[DBX_S_LAST_SUBMIT_ERROR] = atomic_load(&x->usb.last_submit_error);
    o[DBX_S_BUF_NUM] = x->buf_num;
    o[DBX_S_BUF_LEN] = x->buf_len;
    for (int b = 0; b < DBX_GAP_BUCKETS; b++)
        o[DBX_S_GAP_HIST0 + b] = (int64_t)atomic_load(&x->gap_hist[b]);
}

uint32_t dbx_rx_events(const dbx_rx *rx, dbx_drop_event *out, uint32_t max) {
    uint32_t n = atomic_load(&((dbx_rx *)rx)->n_events);
    if (n > DBX_MAX_EVENTS)
        n = DBX_MAX_EVENTS;
    if (n > max)
        n = max;
    memcpy(out, rx->events, n * sizeof(dbx_drop_event));
    return n;
}

uint32_t dbx_rx_seconds(const dbx_rx *rx, int64_t *out, uint32_t max_rows) {
    dbx_rx *x = (dbx_rx *)rx;
    uint32_t n = atomic_load(&x->sec_used);
    if (n > DBX_SEC_SLOTS)
        n = DBX_SEC_SLOTS;
    if (n > max_rows)
        n = max_rows;
    for (uint32_t k = 0; k < n; k++) {
        const dbx_sec_stat *s = &x->sec[k];
        int64_t *o = out + (size_t)k * DBX_SEC_FIELDS;
        o[0] = atomic_load(&((dbx_sec_stat *)s)->callbacks);
        o[1] = atomic_load(&((dbx_sec_stat *)s)->max_gap_ns);
        o[2] = atomic_load(&((dbx_sec_stat *)s)->min_gap_ns);
        o[3] = atomic_load(&((dbx_sec_stat *)s)->late);
        o[4] = atomic_load(&((dbx_sec_stat *)s)->max_fill);
    }
    return n;
}

void dbx_rx_seconds_overflow(const dbx_rx *rx, int64_t out[DBX_SEC_OVERFLOW_FIELDS]) {
    dbx_rx *x = (dbx_rx *)rx;
    out[0] = DBX_SEC_SLOTS;
    out[1] = atomic_load(&x->sec_max_index);
    out[2] = (int64_t)atomic_load(&x->sec_overflow_callbacks);
    out[3] = (int64_t)atomic_load(&x->sec_overflow_late);
    out[4] = atomic_load(&x->sec_overflow_max_gap_ns);
    out[5] = atomic_load(&x->sec_overflow_max_fill);
}

uint32_t dbx_rx_top_gaps(const dbx_rx *rx, int64_t *out) {
    dbx_rx *x = (dbx_rx *)rx;
    int64_t t[DBX_TOP_GAPS][DBX_GAP_FIELDS];
    uint32_t n = 0;
    for (int i = 0; i < DBX_TOP_GAPS; i++) {
        int64_t g = atomic_load(&x->top[i].gap_ns);
        if (g <= 0)
            continue;
        t[n][0] = atomic_load(&x->top[i].t_ns);
        t[n][1] = g;
        t[n][2] = atomic_load(&x->top[i].at_delivered);
        t[n][3] = atomic_load(&x->top[i].fill);
        n++;
    }
    for (uint32_t i = 0; i < n; i++) /* largest first; ties by time */
        for (uint32_t j = i + 1; j < n; j++)
            if (t[j][1] > t[i][1] || (t[j][1] == t[i][1] && t[j][0] < t[i][0]))
                for (int f = 0; f < DBX_GAP_FIELDS; f++) {
                    int64_t v = t[i][f];
                    t[i][f] = t[j][f];
                    t[j][f] = v;
                }
    memcpy(out, t, (size_t)n * DBX_GAP_FIELDS * sizeof(int64_t));
    return n;
}

uint32_t dbx_rx_late_events(const dbx_rx *rx, int64_t *out, uint32_t max_rows, uint32_t *total_out) {
    dbx_rx *x = (dbx_rx *)rx;
    uint32_t total = atomic_load(&x->n_late_events);
    if (total_out)
        *total_out = total;
    uint32_t n = total;
    if (n > DBX_MAX_LATE_EVENTS)
        n = DBX_MAX_LATE_EVENTS;
    if (n > max_rows)
        n = max_rows;
    for (uint32_t i = 0; i < n; i++) {
        int64_t *o = out + (size_t)i * DBX_LATE_FIELDS;
        o[0] = x->late_events[i].t_ns;
        o[1] = x->late_events[i].gap_ns;
        o[2] = x->late_events[i].at_accepted;
        o[3] = x->late_events[i].at_delivered;
        o[4] = x->late_events[i].fill;
    }
    return n;
}

void dbx_rx_destroy(dbx_rx *rx) {
    dbx_ring_free(&rx->ring);
}
