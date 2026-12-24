/* Delta Box Android M2.1: JNI bridge for org.deltabox.android.m21.NativeDsp (dbx_dsp.c).
 * Each engine owns fixed scratch buffers allocated once at creation; a call copies its input into them (no pinning of
 * Java arrays, no allocation per call).  Compiled into the app library and, for host tests, into a desktop JNI library. */
#include <errno.h>
#include <jni.h>
#include <stdlib.h>

#include "dbx_dsp.h"

#define MAX_CHUNK (1 << 18)        /* the largest input accepted per call */
#define MON_MAX_OUT 32             /* windows per call: enough for MAX_CHUNK with windows of >= 4 400 samples */
#define FM_MAX_OUT (1 << 16)       /* audio samples per call (FmDemod.silence callers use the same bound) */
#define OBS_FIELDS 14

typedef struct mon_h {
    dbx_mon m;
    dbx_obs obs[MON_MAX_OUT];
    uint8_t in[MAX_CHUNK];
} mon_h;

typedef struct fm_h {
    dbx_fm f;
    float out[FM_MAX_OUT];
    uint8_t in[MAX_CHUNK];
} fm_h;

#define MH(p) ((mon_h *)(intptr_t)(p))
#define FH(p) ((fm_h *)(intptr_t)(p))

JNIEXPORT jstring JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeVersion(JNIEnv *env, jclass c) {
    return (*env)->NewStringUTF(env, DBX_DSP_VERSION);
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeMaxChunk(JNIEnv *env, jclass c) { return MAX_CHUNK; }

/* 0 on failure (handles are never compared by sign: tagged pointers) */
JNIEXPORT jlong JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeMonNew(JNIEnv *env, jclass c, jint rate,
                                                                              jint window_samples, jint fft) {
    mon_h *h = malloc(sizeof(*h));
    if (!h)
        return 0;
    if (dbx_mon_init(&h->m, rate, window_samples, fft) != 0 || dbx_mon_max_out(&h->m, MAX_CHUNK) > MON_MAX_OUT) {
        free(h);
        return 0;
    }
    return (jlong)(intptr_t)h;
}

/* out: OBS_FIELDS doubles per finished window (index, from, to, power, floor, peak, peak_hz, peak_over_floor,
 * clipped_fraction, complete); returns the number of windows, or a negative errno */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeMonFeed(JNIEnv *env, jclass c, jlong p, jbyteArray data,
                                                                              jint off, jint len, jlong pos, jdoubleArray out) {
    mon_h *h = MH(p);
    if (len < 0 || len > MAX_CHUNK)
        return -EINVAL;
    if ((*env)->GetArrayLength(env, out) < dbx_mon_max_out(&h->m, len) * OBS_FIELDS)
        return -ENOSPC; /* checked before anything is consumed */
    (*env)->GetByteArrayRegion(env, data, off, len, (jbyte *)h->in);
    if ((*env)->ExceptionCheck(env))
        return -EINVAL;
    int n = dbx_mon_feed(&h->m, h->in, len, pos, h->obs, MON_MAX_OUT);
    for (int i = 0; i < n; i++) {
        const dbx_obs *o = &h->obs[i];
        jdouble v[OBS_FIELDS] = {(jdouble)o->index, (jdouble)o->from, (jdouble)o->to, o->power_dbfs, o->floor_dbfs,
                                 o->peak_dbfs, o->peak_hz, o->peak_over_floor, o->clipped_fraction, o->complete,
                                 o->center_dbfs, o->center_over_floor, o->robust_floor_dbfs, o->center_over_robust_floor};
        (*env)->SetDoubleArrayRegion(env, out, i * OBS_FIELDS, OBS_FIELDS, v);
    }
    return n;
}

/* out: observations, incomplete windows */
JNIEXPORT void JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeMonCounters(JNIEnv *env, jclass c, jlong p,
                                                                                  jlongArray out) {
    jlong v[2] = {MH(p)->m.observations, MH(p)->m.incomplete_windows};
    (*env)->SetLongArrayRegion(env, out, 0, 2, v);
}

JNIEXPORT void JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeMonFree(JNIEnv *env, jclass c, jlong p) { free(MH(p)); }

JNIEXPORT jlong JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmNew(JNIEnv *env, jclass c, jint in_rate, jint d1,
                                                                             jint d2, jdouble channel_hz,
                                                                             jdouble deviation_hz, jdouble deemphasis_us,
                                                                             jdouble audio_hz) {
    fm_h *h = malloc(sizeof(*h));
    if (!h)
        return 0;
    if (dbx_fm_init(&h->f, in_rate, d1, d2, channel_hz, deviation_hz, deemphasis_us, audio_hz) != 0 ||
        dbx_fm_max_out(&h->f, MAX_CHUNK) > FM_MAX_OUT) {
        free(h);
        return 0;
    }
    return (jlong)(intptr_t)h;
}

/* demodulates [len] bytes into out[out_off..]; returns the sample count or a negative errno */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmProcess(JNIEnv *env, jclass c, jlong p,
                                                                                jbyteArray data, jint off, jint len,
                                                                                jfloatArray out, jint out_off) {
    fm_h *h = FH(p);
    if (len < 0 || len > MAX_CHUNK || len % 2)
        return -EINVAL;
    if ((*env)->GetArrayLength(env, out) - out_off < dbx_fm_max_out(&h->f, len))
        return -ENOSPC;
    (*env)->GetByteArrayRegion(env, data, off, len, (jbyte *)h->in);
    if ((*env)->ExceptionCheck(env))
        return -EINVAL;
    int n = dbx_fm_process(&h->f, h->in, len, h->out, FM_MAX_OUT);
    if (n > 0)
        (*env)->SetFloatArrayRegion(env, out, out_off, n, h->out);
    return n;
}

JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmSilence(JNIEnv *env, jclass c, jlong p, jlong bytes,
                                                                                jfloatArray out, jint out_off, jint max_out) {
    fm_h *h = FH(p);
    jint room = (*env)->GetArrayLength(env, out) - out_off;
    if (max_out > room)
        max_out = room;
    if (max_out > FM_MAX_OUT)
        max_out = FM_MAX_OUT;
    int n = dbx_fm_silence(&h->f, bytes, h->out, max_out < 0 ? 0 : max_out);
    if (n > 0)
        (*env)->SetFloatArrayRegion(env, out, out_off, n, h->out);
    return n;
}

JNIEXPORT void JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmReset(JNIEnv *env, jclass c, jlong p) {
    dbx_fm_reset(&FH(p)->f);
}

/* out: outputs, muted outputs, audio rate, mid rate, warm-up outputs */
JNIEXPORT void JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmCounters(JNIEnv *env, jclass c, jlong p,
                                                                                 jlongArray out) {
    const dbx_fm *f = &FH(p)->f;
    jlong v[5] = {f->outputs, f->muted_outputs, f->audio_rate, f->mid_rate, f->warmup_outputs};
    (*env)->SetLongArrayRegion(env, out, 0, 5, v);
}

JNIEXPORT void JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeFmFree(JNIEnv *env, jclass c, jlong p) { free(FH(p)); }

/* M3: n monitors + FM concurrently (dbx_dsp_benchmark_n); out needs 2 * DBX_BENCH_MAX_JOBS + 2 doubles */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeBenchmarkN(JNIEnv *env, jclass c, jint rate,
                                                                                 jdouble seconds, jint chunk, jint cap_ms,
                                                                                 jint n_monitors, jint window,
                                                                                 jdoubleArray out) {
    double o[2 * DBX_BENCH_MAX_JOBS + 2] = {0};
    if ((*env)->GetArrayLength(env, out) < 2 * DBX_BENCH_MAX_JOBS + 2)
        return -EINVAL;
    int r = dbx_dsp_benchmark_n(rate, seconds, chunk, cap_ms, n_monitors, window, o);
    (*env)->SetDoubleArrayRegion(env, out, 0, 2 * DBX_BENCH_MAX_JOBS + 2, o);
    return r;
}

/* Phase 3: n monitors + m FM demodulators concurrently (dbx_dsp_benchmark_nm) */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeBenchmarkNM(JNIEnv *env, jclass c, jint rate,
                                                                                  jdouble seconds, jint chunk, jint cap_ms,
                                                                                  jint n_monitors, jint n_fm, jint window,
                                                                                  jdoubleArray out) {
    double o[2 * DBX_BENCH_MAX_JOBS + 2] = {0};
    if ((*env)->GetArrayLength(env, out) < 2 * DBX_BENCH_MAX_JOBS + 2)
        return -EINVAL;
    int r = dbx_dsp_benchmark_nm(rate, seconds, chunk, cap_ms, n_monitors, n_fm, window, o);
    (*env)->SetDoubleArrayRegion(env, out, 0, 2 * DBX_BENCH_MAX_JOBS + 2, o);
    return r;
}

/* M4: voice-activity features of [n] audio samples; out (9): n, frames, voiced_frames, rms_dbfs, voiced_fraction,
 * f0_median_hz, band_ratio, flatness, acf_peak_median.  Returns 0 or a negative errno. */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeVad(JNIEnv *env, jclass c, jfloatArray data, jint n, jint rate,
                                                                          jdoubleArray out) {
    static _Thread_local float buf[DBX_VAD_MAX_N];
    if (n < 0 || n > DBX_VAD_MAX_N || (*env)->GetArrayLength(env, data) < n || (*env)->GetArrayLength(env, out) < 9)
        return -EINVAL;
    (*env)->GetFloatArrayRegion(env, data, 0, n, buf);
    dbx_vad v;
    int r = dbx_vad_features(buf, n, rate, &v);
    if (r)
        return r;
    jdouble o[9] = {v.n, v.frames, v.voiced_frames, v.rms_dbfs, v.voiced_fraction, v.f0_median_hz, v.band_ratio, v.flatness,
                    v.acf_peak_median};
    (*env)->SetDoubleArrayRegion(env, out, 0, 9, o);
    return 0;
}

/* see dbx_dsp_benchmark; out needs 7 doubles */
JNIEXPORT jint JNICALL Java_org_deltabox_android_m21_NativeDsp_nativeBenchmark(JNIEnv *env, jclass c, jint rate,
                                                                                jdouble seconds, jint chunk, jint cap_ms,
                                                                                jdoubleArray out) {
    double o[7] = {0};
    int r = dbx_dsp_benchmark(rate, seconds, chunk, cap_ms, o);
    (*env)->SetDoubleArrayRegion(env, out, 0, 7, o);
    return r;
}
