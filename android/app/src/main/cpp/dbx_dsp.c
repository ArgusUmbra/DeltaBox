/* Delta Box Android M2.1: native RX-B power monitor and RX-A FM demodulator (see dbx_dsp.h).
 * Every function mirrors its Kotlin reference in m2/Dsp.kt; comments name the Kotlin counterpart. */
#define _GNU_SOURCE
#include "dbx_dsp.h"

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

double dbx_db(double x) { return 10 * log10(x > 1e-20 ? x : 1e-20); } /* Dsp.db */

void dbx_fft(double *re, double *im, int n) { /* Dsp.fft */
    int j = 0;
    for (int i = 1; i < n; i++) {
        int bit = n >> 1;
        while (j & bit) {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if (i < j) {
            double t = re[i];
            re[i] = re[j];
            re[j] = t;
            t = im[i];
            im[i] = im[j];
            im[j] = t;
        }
    }
    for (int len = 2; len <= n; len <<= 1) {
        double ang = -2 * M_PI / len;
        double wr = cos(ang), wi = sin(ang);
        for (int i = 0; i < n; i += len) {
            double cr = 1.0, ci = 0.0;
            for (int k = 0; k < len / 2; k++) {
                int a = i + k, b = a + len / 2;
                double xr = re[b] * cr - im[b] * ci, xi = re[b] * ci + im[b] * cr;
                re[b] = re[a] - xr;
                im[b] = im[a] - xi;
                re[a] += xr;
                im[a] += xi;
                double nr = cr * wr - ci * wi;
                ci = cr * wi + ci * wr;
                cr = nr;
            }
        }
    }
}

int dbx_low_pass(double *h, int taps, double cutoff) { /* Dsp.lowPass */
    if (taps % 2 != 1 || !(cutoff > 0 && cutoff < 0.5))
        return -EINVAL;
    int m = (taps - 1) / 2;
    for (int i = 0; i < taps; i++) {
        int n = i - m;
        double sinc = n == 0 ? 2 * cutoff : sin(2 * M_PI * cutoff * n) / (M_PI * n);
        h[i] = sinc * (0.54 - 0.46 * cos(2 * M_PI * i / (taps - 1)));
    }
    double s = 0;
    for (int i = 0; i < taps; i++)
        s += h[i];
    for (int i = 0; i < taps; i++)
        h[i] = h[i] / s;
    return 0;
}

/* ------------------------------------------------------------------ RX-B power monitor (PowerMonitor) */

int dbx_mon_init(dbx_mon *m, int rate, int window_samples, int fft) {
    if (fft <= 0 || fft > DBX_MON_MAX_FFT || (fft & (fft - 1)) || window_samples <= 0 || window_samples % fft || rate <= 0)
        return -EINVAL;
    memset(m, 0, sizeof(*m));
    m->rate = rate;
    m->window_samples = window_samples;
    m->fft = fft;
    for (int i = 0; i < fft; i++)
        m->win[i] = 0.5 - 0.5 * cos(2 * M_PI * i / fft);
    for (int i = 0; i < fft; i++)
        m->win_pow += m->win[i] * m->win[i];
    m->from = -1;
    m->expected_next = -1;
    return 0;
}

int dbx_mon_max_out(const dbx_mon *m, int len) { return len / 2 / m->window_samples + 2; }

static int cmp_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

/* Quantile-to-mean bias factor for the average of [segs] independent complex-Gaussian periodograms (chi2_{2*segs}/(2*segs))
 * at quantile q = DBX_MON_ROBUST_FLOOR_Q (0.15): exact exponential for segs == 1, Wilson-Hilferty for segs >= 2 (< 0.002 dB). */
static double gamma_q15_factor(int segs) {
    if (segs <= 1)
        return -log(1.0 - DBX_MON_ROBUST_FLOOR_Q);
    double k = 2.0 * segs;
    double c = 2.0 / (9.0 * k);
    double t = 1.0 - c - 1.0364333894937898 * sqrt(c);
    return t > 0.0 ? t * t * t : 1.0;
}

static void mon_emit(dbx_mon *m, int64_t end_pos, int complete, dbx_obs *o) { /* PowerMonitor.emitWindow */
    int n = m->fft;
    double power = dbx_db(m->p_sum / (m->n_samp > 1 ? m->n_samp : 1));
    double floor_ = NAN, peak = NAN, peak_hz = NAN;
    if (m->segs > 0) {
        for (int b = 0; b < n; b++)
            m->bins[b] = m->psd[b] / m->segs / n;
        memcpy(m->sorted, m->bins, sizeof(double) * n);
        qsort(m->sorted, n, sizeof(double), cmp_double);
        floor_ = dbx_db(m->sorted[n / 2]);
        int best = -1;
        double bv = -1.0;
        for (int b = 0; b < n; b++) {
            int shifted = (b + n / 2) % n;
            if (abs(shifted - n / 2) <= 1)
                continue; /* DC and its neighbours */
            if (m->bins[b] > bv) {
                bv = m->bins[b];
                best = b;
            }
        }
        peak = dbx_db(bv);
        int signed_bin = best >= n / 2 ? best - n : best;
        peak_hz = (double)signed_bin * m->rate / n;
    }
    o->index = m->index++;
    o->from = m->from;
    o->to = end_pos;
    o->power_dbfs = power;
    o->floor_dbfs = floor_;
    o->peak_dbfs = peak;
    o->peak_hz = peak_hz;
    o->peak_over_floor = peak - floor_;
    o->clipped_fraction = (double)m->clipped / (2.0 * (m->n_samp > 1 ? m->n_samp : 1));
    o->complete = complete;
    o->center_dbfs = NAN;
    o->center_over_floor = NAN;
    o->robust_floor_dbfs = NAN;
    o->center_over_robust_floor = NAN;
    if (m->segs > 0) { /* M4: the tuned channel, |f| <= DBX_MON_CENTER_HZ, DC and its neighbours excluded */
        double s = 0;
        int cnt = 0, in_cnt = 0;
        double inband_hz = DBX_MON_ROBUST_INBAND_FRAC * m->rate;
        for (int b = 0; b < n; b++) {
            int shifted = (b + n / 2) % n, signed_bin = shifted - n / 2;
            double f_abs = fabs((double)signed_bin * m->rate / n);
            if (abs(signed_bin) > 1 && f_abs <= inband_hz)
                m->sorted[in_cnt++] = m->bins[b];
            if (abs(signed_bin) <= 1 || f_abs > DBX_MON_CENTER_HZ)
                continue;
            s += m->bins[b];
            cnt++;
        }
        if (in_cnt > 0) {
            qsort(m->sorted, in_cnt, sizeof(double), cmp_double);
            int q_idx = (int)(DBX_MON_ROBUST_FLOOR_Q * in_cnt);
            if (q_idx >= in_cnt)
                q_idx = in_cnt - 1;
            o->robust_floor_dbfs = dbx_db(m->sorted[q_idx] / gamma_q15_factor(m->segs));
        }
        if (cnt > 0) {
            o->center_dbfs = dbx_db(s / cnt);
            o->center_over_floor = o->center_dbfs - floor_;
            if (!isnan(o->robust_floor_dbfs))
                o->center_over_robust_floor = o->center_dbfs - o->robust_floor_dbfs;
        }
    }
    if (complete)
        m->observations++;
    else
        m->incomplete_windows++;
    memset(m->psd, 0, sizeof(double) * n);
    m->fill = 0;
    m->segs = 0;
    m->n_samp = 0;
    m->p_sum = 0.0;
    m->clipped = 0;
}

int dbx_mon_feed(dbx_mon *m, const uint8_t *iq, int len, int64_t pos, dbx_obs *out, int max_out) { /* PowerMonitor.feed */
    if (len < 0 || max_out < dbx_mon_max_out(m, len))
        return -ENOSPC;
    int no = 0;
    if (m->expected_next >= 0 && pos != m->expected_next && m->n_samp > 0)
        mon_emit(m, m->expected_next, 0, &out[no++]);
    if (m->n_samp == 0)
        m->from = pos;
    int k = 0;
    int64_t p = pos;
    while (k + 1 < len) {
        int bi = iq[k], bq = iq[k + 1];
        if (bi == 0 || bi == 255)
            m->clipped++;
        if (bq == 0 || bq == 255)
            m->clipped++;
        double i = (bi - 127.5) / 127.5, q = (bq - 127.5) / 127.5;
        m->p_sum += i * i + q * q;
        m->re[m->fill] = i * m->win[m->fill];
        m->im[m->fill] = q * m->win[m->fill];
        m->fill++;
        m->n_samp++;
        k += 2;
        p += 2;
        if (m->fill == m->fft) {
            dbx_fft(m->re, m->im, m->fft);
            for (int b = 0; b < m->fft; b++)
                m->psd[b] += (m->re[b] * m->re[b] + m->im[b] * m->im[b]) / m->win_pow;
            m->fill = 0;
            m->segs++;
        }
        if (m->n_samp == m->window_samples) {
            mon_emit(m, p, 1, &out[no++]);
            m->from = p;
        }
    }
    m->expected_next = p;
    return no;
}

/* ------------------------------------------------------------------ RX-A FM demodulator (FmDemod) */

int dbx_fm_init(dbx_fm *f, int in_rate, int d1, int d2, double channel_hz, double deviation_hz, double deemphasis_us,
                double audio_hz) {
    if (in_rate <= 0 || d1 <= 0 || d2 <= 0)
        return -EINVAL;
    memset(f, 0, sizeof(*f));
    f->in_rate = in_rate;
    f->d1 = d1;
    f->d2 = d2;
    f->mid_rate = in_rate / d1;
    f->audio_rate = f->mid_rate / d2;
    double c1 = channel_hz / in_rate, c2 = audio_hz / f->mid_rate;
    if (dbx_low_pass(f->h1, DBX_FM_TAPS1, c1 < 0.45 ? c1 : 0.45) || dbx_low_pass(f->h2, DBX_FM_TAPS2, c2 < 0.45 ? c2 : 0.45))
        return -EINVAL;
    f->dc_r = exp(-2 * M_PI * 20.0 / f->mid_rate);
    f->de_a = exp(-1.0 / (f->mid_rate * deemphasis_us * 1e-6));
    f->gain = f->mid_rate / (2 * M_PI * deviation_hz);
    f->warmup_outputs = (DBX_FM_TAPS1 / d1 + DBX_FM_TAPS2) / d2 + 2;
    dbx_fm_reset(f);
    return 0;
}

void dbx_fm_reset(dbx_fm *f) {
    memset(f->xi, 0, sizeof(f->xi));
    memset(f->xq, 0, sizeof(f->xq));
    memset(f->ya, 0, sizeof(f->ya));
    f->p1 = f->p2 = f->c1 = f->c2 = 0;
    f->last_i = 1.0;
    f->last_q = 0.0;
    f->de = f->dc_x = f->dc_y = 0.0;
    f->since_reset = 0;
}

int dbx_fm_max_out(const dbx_fm *f, int len) { return len / 2 / (f->d1 * f->d2) + 2; }

/* Non-contracted IEEE-754 double polar discriminator (matches scripts/fmref.py and m2/Dsp.kt).
 * Scoped strictly to re/im before atan2 so FMA contraction (e.g., ARM64 fnmul+fmadd) cannot inject a sub-ULP signed
 * residual when im == 0 and re < 0, which otherwise flips atan2 across the +/-pi branch cut while leaving FIR/IIR
 * and monitor hot loops untouched. */
#if defined(__GNUC__) && !defined(__clang__)
__attribute__((noinline, optimize("fp-contract=off")))
#endif
static double fm_discriminator_angle(double si, double sq, double last_i, double last_q) {
#if defined(__clang__)
#pragma STDC FP_CONTRACT OFF
#endif
    double re = si * last_i + sq * last_q; /* polar discriminator: angle of z[n] * conj(z[n-1]) */
    double im = sq * last_i - si * last_q;
    return atan2(im, re);
}

int dbx_fm_process(dbx_fm *f, const uint8_t *iq, int len, float *out, int max_out) {
    if (len < 0 || len % 2 || max_out < dbx_fm_max_out(f, len))
        return -ENOSPC;
    int o = 0;
    for (int k = 0; k < len; k += 2) {
        f->xi[f->p1] = (iq[k] - 127.5) / 127.5;
        f->xq[f->p1] = (iq[k + 1] - 127.5) / 127.5;
        f->p1 = (f->p1 + 1) % DBX_FM_TAPS1;
        if (++f->c1 < f->d1)
            continue;
        f->c1 = 0;
        double si = 0.0, sq = 0.0;
        for (int t = 0; t < DBX_FM_TAPS1; t++) {
            int idx = (f->p1 + t) % DBX_FM_TAPS1;
            si += f->h1[t] * f->xi[idx];
            sq += f->h1[t] * f->xq[idx];
        }
        double fr = fm_discriminator_angle(si, sq, f->last_i, f->last_q) * f->gain;
        f->last_i = si;
        f->last_q = sq;
        f->de = (1 - f->de_a) * fr + f->de_a * f->de;
        f->dc_y = f->de - f->dc_x + f->dc_r * f->dc_y; /* DC blocker */
        f->dc_x = f->de;
        f->ya[f->p2] = f->dc_y;
        f->p2 = (f->p2 + 1) % DBX_FM_TAPS2;
        if (++f->c2 < f->d2)
            continue;
        f->c2 = 0;
        double a = 0.0;
        for (int t = 0; t < DBX_FM_TAPS2; t++)
            a += f->h2[t] * f->ya[(f->p2 + t) % DBX_FM_TAPS2];
        f->since_reset++;
        f->outputs++;
        if (f->since_reset <= f->warmup_outputs) {
            out[o++] = 0.0f;
            f->muted_outputs++;
        } else {
            out[o++] = (float)(a < -1.0 ? -1.0 : a > 1.0 ? 1.0 : a);
        }
    }
    return o;
}

int dbx_fm_silence(dbx_fm *f, int64_t bytes, float *out, int max_out) {
    int64_t in_samples = bytes / 2 + f->c1 + (int64_t)f->c2 * f->d1;
    int64_t n64 = in_samples / (f->d1 * f->d2);
    int n = n64 < max_out ? (int)n64 : max_out;
    if (n < 0)
        n = 0;
    memset(out, 0, sizeof(float) * (size_t)n);
    f->muted_outputs += n;
    f->outputs += n;
    dbx_fm_reset(f);
    return n;
}

/* ------------------------------------------------------------------ M4 voice-activity features (m4/Vad.kt reference) */

static int cmp_double_asc(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

int dbx_vad_features(const float *x, int n, int rate, dbx_vad *out) {
    static _Thread_local double y[DBX_VAD_MAX_N], re[8192], im[8192], f0s[DBX_VAD_MAX_N / 160 + 2], acfs[DBX_VAD_MAX_N / 160 + 2];
    if (n < 0 || n > DBX_VAD_MAX_N || rate <= 0 || rate % 1000 || rate / 80 >= 4096)
        return -EINVAL;
    memset(out, 0, sizeof(*out));
    out->n = n;
    if (n == 0) {
        out->rms_dbfs = dbx_db(0);
        return 0;
    }
    double mean = 0;
    for (int i = 0; i < n; i++)
        mean += x[i];
    mean /= n;
    double e = 0;
    for (int i = 0; i < n; i++) {
        y[i] = x[i] - mean;
        e += y[i] * y[i];
    }
    out->rms_dbfs = dbx_db(e / n);
    int L = rate / 50, hop = rate / 100, lmin = rate / 2000, lmax = rate / 80, vlo = rate / 400, vhi = rate / 80;
    int nv = 0, nf = n >= L ? (n - L) / hop + 1 : 0;
    for (int f = 0; f < nf; f++) {
        const double *w = y + f * hop;
        double fe = 0;
        int zc = 0;
        for (int i = 0; i < L; i++) {
            fe += w[i] * w[i];
            if (i > 0 && ((w[i] >= 0) != (w[i - 1] >= 0)))
                zc++;
        }
        double edb = dbx_db(fe / L), zcr = (double)zc / (L - 1);
        static _Thread_local double rs[4096]; /* lags up to rate / 80: 400 at 32 kHz */
        int top = lmax < L - 1 ? lmax : L - 1;
        double mx = -2;
        for (int l = lmin; l <= top; l++) {
            double c = 0, a = 0, b = 0;
            for (int i = 0; i + l < L; i++) {
                c += w[i] * w[i + l];
                a += w[i] * w[i];
                b += w[i + l] * w[i + l];
            }
            rs[l] = (a > 0 && b > 0) ? c / sqrt(a * b) : 0;
            if (rs[l] > mx)
                mx = rs[l];
        }
        /* the FIRST local peak within 90 % of the maximum: the period, not a multiple of it (octave errors) */
        int best = -1;
        double bv = -2;
        for (int l = lmin; l <= top; l++)
            if (rs[l] >= 0.9 * mx && (l == lmin || rs[l] >= rs[l - 1]) && (l == top || rs[l] >= rs[l + 1])) {
                best = l;
                bv = rs[l];
                break;
            }
        if (edb > -50.0 && zcr <= 0.2 && bv >= 0.55 && best >= vlo && best <= vhi) {
            f0s[nv] = (double)rate / best;
            acfs[nv] = bv;
            nv++;
        }
    }
    out->frames = nf;
    out->voiced_frames = nv;
    out->voiced_fraction = nf > 0 ? (double)nv / nf : 0;
    if (nv > 0) {
        qsort(f0s, nv, sizeof(double), cmp_double_asc);
        qsort(acfs, nv, sizeof(double), cmp_double_asc);
        out->f0_median_hz = f0s[(nv - 1) / 2];
        out->acf_peak_median = acfs[(nv - 1) / 2];
    }
    int N = 1;
    while (N < n && N < 8192)
        N <<= 1;
    int m = n < N ? n : N;
    for (int i = 0; i < N; i++) {
        re[i] = i < m ? y[i] * (0.5 - 0.5 * cos(2 * M_PI * i / (m > 1 ? m - 1 : 1))) : 0.0;
        im[i] = 0.0;
    }
    dbx_fft(re, im, N);
    double band = 0, total = 0, lsum = 0;
    int nb = 0;
    for (int k = 1; k < N / 2; k++) {
        double hz = (double)k * rate / N, p = re[k] * re[k] + im[k] * im[k];
        if (hz >= 50 && hz <= 8000)
            total += p;
        if (hz >= 300 && hz <= 3400) {
            band += p;
            lsum += log(p + 1e-20);
            nb++;
        }
    }
    out->band_ratio = total > 0 ? band / total : 0;
    out->flatness = (nb > 0 && band > 0) ? exp(lsum / nb) / (band / nb) : 0;
    return 0;
}

/* ------------------------------------------------------------------ device-side throughput benchmark */

#define BENCH_SIGNAL_BYTES (1 << 18)

typedef struct bench_job {
    int rate, chunk, cap_ms, which, window; /* which: 0 monitor, 1 FM */
    double seconds;
    const uint8_t *signal;
    double factor, wall_ms;
    int completed, rc;
} bench_job;

static int64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static void *bench_run(void *arg) {
    bench_job *j = arg;
    int64_t total = (int64_t)(2.0 * j->rate * j->seconds), done = 0;
    int64_t t0 = mono_ns(), cap = (int64_t)j->cap_ms * 1000000LL;
    dbx_mon *m = NULL;
    dbx_fm *f = NULL;
    dbx_obs obs[64];
    float *audio = NULL;
    if (j->which == 0) {
        m = malloc(sizeof(*m));
        j->rc = m ? dbx_mon_init(m, j->rate, j->window, 1024) : -ENOMEM;
    } else {
        f = malloc(sizeof(*f));
        j->rc = f ? dbx_fm_init(f, j->rate, 4, 8, 100000.0, 75000.0, 75.0, 15000.0) : -ENOMEM;
        audio = j->rc == 0 ? malloc(sizeof(float) * (size_t)dbx_fm_max_out(f, j->chunk)) : NULL;
        if (j->rc == 0 && !audio)
            j->rc = -ENOMEM;
    }
    while (j->rc == 0 && done < total) {
        int n = (int)(total - done < j->chunk ? total - done : j->chunk);
        n &= ~1;
        if (n <= 0)
            break;
        const uint8_t *src = j->signal + (done % BENCH_SIGNAL_BYTES);
        int r = j->which == 0 ? (dbx_mon_max_out(m, n) > 64 ? -ENOSPC : dbx_mon_feed(m, src, n, done, obs, 64))
                              : dbx_fm_process(f, src, n, audio, dbx_fm_max_out(f, n));
        if (r < 0)
            j->rc = r;
        done += n;
        if (mono_ns() - t0 > cap)
            break;
    }
    int64_t el = mono_ns() - t0;
    j->wall_ms = el / 1e6;
    j->completed = j->rc == 0 && done >= total;
    j->factor = el > 0 ? (done / (2.0 * j->rate)) / (el / 1e9) : 0;
    free(m);
    free(f);
    free(audio);
    return NULL;
}

int dbx_dsp_benchmark(int rate, double seconds, int chunk, int cap_ms, double out[7]) {
    double o[2 * DBX_BENCH_MAX_JOBS + 2] = {0};
    if (rate <= 0 || rate % 10)
        return -EINVAL;
    int r = dbx_dsp_benchmark_n(rate, seconds, chunk, cap_ms, 1, rate / 10, o);
    out[0] = o[0];                          /* monitor */
    out[1] = o[1];                          /* FM */
    out[2] = o[DBX_BENCH_MAX_JOBS];
    out[3] = o[DBX_BENCH_MAX_JOBS + 1];
    out[4] = out[5] = o[2 * DBX_BENCH_MAX_JOBS];
    out[6] = o[2 * DBX_BENCH_MAX_JOBS + 1];
    return r;
}

int dbx_dsp_benchmark_nm(int rate, double seconds, int chunk, int cap_ms, int n_monitors, int n_fm, int window,
                         double out[2 * DBX_BENCH_MAX_JOBS + 2]) {
    if (rate <= 0 || seconds <= 0 || seconds > 10 || chunk < 2 || chunk > BENCH_SIGNAL_BYTES || cap_ms <= 0 ||
        n_monitors < 1 || n_fm < 1 || n_monitors + n_fm > DBX_BENCH_MAX_JOBS || window <= 0 || window % 1024)
        return -EINVAL;
    uint8_t *sig = malloc(2 * BENCH_SIGNAL_BYTES); /* doubled so any chunk starting inside the first half is contiguous */
    if (!sig)
        return -ENOMEM;
    double ph = 0;
    uint32_t lcg = 12345;
    for (int i = 0; i < BENCH_SIGNAL_BYTES; i++) { /* FM tone (1 kHz, 50 kHz deviation, +40 kHz offset) plus noise */
        double fr = 40000.0 + 50000.0 * sin(2 * M_PI * 1000.0 * i / rate);
        ph += 2 * M_PI * fr / rate;
        lcg = lcg * 1664525u + 1013904223u;
        double noise = ((lcg >> 24) - 127.5) / 127.5 * 0.05;
        sig[2 * i] = (uint8_t)fmin(255, fmax(0, 127.5 + 127.5 * (0.5 * cos(ph) + noise)));
        sig[2 * i + 1] = (uint8_t)fmin(255, fmax(0, 127.5 + 127.5 * (0.5 * sin(ph) - noise)));
    }
    int n = n_monitors + n_fm, all_started = 1, rc = 0, all_completed = 1;
    bench_job jobs[DBX_BENCH_MAX_JOBS];
    pthread_t th[DBX_BENCH_MAX_JOBS];
    int started[DBX_BENCH_MAX_JOBS] = {0};
    for (int w = 0; w < n; w++) {
        jobs[w] = (bench_job){.rate = rate, .chunk = chunk & ~1, .cap_ms = cap_ms, .which = (w >= n_monitors), .window = window,
                              .seconds = seconds, .signal = sig};
        started[w] = pthread_create(&th[w], NULL, bench_run, &jobs[w]) == 0;
        if (!started[w])
            bench_run(&jobs[w]); /* no thread: measured alone (reported as -EAGAIN: not concurrent) */
    }
    for (int w = 0; w < n; w++)
        if (started[w])
            pthread_join(th[w], NULL);
    free(sig);
    for (int w = 0; w < DBX_BENCH_MAX_JOBS; w++) {
        out[w] = w < n ? jobs[w].factor : 0;
        out[DBX_BENCH_MAX_JOBS + w] = w < n ? jobs[w].wall_ms : 0;
    }
    for (int w = 0; w < n; w++) {
        all_started &= started[w];
        all_completed &= jobs[w].completed;
        if (!rc)
            rc = jobs[w].rc;
    }
    out[2 * DBX_BENCH_MAX_JOBS] = all_completed;
    out[2 * DBX_BENCH_MAX_JOBS + 1] = seconds;
    return rc ? rc : all_started ? 0 : -EAGAIN;
}

int dbx_dsp_benchmark_n(int rate, double seconds, int chunk, int cap_ms, int n_monitors, int window,
                        double out[2 * DBX_BENCH_MAX_JOBS + 2]) {
    return dbx_dsp_benchmark_nm(rate, seconds, chunk, cap_ms, n_monitors, 1, window, out);
}
