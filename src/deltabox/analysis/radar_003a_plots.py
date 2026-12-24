"""Figures for Phase 4 Task 003A (reads results/processed/phase4_task003a/*; writes PNGs next to the data).
Every figure title states whether it shows SYNTHETIC or MEASURED (real RF) data."""
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

from .radar_003a import OUT, THR_DB  # noqa: E402

INK, INK2, GRID, SURF = "#0b0b0b", "#52514e", "#d9d8d4", "#fcfcfb"
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300"]
SEQ = LinearSegmentedColormap.from_list("seq_blue", ["#fcfcfb", "#cde2fb", "#86b6ef", "#3987e5", "#1c5cab", "#0d366b"])
plt.rcParams.update({"figure.facecolor": SURF, "axes.facecolor": SURF, "axes.edgecolor": GRID, "axes.labelcolor": INK2,
                     "xtick.color": INK2, "ytick.color": INK2, "text.color": INK, "axes.grid": True,
                     "grid.color": GRID, "grid.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
                     "font.size": 9, "lines.linewidth": 2.0, "legend.frameon": False})


def load(sub, name):
    with open(os.path.join(OUT, sub, name)) as f:
        return json.load(f)


def heat(ax, M, taus, freqs, title, vmin=-3, vmax=40, truth=None):
    im = ax.imshow(np.clip(M, vmin, vmax), origin="lower", aspect="auto", cmap=SEQ, vmin=vmin, vmax=vmax,
                   extent=[freqs[0], freqs[-1], taus[0] - 0.5, taus[-1] + 0.5], interpolation="nearest")
    ax.set_xlabel("Doppler f (Hz); f > 0 closing")
    ax.set_ylabel("excess delay tau (samples @512 kS/s; 1 = 586 m)")
    ax.set_title(title, fontsize=9)
    ax.grid(False)
    for t in truth or ():
        ax.scatter([t[1]], [t[0]], s=90, facecolors="none", edgecolors=SERIES[1], linewidths=1.5)
    return im


def fig_real_maps():
    z = np.load(os.path.join(OUT, "real", "real_maps_summary.npz"))
    real = load("real", "real.json")
    pv = real["example_cpi"]
    taus, fr = z["taus"], z["example__freqs"]
    fig, axs = plt.subplots(1, 4, figsize=(17, 4.6), sharey=True)
    for ax, (k, lab) in zip(axs, [("none", "uncancelled"), ("proj", "gain/phase projection"),
                                  ("eca", "multi-delay LS (taps -8..16), whole CPI"), ("ecab50", "multi-delay LS, 50 ms batches")]):
        im = heat(ax, z[f"example__{k}"], taus, fr, lab)
    for ax in axs[1:]:
        ax.set_ylabel("")
    fig.colorbar(im, ax=axs, label="dB over robust map floor (clipped -3..40)", shrink=0.9)
    fig.suptitle(f"MEASURED RF - delay-Doppler maps, one 2 s CPI ({pv['run_id']}, stream t = "
                 f"{pv['stream_time_s'][0]:.2f}-{pv['stream_time_s'][1]:.2f} s, smooth sync). Peaks are UNVALIDATED features.",
                 fontsize=10)
    fig.savefig(os.path.join(OUT, "real", "fig_real_uncancelled_vs_cancelled.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_real_background():
    z = np.load(os.path.join(OUT, "real", "real_maps_summary.npz"))
    real = load("real", "real.json")
    taus = z["taus"]
    per = real["maps"]["T2.0_smooth"]["per_cpi"]
    fig, axs = plt.subplots(1, 3, figsize=(17, 4.4))
    ax = axs[0]
    for i, k in enumerate(("none", "proj", "eca", "ecab50")):
        prof = np.median([p[k]["floor_per_delay_db"] for p in per], 0)
        ax.plot(taus, prof, color=SERIES[i], label=k)
    th = np.median([p["eca"]["floor_theory_db"] for p in per])
    ax.axhline(th, color=INK2, ls="--", lw=1, label="white-noise theory 1/N_eff")
    ax.set_xlabel("excess delay tau (samples)")
    ax.set_ylabel("median power over |f| >= 5 Hz (dB, normalised CAF)")
    ax.set_title("background level per delay (median of CPIs)")
    ax.legend(fontsize=8)
    ax = axs[1]
    fr = z["T2.0_smooth__freqs"]
    for i, (mode_key, lab) in enumerate((("T2.0_smooth__smooth|eca|tau0", "smooth sync"),
                                         ("T2.0_causal__causal|eca|tau0", "causal (live) sync"))):
        fk = z[f"{mode_key.split('__')[0]}__freqs"]
        ax.plot(fk, z[f"{mode_key}__median"], color=SERIES[i], label=f"{lab}: median")
        ax.plot(fk, z[f"{mode_key}__p90"], color=SERIES[i], lw=1, ls=":", label=f"{lab}: 90th pct")
    ax.axhline(THR_DB, color=INK2, ls="--", lw=1, label=f"feature threshold {THR_DB:.0f} dB")
    ax.set_xlim(-10, 10)
    ax.set_xlabel("Doppler f (Hz)")
    ax.set_ylabel("dB over map floor")
    ax.set_title("zero-delay Doppler cut after LS cancellation (2 s CPIs)")
    ax.legend(fontsize=7)
    ax = axs[2]
    im = heat(ax, 100 * z["T2.0_smooth__smooth|eca__frac_over_thr"], taus, fr,
              f"% of 2 s CPIs with power >= {THR_DB:.0f} dB over floor (LS-cancelled)", vmin=0, vmax=60)
    fig.colorbar(im, ax=ax, label="% of CPIs")
    fig.suptitle(f"MEASURED RF - background statistics, {len(per)} clean 2 s CPIs of the 600 s Phase 3 recording", fontsize=10)
    fig.savefig(os.path.join(OUT, "real", "fig_real_clutter_background.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_stability():
    st = load("real", "real.json")["dpi_stability"]
    fig, ax = plt.subplots(figsize=(8.5, 4.6))
    for i, mode in enumerate(("smooth", "causal")):
        f = np.array(st[mode]["f_hz"])
        p = np.array(st[mode]["psd_db_per_hz_median"])
        m = f > 0
        ax.semilogx(f[m], p[m] - 10 * np.log10(4.0), color=SERIES[i], label=f"{mode} sync, f > 0")
        ax.semilogx(-f[~m & (f < 0)], p[~m & (f < 0)] - 10 * np.log10(4.0), color=SERIES[i], lw=1, ls=":",
                    label=f"{mode} sync, f < 0")
    for lv, lab in ((-30, "echo -30 dB"), (-40, "echo -40 dB"), (-50, "echo -50 dB")):
        ax.axhline(lv, color=INK2, ls="--", lw=0.8)
        ax.text(0.27, lv + 0.8, lab + " re direct path", color=INK2, fontsize=7)
    ax.set_xlim(0.25, 80)
    ax.set_xlabel("|f| (Hz), offset from the direct-path carrier")
    ax.set_ylabel("dB re direct path, per 0.25 Hz bin (4 s CPI)")
    ax.set_title(f"MEASURED RF - direct-path gain fluctuation spectrum (median of {st['cpis']} clean 4 s CPIs)", fontsize=9)
    ax.legend(fontsize=7)
    fig.savefig(os.path.join(OUT, "real", "fig_real_dpi_stability.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_floor_vs_T():
    real = load("real", "real.json")
    Ts, fl, th = [], [], []
    for T in (0.5, 1.0, 2.0, 4.0):
        per = real["maps"][f"T{T}_smooth"]["per_cpi"]
        Ts.append(T)
        fl.append([p["eca"]["floor_db"] for p in per])
        th.append(np.median([p["eca"]["floor_theory_db"] for p in per]))
    fig, ax = plt.subplots(figsize=(6.5, 4.2))
    ax.plot(Ts, [np.median(v) for v in fl], "o-", color=SERIES[0], ms=8, label="measured floor (median)")
    ax.fill_between(Ts, [np.percentile(v, 10) for v in fl], [np.percentile(v, 90) for v in fl], color=SERIES[0],
                    alpha=0.15, lw=0, label="10-90 %")
    ax.plot(Ts, th, "s--", color=INK2, ms=7, lw=1, label="white-noise theory -10 log10 N_eff")
    ax.set_xscale("log", base=2)
    ax.set_xticks(Ts, [str(t) for t in Ts])
    ax.set_xlabel("CPI length T (s)")
    ax.set_ylabel("normalised CAF floor (dB), LS-cancelled")
    ax.set_title("MEASURED RF - background floor vs integration time", fontsize=9)
    ax.legend(fontsize=8)
    fig.savefig(os.path.join(OUT, "real", "fig_real_floor_vs_integration.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_bandwidth():
    real = load("real", "real.json")
    bw = real["bandwidth"]["20261018_000010_dual_capture_600s_1024000"]
    t = np.array([b["t_s"] for b in bw])
    w = np.array([b["acf_3db_width_samples"] for b in bw])
    b99 = np.array([b["b99_hz"] for b in bw]) / 1e3
    inv = np.array([np.nan if b["invalid_fraction"] is None else b["invalid_fraction"] for b in bw])
    fig, axs = plt.subplots(1, 3, figsize=(16, 4.2))
    axs[0].plot(t, b99, color=SERIES[0], lw=1)
    axs[0].set_xlabel("stream time (s)")
    axs[0].set_ylabel("99 % occupied bandwidth (kHz)")
    axs[0].set_title("reference channel, 1 s windows")
    axs[1].plot(t, w * 585.5 / 1e3, color=SERIES[1], lw=1)
    axs[1].set_xlabel("stream time (s)")
    axs[1].set_ylabel("ACF -3 dB width x c/fs (km)")
    axs[1].set_title("measured excess-path resolution (zero-Doppler ACF)")
    m = ~np.isnan(inv)
    axs[2].scatter(w[m] * 585.5 / 1e3, 100 * inv[m], s=10, color=SERIES[0], alpha=0.5, edgecolors="none")
    axs[2].set_xlabel("ACF -3 dB width (km)")
    axs[2].set_ylabel("% invalid sync blocks in the same second")
    axs[2].set_title("resolution vs synchronisation validity")
    fig.suptitle("MEASURED RF - effective FM bandwidth and path-length resolution (600 s recording)", fontsize=10)
    fig.savefig(os.path.join(OUT, "real", "fig_real_bandwidth_resolution.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_synthetic():
    syn = load("synthetic", "synthetic.json")
    z = np.load(os.path.join(OUT, "synthetic", "multitarget_maps.npz"))
    tr = [(t["tau"], t["doppler_hz"]) for t in syn["multitarget"]["truth"]["targets"]]
    fig, axs = plt.subplots(1, 3, figsize=(16, 4.6), sharey=True)
    for ax, (k, lab) in zip(axs, [("none", "uncancelled"), ("eca", "multi-delay LS, whole CPI"),
                                  ("ecab50", "multi-delay LS, 50 ms batches")]):
        im = heat(ax, z[k], z["taus"], z["freqs"], lab, truth=tr)
    for ax in axs[1:]:
        ax.set_ylabel("")
    fig.colorbar(im, ax=axs, label="dB over map floor", shrink=0.9)
    fig.suptitle("SYNTHETIC - injected echoes (orange circles = truth): (5, +12 Hz, -40 dB), (9, -7 Hz, -45 dB), "
                 "(0, +2.5 Hz, -35 dB), (14, -20 Hz, -40 dB, 2nd half only); direct path 0 dB, static multipath", fontsize=9)
    fig.savefig(os.path.join(OUT, "synthetic", "fig_synthetic_target_recovery.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)

    ret = syn["retention"]["retention"]
    real = load("real", "real.json")
    inj = real["injection_mds"]
    fig, axs = plt.subplots(1, 2, figsize=(14, 4.4))
    ax = axs[0]
    for i, k in enumerate(("proj", "eca", "ecab500", "ecab50")):
        d = ret["tau0"][k]
        ax.semilogx([x["f_hz"] for x in d], [x["retention_db"] for x in d], "o-", color=SERIES[i], ms=6,
                    label={"proj": "projection", "eca": "LS whole CPI", "ecab500": "LS 0.5 s batches",
                           "ecab50": "LS 50 ms batches"}[k])
    ax.set_xlabel("echo Doppler (Hz)")
    ax.set_ylabel("echo power retained (dB)")
    ax.set_title("SYNTHETIC - cancellation-induced suppression, zero-delay echo, 2 s CPI", fontsize=9)
    ax.legend(fontsize=8)
    ax = axs[1]
    from .radar_003a import MDS_F
    i = 0
    for T in ("2.0", "4.0"):
        v = [syn["mds_ideal_sync"][T]["eca"].get(f"0:{f}") for f in MDS_F]
        ax.semilogx(MDS_F, [np.nan if x is None else x for x in v], "s--", color=SERIES[i], ms=6, lw=1.2,
                    label=f"synthetic, ideal sync, T={T} s")
        lst = inj[T]
        med = []
        for f in MDS_F:
            vals = [c["mds"]["eca"].get(f"0:{f}") for c in lst]
            vals = [100 if x is None else x for x in vals]
            med.append(np.median(vals) if vals else np.nan)
        ax.semilogx(MDS_F, [np.nan if m >= 100 else m for m in med], "o-", color=SERIES[i], ms=7,
                    label=f"injection into MEASURED background, T={T} s (median)")
        i += 1
    ax.set_xlabel("echo Doppler (Hz), zero excess delay")
    ax.set_ylabel("minimum detectable echo (dB re direct path)")
    ax.set_title("minimum detectable zero-delay echo, LS cancellation (whole CPI)", fontsize=9)
    ax.legend(fontsize=7)
    fig.savefig(os.path.join(OUT, "synthetic", "fig_synthetic_retention_mds.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def fig_e2e():
    p = os.path.join(OUT, "e2e")
    fig, axs = plt.subplots(1, 3, figsize=(16, 4.4))
    for i, mode in enumerate(("causal", "smooth")):
        f = os.path.join(p, f"drift_two_targets_{mode}_T4_map.npz")
        if not os.path.exists(f):
            continue
        z = np.load(f)
        ti = list(z["taus"]).index(0)
        axs[0].plot(z["freqs"], z["map"][ti], color=SERIES[i], lw=1.4, label=f"{mode} sync")
    axs[0].axvline(1.0, color=SERIES[2], lw=1, ls="--", label="true echo +1.0 Hz")
    axs[0].axvline(-1.0, color=INK2, lw=1, ls=":", label="mirror position -1.0 Hz")
    axs[0].axhline(THR_DB, color=INK2, lw=0.8, ls="--")
    axs[0].set_xlim(-5, 5)
    axs[0].set_xlabel("Doppler f (Hz), tau = 0")
    axs[0].set_ylabel("dB over map floor")
    axs[0].set_title("SYNTHETIC end-to-end: -30 dB zero-delay echo at +1 Hz, 4 s CPI", fontsize=9)
    axs[0].legend(fontsize=7)
    for ax, fn, lab in ((axs[1], "drift_two_targets_smooth_T4_map.npz", "SYNTHETIC e2e, smooth sync, 4 s CPI"),
                        (axs[2], "drops_unrejected_step_map.npz",
                         "SYNTHETIC DEMO, 2 s CPI forced across a 188-sample loss\n"
                         "(validity gate bypassed; never done on real data)")):
        f = os.path.join(p, fn)
        if os.path.exists(f):
            z = np.load(f)
            im = heat(ax, z["map"], z["taus"], z["freqs"], lab)
    fig.colorbar(im, ax=axs[1:], label="dB over map floor", shrink=0.9)
    fig.savefig(os.path.join(p, "fig_e2e_sync_effects.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def main():
    for fn in (fig_synthetic, fig_e2e, fig_real_maps, fig_real_background, fig_stability, fig_floor_vs_T, fig_bandwidth):
        fn()
        print("ok", fn.__name__)


if __name__ == "__main__":
    main()
