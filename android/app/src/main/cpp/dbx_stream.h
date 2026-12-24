/* Delta Box Android M1: one receiver's bounded acquisition stream.
 *
 * Portable C11 (built for Android arm64 and, for tests, on the host).  The driver is reached only through
 * dbx_driver_ops, so the stream logic is tested with a fake driver and runs unchanged on librtlsdr.
 *
 * Ownership: the driver's transfer buffers are valid only during the sample callback; the callback copies them
 * into this stream's own fixed-size ring and returns.  The ring never grows and never blocks the producer: a chunk
 * that does not fit is dropped whole, counted, and logged as a drop event at its position in the delivered stream.
 *
 * What the counters can establish: bytes the driver delivered, bytes dropped by this ring, USB transfer statuses
 * (when the driver reports them), callback timing.  What they cannot: the RTL2832U carries no sample sequence
 * numbers, so samples lost inside the dongle or a transfer the driver never reports are visible only as a deficit
 * against the expected byte count, which itself rests on the phone clock, not the dongle's sample clock. */
#ifndef DBX_STREAM_H
#define DBX_STREAM_H

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* USB transfer accounting.  MUST be the first member of dbx_rx: the librtlsdr wrapper reaches it through the
 * driver's callback context pointer. */
typedef struct dbx_usbstat {
    _Atomic uint64_t xfer_completed, xfer_error, xfer_timed_out, xfer_cancelled, xfer_stall, xfer_no_device,
        xfer_overflow, xfer_other;
    _Atomic uint64_t xfer_lost;            /* not completed and not cancelled: never delivered, never resubmitted */
    _Atomic uint64_t xfer_lost_bytes_nominal;
    _Atomic uint64_t submit_failures;
    _Atomic int64_t last_submit_error;
} dbx_usbstat;

typedef struct dbx_ring {
    uint8_t *buf;
    uint64_t cap;
    _Atomic uint64_t wr; /* total bytes ever accepted (producer) */
    _Atomic uint64_t rd; /* total bytes ever consumed (consumer) */
} dbx_ring;

#define DBX_MAX_EVENTS 256

typedef struct dbx_drop_event {
    uint64_t at_accepted; /* position in the accepted (recorded) byte stream where the gap lies */
    uint64_t at_delivered;
    uint32_t bytes;
    int64_t t_ns;
} dbx_drop_event;

enum dbx_state { DBX_IDLE = 0, DBX_RUNNING = 1, DBX_STOPPING = 2, DBX_STOPPED = 3, DBX_LOST = 4, DBX_FAILED = 5 };

typedef void (*dbx_sample_cb)(unsigned char *buf, uint32_t len, void *ctx);

typedef struct dbx_driver_ops {
    /* blocks until cancelled or the device is lost; calls cb from its own thread */
    int (*read_async)(void *dev, dbx_sample_cb cb, void *ctx, uint32_t buf_num, uint32_t buf_len);
    int (*cancel_async)(void *dev);
    int (*device_lost)(void *dev); /* nonzero once the driver has declared the device lost */
} dbx_driver_ops;

/* histogram bucket upper edges of the callback interval, in ms; the last bucket is open */
#define DBX_GAP_BUCKETS 8
extern const int64_t DBX_GAP_EDGES_MS[DBX_GAP_BUCKETS - 1];

/* 010Q / Phase 4F.3 Option B: callback-interval statistics per second of the stream (second k = [k, k+1) s after the
 * first callback).  Capacity 7500 bins = 125 minutes (covers the full 7200 s / 120 min continuous acquisition envelope
 * plus 300 s startup/shutdown margin; 7500 * 32 B = 240,000 B = 234.4 KiB per receiver).
 * Callbacks at k >= DBX_SEC_SLOTS are NEVER silently folded into the final bin: they are counted in explicit overflow
 * counters (sec_overflow_*) while still updating late_events and top_gaps.
 * Written by the callback thread alone, read after the stream stopped (a read while running may be torn). */
#define DBX_SEC_SLOTS 7500
#define DBX_TOP_GAPS 8
#define DBX_LATE_GAP_MS 30 /* counted per second; the value of the unchanged M1-M4 criterion, used here for diagnosis */
#define DBX_MAX_LATE_EVENTS 64 /* bounded per-receiver log of callbacks exceeding DBX_LATE_GAP_MS; overflow reported explicitly */
typedef struct dbx_sec_stat {
    _Atomic int64_t max_gap_ns, min_gap_ns, max_fill;
    _Atomic uint32_t callbacks, late;
} dbx_sec_stat;
typedef struct dbx_gap_event {
    _Atomic int64_t t_ns, gap_ns, at_delivered, fill;
} dbx_gap_event;
typedef struct dbx_late_event {
    int64_t t_ns, gap_ns, at_accepted, at_delivered, fill;
} dbx_late_event;
#define DBX_SEC_FIELDS 5 /* export: callbacks, max_gap_ns, min_gap_ns, late, max_fill */
#define DBX_SEC_OVERFLOW_FIELDS 6 /* export: capacity, max_second_index, overflow_callbacks, overflow_late, overflow_max_gap_ns, overflow_max_fill */
#define DBX_GAP_FIELDS 4 /* export: t_ns, gap_ns, at_delivered, fill */
#define DBX_LATE_FIELDS 5 /* export: t_ns, gap_ns, at_accepted, at_delivered, fill */

/* Single producer, read only after shutdown. Zero sequence denotes unavailable context. */
#define DBX_CONTEXT 8
#define DBX_WINDOW (2 * DBX_CONTEXT + 1)
#define DBX_TRACE_FIELDS 11
#define DBX_CONTROL_FIELDS 9
typedef struct { int64_t col[DBX_TRACE_FIELDS]; } dbx_trace_row;
typedef struct {
    dbx_trace_row prior[DBX_CONTEXT], windows[DBX_MAX_LATE_EVENTS][DBX_WINDOW];
    uint32_t first_pending, used;
    _Atomic int64_t submit_start, submit_end, submit_rc;
    /* Separate producer: retune thread publishes completed control spans. */
    int64_t control[DBX_MAX_LATE_EVENTS][DBX_CONTROL_FIELDS];
    _Atomic uint32_t published;
} dbx_trace;

typedef struct dbx_rx {
    dbx_usbstat usb; /* first member, see above */
    dbx_ring ring;
    const dbx_driver_ops *ops;
    void *dev;
    uint32_t buf_num, buf_len;
    _Atomic int state;
    _Atomic int exited;
    int read_async_rc;
    _Atomic uint64_t callbacks, bytes_delivered, short_callbacks, drop_chunks, drop_bytes, ring_high_water;
    _Atomic int64_t first_cb_ns, last_cb_ns, max_gap_ns, start_ns, stop_ns;
    _Atomic uint64_t gap_hist[DBX_GAP_BUCKETS];
    _Atomic uint32_t n_events; /* total drop events (may exceed DBX_MAX_EVENTS; the first ones are kept) */
    dbx_drop_event events[DBX_MAX_EVENTS];
    dbx_sec_stat sec[DBX_SEC_SLOTS];
    _Atomic uint32_t sec_used; /* highest in-bounds second index + 1 (<= DBX_SEC_SLOTS) */
    _Atomic int64_t sec_max_index; /* highest second index k ever observed (-1 if none) */
    _Atomic uint64_t sec_overflow_callbacks; /* callbacks with k >= DBX_SEC_SLOTS (never folded into sec[DBX_SEC_SLOTS-1]) */
    _Atomic uint64_t sec_overflow_late; /* late callbacks (> DBX_LATE_GAP_MS) with k >= DBX_SEC_SLOTS */
    _Atomic int64_t sec_overflow_max_gap_ns; /* largest callback gap among k >= DBX_SEC_SLOTS */
    _Atomic int64_t sec_overflow_max_fill; /* largest ring fill among k >= DBX_SEC_SLOTS */
    dbx_gap_event top[DBX_TOP_GAPS];
    _Atomic uint32_t n_late_events; /* total late-callback events (> DBX_LATE_GAP_MS); first DBX_MAX_LATE_EVENTS kept */
    dbx_late_event late_events[DBX_MAX_LATE_EVENTS];
    dbx_trace trace;
    int64_t (*clock_ns)(void); /* CLOCK_BOOTTIME on Android; replaceable in tests */
    void *thread;              /* opaque pthread handle */
} dbx_rx;

/* Stats export: a fixed layout of int64 values, mirrored by the Kotlin side (StreamStats.FIELDS). */
enum dbx_stat_index {
    DBX_S_STATE, DBX_S_RC, DBX_S_CALLBACKS, DBX_S_BYTES_DELIVERED, DBX_S_BYTES_ACCEPTED, DBX_S_BYTES_CONSUMED,
    DBX_S_SHORT_CALLBACKS, DBX_S_DROP_CHUNKS, DBX_S_DROP_BYTES, DBX_S_RING_CAP, DBX_S_RING_HIGH_WATER,
    DBX_S_FIRST_CB_NS, DBX_S_LAST_CB_NS, DBX_S_MAX_GAP_NS, DBX_S_START_NS, DBX_S_STOP_NS, DBX_S_N_EVENTS,
    DBX_S_XFER_COMPLETED, DBX_S_XFER_ERROR, DBX_S_XFER_TIMED_OUT, DBX_S_XFER_CANCELLED, DBX_S_XFER_STALL,
    DBX_S_XFER_NO_DEVICE, DBX_S_XFER_OVERFLOW, DBX_S_XFER_OTHER, DBX_S_XFER_LOST, DBX_S_XFER_LOST_BYTES,
    DBX_S_SUBMIT_FAILURES, DBX_S_LAST_SUBMIT_ERROR, DBX_S_BUF_NUM, DBX_S_BUF_LEN,
    DBX_S_GAP_HIST0, /* DBX_GAP_BUCKETS values follow */
    DBX_S_COUNT = DBX_S_GAP_HIST0 + DBX_GAP_BUCKETS
};

int dbx_ring_init(dbx_ring *r, uint64_t cap);
void dbx_ring_free(dbx_ring *r);
/* producer: 1 = accepted, 0 = did not fit (nothing written) */
int dbx_ring_push(dbx_ring *r, const uint8_t *src, uint32_t len);
/* consumer: number of bytes copied (0 if empty) */
uint32_t dbx_ring_pop(dbx_ring *r, uint8_t *dst, uint32_t max);

int64_t dbx_clock_boottime_ns(void);

/* the stream; ring_bytes is the fixed ring size */
int dbx_rx_init(dbx_rx *rx, const dbx_driver_ops *ops, void *dev, uint64_t ring_bytes);
int dbx_rx_start(dbx_rx *rx, uint32_t buf_num, uint32_t buf_len);
/* consumer side: waits up to timeout_ms for data */
uint32_t dbx_rx_read(dbx_rx *rx, uint8_t *dst, uint32_t max, int timeout_ms);
/* cancel and join; 0 = joined, -1 = the driver thread did not exit within timeout_ms (left running, NOT joined) */
int dbx_rx_stop(dbx_rx *rx, int timeout_ms);
void dbx_rx_stats(const dbx_rx *rx, int64_t out[DBX_S_COUNT]);
/* copies up to max events; returns the number copied */
uint32_t dbx_rx_events(const dbx_rx *rx, dbx_drop_event *out, uint32_t max);
/* 010Q: per-second rows of DBX_SEC_FIELDS values, up to max_rows; returns the number of rows */
uint32_t dbx_rx_seconds(const dbx_rx *rx, int64_t *out, uint32_t max_rows);
/* Phase 4F.3 Option B: explicit per-second telemetry overflow metadata (never folds k >= DBX_SEC_SLOTS into last bin) */
void dbx_rx_seconds_overflow(const dbx_rx *rx, int64_t out[DBX_SEC_OVERFLOW_FIELDS]);
/* 010Q: the largest callback intervals, DBX_GAP_FIELDS values each, largest first; returns the number */
uint32_t dbx_rx_top_gaps(const dbx_rx *rx, int64_t *out);
/* Phase 2.2: bounded late-callback events (> DBX_LATE_GAP_MS), DBX_LATE_FIELDS each; writes total observed to total_out */
uint32_t dbx_rx_late_events(const dbx_rx *rx, int64_t *out, uint32_t max_rows, uint32_t *total_out);
void dbx_rx_destroy(dbx_rx *rx);

/* the sample callback (exposed for tests) */
void dbx_rx_on_samples(unsigned char *buf, uint32_t len, void *ctx);

#ifdef __cplusplus
}
#endif
#endif
