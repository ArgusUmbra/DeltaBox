"""RESEARCH ONLY (Phase 5 Task 005A): figures from bench.json / validate.json / features/*.csv.
  fig_005a_1_root_cause.png     per recording: invalid-block fraction vs fraction of low-deviation blocks; CPI yield
  fig_005a_2_block_level.png    pooled block-level reference deviation (valid vs invalid); coherence vs delay error
  fig_005a_3_calibration.png    phase prediction error and 2-sigma coverage vs gap length (fixed / adaptive / smoother)
  fig_005a_4_coverage.png       CPIs per recording: 003B gate vs research counts (predsync/0, syncrel/1)
python -m deltabox.research.sync005a_figures <phase5_task005a dir>"""
import csv
import json
import os
import sys

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

INK, MUTED, GRID = "#1f2328", "#57606a", "#d0d7de"
C1, C2, C3, C4 = "#2a6fdb", "#e07b00", "#1a7f37", "#8250df"
plt.rcParams.update({"font.size": 9, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED,
                     "ytick.color": MUTED, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
                     "axes.spines.top": False, "axes.spines.right": False})
ORDER = ["r123213", "r123934", "r124648", "r153516", "h170700", "h171010", "h214711", "h214926", "h600",
         "T2o", "T3o", "T2r", "T3r"]
GROUP = {"r": ("Oct 18 day (replayed)", MUTED), "h": ("Oct 18 evening (Phase 3)", C1),
         "o": ("003C originals (Oct 22)", C2), "rr": ("003C repeats (Oct 23)", C3)}


def group(l):
    return "o" if l in ("T2o", "T3o") else "rr" if l in ("T2r", "T3r") else l[0]


def fig1(d, b):
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.2))
    a = ax[0]
    seen = set()
    for l in ORDER:
        m = b["runs"][l]
        g = group(l)
        lab = GROUP[g][0] if g not in seen else None
        seen.add(g)
        a.plot(100 * m["frac_blocks_dev_below_15k"], 100 * (1 - m["valid_fraction"]), "o", ms=7, color=GROUP[g][1],
               mec="white", mew=1.2, label=lab)
        if 100 * (1 - m["valid_fraction"]) > 1.5 or 100 * m["frac_blocks_dev_below_15k"] > 2:
            a.annotate(l, (100 * m["frac_blocks_dev_below_15k"], 100 * (1 - m["valid_fraction"])), xytext=(5, 2),
                       textcoords="offset points", fontsize=7, color=MUTED)
    a.text(0.4, 3.2, "unlabelled cluster: T2r, T3r, h170700,\nh171010, h214711, r153516", fontsize=7, color=MUTED)
    a.set_xlabel("blocks with reference FM deviation < 15 kHz [%]")
    a.set_ylabel("invalid blocks [%]")
    a.set_title("Invalid blocks follow programme content", loc="left", fontsize=9)
    a.legend(fontsize=7, frameon=False, loc="upper left")
    a = ax[1]
    for l in ORDER:
        m = b["runs"][l]
        g = group(l)
        steps_min = len(m["steps"]) / (m["blocks"] * 0.05 / 60)
        a.plot(m["invalid_episodes_per_min"], m["cpi_003b_per_min"], "o", ms=4 + 1.2 * min(steps_min, 25), color=GROUP[g][1],
               mec="white", mew=1.2, alpha=0.9)
        dy = {"T2r": 6, "h214711": -9, "r153516": 5, "h170700": -8, "h171010": 5, "T3r": -9, "h600": -9, "T2o": 6,
              "T3o": -10}.get(l, 3)
        a.annotate(l, (m["invalid_episodes_per_min"], m["cpi_003b_per_min"]), xytext=(7, dy),
                   textcoords="offset points", fontsize=7, color=MUTED)
    x = np.linspace(0, 150, 200)
    a.plot(x, 28 * np.exp(-4 * x / 60), color=MUTED, lw=0.8, ls="--")
    a.text(62, 7.0, "dashed: 28 grid positions x P(clean 4 s span),\nPoisson episodes; marker area ~ steps/min", fontsize=7, color=MUTED)
    a.set_xlabel("invalid episodes per minute")
    a.set_ylabel("accepted 003B CPIs per minute (frozen gate)")
    a.set_title("CPI yield: episode rate, then sample-loss steps (marker size)", loc="left", fontsize=9)
    fig.tight_layout()
    fig.savefig(os.path.join(d, "fig_005a_1_root_cause.png"), dpi=150)
    plt.close(fig)


def fig2(d, v):
    fig, ax = plt.subplots(1, 2, figsize=(11, 3.9))
    a = ax[0]
    devv, devi = [], []
    for l in ORDER:
        for r in csv.DictReader(open(os.path.join(d, "bench", "features", f"{l}.csv"))):
            (devv if r["ok"] == "True" else devi).append(float(r["ref_dev_hz"]) / 1e3)
    bins = np.linspace(0, 60, 61)
    a.hist(devv, bins=bins, density=True, histtype="step", lw=1.6, color=C1, label=f"valid blocks (n={len(devv)})")
    a.hist(devi, bins=bins, density=True, histtype="step", lw=1.6, color=C2, label=f"invalid blocks (n={len(devi)})")
    a.set_xlabel("reference FM deviation in the 50 ms block [kHz]")
    a.set_ylabel("density")
    a.set_title("All 13 recordings pooled", loc="left", fontsize=9)
    a.legend(fontsize=7, frameon=False)
    a = ax[1]
    for c, col in (("MEASURED", C1), ("LOW_INFO_CONFIRMED", C2)):
        cur = [v["per_run"][l]["V2"]["coherence_vs_delay_error"].get(c) for l in ("T2o", "T3o", "h214926", "h600")]
        cur = [x for x in cur if x]
        if not cur:
            continue
        off = cur[0]["offsets_samples"]
        med = np.median([x["median_abs_rho"] for x in cur], 0)
        a.plot(off, med, "o-", lw=1.6, ms=5, color=col, label=c.replace("_", " ").lower())
    a.set_xlabel("delay error applied [channel samples]")
    a.set_ylabel("|coherence| after correction")
    a.set_title("Low-information blocks: coherence is blind to timing", loc="left", fontsize=9)
    a.legend(fontsize=7, frameon=False, loc="lower left")
    fig.tight_layout()
    fig.savefig(os.path.join(d, "fig_005a_2_block_level.png"), dpi=150)
    plt.close(fig)


def fig3(d, v):
    fig, ax = plt.subplots(1, 2, figsize=(11, 3.9))
    sets = ("h214926", "h214711", "T3o", "h600")
    gaps = ["1", "2", "4", "10"]
    for tag, col, name in (("f", MUTED, "fixed KF (003C-C)"), ("a", C1, "adaptive KF"), ("s", C3, "RTS smoother (two-sided)")):
        rms, cov = [], []
        for g in gaps:
            rr, cc = [], []
            for l in sets:
                V = v["per_run"][l]["V1"]
                V = V["test_half"] if l == "h600" else V
                if g in V and tag in V[g]:
                    rr.append(V[g][tag]["rms_P"])
                    cc.append(V[g][tag]["cov2_P"])
            rms.append(np.median(rr) if rr else np.nan)
            cov.append(np.min(cc) if cc else np.nan)
        x = [int(g) for g in gaps]
        ax[0].plot(x, rms, "o-", color=col, lw=1.6, ms=5, label=name)
        ax[1].plot(x, cov, "o-", color=col, lw=1.6, ms=5, label=name)
    ax[0].set_xscale("log"); ax[1].set_xscale("log")
    for a in ax:
        a.set_xticks([1, 2, 4, 10]); a.set_xticklabels(["1", "2", "4", "10"]); a.set_xlabel("gap length [50 ms blocks]")
    ax[0].set_ylabel("phase prediction error, RMS [rad]")
    ax[0].set_title("Median over 4 recordings incl. the two noisiest", loc="left", fontsize=9)
    ax[1].axhline(0.95, color=MUTED, lw=0.8, ls="--")
    ax[1].text(1.05, 0.953, "target 95 %", fontsize=7, color=MUTED)
    ax[1].set_ylabel("2-sigma coverage, worst recording")
    ax[1].set_ylim(0.6, 1.01)
    ax[1].set_title("Is the stated uncertainty honest?", loc="left", fontsize=9)
    ax[1].legend(fontsize=7, frameon=False, loc="lower left")
    fig.tight_layout()
    fig.savefig(os.path.join(d, "fig_005a_3_calibration.png"), dpi=150)
    plt.close(fig)


def fig4(d, v):
    fig, ax = plt.subplots(figsize=(11, 3.8))
    labs = [l for l in ORDER if l != "h600"]
    w = 0.2
    x = np.arange(len(labs))
    for j, (k, col, name) in enumerate((("gate_003b", INK, "003B gate (frozen, evidence)"), ("predsync0", MUTED, "predsync/0 (research)"),
                                        ("v1_bridged", C1, "syncrel/1 bridged (research)"),
                                        ("v1_bridged_wide", C3, "syncrel/1 + wide window (research)"))):
        vals = [v["coverage"][l][k] for l in labs]
        ax.bar(x + (j - 1.5) * w, vals, width=w - 0.02, color=col, label=name)
    ax.set_xticks(x)
    ax.set_xticklabels(labs, fontsize=8)
    ax.set_ylabel("2 s CPIs (grid of 28 per 60 s)")
    c6 = v["coverage"]["h600"]
    ax.set_title(f"CPI coverage per recording (600 s run, not shown: 003B {c6['gate_003b']}, predsync/0 {c6['predsync0']}, "
                 f"syncrel/1 {c6['v1_bridged']}, +wide {c6['v1_bridged_wide']})", loc="left", fontsize=9)
    ax.legend(fontsize=7, frameon=False, ncol=4, loc="upper left")
    ax.set_ylim(0, 32)
    fig.tight_layout()
    fig.savefig(os.path.join(d, "fig_005a_4_coverage.png"), dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    d = sys.argv[1]
    b = json.load(open(os.path.join(d, "bench", "bench.json")))
    v = json.load(open(os.path.join(d, "validate", "validate.json")))
    fig1(d, b)
    fig2(d, v)
    fig3(d, v)
    fig4(d, v)
    print("ok")
