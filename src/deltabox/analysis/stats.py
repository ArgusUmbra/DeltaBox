import numpy as np


def summarize(values):
    v = np.asarray([x for x in values if x is not None and np.isfinite(x)], float)
    if not len(v):
        return {"n": 0}
    return {"n": int(len(v)), "min": float(v.min()), "median": float(np.median(v)), "mean": float(v.mean()),
            "p95": float(np.percentile(v, 95)), "p99": float(np.percentile(v, 99)), "max": float(v.max()),
            "std": float(v.std(ddof=1)) if len(v) > 1 else 0.0}


def group_summary(rows, key, value="api_ms", fail=lambda r: not r["ok"] or r.get("pll_not_locked")):
    groups = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    out = {}
    for g, rs in sorted(groups.items(), key=lambda kv: str(kv[0])):
        s = summarize([r[value] for r in rs])
        s["failures"] = sum(1 for r in rs if fail(r))
        s["failure_rate"] = s["failures"] / len(rs)
        s["pll_not_locked"] = sum(1 for r in rs if r.get("pll_not_locked"))
        out[g] = s
    return out


def fmt_row(name, s, unit="ms"):
    if not s.get("n"):
        return f"| {name} | 0 | | | | | | | | |"
    return (f"| {name} | {s['n']} | {s['min']:.2f} | {s['median']:.2f} | {s['mean']:.2f} | {s['p95']:.2f} | "
            f"{s['p99']:.2f} | {s['max']:.2f} | {s['std']:.2f} | {s.get('failures', 0)} ({100 * s.get('failure_rate', 0):.2f}%) |")


TABLE_HEAD = ("| group | n | min | median | mean | p95 | p99 | max | std | failures |\n"
              "|---|---|---|---|---|---|---|---|---|---|")
