"""RESEARCH ONLY (Phase 5 Task 005B): extended-Doppler (+-100 Hz) delay-Doppler analysis with its own calibration.

Experimental algorithm `xdop-research-0.1`.  It is the frozen 003B detector run with a SEPARATE configuration; no frozen
module is modified and nothing here is imported by production code (research isolation test):

  * maps        dsp/discriminate.explain(c, fs, XCFG)  with XCFG = discriminate.DEFAULT except fmax = 100 Hz
                (CAF batch rate fs/L = 2000 Hz, so +-100 Hz is far inside the +-1000 Hz Doppler ambiguity; batch droop at
                100 Hz = 0.9960 against 0.9990 at 50 Hz).  Delay span, cancellation, broadcast model (incl. mains
                lines), leakage cleaning, background, slow band, near-delay cell, edge guard (now |f| > 100 - 2/T) and
                every label rule are unchanged.
  * sidelobes   dsp/discriminate.self_ambiguity(c, fs, dtau=48, fmax=200): the template must cover Doppler OFFSETS up
                to 2 x 100 Hz between an anchor and a cell (the frozen +-50 Hz path uses fmax=100 for the same reason).
  * labels      dsp/discriminate.classify(ex, z_x, amb, cfg=XCFG) with the research threshold z_x (calibrated here,
                never the frozen z_map).
  * CPIs        the unchanged 003B validity gate and alignment: analysis/broadcast_003b.starts_for / build (2 s, guard 20,
                smooth sync model).  Nothing about synchronisation is changed.
Every result produced through this module is labelled RESEARCH (and EXPLORATORY for retrospective recordings) and is
written only under results/processed/phase5_task005b/.
"""
import hashlib
import json

import numpy as np

from ..analysis import broadcast_003b as B3
from ..dsp import broadcast as BR
from ..dsp import discriminate as D

VERSION = "xdop-research-0.1"
FMAX = 100.0
XCFG = dict(D.DEFAULT, fmax=FMAX)
FCFG = dict(B3.CFG)                                    # the frozen +-50 Hz configuration (comparison only)
AMB = {"dtau": 48, "fmax": 2 * FMAX}
AMB_FROZEN = {"dtau": 48}                              # as broadcast_003b (self_ambiguity default fmax = 100)
CONFIGS = {"x100": (XCFG, AMB), "f50": (FCFG, AMB_FROZEN)}
LABEL = "RESEARCH - xdop-research-0.1 (+-100 Hz, independent calibration); not a 003B/003C result"
LABEL_RETRO = "EXPLORATORY - retrospective application of a research detector; not evidence"


def config_record():
    rec = {"version": VERSION, "xcfg": XCFG, "amb": AMB, "frozen_cfg": FCFG, "cpi": {"T_s": 2.0, "guard_blocks": B3.GUARD,
           "gate": "dsp/cpi.valid_starts via broadcast_003b.starts_for", "sync_mode": "smooth (broadcast_003b.build)"}}
    rec["config_sha256"] = hashlib.sha256(json.dumps(rec, sort_keys=True, default=str).encode()).hexdigest()
    return rec


def explain(c, name="x100"):
    cfg, _ = CONFIGS[name]
    return D.explain(c, B3.FS, cfg)


def ambiguity(c, name="x100"):
    _, a = CONFIGS[name]
    return D.self_ambiguity(c, B3.FS, **a)


def classify(ex, z, amb, name="x100", unassessable=()):
    cfg, _ = CONFIGS[name]
    return D.classify(ex, z, amb, unassessable=unassessable, cfg=cfg)


def max_stat(ex, region, name="x100"):
    return D.max_stat(ex, region, CONFIGS[name][0])


def region_cells(ex, name="x100"):
    return D.region_cells(ex, CONFIGS[name][0])


def mirrored(ex, amb):
    """Point reflection (tau, f) -> (-tau, -f) of a map and its ambiguity template (broadcast_003b.mirror_null)."""
    exm = dict(ex)
    for k in ("O", "R", "Pred", "retention_map"):
        exm[k] = np.asarray(ex[k])[::-1, ::-1]
    for k in ("b", "b_obs", "retention_db"):
        exm[k] = np.asarray(ex[k])[::-1]
    return exm, dict(amb, P=np.asarray(amb["P"])[::-1, ::-1])


def unit_echo(c, g, tau, f, env=None):
    """Delayed, Doppler-shifted copy of the aligned reference scaled by the fitted direct-path gain (broadcast_003b
    _unit_echo); a amplitude in dB re direct path is applied by the caller."""
    tt = (c["n0"] + np.arange(c["N"])) / B3.FS
    x = g * c["r_ext"][c["o"] - tau:c["o"] - tau + c["N"]] * np.exp(2j * np.pi * f * tt)
    if env is not None:
        x = x * env
    return x.astype(np.complex64)


def with_component(ex, Ot, Rt, amp):
    """Maps of s + amp * t from the linear operator outputs (broadcast_003b.inj_job), background recomputed."""
    exa = dict(ex, O=ex["O"] + amp * Ot, R=ex["R"] + amp * Rt, Pred=ex["Pred"] + amp * (Ot - Rt))
    exa["b"] = BR.delay_background(np.abs(exa["R"]) ** 2, ex["freqs"])
    exa["b_obs"] = BR.delay_background(np.abs(exa["O"]) ** 2, ex["freqs"])
    return exa


def match(feats, tau, f, tol_tau=1, tol_f=0.5):
    h = [x for x in feats if abs(x["tau"] - tau) <= tol_tau and abs(x["f_hz"] - f) <= tol_f]
    return min(h, key=lambda x: -x["Z_res_db"]) if h else None


def slice_frozen(ex100):
    """The frozen +-50 Hz maps derived from a +-100 Hz explain() of the same CPI: the CAF columns |f| <= 50 Hz are
    identical (same FFT, same model fit), and every quantity that depends on the selected columns (per-delay
    backgrounds over |f| >= 5 Hz, retention map) is recomputed / sliced exactly as explain() does.  Verified against a
    direct frozen explain() (tests/unit/test_research_xdop.py and validation V0)."""
    fr = np.asarray(ex100["freqs"])
    sel = np.abs(fr) <= FCFG["fmax"]
    ex = dict(ex100, cfg=dict(FCFG), freqs=fr[sel])
    for k in ("O", "R", "Pred", "retention_map"):
        ex[k] = np.asarray(ex100[k])[:, sel]
    ex["b"] = BR.delay_background(np.abs(ex["R"]) ** 2, ex["freqs"], FCFG["bg_f_excl"])
    ex["b_obs"] = BR.delay_background(np.abs(ex["O"]) ** 2, ex["freqs"], FCFG["bg_f_excl"])
    ex["retention_db"] = ex["retention_map"].min(1)
    return ex
