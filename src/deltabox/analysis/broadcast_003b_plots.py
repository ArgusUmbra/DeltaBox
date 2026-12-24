"""Figures for Phase 4 Task 003B (reads results/processed/phase4_task003b/*; writes PNGs next to the data).
Every title states the data kind: MEASURED (unmodified real RF), SYNTHETIC, or SYNTHETIC-INJECTED-ON-MEASURED."""
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from .broadcast_003b import LONG, OUT, SPLIT_S  # noqa: E402
from .radar_003a_plots import GRID, INK2, SEQ, SERIES  # noqa: E402  (shared style, rcParams)

LAB_COL = {"BROADCAST_EXPLAINED": "#9a9893", "BROADCAST_COMPATIBLE_UNRESOLVED": SERIES[3],
           "DISTINCT_COMPONENT_CANDIDATE": SERIES[1], "UNASSESSABLE": "#52514e", None: "#d9d8d4"}
LAB_SHORT = {"BROADCAST_EXPLAINED": "explained", "BROADCAST_COMPATIBLE_UNRESOLVED": "unresolved",
             "DISTINCT_COMPONENT_CANDIDATE": "distinct candidate", "UNASSESSABLE": "unassessable", None: "not significant"}


def load(sub, name):
    with open(os.path.join(OUT, sub, name)) as f:
        return json.load(f)


def heat(ax, M, taus, freqs, title, vmin, vmax, label=True):
    im = ax.imshow(np.clip(M, vmin, vmax), origin="lower", aspect="auto", cmap=SEQ, vmin=vmin, vmax=vmax,
                   extent=[freqs[0], freqs[-1], taus[0] - 0.5, taus[-1] + 0.5], interpolation="nearest")
    ax.set_xlabel("Doppler f (Hz)")
    if label:
        ax.set_ylabel("excess delay tau (samples; 1 = 586 m)")
    ax.set_title(title, fontsize=9)
    ax.grid(False)
    ax.axhline(0, color=GRID, lw=0.6)
    return im


def zdb(P, b):
    return 10 * np.log10(np.maximum(P, 1e-30) / b[:, None])


def fig_mechanism_maps():
    z = np.load(os.path.join(OUT, "mechanisms", "example_maps.npz"))
    taus, fr = z["taus"], z["freqs"]
    stages = [("obs", "observed: 003A LS taps -8..16"), ("static", "+ static paths -48..48"),
              ("mains", "+ measured mains-ripple lines"), ("parent", "+ slow zero-delay leakage (<= 3 Hz)")]
    fig, axs = plt.subplots(1, 5, figsize=(21, 4.8))
    from ..dsp.broadcast import delay_background
    for ax, (k, lab) in zip(axs, stages):
        P = z[f"map_{k}"]
        im = heat(ax, zdb(P, delay_background(P, fr)), taus, fr, lab, -3, 25, label=(k == "obs"))
    fig.colorbar(im, ax=axs[:4], label="dB over the per-delay background of each map", shrink=0.85, pad=0.01)
    A = 10 * np.log10(np.maximum(z["amb"], 1e-12))
    im2 = heat(axs[4], A, z["amb_taus"], z["amb_freqs"], "reference self-ambiguity |A(dtau, df)|^2", -60, 0, label=False)
    axs[4].set_xlabel("Doppler offset df (Hz)")
    axs[4].set_ylabel("delay offset dtau (samples)")
    fig.colorbar(im2, ax=axs[4], label="dB re peak", shrink=0.85)
    fig.suptitle("MEASURED RF (600 s run, one 2 s CPI): the same CPI after each stage of the broadcast-explanation model, "
                 "and the measured reference's own self-ambiguity. Peaks are unvalidated features.", fontsize=10)
    fig.savefig(os.path.join(OUT, "mechanisms", "fig_mechanism_stages.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_mechanism_counts():
    m = load("mechanisms", "mechanisms.json")
    stages = ["obs", "static", "mains", "parent", "parent_fullband"]
    names = ["observed\n(003A)", "+ static", "+ mains", "+ slow\nleakage", "(full-band\nleakage)"]
    fig, axs = plt.subplots(1, 2, figsize=(15, 4.6), gridspec_kw={"width_ratios": [1, 1.6]})
    ax = axs[0]
    x = np.arange(len(stages))
    for i, (key, lab, col) in enumerate((("z12_neg", "negative-delay control region", SERIES[0]),
                                         ("z12_pos", "positive delay", SERIES[1]))):
        v = np.array([[r["counts"][s][key] for s in stages] for r in m["real"]], float)
        mean = np.median(v, 0)
        ax.bar(x + (i - 0.5) * 0.36, mean, 0.34, color=col, label=lab)
        ax.errorbar(x + (i - 0.5) * 0.36, mean, yerr=[mean - np.percentile(v, 10, 0), np.percentile(v, 90, 0) - mean],
                    fmt="none", ecolor=INK2, elinewidth=0.8, capsize=2)
    ax.set_xticks(x, names)
    ax.set_ylabel("features per 2 s CPI: Z >= 12 dB over the per-delay background,\n"
                  "|tau| >= 3, |f| > 3 Hz (median, p10-p90)")
    ax.set_title(f"MEASURED: {len(m['real'])} CPIs of the 600 s run", fontsize=9)
    ax.legend(fontsize=7.5)
    ax = axs[1]
    scen = list(dict.fromkeys(s["scene"] for s in m["synthetic"]))
    w = 0.16
    for i, st in enumerate(stages[:4]):
        v = [np.mean([s["counts"][st]["z12_neg"] + s["counts"][st]["z12_pos"] for s in m["synthetic"]
                      if s["scene"] == sc]) for sc in scen]
        ax.bar(np.arange(len(scen)) + (i - 1.5) * w, v, w * 0.9, color=SERIES[i], label=names[i].replace("\n", " "))
    ax.set_xticks(np.arange(len(scen)), [s.split("_", 1)[1].replace("_", "\n") for s in scen], fontsize=7.5)
    ax.set_ylabel("features per CPI, same statistic (mean of 3 seeds)")
    ax.set_title("SYNTHETIC: one mechanism at a time (2 s CPIs)", fontsize=9)
    ax.legend(fontsize=7.5)
    fig.savefig(os.path.join(OUT, "mechanisms", "fig_mechanism_feature_counts.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_mains_spectrum():
    z = np.load(os.path.join(OUT, "mechanisms", "q_spectrum.npz"))
    f = z["f"]
    sel = (f > 0.4) & (f <= 1500)
    fig, ax = plt.subplots(figsize=(12, 4))
    ax.plot(f[sel], 10 * np.log10(z["phase_median"][sel]), color=SERIES[0], lw=1.0, label="phase part Im(q)")
    ax.plot(f[sel], 10 * np.log10(z["gain_median"][sel]), color=SERIES[1], lw=1.0, label="gain part Re(q)")
    for h in range(1, 26):
        ax.axvline(60 * h, color=GRID, lw=0.8, zorder=0)
    ax.set_xlabel("frequency of the modulation (Hz); vertical lines at multiples of 60 Hz")
    ax.set_ylabel("PSD of q (dB re direct path / Hz)")
    ax.set_title("MEASURED RF: relative residual q = e / (g r) of the direct path after static cancellation (median of "
                 "24 CPIs, 600 s run). Lines at h x 60 Hz = power-line ripple of the receivers.", fontsize=9)
    ax.legend()
    fig.savefig(os.path.join(OUT, "mechanisms", "fig_mains_ripple_spectrum.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_observed_predicted_residual():
    z = np.load(os.path.join(OUT, "real", "example_maps.npz"))
    real = load("real", "real.json")
    keys = sorted({k.split("__")[0] for k in z.files if "__O" in k})
    taus, fr = z["taus"], z["freqs"]
    for key in keys:
        rid, k0 = key.rsplit("_", 1)
        rec = next(p for p in real["per_cpi"] if p["k0"] == int(k0) and p["T"] == 2.0 and p["rid"].startswith(rid))
        O, Pr, R = (10 * np.log10(np.maximum(z[f"{key}__{n}"], 1e-30)) for n in ("O", "Pred", "R"))
        fig, axs = plt.subplots(1, 3, figsize=(17, 4.8), sharey=True)
        vmax = np.percentile(O, 99.97)
        vmin = vmax - 45
        for ax, M_, lab in zip(axs, (O, Pr, R), ("observed O (003A cancellation)", "predicted, broadcast-related O - R",
                                                   "residual R after the broadcast model")):
            im = heat(ax, M_, taus, fr, lab, vmin, vmax, label=(ax is axs[0]))
        for f in rec["features"]:
            axs[2].scatter([f["f_hz"]], [f["tau"]], s=40, facecolors="none", edgecolors=LAB_COL[f["label"]], linewidths=1.2)
        fig.colorbar(im, ax=axs, label="power re direct path (dB)", shrink=0.85)
        fig.suptitle(f"MEASURED RF - {rec['rid']} stream t = {rec['t0_s']:.1f} s (2 s CPI). Circles on the residual: "
                     f"orange = distinct candidate, amber = unresolved ({rec['summary']['BROADCAST_COMPATIBLE_UNRESOLVED']}), "
                     f"explained features not marked ({rec['n_explained']}). No physical target labels.", fontsize=9.5)
        fig.savefig(os.path.join(OUT, "real", f"fig_observed_predicted_residual_t{rec['t0_s']:.0f}.png"), dpi=120,
                    bbox_inches="tight")
        plt.close(fig)


def fig_background_over_time():
    z = np.load(os.path.join(OUT, "real", "background_timeseries.npz"))
    real = load("real", "real.json")
    per = sorted([p for p in real["per_cpi"] if p["rid"] == LONG and p["T"] == 2.0], key=lambda p: p["t0_s"])
    t = np.array([p["t0_s"] for p in per])
    fig, axs = plt.subplots(4, 1, figsize=(13, 10), sharex=True, gridspec_kw={"height_ratios": [2.2, 1, 1, 1]})
    B = 10 * np.log10(z["b"]).T
    im = axs[0].imshow(B, origin="lower", aspect="auto", cmap=SEQ, extent=[z["t"][0], z["t"][-1] + 2, z["taus"][0] - 0.5,
                                                                            z["taus"][-1] + 0.5],
                       vmin=np.percentile(B, 2), vmax=np.percentile(B, 99.5), interpolation="nearest")
    axs[0].set_ylabel("delay tau (samples)")
    axs[0].grid(False)
    fig.colorbar(im, ax=axs[0], label="per-delay residual background (dB re direct)", pad=0.01)
    axs[0].set_title("MEASURED RF (600 s run, every valid 2 s CPI): residual background and model quantities over time; "
                     "gaps = intervals rejected by the validity gate", fontsize=9.5)
    axs[1].plot(t, [p["model"]["suppression_db"] for p in per], ".", color=SERIES[0], label="broadcast model")
    axs[1].plot(t, [p["model"]["obs_suppression_db"] for p in per], ".", color=SERIES[1], label="003A cancellation")
    axs[1].set_ylabel("suppression (dB)")
    axs[1].legend(fontsize=8, ncol=2)
    mh = [p["model"]["mains_hz"] for p in per]
    axs[2].plot(t, [m if m else np.nan for m in mh], ".", color=SERIES[2])
    axs[2].set_ylabel("mains frequency (Hz)")
    for lab, col in (("BROADCAST_COMPATIBLE_UNRESOLVED", LAB_COL["BROADCAST_COMPATIBLE_UNRESOLVED"]),
                     ("DISTINCT_COMPONENT_CANDIDATE", LAB_COL["DISTINCT_COMPONENT_CANDIDATE"])):
        axs[3].plot(t, [p["summary"][lab] for p in per], ".", color=col, label=LAB_SHORT[lab])
    axs[3].set_ylabel("features per CPI")
    axs[3].legend(fontsize=8)
    axs[3].axvline(SPLIT_S, color=INK2, lw=0.8, ls="--")
    axs[3].set_xlabel("stream time (s); dashed: training / test split")
    fig.savefig(os.path.join(OUT, "real", "fig_background_over_time.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_false_alarm():
    cal = load("calibrate", "calibration.json")
    real = load("real", "real.json")
    fig, axs = plt.subplots(1, 3, figsize=(16, 4.4))
    for ax, T in zip(axs, ("1.0", "2.0", "4.0")):
        c = cal[T]
        per = [p for p in real["per_cpi"] if p["rid"] == LONG and p["T"] == float(T) and p["t0_s"] >= SPLIT_S]
        for v, lab, col in ((c["max_pos_db"], f"unrelated-ref controls, train (n={len(c['max_pos_db'])})", SERIES[0]),
                            ([p["max_pos_db"] for p in per], f"real residual, positive region, test (n={len(per)})", SERIES[1]),
                            ([p["max_neg_db"] for p in per], f"real residual, negative control region, test", SERIES[2])):
            v = np.sort(v)
            if len(v):
                ax.step(v, 1 - np.arange(len(v)) / len(v), where="post", color=col, label=lab)
        zz = np.linspace(8, 16, 200)
        ccdf = 1 - (1 - np.exp(-10 ** (zz / 10))) ** c["m_eff"]
        ax.plot(zz, ccdf, color=INK2, lw=1, ls=":", label=f"fitted law, m_eff = {c['m_eff']:.0f}")
        ax.axvline(c["z_map_db"], color=INK2, lw=1, ls="--")
        ax.set_yscale("log")
        ax.set_ylim(5e-3, 1.1)
        ax.set_xlabel("map maximum of Z (dB)")
        ax.set_title(f"T = {T} s: threshold {c['z_map_db']:.2f} dB (alpha 0.01 per map)", fontsize=9)
        if T == "1.0":
            ax.set_ylabel("fraction of maps with max >= x")
        ax.legend(fontsize=7)
    fig.suptitle("MEASURED RF: whole-map false-alarm calibration (maximum statistic of the residual map)", fontsize=10)
    fig.savefig(os.path.join(OUT, "real", "fig_false_alarm_calibration.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_preservation():
    inj = load("inject", "inject.json")
    test = inj["test"]
    fig, axs = plt.subplots(1, 3, figsize=(17, 4.8), gridspec_kw={"width_ratios": [1.3, 1.3, 1]})
    names = [f"({e['tau']}, {e['f']:+g} Hz)" for e in test[0]["echo"]]
    x = np.arange(len(names))
    ax = axs[0]
    for i, (key, lab, col) in enumerate((("retention_obs_db", "after 003A cancellation", SERIES[1]),
                                         ("retention_model_db", "after the broadcast model", SERIES[0]))):
        v = np.array([[e[key] for e in r["echo"]] for r in test])
        med = np.median(v, 0)
        ax.bar(x + (i - 0.5) * 0.36, med, 0.34, color=col, label=lab)
        ax.errorbar(x + (i - 0.5) * 0.36, med, yerr=[med - v.min(0), v.max(0) - med], fmt="none", ecolor=INK2, capsize=2,
                    elinewidth=0.8)
    ax.set_xticks(x, names, rotation=30, fontsize=8)
    ax.set_ylabel("echo power kept at its cell (dB; median, min-max)")
    ax.set_title("retention of injected echoes", fontsize=9)
    ax.legend(fontsize=8)
    ax = axs[1]
    v = np.array([[e["mds_distinct_db"] if e["mds_distinct_db"] is not None else np.nan for e in r["echo"]] for r in test])
    s = np.array([[e["mds_sig_db"] if e["mds_sig_db"] is not None else np.nan for e in r["echo"]] for r in test])
    for arr, lab, col, dx in ((s, "significant (any label)", SERIES[2], -0.18), (v, "labelled distinct candidate", SERIES[1], 0.18)):
        first = True
        for i in range(arr.shape[1]):
            ok = arr[:, i][~np.isnan(arr[:, i])]
            if len(ok):
                ax.scatter(np.full(len(ok), i + dx), ok, s=12, color=col, alpha=0.6, label=lab if first else None)
                first = False
                ax.plot([i + dx - 0.12, i + dx + 0.12], [np.median(ok)] * 2, color=INK2, lw=1.5)
            ax.text(i + dx, -20, f"{len(ok)}/{arr.shape[0]}", ha="center", fontsize=6.5, color=col)
    ax.set_xticks(x, names, rotation=30, fontsize=8)
    ax.set_ylabel("minimum level (dB re direct path)")
    ax.set_ylim(-80, -18)
    ax.set_title("detection sensitivity per CPI (count = CPIs reaching it)", fontsize=9)
    ax.legend(fontsize=8)
    ax = axs[2]
    labs = ["DISTINCT_COMPONENT_CANDIDATE", "BROADCAST_COMPATIBLE_UNRESOLVED", "BROADCAST_EXPLAINED", None]
    bottom = np.zeros(len(names))
    for lab in labs:
        cnt = np.array([sum(r["echo"][i]["label_at_high"] == lab for r in test) for i in range(len(names))])
        ax.barh(x, cnt, left=bottom, color=LAB_COL[lab], label=LAB_SHORT[lab])
        bottom += cnt
    ax.set_yticks(x, names, fontsize=8)
    ax.set_xlabel(f"CPIs (of {len(test)}) - label at {inj['levels_db'][-1]:g} dB")
    ax.set_title("classification stability", fontsize=9)
    ax.legend(fontsize=7, loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=2)
    fig.suptitle("SYNTHETIC-INJECTED-ON-MEASURED: echoes added to held-out 2 s CPIs of the 600 s run (files unchanged)",
                 fontsize=10)
    fig.savefig(os.path.join(OUT, "inject", "fig_component_preservation.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_synthetic_controls():
    syn = load("synthetic", "synthetic.json")
    conds = list(dict.fromkeys(s["cond"] for s in syn["scenes"]))
    fig, ax = plt.subplots(figsize=(14, 4.6))
    labs = ["BROADCAST_EXPLAINED", "BROADCAST_COMPATIBLE_UNRESOLVED", "DISTINCT_COMPONENT_CANDIDATE", "UNASSESSABLE"]
    bottom = np.zeros(len(conds))
    for lab in labs:
        v = np.array([np.mean([s["summary"][lab] for s in syn["scenes"] if s["cond"] == c]) for c in conds])
        ax.bar(np.arange(len(conds)), v, 0.6, bottom=bottom, color=LAB_COL[lab], label=LAB_SHORT[lab])
        bottom += v
    for i, c in enumerate(conds):
        sc = [s for s in syn["scenes"] if s["cond"] == c]
        tr = [x for s in sc for x in s["caf_truth"]]
        sp = [x for s in sc for x in s["spec_truth"]]
        txt = []
        if tr:
            txt.append(f"echo {sum(bool(x['match']) and x['match']['label'] == 'DISTINCT_COMPONENT_CANDIDATE' for x in tr)}/{len(tr)}")
        if sp:
            txt.append(f"spec {sum(bool(x['match']) and x['match']['label'] == 'DISTINCT_COMPONENT_CANDIDATE' for x in sp)}/{len(sp)}")
        fp = sum(len([d for d in s["distinct"] if not any(abs(d['tau'] - x['tau']) <= 1 for x in s['caf_truth'])]) for s in sc)
        txt.append(f"other distinct {fp}")
        ax.text(i, bottom[i] + 0.5, "\n".join(txt), ha="center", fontsize=7)
    ax.set_xticks(np.arange(len(conds)), [c.split("_", 1)[1].replace("_", "\n") for c in conds], fontsize=7.5)
    ax.set_ylabel("delay-Doppler features per CPI (mean of seeds)")
    ax.set_ylim(0, bottom.max() * 1.35)
    ax.legend(fontsize=8, ncol=4)
    ax.set_title("SYNTHETIC control scenes (2 s CPIs, measured-like impairments): labels; text = true components "
                 "labelled distinct / total, and distinct labels not at a true component", fontsize=9)
    fig.savefig(os.path.join(OUT, "synthetic", "fig_synthetic_controls.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_spectral_example():
    z = np.load(os.path.join(OUT, "real", "example_maps.npz"))
    keys = sorted({k.split("__")[0] for k in z.files if "__spec_f" in k})
    if not keys:
        return
    k = keys[0]
    f, ps, ex = z[f"{k}__spec_f"], z[f"{k}__spec_Ps"], z[f"{k}__spec_excess_s"]
    fig, axs = plt.subplots(2, 1, figsize=(12, 6), sharex=True)
    axs[0].plot(f / 1e3, 10 * np.log10(ps), color=SERIES[0], lw=0.8)
    axs[0].set_ylabel("residual PSD (dB, arb.)")
    axs[1].plot(f / 1e3, 10 * np.log10(ex), color=SERIES[1], lw=0.8)
    axs[1].axhline(3.0, color=INK2, ls="--", lw=1)
    axs[1].set_ylabel("excess over local median (dB)")
    axs[1].set_xlabel("channel frequency (kHz)")
    axs[0].set_title("MEASURED RF: surveillance residual spectrum after the broadcast model (reconstructed-reference "
                     "regressors), one 2 s CPI; dashed: 3 dB minimum line excess", fontsize=9)
    fig.savefig(os.path.join(OUT, "real", "fig_spectral_residual_example.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def fig_doppler_track(rid="20261018_000007_dual_capture_60s_1024000", taus=(18, 22)):
    real = load("real", "real.json")
    per = sorted([p for p in real["per_cpi"] if p["rid"] == rid and p["T"] == 2.0], key=lambda p: p["t0_s"])
    fig, ax = plt.subplots(figsize=(10, 4))
    for p in per:
        ax.axvspan(p["t0_s"], p["t0_s"] + 2.0, color=GRID, alpha=0.35, lw=0)
        for f in p["features"]:
            if taus[0] <= f["tau"] <= taus[1] and abs(f["f_hz"]) > 0.5:
                ax.scatter(p["t0_s"] + 1.0, f["f_hz"], s=12 + 6 * max(0.0, f["Z_res_db"] - 11), color=LAB_COL[f["label"]],
                           edgecolors="none", label=LAB_SHORT[f["label"]])
                ax.annotate(f"{f['tau']}", (p["t0_s"] + 1.0, f["f_hz"]), textcoords="offset points", xytext=(4, 3),
                            fontsize=7, color=INK2)
    h, lab = ax.get_legend_handles_labels()
    uniq = dict(zip(lab, h))
    ax.legend(uniq.values(), uniq.keys(), fontsize=8)
    ax.axhline(0, color=INK2, lw=0.6)
    ax.set_xlabel("stream time (s); shaded = valid 2 s CPIs")
    ax.set_ylabel("Doppler f (Hz); f > 0 closing")
    ax.set_title(f"MEASURED RF ({rid[:15]}): residual features at excess delay {taus[0]}-{taus[1]} samples "
                 f"(10.5-12.9 km), label and delay annotated. Unvalidated; no target label.", fontsize=9)
    fig.savefig(os.path.join(OUT, "real", "fig_real_doppler_track_171010.png"), dpi=120, bbox_inches="tight")
    plt.close(fig)


def main():
    for fn in (fig_mechanism_maps, fig_mechanism_counts, fig_mains_spectrum, fig_observed_predicted_residual,
               fig_background_over_time, fig_false_alarm, fig_preservation, fig_synthetic_controls, fig_spectral_example,
               fig_doppler_track):
        try:
            fn()
            print("ok", fn.__name__)
        except FileNotFoundError as e:
            print("skipped", fn.__name__, e)


if __name__ == "__main__":
    main()
