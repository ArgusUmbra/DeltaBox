"""Tuning verification for the versioned hybrid sweep engine v2 (Phase 008J).

Two independent layers, never merged:

  driver layer   what the driver said: return code, readback of rtlsdr_get_center_freq, driver messages.
                 A clean driver result is NOT proof of the RF frequency (008H: a failed i2c write left the tuner
                 on its previous frequency).
  RF layer       what the samples say: the window's power spectrum correlated with a band RF map assembled from
                 OTHER windows of the same run, at the requested centre, at the receiver's previous centre, and
                 over a coarse search.  Conservative: quiet or featureless spectra give UNCONFIRMED, never
                 CONTRADICTED.

Per-window frequency state (exactly one):
  CONFIRMED          driver OK before the window started AND the spectrum matches the band map at the requested
                     centre (>= T_HI), clearly not the receiver's previous tuning (by >= DELTA), and no searched centre
                     matches clearly better (by > BEST_MARGIN): consistency with
                     the request, not a unique identification (the FM channel raster aliases at 200 kHz multiples)
  UNCONFIRMED        driver OK, RF evidence inconclusive (quiet / featureless / no map coverage / ADC floor)
  CONTRADICTED       driver OK, but the spectrum matches a different tuning (e.g. the previous one) and not the
                     requested one
  RETUNE_FAILED      the driver retune did not succeed before the window (rc error, readback mismatch, driver
                     fault message, attempts or deadline exhausted, receiver never ready)
  DATA_UNAVAILABLE   no usable samples for the window (no time model, capture ended, stream error)

Thresholds below are PROVISIONAL, set from the 008H forensics (healthy windows: c_nom median 0.95-0.97;
the two failed windows: c_nom -0.31/-0.34, c_prev 0.83/0.99).  They are not validated on fresh data."""
import numpy as np

STATES = ("CONFIRMED", "UNCONFIRMED", "CONTRADICTED", "RETUNE_FAILED", "DATA_UNAVAILABLE")
AUDIO_STATES = ("CONFIRMED", "UNCONFIRMED")            # states whose audio may carry the requested frequency
DRIVER_OK = ("OK", "OK_WARN")                          # attempt outcomes that make a receiver ready

# retry policy (deterministic): an attempt starts only if a complete worst-case retune plus the settle margin
# still ends before the window's first slot
MAX_ATTEMPTS = 2
API_BUDGET_S = 0.040        # osmocom 2.0.3 in 008H: median 30 ms, max 36.1 ms over 114 retunes
SETTLE_S = 0.030            # ready margin after a successful return (the 008H setting)
FAULT_MARKERS = ("failed", "error")
PLL_MARKER = "PLL not locked"

# RF evidence (PROVISIONAL)
NFFT = 1024
T_HI, T_LO, DELTA = 0.6, 0.3, 0.3
MIN_BINS = 200              # map coverage needed for a correlation
BEST_MARGIN = 0.1          # best-explanation margin against the coarse search; also the alias_risk flag
SEARCH_HALF_HZ = 2_000_000
SEARCH_STEP_HZ = 100_000
MIN_FEATURE_DB = 6.0        # a spectrum whose 25 kHz-smoothed range is below this is featureless


def driver_outcome(rc, requested_hz, readback_hz, msgs):
    """Classify one retune attempt from the driver's own evidence only."""
    msgs = msgs or []
    if rc != 0:
        return "RC_ERROR"
    if readback_hz != requested_hz:
        return "READBACK_MISMATCH"
    if any(any(m in s.lower() for m in FAULT_MARKERS) for s in msgs) or any(PLL_MARKER in s for s in msgs):
        # librtlsdr's message log is shared by both receivers, so a message drained after this call cannot be
        # attributed to it with certainty (008H S2 window 43: 'PLL not locked' with rc 0, correct readback and a
        # spectrum matching the request).  Driver-OK with a warning; the RF layer must confirm.
        return "OK_WARN"
    return "OK"


def attempt_allowed(now, deadline, attempt_index, max_attempts=MAX_ATTEMPTS, api_budget_s=API_BUDGET_S,
                    settle_s=SETTLE_S):
    """A (re)try may start only if a full worst-case retune and its settle margin fit before the deadline.
    The first attempt is always made (the engine records whether it was late)."""
    if attempt_index == 0:
        return True
    if attempt_index >= max_attempts:
        return False
    return now + api_budget_s + settle_s <= deadline


# ------------------------------------------------------------------------------------------------ RF layer
def window_psd(raw_u8, rate, nfft=NFFT):
    """(relative frequency axis Hz, PSD dB minus its median) over |f| < 0.4 rate, or (None, None)."""
    a = np.asarray(raw_u8, np.uint8).astype(np.float32) - 127.5
    x = a[0::2] + 1j * a[1::2]
    m = len(x) // nfft
    if m < 1:
        return None, None
    s = np.abs(np.fft.fftshift(np.fft.fft(x[:m * nfft].reshape(m, nfft) * np.hanning(nfft), axis=1), axes=1)) ** 2
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
    p = 10 * np.log10(s.mean(0) + 1e-12)
    keep = np.abs(f) < 0.4 * rate
    return f[keep], p[keep] - np.median(p[keep])


def featureless(p):
    k = 25
    sm = np.convolve(p, np.ones(k) / k, mode="same")[k:-k]
    return (sm.max() - np.median(sm)) < MIN_FEATURE_DB if len(sm) else True


class DenseMap:
    """Band RF map on a 1 kHz grid: running sum and count per bin, so a leave-one-out view is a subtraction.
    Values are the MEAN of the contributing windows' spectra (with two passes most bins have two windows)."""

    def __init__(self, f_lo_hz, f_hi_hz, grid_hz=1000):
        self.g0, self.grid = int(f_lo_hz // grid_hz), grid_hz
        n = int(f_hi_hz // grid_hz) - self.g0 + 1
        self.sum, self.cnt = np.zeros(n), np.zeros(n)

    def _idx(self, center_hz, f_rel):
        return np.round((f_rel + center_hz) / self.grid).astype(np.int64) - self.g0

    def add(self, center_hz, f_rel, p, sign=1.0):
        i = self._idx(center_hz, f_rel)
        ok = (i >= 0) & (i < len(self.sum))
        np.add.at(self.sum, i[ok], sign * p[ok])
        np.add.at(self.cnt, i[ok], sign)

    def without(self, center_hz, f_rel, p):
        m = DenseMap.__new__(DenseMap)
        m.g0, m.grid, m.sum, m.cnt = self.g0, self.grid, self.sum.copy(), self.cnt.copy()
        m.add(center_hz, f_rel, p, -1.0)
        return m

    def values(self, center_hz, f_rel):
        i = self._idx(center_hz, f_rel)
        out = np.full(len(i), np.nan)
        ok = (i >= 0) & (i < len(self.sum))
        c = self.cnt[i[ok]]
        out[ok] = np.where(c > 0.5, self.sum[i[ok]] / np.maximum(c, 1), np.nan)
        return out


def build_map(entries, grid_hz=1000):
    """entries: [(center_hz, f_rel, p_db)] -> DenseMap covering them."""
    if not entries:
        return {}
    lo = min(c + f.min() for c, f, _ in entries) - 3 * SEARCH_HALF_HZ
    hi = max(c + f.max() for c, f, _ in entries) + 3 * SEARCH_HALF_HZ
    m = DenseMap(lo, hi, grid_hz)
    for c, f, p in entries:
        m.add(c, f, p)
    return m


def corr_at(f_rel, p, band_map, center_hz, grid_hz=1000):
    if isinstance(band_map, DenseMap):
        ref = band_map.values(center_hz, f_rel)
    else:
        keys = np.round((f_rel + center_hz) / grid_hz).astype(np.int64)
        ref = np.array([band_map.get(int(k), np.nan) for k in keys])
    ok = ~np.isnan(ref)
    if ok.sum() < MIN_BINS or np.std(p[ok]) == 0 or np.std(ref[ok]) == 0:
        return None
    return float(np.corrcoef(p[ok], ref[ok])[0, 1])


def rf_evidence(f_rel, p, band_map, nominal_hz, previous_hz=None, search=True):
    """RF status of one window (or slot): RF_CONFIRMED / RF_CONTRADICTED / RF_UNCONFIRMED with its basis.
    search=False skips the coarse search (slot-level checks); without it the best-explanation guards are not
    applied, so slot-level results are only used to DOWNGRADE (never to confirm)."""
    out = {"c_nom": None, "c_prev": None, "c_best": None, "f_best_hz": None, "featureless": None}
    if f_rel is None:
        out.update(rf_status="RF_UNCONFIRMED", basis="no samples")
        return out
    out["featureless"] = bool(featureless(p))
    out["c_nom"] = corr_at(f_rel, p, band_map, nominal_hz)
    if previous_hz is not None and previous_hz != nominal_hz:
        out["c_prev"] = corr_at(f_rel, p, band_map, previous_hz)
    best, fbest = None, None
    for c in (range(nominal_hz - SEARCH_HALF_HZ, nominal_hz + SEARCH_HALF_HZ + 1, SEARCH_STEP_HZ) if search else ()):
        if abs(c - nominal_hz) < 2 * SEARCH_STEP_HZ:
            continue
        v = corr_at(f_rel, p, band_map, c)
        if v is not None and (best is None or v > best):
            best, fbest = v, c
    out["c_best"], out["f_best_hz"] = best, fbest
    if out["featureless"]:
        out.update(rf_status="RF_UNCONFIRMED", basis="featureless spectrum (quiet RF or ADC floor)")
        return out
    cn, cp = out["c_nom"], out["c_prev"]
    # the coarse search finds high correlations at whole multiples of the 200 kHz FM channel raster (008H runs:
    # best alternatives at +-800 / +-1600 kHz, median 0.88-0.95), so it cannot discriminate and is only reported
    out["alias_risk"] = best is not None and cn is not None and best >= cn - BEST_MARGIN
    if cn is not None and cn >= T_HI and cp is not None and cn - cp >= DELTA and (best is None or best < cn + BEST_MARGIN):
        out.update(rf_status="RF_CONFIRMED", basis="spectrum matches the band map at the requested centre and not "
                                                    "the receiver's previous tuning (consistency, not unique identification)")
    elif cp is not None and cp >= T_HI and cn is not None and cn < T_LO and (best is None or cp >= best - BEST_MARGIN):
        # only the receiver's previous tuning can contradict, and only when it is (within BEST_MARGIN) the best
        # explanation of the spectrum: sparse spectra correlate by chance up to ~0.75 with unrelated centres
        # (008H/17 Oct healthy windows: c_prev up to 0.73); a coarse-search match alone never proves a wrong frequency
        out.update(rf_status="RF_CONTRADICTED", inferred_center_hz=previous_hz,
                   basis="spectrum matches the receiver's previous tuning and not the requested centre")
    else:
        out.update(rf_status="RF_UNCONFIRMED", basis="no decisive match (coverage, quiet RF or ambiguity)")
    return out


def window_state(driver_ready, data_ok, rf_status):
    """Combine the layers into one of STATES (driver failure dominates; RF can only downgrade)."""
    if not driver_ready:
        return "RETUNE_FAILED"
    if not data_ok:
        return "DATA_UNAVAILABLE"
    return {"RF_CONFIRMED": "CONFIRMED", "RF_CONTRADICTED": "CONTRADICTED"}.get(rf_status, "UNCONFIRMED")
