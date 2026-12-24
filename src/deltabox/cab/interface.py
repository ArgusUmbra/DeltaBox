"""CAB observation interface, queue policy and provenance boundaries (no adaptive learning).

Data flow (future live use): the acquisition process already copies samples into the live-monitor ring; a separate,
low-priority CAB worker turns sample-index-defined windows into Observations using the SAME measurement code as BES
(REM measured / quality fields) and the existing synchronisation framework's block timestamps.  The producer side only
ever calls BoundedQueue.offer(), which never blocks and never retunes or touches a receiver: when the queue is full the
observation is dropped and the drop (count and sample range) is accounted, so the radar chain is never delayed.

Provenance boundary:
  * the initial BES snapshot is held as a read-only mapping with its SHA-256; every evaluation re-checks that hash;
  * every Evaluation carries the observation itself, the BES id, the baseline version and the baseline SHA-256 used;
  * evaluations are appended to a hash-chained log that has no update or delete operation, so historical decisions are
    never changed retroactively;
  * quarantined observations are recorded but can never be selected as baseline-update candidates;
  * the state vocabulary has no "clear" / "empty" / "nothing present" state: a WITHIN_PROVISIONAL_LIMITS window says
    only that the measured conditions resembled the baseline, never that nothing was present;
  * (Phase 008E) the |z| limit is PROVISIONAL: an exceedance is recorded and keeps the window out of any future update,
    but never establishes drift or invalidates the fixed baseline; a zero-spread metric gets no score (SCORE_UNAVAILABLE).

Execution (Phase 008E, R2): for any live use the CAB runs in a SEPARATE, low-priority process (cab.process); the
radar or receiver pipeline only offers observations through a bounded, non-blocking interprocess channel.  It must
never run as a thread inside the receiver or radar process (008D: a busy in-process CAB thread starved the frozen
chain).  BoundedQueue below is the in-process building block used inside the CAB process and in tests.
"""
import collections
import hashlib
import json
import math
import os
import threading
from dataclasses import dataclass, field

from ..bes import canon
from ..dsp import rem as M

OBS_SCHEMA = "deltabox.cab.observation/0.2"          # 0.2: metric values must be finite numbers or None
EVAL_SCHEMA = "deltabox.cab.evaluation/0.2"          # 0.2: provisional-limit vocabulary, unavailable scores
LOG_FORMAT = "deltabox.cab.log/2"                    # versioned envelope; O(1) append (Phase 008E, R1)
# Phase 008E drift policy: the |z| limit is PROVISIONAL (not validated; 008D).  Exceeding it is recorded and keeps the
# window out of any future update, but it never establishes drift or invalidates the fixed baseline.
STATES = ("WITHIN_PROVISIONAL_LIMITS", "EXCEEDS_PROVISIONAL_LIMIT", "UNASSESSABLE", "QUARANTINED")
THRESHOLD_STATUS = "PROVISIONAL_NOT_VALIDATED"
SYNC_FRAMEWORK = "dsp.live.LiveSync -> dsp.causal.CausalSync (50 ms blocks; host perf_counter epoch)"
ABSENCE_NOTE = "No state means 'nothing present': lack of a detection is not evidence of absence."
DRIFT_NOTE = ("A provisional-limit exceedance is a measurement note: it does not establish environmental drift and "
              "does not invalidate the baseline; whether anything physical changed is UNKNOWN unless documented.")


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class ProvenanceError(Exception):
    pass


@dataclass(frozen=True)
class Observation:
    """One analysis window.  sample_range / block_range are absolute indices of the surveillance stream and of the
    sync framework's 50 ms blocks; stream_time_s is derived from them, never from wall-clock reads."""
    seq: int
    source: str                         # "live" | "replay"
    run_id: str
    sample_range: tuple
    block_range: tuple
    stream_time_s: tuple
    sync: object                        # e.g. {"valid_fraction":..., "D_hat":..., "cfo_hat":..., "framework":...}
    metrics: object                     # REM measured metrics (names from dsp.rem.BASELINE_METRICS)
    quality: object                     # {"assessable": bool, "reasons": [...]}
    bes_id: str
    baseline_version: str
    schema: str = field(default=OBS_SCHEMA)

    def __post_init__(self):
        if self.source not in ("live", "replay"):
            raise ValueError("source must be 'live' or 'replay'")
        for name in ("sample_range", "block_range", "stream_time_s"):
            v = tuple(getattr(self, name))
            if len(v) != 2 or not v[0] <= v[1]:
                raise ValueError(f"{name} must be an increasing (start, end) pair")
            object.__setattr__(self, name, v)
        unknown = set(self.metrics) - set(M.BASELINE_METRICS)
        if unknown:
            raise ValueError(f"metrics outside the REM baseline set: {sorted(unknown)}")
        bad = sorted(k for k, v in dict(self.metrics).items() if v is not None and not _finite(v))
        if bad:
            raise ValueError(f"metric values must be finite numbers or None: {bad}")
        if "assessable" not in self.quality:
            raise ValueError("quality.assessable is required")
        sync = dict(self.sync)
        sync.setdefault("framework", SYNC_FRAMEWORK)
        object.__setattr__(self, "sync", canon.freeze(sync))
        object.__setattr__(self, "metrics", canon.freeze(dict(self.metrics)))
        object.__setattr__(self, "quality", canon.freeze(dict(self.quality)))

    def to_dict(self):
        return canon.plain({k: getattr(self, k) for k in ("schema", "seq", "source", "run_id", "sample_range",
                                                          "block_range", "stream_time_s", "sync", "metrics", "quality",
                                                          "bes_id", "baseline_version")})

    @classmethod
    def from_dict(cls, d):
        """Rebuild from to_dict() output (the interprocess transfer format); the schema must match."""
        if d.get("schema") != OBS_SCHEMA:
            raise ValueError(f"observation schema {d.get('schema')!r} is not {OBS_SCHEMA}")
        return cls(**{k: d[k] for k in ("seq", "source", "run_id", "sample_range", "block_range", "stream_time_s",
                                        "sync", "metrics", "quality", "bes_id", "baseline_version")})


class BoundedQueue:
    """Fixed-capacity, non-blocking hand-off between producer and CAB worker.  offer() never waits: on overflow the
    configured policy drops one observation and the drop is accounted (count, samples, ranges).  There is no blocking
    put; the producer can never be delayed by a slow consumer."""

    POLICIES = ("drop_newest", "drop_oldest")

    def __init__(self, capacity, policy="drop_newest", max_logged_drops=1000):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if policy not in self.POLICIES:
            raise ValueError(f"policy must be one of {self.POLICIES}")
        self.capacity, self.policy, self.max_logged = capacity, policy, max_logged_drops
        self._q = collections.deque()
        self._lock = threading.Lock()
        self.offered = self.accepted = self.dropped = self.dropped_samples = self.delivered = 0
        self.drop_log = []                  # first max_logged_drops dropped (seq, sample_range)
        self.drop_log_truncated = 0

    def offer(self, obs):
        """Non-blocking.  Returns True if obs was queued, False if obs itself was dropped."""
        with self._lock:
            self.offered += 1
            if len(self._q) < self.capacity:
                self._q.append(obs)
                self.accepted += 1
                return True
            victim = obs if self.policy == "drop_newest" else self._q.popleft()
            self._account(victim)
            if self.policy == "drop_oldest":
                self._q.append(obs)
                self.accepted += 1
                return True
            return False

    def _account(self, o):
        self.dropped += 1
        self.dropped_samples += int(o.sample_range[1] - o.sample_range[0])
        if len(self.drop_log) < self.max_logged:
            self.drop_log.append({"seq": o.seq, "sample_range": list(o.sample_range)})
        else:
            self.drop_log_truncated += 1

    def poll(self):
        """Non-blocking take; None when empty."""
        with self._lock:
            if not self._q:
                return None
            self.delivered += 1
            return self._q.popleft()

    def __len__(self):
        return len(self._q)

    def stats(self):
        with self._lock:
            return {"capacity": self.capacity, "policy": self.policy, "offered": self.offered,
                    "accepted": self.accepted, "dropped": self.dropped, "dropped_samples": self.dropped_samples,
                    "delivered": self.delivered, "queued": len(self._q), "drop_log": list(self.drop_log),
                    "drop_log_truncated": self.drop_log_truncated,
                    "conservation_ok": self.offered == self.delivered + len(self._q) + self.dropped}


class BESReference:
    """Read-only view of one BES snapshot's baseline, pinned by SHA-256.  Never modified, never replaced in place."""

    def __init__(self, snapshot, version="bes-fixed"):
        if not snapshot.get("baseline"):
            raise ProvenanceError("BES snapshot has no frozen baseline (INSUFFICIENT_BASELINE)")
        plain = canon.plain(snapshot)
        self._snap = canon.freeze(plain)
        self.sha256 = canon.sha(plain)
        self.bes_id = plain["bes_id"]
        self.version = version

    @property
    def baseline(self):
        return self._snap["baseline"]

    def check(self):
        if canon.sha(canon.plain(self._snap)) != self.sha256:
            raise ProvenanceError("BES snapshot changed after it was pinned")


@dataclass(frozen=True)
class QuarantinePolicy:
    """Predeclared reasons that stop an observation from ever reaching a baseline update.  The numeric limits are
    PROVISIONAL (inherited, not validated; Phase 008D) and are not tuned on S1-S6."""
    min_sync_valid_fraction: float = 0.8
    abs_z_provisional_limit: float = 5.0
    quarantine_on_exceedance: bool = True
    version: str = "deltabox.cab.quarantine/0.2"

    def reasons(self, obs, z, adjacent_drop=False, z_unavailable=()):
        why = []
        if not obs.quality.get("assessable"):
            why.append("QUALITY_UNASSESSABLE")
        vf = obs.sync.get("valid_fraction")
        if not _finite(vf) or vf < self.min_sync_valid_fraction:
            why.append("SYNC_INVALID_OR_UNKNOWN")
        if adjacent_drop:
            why.append("ADJACENT_TO_DROPPED_OBSERVATION")
        if obs.quality.get("assessable") and z_unavailable:
            why.append("SCORE_UNAVAILABLE")              # zero spread or missing input: no certainty is invented
        if self.quarantine_on_exceedance and z and any(abs(v) > self.abs_z_provisional_limit for v in z.values()):
            why.append("EXCEEDS_PROVISIONAL_LIMIT")
        return why


def robust_z(value, median, mad):
    """Score against a fixed baseline, or None when it is undefined (non-finite input, or zero / non-finite MAD).
    A zero MAD is never turned into an infinite or zero score."""
    if not (_finite(value) and _finite(median) and _finite(mad)) or mad <= 0:
        return None
    return (value - median) / mad


def evaluate(obs, ref, policy, adjacent_drop=False):
    """Evaluation of one observation against the fixed BES baseline (robust z).  Pure: changes nothing."""
    ref.check()
    if obs.bes_id != ref.bes_id:
        raise ProvenanceError("observation was produced for a different BES")
    bl = ref.baseline
    z, z_na = None, []
    if obs.quality.get("assessable"):
        z = {}
        for m, v in obs.metrics.items():
            if v is None or m not in bl["metrics"]:
                continue
            s = robust_z(v, bl["metrics"][m].get("median"), bl["metrics"][m].get("mad"))
            if s is None:
                z_na.append(m)
            else:
                z[m] = round(s, 3)
    why = policy.reasons(obs, z, adjacent_drop, z_na)
    if not obs.quality.get("assessable"):
        state = "UNASSESSABLE"
    elif not why:
        state = "WITHIN_PROVISIONAL_LIMITS"
    elif why == ["EXCEEDS_PROVISIONAL_LIMIT"]:
        state = "EXCEEDS_PROVISIONAL_LIMIT"
    else:
        state = "QUARANTINED"
    return canon.freeze({"schema": EVAL_SCHEMA, "observation": obs.to_dict(), "bes_id": ref.bes_id,
                         "baseline_version": ref.version, "baseline_sha256": ref.sha256, "z": z,
                         "z_unavailable": sorted(z_na), "state": state, "quarantine_reasons": why,
                         "quarantined": bool(why), "policy": policy.version, "threshold_status": THRESHOLD_STATUS,
                         "drift_established": False, "physical_change_status": "UNKNOWN",
                         "note": ABSENCE_NOTE, "drift_note": DRIFT_NOTE})


def update_candidates(evaluations):
    """The only observations a FUTURE adaptive stage may consider: assessable, not quarantined, within the
    provisional limits.  Flagged, unscored and quarantined windows are never candidates."""
    return [e for e in evaluations if e["state"] == "WITHIN_PROVISIONAL_LIMITS" and not e["quarantined"]]


class AdaptiveUpdater:
    """Placeholder.  Adaptive baseline learning is not implemented and not authorised (Phases 008C-008E)."""

    def update(self, *_a, **_k):
        raise NotImplementedError("adaptive baseline learning is not authorised (Phases 008C-008E)")


def _sha(b):
    return hashlib.sha256(b).hexdigest()


class AppendOnlyLog:
    """Hash-chained, versioned JSON-lines log (format deltabox.cab.log/2).  Methods: append, read, iter_records,
    verify; there is no update or delete.

    Each line is an envelope {"log_format", "seq", "prev_sha256", "kind", "record"}; prev_sha256 is the SHA-256 of
    the previous complete line's bytes, so any change to an earlier line breaks the chain.

    Cost: the whole file is verified ONCE when the log is opened (streamed; no lines are kept in memory).  After that
    append() is O(1) in the log length: it checks that the file still ends exactly where this writer left it (size)
    and that the last line still hashes to the remembered head (one record read), then writes one line.  The log
    keeps one append and one read handle open; close() (or a with-block) releases them.  A change to
    an EARLIER line made by another process while the log is open is caught by the next verify() or open, not by
    append() (documented trade-off for bounded cost).  One writer per file.

    Interrupted writes: a final line without its newline that is not a complete record (a torn write) is never
    rewritten or truncated.  Opening the log for append records a RECOVERY envelope after it that names the torn
    bytes' offset, length and SHA-256; verify() accepts a torn segment only when such a recovery record follows it.
    A torn or unparseable line anywhere else, or a broken chain, is refused.

    Logs written in the 008C/008D format (no envelope) verify read-only via verify_file(); they cannot be appended to.
    """

    def __init__(self, path, fsync=True, recover=True):
        self.path, self.fsync = path, fsync
        chk = self.verify_file(path)
        if chk.get("format") == "legacy-1":
            raise ProvenanceError("legacy (008C/008D) log format is read-only; start a new log")
        if chk["torn_tail"] and recover and len(chk["problems"]) == 1:   # recover only a clean torn tail
            self._recover(chk)
            chk = self.verify_file(path)
        if not chk["ok"]:
            raise ProvenanceError("log hash chain broken: " + "; ".join(chk["problems"]))
        self._head, self._seq, self._size, self._last_len = chk["head_sha256"], chk["records"], chk["size"], chk["last_len"]
        # persistent handles: re-opening a just-written file costs milliseconds on Windows (on-access scanning)
        self._fa = open(path, "ab")
        self._fr = open(path, "rb")

    def close(self):
        for h in (getattr(self, "_fa", None), getattr(self, "_fr", None)):
            if h is not None and not h.closed:
                h.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        self.close()

    # ------------------------------------------------------------------ verification (streamed, O(n) once)
    @staticmethod
    def verify_file(path):
        res = {"ok": True, "problems": [], "records": 0, "lines": 0, "recoveries": [], "torn_tail": None,
               "head_sha256": None, "size": 0, "last_len": 0, "format": LOG_FORMAT}
        if not os.path.exists(path):
            return res
        prev, pending_torn, offset, legacy = None, None, 0, None
        with open(path, "rb") as f:
            for raw in f:
                start, offset = offset, offset + len(raw)
                complete = raw.endswith(b"\n")
                body = raw[:-1] if complete else raw
                res["lines"] += 1
                try:
                    rec = json.loads(body)
                    ok_json = isinstance(rec, dict)
                except ValueError:
                    rec, ok_json = None, False
                if legacy is None and ok_json:
                    legacy = "log_format" not in rec
                    if legacy:
                        res["format"] = "legacy-1"
                if ok_json and legacy:                                   # 008C/008D format: top-level prev_sha256
                    if rec.get("prev_sha256") != prev:
                        res["problems"].append(f"line {res['lines']}: hash chain broken")
                    prev = _sha(body)
                    res["records"] += 1
                    continue
                valid = (ok_json and rec.get("log_format") == LOG_FORMAT and rec.get("prev_sha256") == prev
                         and rec.get("seq") == res["records"])
                if valid and pending_torn is not None:
                    t = rec.get("record", {}).get("torn", {}) if rec.get("kind") == "RECOVERY" else {}
                    if (t.get("offset"), t.get("length"), t.get("sha256")) != pending_torn:
                        res["problems"].append(f"line {res['lines']}: torn segment not accounted by a recovery record")
                    else:
                        res["recoveries"].append(rec["record"]["torn"])
                    pending_torn = None
                if valid and complete:
                    prev = _sha(body)
                    res["records"] += 1
                    res["last_len"] = len(body)
                    continue
                if valid and not complete:                             # complete record, newline missing
                    res["torn_tail"] = {"kind": "missing_newline", "offset": start, "length": len(body)}
                    prev = _sha(body)
                    res["records"] += 1
                    res["last_len"] = len(body)
                    continue
                if not complete or (not ok_json and pending_torn is None and complete):
                    seg = (start, len(body), _sha(body))
                    if pending_torn is not None:
                        res["problems"].append(f"line {res['lines']}: consecutive torn segments")
                    pending_torn = seg
                    if not complete:
                        res["torn_tail"] = {"kind": "torn_record", "offset": start, "length": len(body),
                                            "sha256": seg[2]}
                    continue
                res["problems"].append(f"line {res['lines']}: hash chain broken or invalid envelope")
        res["size"] = offset
        if pending_torn is not None and res["torn_tail"] is None:
            res["problems"].append("torn segment without a recovery record")
        if res["torn_tail"] is not None:
            res["problems"].append(f"torn tail at byte {res['torn_tail']['offset']} (interrupted write); "
                                   "open the log for append to record the recovery")
        res["head_sha256"] = prev
        res["ok"] = not res["problems"]
        return res

    def verify(self):
        return self.verify_file(self.path)

    # ------------------------------------------------------------------ recovery (append-only)
    def _recover(self, chk):
        t = chk["torn_tail"]
        with open(self.path, "ab") as f:
            f.write(b"\n")                                             # terminate the torn bytes; never truncate
            if t["kind"] == "torn_record":
                head, seq = chk["head_sha256"], chk["records"]
                env = {"log_format": LOG_FORMAT, "seq": seq, "prev_sha256": head, "kind": "RECOVERY",
                       "record": {"torn": {"offset": t["offset"], "length": t["length"], "sha256": t["sha256"]},
                                  "note": "interrupted write: the torn bytes above are preserved, not part of the "
                                          "chain, and were never rewritten"}}
                f.write((canon.dumps(env) + "\n").encode())
            f.flush()
            if self.fsync:
                os.fsync(f.fileno())

    # ------------------------------------------------------------------ append, O(1)
    def _tail_ok(self):
        try:
            size = os.fstat(self._fr.fileno()).st_size
        except (OSError, ValueError):
            return False
        if size != self._size:
            return False
        if self._head is None:
            return size == 0
        self._fr.seek(size - self._last_len - 1)
        last = self._fr.read(self._last_len + 1)
        return last.endswith(b"\n") and _sha(last[:-1]) == self._head

    def append(self, record, kind="RECORD"):
        if not self._tail_ok():
            raise ProvenanceError("log changed outside this writer (size or last record differs); refusing to append")
        env = {"log_format": LOG_FORMAT, "seq": self._seq, "prev_sha256": self._head, "kind": kind,
               "record": canon.plain(record)}
        line = canon.dumps(env).encode()
        self._fa.write(line + b"\n")
        self._fa.flush()
        if self.fsync:
            os.fsync(self._fa.fileno())
        self._head, self._seq = _sha(line), self._seq + 1
        self._size += len(line) + 1
        self._last_len = len(line)
        return self._head

    # ------------------------------------------------------------------ reading (streamed)
    def iter_records(self, kinds=("RECORD",)):
        with open(self.path, "rb") as f:
            for raw in f:
                try:
                    env = json.loads(raw)
                except ValueError:
                    continue                                           # a recorded torn segment
                if not isinstance(env, dict):
                    continue
                if "log_format" not in env and "RECORD" in kinds:   # legacy 008C/008D line
                    yield canon.freeze({k: v for k, v in env.items() if k != "prev_sha256"})
                elif env.get("kind") in kinds:
                    yield canon.freeze(env["record"])

    def read(self):
        return list(self.iter_records())
