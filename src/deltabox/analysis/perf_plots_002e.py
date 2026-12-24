"""Phase 3 Task 002E: before/after performance plots from results/processed/phase3_task002e/{baseline,optimized}.json."""
import json
import os


def plot(out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    b = json.load(open(os.path.join(out_dir, "baseline.json")))
    o = json.load(open(os.path.join(out_dir, "optimized.json")))
    fig, ax = plt.subplots(2, 2, figsize=(13, 9))
    # CPU per data second (single-core equivalent), two streams + synchroniser
    lab = ["convert x2", "mix x2", "FIR x2", "synchroniser"]
    bc, oc = b["channelizer"]["components_cpu_per_data_s"], o["channelizer"]["components_cpu_per_data_s"]
    bv = [2 * bc["convert"], 2 * bc["mix"], 2 * bc["fir"], b["sync"]["cpu_per_data_s"]]
    ov = [2 * oc["convert"], 2 * oc["mix"], 2 * oc["fir"], o["sync_live"]["cpu_per_data_s"]]
    x = range(len(lab))
    ax[0, 0].bar([i - 0.2 for i in x], bv, 0.4, label=f"002D baseline (sum {sum(bv):.2f})")
    ax[0, 0].bar([i + 0.2 for i in x], ov, 0.4, label=f"002E optimised (sum {sum(ov):.2f})")
    ax[0, 0].set_xticks(list(x))
    ax[0, 0].set_xticklabels(lab)
    ax[0, 0].set(title="offline CPU per second of data (one core = 1.0)", ylabel="CPU s / data s")
    ax[0, 0].legend(fontsize=8)
    # memory over time in the real-time replay
    for name, r in (("002D baseline", b["realtime"]), ("002E optimised", o["realtime"])):
        s = r["child_samples"]
        ax[0, 1].plot([z["t"] for z in s], [z["rss_mb"] for z in s], label=name)
    ax[0, 1].set(title="monitor process RSS, real-time replay of the 60 s recording", xlabel="t (s)", ylabel="MB")
    ax[0, 1].legend(fontsize=8)
    # monitor CPU over time
    for name, r in (("002D baseline", b["realtime"]), ("002E optimised", o["realtime"]),
                    ("002E + 6 burners", o.get("realtime_contention_6")), ("002E + 11 burners", o.get("realtime_contention_11"))):
        if not r:
            continue
        s = r["child_samples"]
        ax[1, 0].plot([z["t"] for z in s], [z["cpu_pct"] for z in s], label=name, lw=0.8)
    ax[1, 0].axhline(100, color="k", lw=0.5)
    ax[1, 0].set(title="monitor process CPU (% of one core)", xlabel="t (s)", ylabel="%")
    ax[1, 0].legend(fontsize=7)
    # block latency summary
    names, med, p99, mx = [], [], [], []
    for name, r in (("002D", b["sync"]), ("002E live", o["sync_live"]), ("002E +diag", o["sync_with_diagnostics"])):
        names.append(name)
        med.append(r["block_latency_ms"]["median"])
        p99.append(r["block_latency_ms"]["p99"])
        mx.append(r["block_latency_ms"]["max"])
    x = range(len(names))
    ax[1, 1].bar([i - 0.25 for i in x], med, 0.25, label="median")
    ax[1, 1].bar(list(x), p99, 0.25, label="p99")
    ax[1, 1].bar([i + 0.25 for i in x], mx, 0.25, label="max")
    ax[1, 1].axhline(50, color="r", lw=0.8, label="block period 50 ms")
    ax[1, 1].set_xticks(list(x))
    ax[1, 1].set_xticklabels(names)
    ax[1, 1].set(title="synchroniser processing time per 50 ms block (offline profile)", ylabel="ms")
    ax[1, 1].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "performance_overview.png"), dpi=90)
    plt.close(fig)
