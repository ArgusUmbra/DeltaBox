/* Delta Box Android M2.1: JNI bridge for org.deltabox.android.m21.NativeM21 -- the session clock and the
 * instrumented retune.
 * SPDX-License-Identifier: GPL-2.0-or-later
 * (links Osmocom librtlsdr) */
#include <jni.h>
#include <time.h>

#include "dbx_handle.h"

/* the clock of every native timestamp (stream callbacks, retune request/ack, control transfers): M2.1 uses it for
 * everything, including the planned slot times */
JNIEXPORT jlong JNICALL Java_org_deltabox_android_m21_NativeM21_nativeClockNs(JNIEnv *env, jclass c) {
    return dbx_clock_boottime_ns();
}

JNIEXPORT jstring JNICALL Java_org_deltabox_android_m21_NativeM21_nativeClockDomain(JNIEnv *env, jclass c) {
#ifdef CLOCK_BOOTTIME
    return (*env)->NewStringUTF(env, "CLOCK_BOOTTIME");
#else
    return (*env)->NewStringUTF(env, "CLOCK_MONOTONIC");
#endif
}

#define RETUNE_FIELDS (8 + 5 + DBX_CTRL_BUCKETS + 6 + DBX_TUNER_STATE_FIELDS)

/* as nativeRetune (M2), plus the control-transfer summary of this retune.  out[] = rc, t_request_ns, t_ack_ns,
 * accepted_at_request, accepted_at_ack, delivered_at_request, delivered_at_ack, readback_hz, ctrl_count, ctrl_errors,
 * ctrl_sum_ns, ctrl_min_ns, ctrl_max_ns, ctrl_hist[DBX_CTRL_BUCKETS], then (010V) pll_checks, pll_first, pll_final,
 * pll_raw_first, pll_raw_final, pll_read_errors, then (010W) st_reads, st_raw[5], st_read_errors, pllw_writes,
 * pllw_raw[7], pllw_errors, vco_retry_writes, vco_retry_raw (rtlsdr_sysdev.h).  The probe covers exactly the
 * rtlsdr_set_center_freq call, between the request and ack timestamps. */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeM21_nativeRetuneInstrumented(JNIEnv *env, jclass c, jlong p,
                                                                                       jint freq_hz, jlongArray out) {
    dbx_handle *h = H(p);
    jlong o[RETUNE_FIELDS];
    dbx_ctrl_probe probe;
    o[3] = (jlong)atomic_load(&h->rx.ring.wr);
    o[5] = (jlong)atomic_load(&h->rx.bytes_delivered);
    dbx_ctrl_probe_begin(&probe);
    o[1] = h->rx.clock_ns();
    o[0] = rtlsdr_set_center_freq(h->dev, (uint32_t)freq_hz);
    o[2] = h->rx.clock_ns();
    dbx_ctrl_probe_end();
    o[4] = (jlong)atomic_load(&h->rx.ring.wr);
    o[6] = (jlong)atomic_load(&h->rx.bytes_delivered);
    o[7] = rtlsdr_get_center_freq(h->dev);
    o[8] = probe.count;
    o[9] = probe.errors;
    o[10] = probe.sum_ns;
    o[11] = probe.min_ns;
    o[12] = probe.max_ns;
    /* First retune finishing at or after each observed trigger. Times allow
       offline rejection of unrelated transfers. Never infer causality here. */
    dbx_trace *trace = &h->rx.trace;
    uint32_t late = atomic_load_explicit(&h->rx.n_late_events, memory_order_relaxed);
    uint32_t i = atomic_load_explicit(&trace->published, memory_order_relaxed);
    for (; i < late && i < DBX_MAX_LATE_EVENTS; ++i) {
        int64_t *v = trace->control[i];
        v[0] = o[1]; v[1] = o[2]; v[2] = freq_hz; v[3] = probe.count;
        v[4] = probe.longest_start; v[5] = probe.max_ns; v[6] = probe.longest_ordinal;
        v[7] = probe.longest_direction; v[8] = probe.longest_rc;
        atomic_store_explicit(&trace->published, i+1, memory_order_release);
    }
    for (int i = 0; i < DBX_CTRL_BUCKETS; i++)
        o[13 + i] = probe.hist[i];
    int k = 13 + DBX_CTRL_BUCKETS;
    o[k++] = probe.pll_checks;
    o[k++] = probe.pll_first;
    o[k++] = probe.pll_final;
    o[k++] = probe.pll_raw_first;
    o[k++] = probe.pll_raw_final;
    o[k++] = probe.pll_read_errors;
    o[k++] = probe.st_reads;                                    /* 010W: the tuner-state part (rtlsdr_sysdev.h) */
    for (int i = 0; i < DBX_TUNER_STATUS_LEN; i++)
        o[k++] = probe.st_raw[i];
    o[k++] = probe.st_read_errors;
    o[k++] = probe.pllw_writes;
    for (int i = 0; i < DBX_TUNER_PLL_WRITE_LEN - 1; i++)
        o[k++] = probe.pllw_raw[i];
    o[k++] = probe.pllw_errors;
    o[k++] = probe.vco_retry_writes;
    o[k++] = probe.vco_retry_raw;
    if ((*env)->GetArrayLength(env, out) < RETUNE_FIELDS)
        return -22;
    (*env)->SetLongArrayRegion(env, out, 0, RETUNE_FIELDS, o);
    return (jint)o[0];
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeM21_nativeRetuneFields(JNIEnv *env, jclass c) {
    return RETUNE_FIELDS;
}
