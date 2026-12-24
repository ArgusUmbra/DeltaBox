"""Seal-verified, read-only access to one sealed Android session folder (M3/M4/DIAG schema)."""
import bisect
import hashlib
import json
import os

import numpy as np


class EvidenceError(Exception):
    """the session cannot be used as evidence (seal missing or not matching, unsealed files, unreadable files)"""


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _jsonl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


class Session:
    """Opens a session read-only.  The seal is verified (every covered file re-hashed, no unsealed file) before any
    data is returned; a failure raises EvidenceError.  Nothing is ever written into the session folder."""

    def __init__(self, path, verify=True):
        self.path = os.path.abspath(path)
        sp = os.path.join(self.path, "seal.json")
        if not os.path.isfile(sp):
            raise EvidenceError(f"no seal.json in {self.path}")
        self.seal = json.load(open(sp, encoding="utf-8"))
        self.seal_sha256 = sha256_file(sp)
        self.covers = self.seal.get("covers", {})
        if verify:
            self.verify()
        self.manifest = json.load(open(self._p("manifest.json"), encoding="utf-8"))
        self.run_id = self.manifest.get("run_id")
        self._cache = {}

    # -------------------------------------------------------------------------------------------- integrity
    def verify(self):
        problems = []
        for name, v in self.covers.items():
            p = self._p(name)
            if not os.path.isfile(p):
                problems.append(f"{name}: missing")
            elif os.path.getsize(p) != v.get("bytes"):
                problems.append(f"{name}: size {os.path.getsize(p)} != sealed {v.get('bytes')}")
            elif sha256_file(p) != v.get("sha256"):
                problems.append(f"{name}: sha256 differs from the seal")
        extra = sorted(set(os.listdir(self.path)) - set(self.covers) - {"seal.json"})
        if extra:
            problems.append(f"unsealed files present: {extra}")
        if problems:
            raise EvidenceError("; ".join(problems))
        return True

    def _p(self, name):
        return os.path.join(self.path, name)

    def has(self, name):
        return name in self.covers and os.path.isfile(self._p(name))

    def ref(self, name, **rng):
        """evidence_ref/1 for a sealed file and a covered range"""
        return {"file": name, "sha256": self.covers.get(name, {}).get("sha256"), "range": rng}

    # -------------------------------------------------------------------------------------------- readers
    def _rows(self, name):
        if name not in self._cache:
            self._cache[name] = _jsonl(self._p(name)) if self.has(name) else None
        return self._cache[name]

    def timeline(self, role):
        rows = self._rows(f"timeline_{role[-1]}.jsonl")
        return None if rows is None else {r["slot"]: r for r in rows if "slot" in r}

    def audio_index(self):
        return self._rows("audio_index.jsonl")

    def by_slot(self, name):
        rows = self._rows(name)
        return None if rows is None else {r["slot"]: r for r in rows}

    def blocks(self, role):
        return self._rows(f"blocks_{role[-1]}.jsonl")

    def audio_rate(self):
        a = self.manifest.get("audio") or {}
        return int(a.get("sample_rate") or 32000)

    def audio_samples(self, lo=None, hi=None):
        """L2 samples (int16) of audio_A.s16le, or None when the session has no recorded audio"""
        if not self.has("audio_A.s16le"):
            return None
        a = np.memmap(self._p("audio_A.s16le"), dtype="<i2", mode="r")
        return np.asarray(a[lo:hi]) if (lo is not None or hi is not None) else a

    def iq_window(self, role):
        """[first, last) accepted-byte offsets recorded in rx_X.iq.u8, or None when absent"""
        name = f"rx_{role[-1]}.iq.u8"
        if not self.has(name):
            return None
        rec = (self.manifest.get("receivers", {}).get(role, {}) or {}).get("recording") or {}
        start = rec.get("window_start_byte", self.manifest["config"].get("record_start_bytes", 0))
        n = os.path.getsize(self._p(name))
        return (int(start), int(start) + n)

    def iq_bytes(self, role, lo, hi):
        """raw u8 I/Q of accepted bytes [lo, hi); None unless entirely inside the recorded window"""
        w = self.iq_window(role)
        if w is None or lo < w[0] or hi > w[1] or hi < lo:
            return None
        m = np.memmap(self._p(f"rx_{role[-1]}.iq.u8"), dtype=np.uint8, mode="r")
        return np.asarray(m[lo - w[0]:hi - w[0]])

    def identity(self, role):
        r = (self.manifest.get("receivers", {}).get(role, {}) or {}).get("identity") or {}
        mp = ((self.manifest.get("diagnostic") or {}).get("operator_receiver_mapping") or {}).get(role) or {}
        return {"role": role, "device_name": r.get("device_name"), "serial": r.get("serial"),
                "declared_label": mp.get("physical_label"),
                "identity_status": (self.manifest.get("identity_assessment") or {}).get("serial_status"),
                "note": "physical dongle not inferred here: use the serial and the hardware inventory (010X section 4)"}


def find_span_index(index_rows, sample):
    """index of the audio_index row containing audio sample [sample] (rows are contiguous in sample order)"""
    starts = [r["sample_from"] for r in index_rows]
    i = bisect.bisect_right(starts, sample) - 1
    return max(i, 0)
