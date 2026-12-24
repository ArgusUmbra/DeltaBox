"""Phase 4 Task 003C: figures and the generated Markdown report of one control analysis (control_003c.analyse)."""
import os

import numpy as np

CONF_STYLE = {"T0": ("#6b6b6b", "T0 both terminated"), "T1": ("#1f77b4", "T1 surveillance terminated"),
              "T2": ("#d62728", "T2 antennas swapped"), "T3": ("#2ca02c", "T3 normal")}


def _mark(ax, synthetic):
    ax.text(0.01, 0.98, "SYNTHETIC TEST FIXTURE" if synthetic else "MEASURED", transform=ax.transAxes, va="top",
            fontsize=9, fontweight="bold", color="#b00000" if synthetic else "#000000")


def figures(out, arrays, per, dd, hist, p, synthetic):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    files = []
    b = p["analysis"]["b26"]
    for lb, title in (("ref", "reference receiver chain"), ("surv", "surveillance receiver chain")):
        fig, ax = plt.subplots(figsize=(11, 4.2))
        for cid in sorted(arrays):
            f, ps = arrays[cid][lb]
            inp = per[cid]["channels"][lb]["input"]
            c, name = CONF_STYLE[cid]
            ax.plot(f / 1e3, 10 * np.log10(np.maximum(ps, 1e-30)), lw=0.7, color=c, label=f"{name} ({inp})")
        off = next(iter(per.values()))["station_offset_hz"]
        ax.axvline(off / 1e3, color="k", lw=0.5, ls=":")
        ax.axvspan((off + b["station_rel_center_hz"] - b["width_hz"] / 2) / 1e3,
                   (off + b["station_rel_center_hz"] + b["width_hz"] / 2) / 1e3, color="#ffbf00", alpha=0.3,
                   label="B26 preselected band")
        ax.set_xlabel("baseband offset from the tuned centre (kHz)")
        ax.set_ylabel("PSD (dBFS/Hz)")
        ax.set_title(f"60 s mean spectrum, {title} (same gain in every configuration)")
        ax.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=5, frameon=False)
        _mark(ax, synthetic)
        fn = f"fig_spectra_{lb}.png"
        fig.tight_layout()
        fig.savefig(os.path.join(out, fn), dpi=110, bbox_inches="tight")
        plt.close(fig)
        files.append(fn)
    fig, axs = plt.subplots(1, 2, figsize=(11, 3.8), sharey=False)
    off = next(iter(per.values()))["station_offset_hz"]
    for ax, lb in zip(axs, ("ref", "surv")):
        for cid in sorted(arrays):
            f, ps = arrays[cid][lb]
            m = (f >= off) & (f <= off + 60e3)
            c, name = CONF_STYLE[cid]
            ax.plot((f[m] - off) / 1e3, 10 * np.log10(np.maximum(ps[m], 1e-30)), lw=0.8, color=c, label=name)
        ax.axvspan((b["station_rel_center_hz"] - b["width_hz"] / 2) / 1e3,
                   (b["station_rel_center_hz"] + b["width_hz"] / 2) / 1e3, color="#ffbf00", alpha=0.3)
        ax.set_xlabel("offset from the station carrier (kHz)")
        ax.set_ylabel("PSD (dBFS/Hz)")
        ax.set_title(f"{lb} chain: station +0..60 kHz (raw channel)")
        _mark(ax, synthetic)
    axs[0].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_b26_zoom.png"), dpi=110)
    plt.close(fig)
    files.append("fig_b26_zoom.png")
    t3 = dd.get("T3")
    if t3 and t3.get("per_cpi") and hist:
        fig, ax = plt.subplots(figsize=(7, 3.6))
        bins = np.arange(10, 31, 0.5)
        ax.hist(hist["suppression_db"], bins=bins, density=True, alpha=0.5, color="#888888",
                label=f"historical {hist['run_id'][:15]} ({hist['cpis']} CPIs)")
        ax.hist([x["suppression_db"] for x in t3["per_cpi"]], bins=bins, density=True, alpha=0.6, color="#2ca02c",
                label=f"T3 ({len(t3['per_cpi'])} CPIs)")
        ax.set_xlabel("broadcast-model suppression per 2 s CPI (dB)")
        ax.set_ylabel("density")
        ax.legend(fontsize=8)
        _mark(ax, synthetic)
        fig.tight_layout()
        fig.savefig(os.path.join(out, "fig_t3_vs_historical.png"), dpi=110)
        plt.close(fig)
        files.append("fig_t3_vs_historical.png")
    return files


def _f(x, nd=1):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def write_report(path, res, figs):
    L = [f"# Delta Box 003C control analysis", "",
         f"**Data:** {res['label']}  ", f"**Status:** {res['status']}  ",
         f"**Protocol:** `{res['protocol']['id']}` sha256 `{res['protocol']['sha256'][:16]}`  ",
         f"**Code fingerprint:** `{res['code_fingerprint']}`; {res['analysis_version']}, {res['rxnull_version']}", "",
         "Nothing in this report is a passive-radar detection, a target, an independent transmitter or a paranormal "
         "observation. Terminated-input captures are receiver controls and never reach the delay-Doppler classifier.",
         "", "## 1. Capture integrity", "",
         "| Run | Config | Gate | Role | Reasons | Warnings |", "|---|---|---|---|---|---|"]
    for c in res["captures"]:
        L.append(f"| `{c['run_id']}` | {c['config_id']} | {c['status']} | {c['role']} | {'; '.join(c['reasons']) or '-'} | "
                 f"{'; '.join(c['warnings']) or '-'} |")
    if not res["captures"]:
        L.append("| (no 003C capture found) | | | | | |")
    if res["missing"]:
        L += ["", f"Missing configurations: {', '.join(res['missing'])}."]
    low = [(c["run_id"], c["config_id"], lb, v) for c in res["captures"]
           for lb, v in (res["gates"][c["run_id"]].get("verification") or {}).items() if v.get("low_input")]
    if low:
        L += ["", "Terminated-input low-level rule (protocol revision 2): a terminated receiver at the ADC floor is an "
                  "EXPECTED experimental condition, not a healthy antenna signal; the deaf receiver state is not "
                  "excluded for it.", "",
              "| Run | Config | Chain | Signal class | Pinned / segments | Invalid segments | Pre-check |", "|---|---|---|---|---|---|---|"]
        for rid, cid, lb, v in low:
            li = v["low_input"]
            L.append(f"| `{rid}` | {cid} | {lb} | {v['signal_class']} | {li['pinned_segments']} / {li['segments']} | "
                     f"{len(li['invalid_segments'])} | {v.get('precheck_health') or '-'} |")
    L += ["", "## 2. Receiver configuration", "",
          "| Config | Chain | USB role | Port path | Serial | Tuner | Gain (dB) | Centre (Hz) | Rate | AGC | Input | Connected | Warm-up |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for cid, rid in sorted(res["primary"].items()):
        g = res["gates"][rid]
        cap = g.get("capture", {})
        for lb, r in (cap.get("receivers") or {}).items():
            con = ((cap.get("connections") or {}).get(lb) or {}).get("description", "-")
            L.append(f"| {cid} | {lb} | {r['role']} | `{r['usb_port_path']}` | {r['serial']} | {r['tuner']} | "
                     f"{_f((r['gain_tenth_db'] or 0) / 10)} | {r['center_freq_hz']} | {r['sample_rate']} | "
                     f"tuner {r['tuner_agc']}, RTL {r['rtl_agc']} | {r['input']} | {con} | {cap.get('warmup_s')} s |")
        if cap.get("operator_notes"):
            L.append(f"| {cid} | notes | {cap['operator_notes']} | | | | | | | | | | |")
    L += ["", "## 3. Synchronisation (live monitor, 50 ms blocks)", "",
          "| Config | Sync expected | Blocks | Valid | Valid fraction | Longest valid stretch (blocks / s) | "
          "Lock transitions | Unlocks by cause | Steps | Reading |", "|---|---|---|---|---|---|---|---|---|---|"]
    for cid, x in sorted(res["per_capture"].items()):
        s = x["sync"]
        lv = s.get("longest_valid_run_blocks")
        unl = ", ".join(f"{k} {v}" for k, v in sorted((s.get("unlocks_by_cause") or {}).items())) or "-"
        L.append(f"| {cid} | {s['sync_expected']} | {s.get('blocks', '-')} | {s.get('valid_blocks', '-')} | "
                 f"{_f(s.get('valid_fraction'), 3)} | {_f(lv)} / {_f(s.get('longest_valid_run_s'), 2)} | "
                 f"{s.get('locks', '-')} | {unl} | {s.get('steps', '-')} | "
                 f"{s.get('reading', 'live_sync.json not available')} |")
    L += ["", "A lock transition marks a change of the per-block measurement validity (an unlock 'via "
              "measurement_failed' is one 50 ms block whose own timing measurement was not confident); it is not by "
              "itself a loss of synchronisation. The 003B CPI gate needs every block of a CPI and its guards valid."]
    L += ["", "## 4. Spectra (absolute scale, dBFS/Hz)", "",
          "| Config | Chain | Input | Floor dBFS/Hz | Total dBFS | DC line dBFS | Station band excess dB | Lines (recurrent) |",
          "|---|---|---|---|---|---|---|---|"]
    for cid, x in sorted(res["per_capture"].items()):
        for lb, c in x["channels"].items():
            L.append(f"| {cid} | {lb} | {c['input']} | {_f(c['noise_floor_dbfs_hz'])} | {_f(c['total_power_dbfs'])} | "
                     f"{_f(c['dc_line_dbfs'])} | {_f(c['station']['excess_db'])} | {len(c['lines'])} ({c['recurrent_lines']}) |")
    L += ["", "## 5. Preselected band B26 (station +24.4 to +28.6 kHz)", "",
          "Raw channel, B26 against neighbouring bands (60 s mean). On a terminated input this is the primary B26 "
          "measurement. On an antenna-connected input the band lies inside the broadcast spectrum, whose shape sets the "
          "neighbour spread and hence a high threshold: there the 003B residual statistic below is the relevant one.", "",
          "| Config | Chain | Input | Excess dB | Threshold dB | Detected | Blocks detected | Excess density | Upper limit | Lines in band |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for cid, x in sorted(res["per_capture"].items()):
        for lb, c in x["channels"].items():
            b = c["b26"]
            L.append(f"| {cid} | {lb} | {c['input']} | {_f(b['excess_db'], 2)} | {_f(b['threshold_db'], 2)} | {b['detected']} | "
                     f"{_f(b['block_detected_fraction'], 2)} | {_f(b['excess_density_dbfs_hz'])} | "
                     f"{_f(b['upper_limit_density_dbfs_hz'])} | {len(c['b26_lines'])} |")
    if res["delay_doppler"]:
        L += ["", "003B band detector at B26 (T2/T3, 2 s CPIs, every valid capture pooled). Surveillance chain: the 003B "
                  "surveillance residual e_s; reference chain: the same detector on the reference's non-FM residual e_r.", "",
              "| Config | Captures | CPIs (assessable) | Chain | B26 feature (fraction) | Median statistic / threshold dB | "
              "Median excess density | Median upper limit |", "|---|---|---|---|---|---|---|---|"]
        for cid, v in sorted(res["delay_doppler"].items()):
            s = v.get("summary")
            if not s or not s["cpis"]:
                L.append(f"| {cid} | {len(v.get('runs', []))} | 0 | - | - | - | - | - |")
                continue
            for lb in ("surv", "ref"):
                c = s["b26_chain"][lb]
                L.append(f"| {cid} | {len(v.get('runs', []))} | {s['cpis']} ({s['assessable']}) | {lb} | "
                         f"{c['cpis_with_feature']} ({_f(c['fraction'], 2)}) | {_f(c['stat_db_median'], 2)} / "
                         f"{_f(c['threshold_db_median'], 2)} | {_f(c['excess_density_dbfs_hz_median'])} | "
                         f"{_f(c['upper_limit_density_dbfs_hz_median'])} |")
    L += ["", f"Channel-extraction gain at B26 (links 003B residual densities to the raw scale): "
              f"{res['channel_gain_db_b26']:+.2f} dB.", "", "## 6. Receiver spur observations (recurrent lines)", ""]
    for cid, x in sorted(res["per_capture"].items()):
        for lb, c in x["channels"].items():
            rec = sorted([ln for ln in c["lines"] if ln["recurrent"]], key=lambda ln: -ln["excess_db"])[:25]
            if not rec:
                continue
            L += [f"**{cid} {lb} ({c['input']})**", "", "| Baseband kHz | Station-rel kHz | Excess dB | Power dBFS | Persistence | Context |",
                  "|---|---|---|---|---|---|"]
            for ln in rec:
                L.append(f"| {ln['f_hz'] / 1e3:+.2f} | {ln['station_rel_hz'] / 1e3:+.2f} | {ln['excess_db']:.1f} | "
                         f"{ln['power_dbfs']:.1f} | {ln['persistence']:.2f} | {ln['context']} |")
            L.append("")
        if x["shared_lines"]:
            L.append(f"{cid}: {len(x['shared_lines'])} recurrent line(s) at the same frequency in both chains "
                     f"(SHARED_FREQUENCY; coupling not established).")
            L.append("")
    L += ["## 7. Broadcast-model suppression and negative-delay controls (T2/T3, unchanged 003B pipeline)", ""]
    if res["delay_doppler"]:
        L += ["| Config | CPIs | Suppression median [p10, p90] dB | CPIs with distinct | Mirror-null CPIs with distinct | "
              "Negative-delay control exceedances | Unrelated-reference exceedances |", "|---|---|---|---|---|---|---|"]
        for cid, v in sorted(res["delay_doppler"].items()):
            s = v.get("summary")
            if s and s["cpis"]:
                L.append(f"| {cid} | {s['cpis']} | {_f(s['suppression_db_median'])} [{_f(s['suppression_db_p10_p90'][0])}, "
                         f"{_f(s['suppression_db_p10_p90'][1])}] | {s['cpis_with_distinct']} | {s['cpis_with_mirror_distinct']} | "
                         f"{s['cpis_with_control_exceed']} | {s['unrelated_ref_exceed']} |")
            else:
                L.append(f"| {cid} | 0 | {'; '.join(v.get('readings', [])) or '-'} | | | | |")
        L += ["", "A distinct candidate is a residual the broadcast model does not explain; it is not a target and not "
                  "a transmitter. The mirror-null count is the rate the same rules produce where no physical echo can exist.",
              "", "**003B CPI validity gate (unchanged; every valid capture)**", "",
              "| Config | Run | CPI positions | Accepted | Rejected by reason | Longest valid stretch (blocks) | "
              "Required consecutive valid blocks |", "|---|---|---|---|---|---|---|"]
        for cid, v in sorted(res["delay_doppler"].items()):
            for rid, g in sorted((v.get("cpi_gate") or {}).items()):
                rj = ", ".join(f"{k} {n}" for k, n in sorted(g["rejected_by_reason"].items())) or "-"
                L.append(f"| {cid} | `{rid}` | {g['candidate_positions']} | {g['accepted']} | {rj} | "
                         f"{g['longest_valid_run_blocks']} | {g['required_consecutive_blocks']} "
                         f"({g['cpi_blocks']} CPI + 2 x {g['guard_blocks']} guard) |")
    else:
        L.append("Not run (T2/T3 missing, synthetic fixture, or --no-delay-doppler).")
    L += ["", "## 8. Predeclared comparisons", ""]
    for k in ("A", "B", "C", "D"):
        c = res["comparisons"][k]
        L.append(f"**{k}: {c['outcome']}**" + (f" - {c['reading']}" if c.get("reading") else ""))
        for e in c.get("evidence", []):
            L.append(f"- {e}")
        if k == "C" and c.get("b26"):
            for e in c["b26"].get("evidence", []):
                L.append(f"- B26: {e}")
        if k == "D" and c.get("rows"):
            L += ["", "| Metric | T3 | Historical | p (Fisher) | Result |", "|---|---|---|---|---|"]
            for r in c["rows"]:
                L.append(f"| {r['metric']} | {_f(r['t3'])} | {_f(r['historical'])} | {_f(r.get('fisher_p'), 3)} | {r['result']} |")
            L.append(f"\n{c['caveat']}")
        L.append("")
    L += ["Features not covered by A-D are EXPLORATORY.", "", "## 9. Recommended follow-up", ""]
    L += [f"- {x}" for x in res["follow_ups"]]
    if figs:
        L += ["", "## Figures", ""] + [f"![{fn}]({fn})" for fn in figs]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
