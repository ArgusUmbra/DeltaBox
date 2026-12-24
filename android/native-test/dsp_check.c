/* Delta Box Android M2.1: native DSP checks (host and device builds; dbx_dsp.c only, no USB).
 *
 *   dsp_check                       properties, buffer guards, benchmark smoke test
 *   dsp_check <fixture dir>         + numerical equivalence with the Kotlin reference outputs in the fixture
 *   dsp_check --bench <seconds>     device-side throughput only (monitor and FM concurrently), printed as JSON
 *
 * Equivalence tolerances (predeclared, docs/M21_DSP_EQUIVALENCE.md): window index/from/to/complete, peak bin and
 * clipped fraction exact; power, noise floor, peak and peak-over-floor within 1e-9 dB; FM sample counts exact and
 * every audio sample within 1e-6 (float output). */
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "dbx_dsp.h"

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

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

#define TOL_DB 1e-9
#define TOL_AUDIO 1e-6

static uint8_t *fm_iq(double seconds, int rate, double offset_hz, double tone_hz, double dev_hz, double amp, int *len) {
    int n = (int)(seconds * rate);
    uint8_t *o = malloc(2 * (size_t)n);
    double ph = 0;
    for (int i = 0; i < n; i++) {
        double f = offset_hz + dev_hz * sin(2 * M_PI * tone_hz * i / rate);
        ph += 2 * M_PI * f / rate;
        double a = 127.5 + 127.5 * amp * cos(ph), b = 127.5 + 127.5 * amp * sin(ph);
        o[2 * i] = (uint8_t)(a < 0 ? 0 : a > 255 ? 255 : (int)a);
        o[2 * i + 1] = (uint8_t)(b < 0 ? 0 : b > 255 ? 255 : (int)b);
    }
    *len = 2 * n;
    return o;
}

static void properties(void) {
    static dbx_mon m;
    static dbx_obs obs[16];
    int len;
    /* a pure tone at +125 kHz, amplitude 0.5 (as the Kotlin PowerMonitor test) */
    uint8_t *iq = fm_iq(0.2, 1024000, 125000.0, 1000.0, 0.0, 0.5, &len);
    CHECK(dbx_mon_init(&m, 1024000, 102400, 1024) == 0, "mon init");
    int n = dbx_mon_feed(&m, iq, len, 0, obs, 16);
    CHECK(n == 2, "two windows, got %d", n);
    CHECK(obs[0].complete && obs[0].from == 0 && obs[0].to == 204800, "window 0 geometry");
    CHECK(fabs(obs[0].power_dbfs - 20 * log10(0.5)) < 0.3, "power %f", obs[0].power_dbfs);
    CHECK(fabs(obs[0].peak_hz - 125000.0) <= 1024000 / 1024.0, "peak %f", obs[0].peak_hz);
    CHECK(obs[0].peak_over_floor > 30, "peak over floor %f", obs[0].peak_over_floor);
    CHECK(obs[0].clipped_fraction == 0.0, "no clipping");
    free(iq);
    /* a gap ends the window as incomplete; nothing is interpolated */
    CHECK(dbx_mon_init(&m, 1024000, 2048, 1024) == 0, "mon init small");
    iq = fm_iq(0.002, 1024000, 10000.0, 1000.0, 0.0, 0.6, &len);
    CHECK(dbx_mon_feed(&m, iq, 2000, 0, obs, 16) == 0, "first part");
    n = dbx_mon_feed(&m, iq, 2000, 10000, obs, 16);
    CHECK(n == 1 && !obs[0].complete && obs[0].to == 2000, "incomplete window at the gap (n %d)", n);
    CHECK(m.incomplete_windows == 1 && m.observations == 0, "counters");
    /* bounded output: too small an output array is refused, nothing consumed */
    CHECK(dbx_mon_feed(&m, iq, 2000, 12000, obs, 1) == -ENOSPC, "ENOSPC monitor");
    CHECK(m.incomplete_windows == 1, "unchanged after refusal");
    free(iq);
    CHECK(dbx_mon_init(&m, 1024000, 1000, 1024) == -EINVAL, "window not a multiple of the FFT");
    CHECK(dbx_mon_init(&m, 1024000, 8192, 8192) == -EINVAL, "FFT larger than the fixed buffers");

    /* FM: a 1 kHz tone at 75 kHz deviation is recovered near full scale (as the Kotlin FmDemod test) */
    static dbx_fm f;
    CHECK(dbx_fm_init(&f, 1024000, 4, 8, 100000.0, 75000.0, 75.0, 15000.0) == 0, "fm init");
    CHECK(f.mid_rate == 256000 && f.audio_rate == 32000, "rates");
    iq = fm_iq(0.5, 1024000, 0.0, 1000.0, 75000.0, 0.6, &len);
    int cap = dbx_fm_max_out(&f, len);
    float *out = malloc(sizeof(float) * (size_t)cap);
    n = dbx_fm_process(&f, iq, len, out, cap);
    CHECK(n == len / 2 / 32, "audio count %d", n);
    double c = 0, s = 0;
    int from = n / 4, cnt = 8000;
    for (int i = 0; i < cnt; i++) {
        c += out[from + i] * cos(2 * M_PI * 1000.0 * i / 32000);
        s += out[from + i] * sin(2 * M_PI * 1000.0 * i / 32000);
    }
    double a1k = 2 * sqrt(c * c + s * s) / cnt;
    CHECK(a1k > 0.75 && a1k < 1.0, "1 kHz amplitude %f", a1k);
    CHECK(f.muted_outputs == f.warmup_outputs, "warm-up muted");
    CHECK(dbx_fm_process(&f, iq, len, out, 3) == -ENOSPC, "ENOSPC fm");
    CHECK(dbx_fm_process(&f, iq, 3, out, cap) == -ENOSPC, "odd length refused");
    int64_t muted0 = f.muted_outputs;
    n = dbx_fm_silence(&f, 2LL * 32 * 1000, out, cap);
    CHECK(n == 1000 && f.muted_outputs == muted0 + 1000, "silence count %d", n);
    free(out);
    free(iq);

    /* Phase 4B.2: deterministic polar-discriminator branch-cut regression (slot-38 (127,127) and quiet antiparallel IQ) */
    const uint8_t pats[3][2] = {{127, 127}, {128, 128}, {127, 128}};
    const int want_i16_10[3] = {194, 322, 386};
    const double want_f32_10[3] = {0.00592226394, 0.00982068209, 0.0117698912};
    uint8_t qiq[1280];
    float qout[32];
    for (int p = 0; p < 3; p++) {
        for (int i = 0; i < 640; i++) {
            qiq[2 * i] = pats[p][0];
            qiq[2 * i + 1] = pats[p][1];
        }
        CHECK(dbx_fm_init(&f, 1024000, 4, 8, 100000.0, 75000.0, 75.0, 15000.0) == 0, "branch-cut fm init %d", p);
        int qn = dbx_fm_process(&f, qiq, (int)sizeof(qiq), qout, 32);
        CHECK(qn == 20, "branch-cut sample count %d (got %d)", p, qn);
        int warmup_zero = 1;
        for (int i = 0; i < f.warmup_outputs; i++)
            if (qout[i] != 0.0f)
                warmup_zero = 0;
        CHECK(warmup_zero, "branch-cut warmup exact zero %d", p);
        int got_i16 = (int)llround((double)qout[10] * 32767.0);
        CHECK(got_i16 == want_i16_10[p] && fabs((double)qout[10] - want_f32_10[p]) < TOL_AUDIO,
              "branch-cut pat (%u,%u) sample[10]: got i16=%d f32=%.9g, want i16=%d f32=%.9g",
              pats[p][0], pats[p][1], got_i16, (double)qout[10], want_i16_10[p], want_f32_10[p]);
    }
    /* Signed zero and near-zero nonzero imaginary values across the negative real axis */
    double neg_re = -5.0e-9;
    CHECK(fabs(atan2(+0.0, neg_re) - M_PI) < 1e-12, "atan2(+0.0, -re) == +pi");
    CHECK(fabs(atan2(-0.0, neg_re) + M_PI) < 1e-12, "atan2(-0.0, -re) == -pi");
    CHECK(fabs(atan2(+1e-18, neg_re) - (M_PI - 2.0e-10)) < 1e-12, "atan2(+1e-18, -re) near +pi");
    CHECK(fabs(atan2(-1e-18, neg_re) - (-M_PI + 2.0e-10)) < 1e-12, "atan2(-1e-18, -re) near -pi");
}

/* ------------------------------------------------------------------ equivalence with the Kotlin references */

static uint8_t *read_all(const char *path, long *size) {
    FILE *fp = fopen(path, "rb");
    if (!fp)
        return NULL;
    fseek(fp, 0, SEEK_END);
    *size = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    uint8_t *b = malloc((size_t)*size + 1);
    if (fread(b, 1, (size_t)*size, fp) != (size_t)*size) {
        free(b);
        b = NULL;
    }
    fclose(fp);
    return b;
}

static double dmax(double a, double b) { return a > b ? a : b; }

static int same_or_both_nan(double a, double b, double tol, double *maxd) {
    if (isnan(a) || isnan(b))
        return isnan(a) && isnan(b);
    *maxd = dmax(*maxd, fabs(a - b));
    return fabs(a - b) <= tol;
}

static void equivalence(const char *dir) {
    char p[1024];
    long iq_n = 0, fm_n = 0;
    snprintf(p, sizeof p, "%s/iq.u8", dir);
    uint8_t *iq = read_all(p, &iq_n);
    snprintf(p, sizeof p, "%s/fm_ref.f32", dir);
    float *fm_ref = (float *)read_all(p, &fm_n);
    snprintf(p, sizeof p, "%s/ops.txt", dir);
    FILE *ops = fopen(p, "r");
    snprintf(p, sizeof p, "%s/mon_ref.txt", dir);
    FILE *mref = fopen(p, "r");
    CHECK(iq && fm_ref && ops && mref, "fixture files present in %s", dir);
    if (!(iq && fm_ref && ops && mref))
        return;
    static dbx_mon m;
    static dbx_fm f;
    static dbx_obs obs[16];
    static float out[1 << 17];
    char op[8];
    long mon_windows = 0, fm_samples = 0, fm_pos = 0;
    double max_db = 0, max_audio = 0;
    int mismatches = 0;
    while (fscanf(ops, "%7s", op) == 1) {
        if (!strcmp(op, "CFG")) {
            int rate, win, fft;
            if (fscanf(ops, "%d %d %d", &rate, &win, &fft) != 3)
                break;
            CHECK(dbx_mon_init(&m, rate, win, fft) == 0, "fixture monitor geometry");
            CHECK(dbx_fm_init(&f, rate, 4, 8, 100000.0, 75000.0, 75.0, 15000.0) == 0, "fixture fm");
        } else if (!strcmp(op, "MON")) {
            long off, len, pos;
            if (fscanf(ops, "%ld %ld %ld", &off, &len, &pos) != 3)
                break;
            int n = dbx_mon_feed(&m, iq + off, (int)len, pos, obs, 16);
            for (int i = 0; i < n; i++) {
                double r[10];
                if (fscanf(mref, "%lf %lf %lf %lf %lf %lf %lf %lf %lf %lf", &r[0], &r[1], &r[2], &r[3], &r[4], &r[5], &r[6],
                           &r[7], &r[8], &r[9]) != 10) {
                    CHECK(0, "monitor reference has fewer windows than native (%ld)", mon_windows);
                    mismatches++;
                    break;
                }
                const dbx_obs *o = &obs[i];
                int ok = o->index == (int64_t)r[0] && o->from == (int64_t)r[1] && o->to == (int64_t)r[2] &&
                         o->complete == (r[9] != 0) && same_or_both_nan(o->peak_hz, r[6], 0.0, &(double){0}) &&
                         same_or_both_nan(o->clipped_fraction, r[8], 0.0, &(double){0}) &&
                         same_or_both_nan(o->power_dbfs, r[3], TOL_DB, &max_db) &&
                         same_or_both_nan(o->floor_dbfs, r[4], TOL_DB, &max_db) &&
                         same_or_both_nan(o->peak_dbfs, r[5], TOL_DB, &max_db) &&
                         same_or_both_nan(o->peak_over_floor, r[7], TOL_DB, &max_db);
                if (!ok && mismatches++ < 5)
                    printf("  window %ld differs: native (%lld %lld %lld %.17g %.17g %.17g %.17g %d) ref (%.0f %.0f %.0f %.17g %.17g %.17g %.17g %.0f)\n",
                           mon_windows, (long long)o->index, (long long)o->from, (long long)o->to, o->power_dbfs, o->floor_dbfs,
                           o->peak_dbfs, o->peak_hz, o->complete, r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[9]);
                mon_windows++;
            }
        } else if (!strcmp(op, "FMP") || !strcmp(op, "FMS")) {
            long a, b = 0;
            int n;
            if (!strcmp(op, "FMP")) {
                if (fscanf(ops, "%ld %ld", &a, &b) != 2)
                    break;
                n = dbx_fm_process(&f, iq + a, (int)b, out, (int)(sizeof out / sizeof out[0]));
            } else {
                if (fscanf(ops, "%ld", &a) != 1)
                    break;
                n = dbx_fm_silence(&f, a, out, 1 << 16);
            }
            long want;
            if (fscanf(ops, "%ld", &want) != 1)
                break;
            if (n != want && mismatches++ < 5)
                printf("  FM op %s produced %d samples, reference %ld\n", op, n, want);
            for (int i = 0; i < n && fm_pos + i < fm_n / 4; i++) {
                double d = fabs((double)out[i] - fm_ref[fm_pos + i]);
                max_audio = dmax(max_audio, d);
                if (d > TOL_AUDIO && mismatches++ < 5)
                    printf("  audio sample %ld differs by %g\n", fm_pos + i, d);
            }
            fm_pos += want;
            fm_samples += n;
        } else if (!strcmp(op, "FMR")) {
            dbx_fm_reset(&f);
        } else if (!strcmp(op, "END")) {
            long obsN, inc, outN, mutedN;
            if (fscanf(ops, "%ld %ld %ld %ld", &obsN, &inc, &outN, &mutedN) == 4) {
                CHECK(m.observations == obsN && m.incomplete_windows == inc, "monitor counters %lld/%lld vs %ld/%ld",
                      (long long)m.observations, (long long)m.incomplete_windows, obsN, inc);
                CHECK(f.outputs == outN && f.muted_outputs == mutedN, "fm counters %lld/%lld vs %ld/%ld",
                      (long long)f.outputs, (long long)f.muted_outputs, outN, mutedN);
            }
        }
    }
    double extra;
    CHECK(fscanf(mref, "%lf", &extra) != 1, "monitor reference has more windows than native (%ld)", mon_windows);
    CHECK(fm_pos * 4 == fm_n, "fm reference length %ld samples vs ops %ld", fm_n / 4, fm_pos);
    CHECK(mismatches == 0, "%d mismatch(es)", mismatches);
    printf("equivalence: %ld monitor windows, %ld FM samples; max |d| dB %.3g (tol %.0e), audio %.3g (tol %.0e)\n", mon_windows,
           fm_samples, max_db, TOL_DB, max_audio, TOL_AUDIO);
    fclose(ops);
    fclose(mref);
    free(iq);
    free(fm_ref);
}

static void bench_print(double seconds) {
    double o[7];
    int rc = dbx_dsp_benchmark(1024000, seconds, 32768, 3000 + (int)(seconds * 1000), o);
    printf("{\"rc\": %d, \"monitor_x_realtime\": %.3f, \"fm_x_realtime\": %.3f, \"monitor_wall_ms\": %.1f, \"fm_wall_ms\": %.1f, "
           "\"monitor_completed\": %d, \"fm_completed\": %d, \"input_seconds\": %.2f, \"concurrent\": true}\n",
           rc, o[0], o[1], o[2], o[3], (int)o[4], (int)o[5], o[6]);
}

static void bench2_print(double seconds) {
    double o[2 * DBX_BENCH_MAX_JOBS + 2];
    int rc = dbx_dsp_benchmark_n(1024000, seconds, 32768, 3000 + (int)(seconds * 1000), 2, 10240, o);
    printf("{\"rc\": %d, \"monitor_A_x_realtime\": %.3f, \"monitor_B_x_realtime\": %.3f, \"fm_x_realtime\": %.3f, "
           "\"wall_ms\": [%.1f, %.1f, %.1f], \"all_completed\": %d, \"input_seconds\": %.2f, \"concurrent\": true, "
           "\"monitor_block_samples\": 10240}\n", rc, o[0], o[1], o[2], o[DBX_BENCH_MAX_JOBS], o[DBX_BENCH_MAX_JOBS + 1],
           o[DBX_BENCH_MAX_JOBS + 2], (int)o[2 * DBX_BENCH_MAX_JOBS], o[2 * DBX_BENCH_MAX_JOBS + 1]);
}

int main(int argc, char **argv) {
    if (argc == 3 && !strcmp(argv[1], "--bench")) {
        bench_print(atof(argv[2]));
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "--bench2")) {
        bench2_print(atof(argv[2]));
        return 0;
    }
    properties();
    double o[7];
    CHECK(dbx_dsp_benchmark(1024000, 0.2, 32768, 5000, o) == 0 && o[4] == 1 && o[5] == 1 && o[0] > 0 && o[1] > 0,
          "benchmark smoke (rc, completed %g %g)", o[4], o[5]);
    CHECK(dbx_dsp_benchmark(1024000, 5.0, 32768, 1, o) == 0 && o[4] == 0 && o[5] == 0, "benchmark stops at its time cap");
    CHECK(dbx_dsp_benchmark(1024000, 20.0, 32768, 1000, o) == -EINVAL, "benchmark input bounded");
    double o2[2 * DBX_BENCH_MAX_JOBS + 2];
    CHECK(dbx_dsp_benchmark_n(1024000, 0.2, 32768, 5000, 2, 10240, o2) == 0 && o2[2 * DBX_BENCH_MAX_JOBS] == 1 && o2[0] > 0 && o2[1] > 0 &&
          o2[2] > 0 && o2[3] == 0, "dual benchmark: two monitors + FM, all completed");
    CHECK(dbx_dsp_benchmark_n(1024000, 0.2, 32768, 5000, 4, 10240, o2) == -EINVAL, "at most 3 monitors");
    CHECK(dbx_dsp_benchmark_n(1024000, 0.2, 32768, 5000, 2, 1000, o2) == -EINVAL, "window must be a multiple of the FFT");
    if (argc == 2)
        equivalence(argv[1]);
    printf("dsp_check: %d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
