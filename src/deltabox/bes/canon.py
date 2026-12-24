"""Canonical JSON, hashing and deep immutability for BES records."""
import hashlib
import json
import math
from types import MappingProxyType

import numpy as np


def plain(o):
    """JSON-ready copy: numpy scalars/arrays to Python, tuples to lists, non-finite floats to None."""
    if isinstance(o, dict) or isinstance(o, MappingProxyType):
        return {str(k): plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [plain(v) for v in o]
    if isinstance(o, np.ndarray):
        return plain(o.tolist())
    if isinstance(o, np.generic):
        return plain(o.item())
    if isinstance(o, float) and not math.isfinite(o):
        return None
    return o


def dumps(obj):
    """Canonical serialisation: sorted keys, no whitespace, plain types.  Byte-identical for identical content."""
    return json.dumps(plain(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sha(obj):
    return hashlib.sha256(dumps(obj).encode()).hexdigest()


def sha_bytes(b):
    return hashlib.sha256(b).hexdigest()


def freeze(o):
    """Deep read-only view: dicts become MappingProxyType, lists become tuples."""
    if isinstance(o, dict):
        return MappingProxyType({k: freeze(v) for k, v in o.items()})
    if isinstance(o, (list, tuple)):
        return tuple(freeze(v) for v in o)
    return o


def robust(values):
    """Robust distribution summary (median, MAD x 1.4826, quantiles); None entries are ignored."""
    v = np.array([x for x in values if x is not None], float)
    v = v[np.isfinite(v)]
    if not len(v):
        return {"n": 0}
    med = float(np.median(v))
    q = np.percentile(v, [1, 5, 25, 75, 95, 99])
    return {"n": int(len(v)), "median": round(med, 6), "mad": round(float(np.median(np.abs(v - med)) * 1.4826), 6),
            "min": round(float(v.min()), 6), "p01": round(float(q[0]), 6), "p05": round(float(q[1]), 6),
            "p25": round(float(q[2]), 6), "p75": round(float(q[3]), 6), "p95": round(float(q[4]), 6),
            "p99": round(float(q[5]), 6), "max": round(float(v.max()), 6)}
