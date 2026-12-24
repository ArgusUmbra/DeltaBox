"""Host-to-UTC clock anchors for sweep runs (Phase 008S).

An anchor brackets one wall-clock reading between two perf_counter readings:
  {perf_before, utc_ns, perf_after, perf_mid, half_width_s, offset_s}   offset_s = utc - perf_mid
half_width_s bounds where, on the perf_counter axis, the UTC reading was taken.  It says nothing about the
correctness of the host clock itself: absolute accuracy is limited by the host's time synchronisation, which is
recorded separately (clock_sync, e.g. the w32tm status captured at preflight) and never inferred.

AnchorLog takes anchors at start, every period_s from a daemon thread, and at stop (bounded count).  assess()
flags a DISCONTINUITY where the offset between consecutive anchors jumps by more than step_tol_s beyond the
fitted drift (e.g. a clock step from time synchronisation).  utc_of() converts a perf_counter time to UTC only
between two anchors with no discontinuity between them:
  ANCHORED       interpolated; uncertainty = larger bracket half-width + half the offset change across the pair
  EXTRAPOLATED   outside the anchored span; uncertainty also grows with |drift| x distance to the nearest anchor
  CLOCK_DISCONTINUITY / NO_ANCHORS   utc None (never guessed)"""
import threading
import time

VERSION = "clock_anchor/1"


def take(perf=time.perf_counter, wall_ns=time.time_ns):
    a = perf()
    u = wall_ns()
    b = perf()
    return {"perf_before": a, "utc_ns": u, "perf_after": b, "perf_mid": (a + b) / 2, "half_width_s": (b - a) / 2,
            "offset_s": u / 1e9 - (a + b) / 2}


class AnchorLog:
    def __init__(self, period_s=5.0, max_anchors=10_000, perf=time.perf_counter, wall_ns=time.time_ns):
        self.period_s, self.max_anchors = period_s, max_anchors
        self.perf, self.wall_ns = perf, wall_ns
        self.anchors, self.dropped = [], 0
        self._stop = threading.Event()
        self._t = None

    def _add(self, label):
        if len(self.anchors) >= self.max_anchors:
            self.dropped += 1
            return
        a = take(self.perf, self.wall_ns)
        a["label"] = label
        self.anchors.append(a)

    def _run(self):
        while not self._stop.wait(self.period_s):
            self._add("periodic")

    def start(self):
        self._add("start")
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        return self

    def mark(self, label):
        self._add(label)

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(2)
        self._add("stop")
        return self.anchors


def assess(anchors, step_tol_s=0.002):
    """Drift (ppm, from the end points of each continuous segment) and discontinuities between anchors."""
    a = sorted(anchors, key=lambda x: x["perf_mid"])
    disc = []
    for i in range(1, len(a)):
        d = a[i]["offset_s"] - a[i - 1]["offset_s"]
        tol = step_tol_s + a[i]["half_width_s"] + a[i - 1]["half_width_s"]
        if abs(d) > tol:
            disc.append({"between": [i - 1, i], "offset_jump_s": d, "perf_mid": a[i]["perf_mid"]})
    cut = {x["between"][1] for x in disc}
    segs, cur = [], [a[0]] if a else []
    for i in range(1, len(a)):
        if i in cut:
            segs.append(cur)
            cur = []
        cur.append(a[i])
    if cur:
        segs.append(cur)
    drift = [(s[-1]["offset_s"] - s[0]["offset_s"]) / (s[-1]["perf_mid"] - s[0]["perf_mid"]) * 1e6
             for s in segs if len(s) >= 2 and s[-1]["perf_mid"] > s[0]["perf_mid"]]
    return {"n": len(a), "discontinuities": disc, "drift_ppm": drift,
            "half_width_s_max": max((x["half_width_s"] for x in a), default=None), "version": VERSION}


def utc_of(t_perf, anchors, step_tol_s=0.002):
    a = sorted(anchors, key=lambda x: x["perf_mid"])
    if not a:
        return {"utc_s": None, "status": "NO_ANCHORS", "uncertainty_s": None}
    disc = {x["between"][1] for x in assess(a, step_tol_s)["discontinuities"]}
    if t_perf < a[0]["perf_mid"] or t_perf > a[-1]["perf_mid"] or len(a) == 1:
        near = a[0] if t_perf < a[0]["perf_mid"] else a[-1]
        nxt = a[1] if near is a[0] and len(a) > 1 else (a[-2] if len(a) > 1 else None)
        drift = 0.0
        if nxt is not None and (a.index(nxt) not in disc and a.index(near) not in disc) and nxt["perf_mid"] != near["perf_mid"]:
            drift = (nxt["offset_s"] - near["offset_s"]) / (nxt["perf_mid"] - near["perf_mid"])
        dt = abs(t_perf - near["perf_mid"])
        return {"utc_s": t_perf + near["offset_s"], "status": "EXTRAPOLATED",
                "uncertainty_s": near["half_width_s"] + abs(drift) * dt}
    for i in range(1, len(a)):
        if a[i - 1]["perf_mid"] <= t_perf <= a[i]["perf_mid"]:
            if i in disc:
                return {"utc_s": None, "status": "CLOCK_DISCONTINUITY", "uncertainty_s": None}
            lo, hi = a[i - 1], a[i]
            span = hi["perf_mid"] - lo["perf_mid"]
            f = (t_perf - lo["perf_mid"]) / span if span > 0 else 0.0
            off = lo["offset_s"] + f * (hi["offset_s"] - lo["offset_s"])
            return {"utc_s": t_perf + off, "status": "ANCHORED",
                    "uncertainty_s": max(lo["half_width_s"], hi["half_width_s"]) + abs(hi["offset_s"] - lo["offset_s"]) / 2}
    return {"utc_s": None, "status": "NO_ANCHORS", "uncertainty_s": None}
