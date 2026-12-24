/* Delta Box Android M2.1: native RX-B power monitor and RX-A FM demodulator.
 *
 * Operation-for-operation ports of the Kotlin references org.deltabox.android.m2.PowerMonitor and FmDemod (Dsp.kt):
 * the same definitions, constants, filter designs, operation order and window/gap rules, in double precision, so
 * that outputs agree within the predeclared tolerances (docs/M21_DSP_EQUIVALENCE.md).  Fixed-size state only: every
 * buffer is allocated once at creation; feeding never allocates. */
#ifndef DBX_DSP_H
#define DBX_DSP_H

#include <stdint.h>

#define DBX_DSP_VERSION "dbx_dsp/1"
#define DBX_MON_MAX_FFT 4096
#define DBX_FM_TAPS1 31
#define DBX_FM_TAPS2 63

/* one RX-B observation window (times are added by the caller from the position) */
typedef struct dbx_obs {
    int64_t index, from, to;
    double power_dbfs, floor_dbfs, peak_dbfs, peak_hz, peak_over_floor, clipped_fraction;
    int complete;
    /* M4: mean bin power of the tuned channel (|f| <= DBX_MON_CENTER_HZ, DC and its neighbours excluded) and its
     * height over the median-bin floor of the window; NAN when the window had no FFT segment */
    double center_dbfs, center_over_floor;
    /* BES v2 (additive): bias-corrected 15th-percentile in-band floor (|f| <= 0.40 * rate, DC +-1 bin excluded)
     * and tuned-channel height over it; immune to crowded-band median inflation up to ~85 % span occupancy */
    double robust_floor_dbfs, center_over_robust_floor;
} dbx_obs;

#define DBX_MON_CENTER_HZ 100000.0
#define DBX_MON_ROBUST_FLOOR_Q 0.15
#define DBX_MON_ROBUST_INBAND_FRAC 0.40

typedef struct dbx_mon {
    int rate, window_samples, fft;
    double win[DBX_MON_MAX_FFT], re[DBX_MON_MAX_FFT], im[DBX_MON_MAX_FFT], psd[DBX_MON_MAX_FFT];
    double bins[DBX_MON_MAX_FFT], sorted[DBX_MON_MAX_FFT];
    double win_pow, p_sum;
    int fill, segs, n_samp;
    int64_t clipped, from, expected_next, index;
    int64_t observations, incomplete_windows;
} dbx_mon;

/* 0, or -EINVAL for an unsupported geometry (fft a power of two <= DBX_MON_MAX_FFT dividing window_samples) */
int dbx_mon_init(dbx_mon *m, int rate, int window_samples, int fft);
/* feed [len] bytes of u8 I/Q that start at accepted position [pos]; writes up to [max_out] finished windows to
 * [out] and returns their number, or -ENOSPC (nothing consumed) when [max_out] could be too small for [len]:
 * the caller must allow dbx_mon_max_out(m, len) records */
int dbx_mon_feed(dbx_mon *m, const uint8_t *iq, int len, int64_t pos, dbx_obs *out, int max_out);
int dbx_mon_max_out(const dbx_mon *m, int len);

typedef struct dbx_fm {
    int in_rate, d1, d2, mid_rate, audio_rate, warmup_outputs;
    double h1[DBX_FM_TAPS1], h2[DBX_FM_TAPS2], xi[DBX_FM_TAPS1], xq[DBX_FM_TAPS1], ya[DBX_FM_TAPS2];
    int p1, p2, c1, c2, since_reset;
    double last_i, last_q, de, dc_x, dc_y, dc_r, de_a, gain;
    int64_t outputs, muted_outputs;
} dbx_fm;

int dbx_fm_init(dbx_fm *f, int in_rate, int d1, int d2, double channel_hz, double deviation_hz, double deemphasis_us,
                double audio_hz);
void dbx_fm_reset(dbx_fm *f);
/* demodulate [len] (even) bytes; writes at most [max_out] samples; returns the count, or -ENOSPC (nothing consumed)
 * when [max_out] < dbx_fm_max_out(f, len) */
int dbx_fm_process(dbx_fm *f, const uint8_t *iq, int len, float *out, int max_out);
int dbx_fm_max_out(const dbx_fm *f, int len);
/* the muted samples a span of [bytes] input bytes corresponds to, then a reset (as FmDemod.silence) */
int dbx_fm_silence(dbx_fm *f, int64_t bytes, float *out, int max_out);

/* in-place radix-2 FFT and the Hamming windowed-sinc low-pass of Dsp.kt (unity DC gain) */
void dbx_fft(double *re, double *im, int n);
int dbx_low_pass(double *h, int taps, double cutoff);
double dbx_db(double x);

/* Device-side throughput benchmark: the RX-B monitor and the RX-A FM demodulator run CONCURRENTLY in two threads,
 * each on [seconds] of a deterministic synthetic signal at [rate] (all input demodulated, the worst case), fed in
 * [chunk]-byte pieces from one fixed buffer per engine.  Each stops early at [cap_ms] wall time.
 * out: [0] monitor x real time, [1] FM x real time, [2] monitor wall ms, [3] FM wall ms, [4] monitor completed (0/1),
 *      [5] FM completed (0/1), [6] input seconds per engine.  Returns 0, or a negative errno. */
int dbx_dsp_benchmark(int rate, double seconds, int chunk, int cap_ms, double out[7]);

/* M3 (synchronised dual sweep): [n_monitors] monitors (one per sweeping receiver, [window]-sample windows) and one FM
 * demodulator, all concurrently, each on [seconds] of the synthetic signal.  out (2 * DBX_BENCH_MAX_JOBS + 2):
 * [0..n] x real time per job (monitors first, FM last), [DBX_BENCH_MAX_JOBS..] wall ms per job,
 * [2*DBX_BENCH_MAX_JOBS] 1 when every job completed, [2*DBX_BENCH_MAX_JOBS + 1] input seconds per job. */
#define DBX_BENCH_MAX_JOBS 4
/* M4 voice-activity features of one audio segment (m4/Vad.kt is the Kotlin reference; classification is done there).
 * 20 ms frames, 10 ms hop; a frame is voiced when its energy is above -50 dBFS, its zero-crossing rate is at most 0.2
 * and its normalised autocorrelation peak (lags 0.5-12.5 ms; the first local peak within 90 % of the maximum) is at
 * least 0.55 at a lag giving 80-400 Hz.  Band ratio:
 * 300-3400 Hz energy over 50-8000 Hz energy, and spectral flatness over 300-3400 Hz, from one Hann-windowed FFT of
 * the first min(n, 8192) samples. */
typedef struct dbx_vad {
    int n, frames, voiced_frames;
    double rms_dbfs, voiced_fraction, f0_median_hz, band_ratio, flatness, acf_peak_median;
} dbx_vad;
#define DBX_VAD_MAX_N 16384
/* 0, or -EINVAL (n > DBX_VAD_MAX_N or a rate that is not a multiple of 1000) */
int dbx_vad_features(const float *x, int n, int rate, dbx_vad *out);

int dbx_dsp_benchmark_n(int rate, double seconds, int chunk, int cap_ms, int n_monitors, int window,
                        double out[2 * DBX_BENCH_MAX_JOBS + 2]);
/* Phase 3 (dual-receiver audio): [n_monitors] monitors + [n_fm] FM demodulators concurrently (n_monitors + n_fm <= DBX_BENCH_MAX_JOBS).
 * out layout matches dbx_dsp_benchmark_n: [0..n_monitors-1] monitor x-rt, [n_monitors..n_monitors+n_fm-1] FM x-rt,
 * [DBX_BENCH_MAX_JOBS..] wall ms per job, [2*DBX_BENCH_MAX_JOBS] all_completed, [2*DBX_BENCH_MAX_JOBS+1] seconds. */
int dbx_dsp_benchmark_nm(int rate, double seconds, int chunk, int cap_ms, int n_monitors, int n_fm, int window,
                         double out[2 * DBX_BENCH_MAX_JOBS + 2]);

#endif
