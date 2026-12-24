"""Phase 2 Task 1: classify the Phase-1 'deaf' (no_signal) intervals from EXISTING raw captures.

Read-only on results/raw (memory-mapped, nothing copied).  Writes results/processed/phase2_task1/.
Usage:  .venv\\Scripts\\python scripts\\phase2_task1_deaf.py
"""
import collections
import json
import os
import sys

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
from deltabox.analysis import deaf  # noqa: E402
from deltabox.dsp.settle import TimeModel  # noqa: E402
from deltabox.provenance.results_root import bound_paths  # noqa: E402  (011S: active results root)
_RAW, PROCESSED = bound_paths()

RAW, OUT = _RAW, os.path.join(PROCESSED, "phase2_task1")
CONT_PAD_S = 0.25
SUSPECT_RMS = 0.62          # the Phase-1 no_signal criterion (per-component RMS), reused unchanged

HYBRID_RUNS = ["20261017_000006_hybrid_hybrid_25ms_100k_1024000",
               "20261017_000005_hybrid_hybrid_50ms_100k_1024000",
               "20261017_000004_hybrid_hybrid_50ms_50k_1024000"]
SETTLE_RUNS = ["20261017_000001_settle_RX-A_2048000", "20261017_000002_settle_RX-A_2048000"]


def jl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def jload(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def measure(raw, s0, s1):
    seg = raw[2 * s0:2 * s1]
    st = deaf.component_stats(seg)
    st["station_excess_db"] = deaf.station_excess_db(seg)
    st["rms"] = (st["rms_i"] + st["rms_q"]) / 2
    return st


def hybrid_intervals():
    out = []
    for rid in HYBRID_RUNS:
        d = os.path.join(RAW, rid)
        man = jload(os.path.join(d, "manifest.json"))
        T0, rate, buf_len = man["T0"], man["config"]["rate"], man["config"]["buf_len"]
        events = jl(os.path.join(PROCESSED, rid, "events.jsonl"))
        for rx, info in man["devices"].items():
            raw = np.memmap(os.path.join(d, f"iq_{rx}.u8"), np.uint8, "r")
            tl = np.load(os.path.join(d, f"timeline_{rx}.npz"))
            cmds = {c["window"]: c for c in jl(os.path.join(d, f"commands_{rx}.jsonl"))}
            prev_to = {}
            last = 98_000_000
            for w in sorted(cmds):
                prev_to[w] = last
                last = cmds[w]["to_hz"]
            for e in (x for x in events if x["rx"] == rx):
                st = measure(raw, e["rf_sample_start"], e["rf_sample_end"])
                c = cmds.get(e["window"], {})
                out.append({"run": rid, "kind": "hybrid", "rx": rx, "gain_tenth_db": info["gain_tenth_db"], "rate": rate,
                            "buf_len": buf_len, "freq_hz": e["freq_hz"], "window": e["window"], "seq": e["seq"],
                            "center_hz": e["center_hz"], "phase1_verdict": e["verdict"],
                            "suspect": e["verdict"] == "no_signal",
                            "byte0": 2 * e["rf_sample_start"], "byte1": 2 * e["rf_sample_end"],
                            # arrival window: production span + up to one buffer of delivery latency
                            "t0": T0 + e["rf_host_start"], "t1": T0 + e["rf_host_end"] + buf_len / 2 / rate,
                            "retune_from_hz": prev_to.get(e["window"]), "retune_to_hz": c.get("to_hz"),
                            "first_slot_of_window": e["seq"] == min(x["seq"] for x in events if x["window"] == e["window"]),
                            **{k: st[k] for k in st}})
    return out


def settle_intervals():
    out = []
    for rid in SETTLE_RUNS:
        d = os.path.join(RAW, rid)
        man = jload(os.path.join(d, "manifest.json"))
        rate, buf_len = man["config"]["rate"], man["config"]["buf_len"]
        rows = jl(os.path.join(d, "retunes.jsonl"))
        tl = np.load(os.path.join(d, "stream_timeline.npz"))
        tm = TimeModel(tl["cb_bytes"].astype(float), tl["cb_time"], rate)
        raw = np.memmap(os.path.join(d, "iq.u8"), np.uint8, "r")
        for i in range(len(rows) - 1):
            r, nx = rows[i], rows[i + 1]
            ta, tb = r["t_end"] + 0.005, nx["t_start"]
            loc = tm.local(ta)
            if loc is None or tb - ta < 0.02:
                continue
            s0, s1 = int(tm.sample_at(ta, loc[0])), int(tm.sample_at(tb, loc[0]))
            if s0 < 0 or 2 * s1 > len(raw):
                continue
            st = measure(raw, s0, s1)
            out.append({"run": rid, "kind": "settle_dwell", "rx": man["device"]["role"], "gain_tenth_db": man["gain_tenth_db"],
                        "rate": rate, "buf_len": buf_len, "freq_hz": r["to_hz"], "window": r["seq"], "seq": r["seq"],
                        "center_hz": r["to_hz"], "phase1_verdict": None, "suspect": st["rms"] < SUSPECT_RMS,
                        "byte0": 2 * s0, "byte1": 2 * s1, "t0": ta, "t1": tb + buf_len / 2 / rate,
                        "retune_from_hz": r["from_hz"], "retune_to_hz": r["to_hz"], "pattern": r["test"],
                        "first_slot_of_window": True, "pll_not_locked": r["pll_not_locked"], **{k: st[k] for k in st}})
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    ivs = hybrid_intervals() + settle_intervals()
    # healthy references per (receiver, gain, rate): hybrid = Phase-1 IQ-verified 'valid' slots;
    # settle = dwells above the suspect level in the same run
    healthy = collections.defaultdict(list)
    for v in ivs:
        if (v["kind"] == "hybrid" and v["phase1_verdict"] == "valid") or (v["kind"] == "settle_dwell" and not v["suspect"]):
            healthy[(v["rx"], v["gain_tenth_db"], v["rate"], v["kind"])].append(v)
    refs = {k: {"n": len(vs), "floor_rms_p5": float(np.percentile([x["rms"] for x in vs], 5)),
                "rms_min": float(min(x["rms"] for x in vs)), "rms_median": float(np.median([x["rms"] for x in vs])),
                "unique_median": float(np.median([x["unique_values"] for x in vs])),
                "unique_min": int(min(x["unique_values"] for x in vs)),
                "pct127128_max": float(max(x["pct_iq_both_127_128"] for x in vs)),
                "power_dbfs_median": float(np.median([x["power_dbfs"] for x in vs]))} for k, vs in healthy.items()}
    by_freq = collections.defaultdict(list)
    for k, vs in healthy.items():
        for x in vs:
            by_freq[k + (x["freq_hz"],)].append(x)

    # same-session gain scan (read_sync at 98.0 MHz, same receiver/gain/rate) - used only where a
    # settle run has no healthy dwell at that frequency
    scan_ref = {}
    for rid in SETTLE_RUNS:
        man = jload(os.path.join(RAW, rid, "manifest.json"))
        for e in man.get("gain_scan") or []:
            if e.get("gain_tenth_db") == man["gain_tenth_db"]:
                scan_ref[(rid, 98_000_000)] = {"rms": float(e["rms"]), "station_excess_db": float("nan"),
                                              "source": "same-session gain scan at 98.0 MHz"}

    # buffer-level checks, one hash table per capture file
    tables = {}
    results = []
    for v in ivs:
        if not v["suspect"]:
            continue
        d = os.path.join(RAW, v["run"])
        fn = f"iq_{v['rx']}.u8" if v["kind"] == "hybrid" else "iq.u8"
        tn = f"timeline_{v['rx']}.npz" if v["kind"] == "hybrid" else "stream_timeline.npz"
        key = (v["run"], fn)
        if key not in tables:
            raw = np.memmap(os.path.join(d, fn), np.uint8, "r")
            tl = np.load(os.path.join(d, tn))
            tab = deaf.buffer_table(raw, tl["cb_bytes"])
            tables[key] = (raw, tl["cb_bytes"], tl["cb_time"], tab, deaf.repeated_buffers(tab))
        raw, cbb, cbt, tab, rep = tables[key]
        ks = [b["k"] for b in tab if b["end"] > v["byte0"] and b["start"] < v["byte1"]]
        replay, chance = deaf.replay_score(raw, tab, ks, max_lag=8)
        # continuity over the interval padded by +-0.25 s (~60 buffers): a 25 ms slot alone spans 3-4
        # buffers, where arrival jitter would masquerade as missing bytes
        cont = deaf.continuity(cbb, cbt, v["rate"], v["t0"] - CONT_PAD_S, v["t1"] + CONT_PAD_S, v["buf_len"])
        rk = (v["rx"], v["gain_tenth_db"], v["rate"], v["kind"])
        ref = refs.get(rk)
        same = by_freq.get(rk + (v["freq_hz"],))
        ref_same = ({"rms": float(np.median([x["rms"] for x in same])),
                     "station_excess_db": float(np.median([x["station_excess_db"] for x in same])),
                     "source": "healthy intervals, same run group"} if same else scan_ref.get((v["run"], v["freq_hz"])))
        label, why = deaf.classify(v, cont, sum(1 for k in ks if k in rep), replay, chance,
                                   ref["floor_rms_p5"] if ref else None, ref_same)
        results.append({**{k: v[k] for k in v if k not in ("top_values",)}, "top_values": v["top_values"],
                        "buffers": len(ks), "repeated_buffers": sum(1 for k in ks if k in rep),
                        "constant_buffers": sum(1 for k in ks if tab[k]["constant"]),
                        "replay_max": replay, "replay_chance": chance, "continuity": cont,
                        "ref": ref, "ref_same_freq": ref_same, "label": label, "evidence": why})

    with open(os.path.join(OUT, "intervals.jsonl"), "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, default=str) + "\n")

    groups = collections.OrderedDict()
    for r in results:
        groups.setdefault((r["run"], r["rx"]), []).append(r)
    summary = []
    for (run, rx), rs in groups.items():
        all_rx = [v for v in ivs if v["run"] == run and v["rx"] == rx]
        sus = sorted(rs, key=lambda r: r["seq"])
        # episodes = runs of consecutive suspect intervals (in sequence order of that receiver)
        order = [v["seq"] for v in sorted(all_rx, key=lambda v: v["seq"])]
        sset = {r["seq"] for r in sus}
        episodes, cur = [], []
        for s in order:
            if s in sset:
                cur.append(s)
            elif cur:
                episodes.append(cur); cur = []
        if cur:
            episodes.append(cur)
        bymap = {v["seq"]: v for v in all_rx}
        onsets = []
        for ep in episodes:
            v = bymap[ep[0]]
            onsets.append({"first_seq": ep[0], "length": len(ep), "freq_mhz": v["freq_hz"] / 1e6,
                           "retune_from_mhz": (v["retune_from_hz"] or 0) / 1e6, "retune_to_mhz": (v["retune_to_hz"] or 0) / 1e6,
                           "jump_mhz": abs((v["retune_to_hz"] or 0) - (v["retune_from_hz"] or 0)) / 1e6,
                           "at_window_start": v["first_slot_of_window"], "pattern": v.get("pattern")})
        band = lambda f: "88-96" if f < 96e6 else ("96-104" if f < 104e6 else "104-108")
        sb = collections.Counter(band(r["freq_hz"]) for r in sus)
        ab = collections.Counter(band(v["freq_hz"]) for v in all_rx)
        h = refs.get((rx, rs[0]["gain_tenth_db"], rs[0]["rate"], rs[0]["kind"]))
        summary.append({"run": run, "rx": rx, "kind": rs[0]["kind"], "gain_db": rs[0]["gain_tenth_db"] / 10,
                        "rate": rs[0]["rate"], "freq_range_mhz": [min(r["freq_hz"] for r in sus) / 1e6, max(r["freq_hz"] for r in sus) / 1e6],
                        "intervals_total": len(all_rx), "suspect": len(sus), "episodes": len(episodes),
                        "labels": dict(collections.Counter(r["label"] for r in sus)),
                        "suspect_rms_median": float(np.median([r["rms"] for r in sus])),
                        "suspect_unique_median": float(np.median([r["unique_values"] for r in sus])),
                        "suspect_unique_max": int(max(r["unique_values"] for r in sus)),
                        "suspect_pct127128_median": float(np.median([r["pct_iq_both_127_128"] for r in sus])),
                        "suspect_power_dbfs_median": float(np.median([r["power_dbfs"] for r in sus])),
                        "suspect_station_excess_median": float(np.median([r["station_excess_db"] for r in sus])),
                        "repeated_buffers": int(sum(r["repeated_buffers"] for r in sus)),
                        "constant_buffers": int(sum(r["constant_buffers"] for r in sus)),
                        "replay_max": float(max(r["replay_max"] for r in sus)),
                        "replay_chance_max": float(max(r["replay_chance"] for r in sus)),
                        "throughput_min": float(min(r["continuity"].get("throughput_ratio") or 1 for r in sus)),
                        "max_gap_ms": float(max(r["continuity"].get("max_gap_ms", 0) for r in sus)),
                        "healthy_ref": h, "same_freq_refs": sum(1 for r in sus if r["ref_same_freq"]),
                        "same_freq_station_seen_when_healthy": sum(1 for r in sus if r["ref_same_freq"] and r["ref_same_freq"]["station_excess_db"] >= 15),
                        "suspect_by_band": dict(sb), "all_by_band": dict(ab), "onsets": onsets})
    with open(os.path.join(OUT, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"references": {"|".join(map(str, k)): v for k, v in refs.items()}, "groups": summary}, f, indent=1, default=str)
    for s in summary:
        print(f"{s['run']} {s['rx']} gain {s['gain_db']} rate {s['rate']}: suspect {s['suspect']}/{s['intervals_total']} "
              f"in {s['episodes']} episode(s) {s['labels']}")
        print(f"   suspect rms {s['suspect_rms_median']:.2f} uniq med/max {s['suspect_unique_median']:.0f}/{s['suspect_unique_max']} "
              f"127/128 {s['suspect_pct127128_median']:.1f}% power {s['suspect_power_dbfs_median']:.1f} dBFS station {s['suspect_station_excess_median']:.1f} dB")
        print(f"   buffers: repeated {s['repeated_buffers']} constant {s['constant_buffers']} replay max {s['replay_max']:.2f} "
              f"(chance {s['replay_chance_max']:.2f}); throughput min {s['throughput_min']:.4f}; max gap {s['max_gap_ms']:.1f} ms")
        h = s["healthy_ref"]
        if h:
            print(f"   healthy ref n={h['n']}: rms p5 {h['floor_rms_p5']:.2f} min {h['rms_min']:.2f} median {h['rms_median']:.2f}; "
                  f"unique min/median {h['unique_min']}/{h['unique_median']:.0f}; 127/128 max {h['pct127128_max']:.1f}%")
        print(f"   same-freq healthy refs {s['same_freq_refs']} (station seen {s['same_freq_station_seen_when_healthy']}); "
              f"bands suspect {s['suspect_by_band']} / all {s['all_by_band']}")
        for o in s["onsets"][:6]:
            print(f"   onset seq {o['first_seq']} len {o['length']} @ {o['freq_mhz']:.2f} MHz after retune "
                  f"{o['retune_from_mhz']:.2f}->{o['retune_to_mhz']:.2f} (jump {o['jump_mhz']:.2f} MHz, window start {o['at_window_start']}, {o.get('pattern')})")
        if len(s["onsets"]) > 6:
            print(f"   ... {len(s['onsets'])} episodes total")


if __name__ == "__main__":
    main()
