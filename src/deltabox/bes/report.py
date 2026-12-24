"""BES_REPORT.md rendering from a snapshot.  Presentation only: every number is read from the snapshot."""


def _v(x, nd=3):
    if isinstance(x, dict) and x.get("status") == "UNAVAILABLE":
        return f"UNAVAILABLE ({x.get('reason')})"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def _dist(d, unit=""):
    if not isinstance(d, dict) or not d.get("n"):
        return _v(d) if isinstance(d, dict) and d.get("status") else "no data"
    return f"median {d['median']:.3f}{unit}, MAD {d['mad']:.3f}, p05–p95 {d['p05']:.3f}–{d['p95']:.3f} (n {d['n']})"


def render(s):
    q, m, sess = s["quality"], s["measured"], s["session"]
    L = [f"# Baseline Environment Scan — `{s['bes_id']}`", "",
         f"**Verdict: {s['verdict']}** ({s['verdict_status']}).", "",
         "A BES records measurement conditions for one session. **It is not a detection, and it is not evidence that "
         "nothing was present.**", "",
         "## Session", "", "| Item | Value |", "|---|---|",
         f"| Recording | `{sess['run_id']}` (simulated: {sess['simulated']}) |",
         f"| Measurement window (host local time) | {_v(sess['measurement_start_wall'])} → {_v(sess['measurement_end_wall'])} |",
         f"| Method | {s['method_version']}; config `{s['config']['sha256'][:16]}…` ({s['config']['status']}) |",
         f"| Configuration fingerprint | `{s['fingerprint']['hash']}` |",
         f"| Setup record | `{s['setup']['sha256'][:16]}…`; placement `{s['setup']['record']['antenna_placement_id']}`; "
         f"sweep `{s['setup']['record']['sweep_config_id']}`; separation `{s['setup']['record']['antenna_separation_declared']}` |",
         f"| Software | HEAD `{(s['software']['git_head'] or 'unknown')[:12]}`, src fingerprint `{s['software']['code_fingerprint_src']}`, "
         f"src clean: {s['software']['src_worktree_clean']} |",
         f"| RAW manifest | {s['provenance']['raw_files']['n_files']} files, all verified: {s['provenance']['raw_files']['all_ok']} |",
         "", "## Required checks", "", "| Check | Result |", "|---|---|"]
    cs = s.get("check_status") or {}
    for k, v in s["checks"].items():
        L.append(f"| {k} | {cs.get(k) or ('PASS' if v else ('UNAVAILABLE' if v is None else 'FAIL'))} |")
    if s.get("check_status_legend"):
        L += ["", s["check_status_legend"] + "."]
    L += ["", "Verdict reasons: " + "; ".join(s["verdict_reasons"]), "", "## Receivers", "",
          "| | Port path | Tuner | Rate (req/readback) | Centre (req/readback) | Gain 0.1 dB (req/cfg/readback) | AGC tuner / RTL |",
          "|---|---|---|---|---|---|---|"]
    for lb, r in q["receivers"].items():
        g = r["gain_tenth_db"]
        L.append(f"| {lb} | `{_v(r['identity']['usb_port_path'])}` | {_v(r['identity']['tuner'])} | "
                 f"{_v(r['sample_rate']['requested'])} / {_v(r['sample_rate']['readback'])} | "
                 f"{_v(r['center_frequency']['requested'])} / {_v(r['center_frequency']['readback'])} | "
                 f"{_v(g['requested'])} / {_v(g['configured'])} / {_v(g['readback'])} | {_v(r['agc']['tuner'])} / {_v(r['agc']['rtl'])} |")
    L += ["", "## Streams and levels", "", "| | Throughput | Gaps > queue | Suspected interruptions | Clip max | Carrier-to-floor dB | Occupied fraction (mean spectrum) |",
          "|---|---|---|---|---|---|---|"]
    for lb, x in q["streams"].items():
        o = m["spectral_occupancy"].get(lb, {})
        L.append(f"| {lb} | {_v(x['timing'].get('throughput_ratio'), 7)} | {x['timing'].get('gaps_over_queue')} | "
                 f"{x['suspected_interruptions']} | {_v((x['summary'] or {}).get('clip_frac_max'), 6)} | "
                 f"{_dist(x['carrier_to_floor_db'])} | {_v(o.get('mean_spectrum_occupied_fraction'), 4)} ({o.get('n_bands')} bands) |")
    sy = q["sync"]
    L += ["", "## Synchronisation", "",
          f"- Valid block fraction {sy['validity']['measured_valid_fraction']}; longest valid stretch {sy['validity']['longest_valid_s']} s; "
          f"lock/unlock {sy['lock_transitions']['lock']}/{sy['lock_transitions']['unlock']}.",
          f"- Steps: {sy['steps']['verified_sample_loss_signature']} sample-loss signature, {sy['steps']['not_sample_loss']} other; "
          f"innovation flags {sy['innovation_screen_flags']}.",
          f"- Cross-receiver coherence |ρ|: {_dist(sy['coherence_abs_rho_valid_blocks'])}.",
          f"- Clock drift: {_v(sy['clock_drift'])}.",
          f"- Frozen 003B CPIs accepted {s['cpis']['accepted_by_frozen_grid']}; processed {s['cpis']['processed']}; assessable {s['cpis']['assessable']}.",
          "", "## Baseline", ""]
    if s["baseline"]:
        L += ["| Metric | Median | MAD | p01 | p99 | n |", "|---|---|---|---|---|---|"]
        for k, v in s["baseline"]["metrics"].items():
            L.append(f"| {k} | {v['median']:.3f} | {v['mad']:.3f} | {v['p01']:.3f} | {v['p99']:.3f} | {v['n']} |")
    else:
        L.append(f"**{s['baseline_status']}**: " + "; ".join(s["baseline_not_ready_reasons"]))
    c = s.get("comparison", {})
    L += ["", "## Drift screen against the prior BES (PROVISIONAL threshold, not validated)", "",
          f"Status: **{c.get('status')}**"
          + (f" against `{c['prior_bes_id']}`" if c.get("prior_bes_id") else "")
          + (f"; above the provisional threshold: {', '.join(c['flags'])}" if c.get("flags") else "")
          + (f"; scores unavailable: {', '.join(c['scores_unavailable'])}" if c.get("scores_unavailable") else ""), ""]
    if "drift_established" in c:
        L += [f"- Drift established: **{c['drift_established']}**; baseline invalidated: **{c['baseline_invalidated']}**; "
              f"declared setup change: {c['declared_setup_change']}; physical change: **{c['physical_change_status']}**.",
              f"- {c.get('effect', '')}", ""]
    L += ["## Unavailable metrics", ""]
    L += [f"- {x}" for x in s["uncertainty_and_limitations"]["unavailable_metrics"]] or ["- none"]
    L += ["", "## What this BES cannot establish", ""] + [f"- {x}" for x in s["uncertainty_and_limitations"]["cannot_establish"]]
    return "\n".join(L) + "\n"
