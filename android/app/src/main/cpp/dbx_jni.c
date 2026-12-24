/* Delta Box Android M1: JNI bridge for org.deltabox.android.stream.NativeRtlSdr.
 * SPDX-License-Identifier: GPL-2.0-or-later
 * (links Osmocom librtlsdr) */
#include <jni.h>
#include <stdlib.h>
#include <string.h>

#include "dbx_build_info.h"
#include "dbx_handle.h"

JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeWindow(
        JNIEnv *env, jclass c, jlong p, jint index, jlongArray out) {
    dbx_rx *rx = &H(p)->rx;
    enum { N = DBX_WINDOW * DBX_TRACE_FIELDS };
    if (!atomic_load(&rx->exited) || index < 0 || (unsigned)index >= rx->trace.used ||
        (*env)->GetArrayLength(env, out) != N + DBX_CONTROL_FIELDS) return -1;
    jlong data[N + DBX_CONTROL_FIELDS] = {0};
    memcpy(data, rx->trace.windows[index], N * sizeof(jlong));
    if ((unsigned)index < atomic_load_explicit(&rx->trace.published, memory_order_acquire))
        memcpy(data+N, rx->trace.control[index], DBX_CONTROL_FIELDS * sizeof(jlong));
    (*env)->SetLongArrayRegion(env, out, 0, N + DBX_CONTROL_FIELDS, data);
    return 0;
}

JNIEXPORT jstring JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeBuildInfo(JNIEnv *env, jclass c) {
    return (*env)->NewStringUTF(env, DBX_BUILD_INFO);
}

/* returns a handle, or 0 on failure with err[0] = the rtlsdr_open result and err[1] = the libusb init/wrap error.
 * Handles are never compared with 0 by sign: Android tags heap pointers in the top byte (they may look negative). */
JNIEXPORT jlong JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeOpen(JNIEnv *env, jclass c, jint fd,
                                                                                  jlong ring_bytes, jlongArray err) {
    jlong e[2] = {0, 0};
    dbx_handle *h = calloc(1, sizeof(*h));
    if (!h) {
        e[0] = -12;
    } else {
        int wrap_rc = 0;
        int r = dbx_rtlsdr_open_fd(&h->dev, fd, &wrap_rc);
        if (r < 0 || !h->dev) {
            e[0] = r < 0 ? r : -1;
            e[1] = wrap_rc;
        } else if (dbx_rx_init(&h->rx, &DBX_RTLSDR_OPS, h->dev, (uint64_t)ring_bytes) != 0) {
            rtlsdr_close(h->dev);
            e[0] = -12;
        }
        if (e[0] != 0) {
            free(h);
            h = NULL;
        }
    }
    (*env)->SetLongArrayRegion(env, err, 0, 2, e);
    return (jlong)(intptr_t)h;
}

/* fixed settings; out[] receives the read-backs: rate, center Hz, gain (tenth dB), tuner type, rtl xtal, tuner xtal,
 * and the six return codes in order (rate, freq, gain mode, gain, agc, reset buffer) */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeConfigure(JNIEnv *env, jclass c, jlong p,
                                                                                      jint rate, jint freq_hz,
                                                                                      jint gain_tenth_db,
                                                                                      jlongArray out) {
    rtlsdr_dev_t *d = H(p)->dev;
    jlong o[12] = {0};
    o[6] = rtlsdr_set_sample_rate(d, (uint32_t)rate);
    o[7] = rtlsdr_set_center_freq(d, (uint32_t)freq_hz);
    o[8] = rtlsdr_set_tuner_gain_mode(d, 1); /* manual gain */
    o[9] = rtlsdr_set_tuner_gain(d, gain_tenth_db);
    o[10] = rtlsdr_set_agc_mode(d, 0); /* RTL2832U digital AGC off */
    o[11] = rtlsdr_reset_buffer(d);
    uint32_t rx = 0, tx = 0;
    o[0] = rtlsdr_get_sample_rate(d);
    o[1] = rtlsdr_get_center_freq(d);
    o[2] = rtlsdr_get_tuner_gain(d);
    o[3] = rtlsdr_get_tuner_type(d);
    rtlsdr_get_xtal_freq(d, &rx, &tx);
    o[4] = rx;
    o[5] = tx;
    (*env)->SetLongArrayRegion(env, out, 0, 12, o);
    for (int i = 6; i < 12; i++)
        if (o[i] < 0)
            return (jint)(-(i - 5));
    return 0;
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeStart(JNIEnv *env, jclass c, jlong p,
                                                                                  jint buf_num, jint buf_len) {
    return dbx_rx_start(&H(p)->rx, (uint32_t)buf_num, (uint32_t)buf_len);
}

/* copies into a direct ByteBuffer; returns bytes copied */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeRead(JNIEnv *env, jclass c, jlong p,
                                                                                 jobject buf, jint timeout_ms) {
    uint8_t *dst = (*env)->GetDirectBufferAddress(env, buf);
    jlong cap = (*env)->GetDirectBufferCapacity(env, buf);
    if (!dst || cap <= 0)
        return -22;
    return (jint)dbx_rx_read(&H(p)->rx, dst, (uint32_t)(cap > 0x7fffffff ? 0x7fffffff : cap), timeout_ms);
}

JNIEXPORT void JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeStats(JNIEnv *env, jclass c, jlong p,
                                                                                  jlongArray out) {
    int64_t s[DBX_S_COUNT];
    dbx_rx_stats(&H(p)->rx, s);
    (*env)->SetLongArrayRegion(env, out, 0, DBX_S_COUNT, (const jlong *)s);
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeStatCount(JNIEnv *env, jclass c) {
    return DBX_S_COUNT;
}

/* 010Q: [DBX_SEC_SLOTS, DBX_SEC_FIELDS, DBX_TOP_GAPS, DBX_GAP_FIELDS, DBX_LATE_GAP_MS] */
JNIEXPORT void JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeTimingLayout(JNIEnv *env, jclass c, jlongArray out) {
    jlong v[5] = {DBX_SEC_SLOTS, DBX_SEC_FIELDS, DBX_TOP_GAPS, DBX_GAP_FIELDS, DBX_LATE_GAP_MS};
    (*env)->SetLongArrayRegion(env, out, 0, 5, v);
}

/* 010Q: per-second delivery rows (DBX_SEC_FIELDS each) into out; returns the number of rows */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeSeconds(JNIEnv *env, jclass c, jlong p, jlongArray out) {
    jsize cap = (*env)->GetArrayLength(env, out) / DBX_SEC_FIELDS;
    uint32_t max_rows = cap < 0 ? 0u : ((uint32_t)cap < DBX_SEC_SLOTS ? (uint32_t)cap : DBX_SEC_SLOTS);
    if (max_rows == 0)
        return 0;
    int64_t *buf = malloc((size_t)max_rows * DBX_SEC_FIELDS * sizeof(int64_t));
    if (!buf)
        return -12;
    uint32_t n = dbx_rx_seconds(&H(p)->rx, buf, max_rows);
    if (n > 0)
        (*env)->SetLongArrayRegion(env, out, 0, (jsize)(n * DBX_SEC_FIELDS), (const jlong *)buf);
    free(buf);
    return (jint)n;
}

/* Phase 4F.3 Option B: explicit per-second telemetry overflow counters (DBX_SEC_OVERFLOW_FIELDS = 6) */
JNIEXPORT void JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeSecondsOverflow(JNIEnv *env, jclass c, jlong p,
                                                                                           jlongArray out) {
    if ((*env)->GetArrayLength(env, out) < DBX_SEC_OVERFLOW_FIELDS)
        return;
    int64_t buf[DBX_SEC_OVERFLOW_FIELDS];
    dbx_rx_seconds_overflow(&H(p)->rx, buf);
    (*env)->SetLongArrayRegion(env, out, 0, DBX_SEC_OVERFLOW_FIELDS, (const jlong *)buf);
}

/* 010Q: the largest callback intervals (DBX_GAP_FIELDS each, largest first); returns the number */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeTopGaps(JNIEnv *env, jclass c, jlong p, jlongArray out) {
    int64_t buf[DBX_TOP_GAPS * DBX_GAP_FIELDS];
    uint32_t n = dbx_rx_top_gaps(&H(p)->rx, buf);
    if ((jsize)(n * DBX_GAP_FIELDS) > (*env)->GetArrayLength(env, out))
        n = (uint32_t)((*env)->GetArrayLength(env, out) / DBX_GAP_FIELDS);
    (*env)->SetLongArrayRegion(env, out, 0, (jsize)(n * DBX_GAP_FIELDS), (const jlong *)buf);
    return (jint)n;
}

/* Phase 2.2: bounded late-callback events (DBX_LATE_FIELDS each); meta[0]=total_observed, meta[1]=capacity */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeLateEvents(JNIEnv *env, jclass c, jlong p,
                                                                                       jlongArray out, jlongArray meta) {
    int64_t buf[DBX_MAX_LATE_EVENTS * DBX_LATE_FIELDS];
    uint32_t total = 0;
    jsize cap = (*env)->GetArrayLength(env, out) / DBX_LATE_FIELDS;
    uint32_t max_rows = cap < DBX_MAX_LATE_EVENTS ? (uint32_t)(cap > 0 ? cap : 0) : DBX_MAX_LATE_EVENTS;
    uint32_t n = dbx_rx_late_events(&H(p)->rx, buf, max_rows, &total);
    if (n > 0)
        (*env)->SetLongArrayRegion(env, out, 0, (jsize)(n * DBX_LATE_FIELDS), (const jlong *)buf);
    jlong m[2] = {(jlong)total, (jlong)DBX_MAX_LATE_EVENTS};
    if ((*env)->GetArrayLength(env, meta) >= 2)
        (*env)->SetLongArrayRegion(env, meta, 0, 2, m);
    return (jint)n;
}

/* drop events as quadruples (at_accepted, at_delivered, bytes, t_ns); returns the number of events copied */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeEvents(JNIEnv *env, jclass c, jlong p,
                                                                                   jlongArray out) {
    dbx_drop_event ev[DBX_MAX_EVENTS];
    uint32_t n = dbx_rx_events(&H(p)->rx, ev, DBX_MAX_EVENTS);
    jsize cap = (*env)->GetArrayLength(env, out) / 4;
    if (n > (uint32_t)cap)
        n = (uint32_t)cap;
    for (uint32_t i = 0; i < n; i++) {
        jlong q[4] = {(jlong)ev[i].at_accepted, (jlong)ev[i].at_delivered, ev[i].bytes, ev[i].t_ns};
        (*env)->SetLongArrayRegion(env, out, (jsize)(4 * i), 4, q);
    }
    return (jint)n;
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeStop(JNIEnv *env, jclass c, jlong p,
                                                                                 jint timeout_ms) {
    int r = dbx_rx_stop(&H(p)->rx, timeout_ms);
    if (r != 0)
        H(p)->stop_failed = 1;
    return r;
}

/* 0 closed; -1 refused because the stream thread may still use the device (the handle is intentionally leaked) */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeClose(JNIEnv *env, jclass c, jlong p) {
    dbx_handle *h = H(p);
    if (h->stop_failed || h->rx.thread)
        return -1;
    rtlsdr_close(h->dev);
    dbx_rx_destroy(&h->rx);
    free(h);
    return 0;
}

/* M2: retune while streaming (RX-A sweep).  out[] = rc, t_request_ns, t_ack_ns, accepted_at_request,
 * accepted_at_ack, delivered_at_request, delivered_at_ack, readback_hz.  The byte positions place the retune in the
 * accepted (recorded) stream; samples the dongle had already captured are delivered after the request, so the caller
 * must treat the interval after the ack (in-flight transfers plus tuner settling) as invalid. */
JNIEXPORT jint JNICALL Java_org_deltabox_android_stream_NativeRtlSdr_nativeRetune(JNIEnv *env, jclass c, jlong p,
                                                                                   jint freq_hz, jlongArray out) {
    dbx_handle *h = H(p);
    jlong o[8];
    o[1] = h->rx.clock_ns();
    o[3] = (jlong)atomic_load(&h->rx.ring.wr);
    o[5] = (jlong)atomic_load(&h->rx.bytes_delivered);
    o[0] = rtlsdr_set_center_freq(h->dev, (uint32_t)freq_hz);
    o[2] = h->rx.clock_ns();
    o[4] = (jlong)atomic_load(&h->rx.ring.wr);
    o[6] = (jlong)atomic_load(&h->rx.bytes_delivered);
    o[7] = rtlsdr_get_center_freq(h->dev);
    (*env)->SetLongArrayRegion(env, out, 0, 8, o);
    return (jint)o[0];
}
