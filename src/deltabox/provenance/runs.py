"""Run directories with provenance; raw data is made read-only once captured.

results/raw/<run_id>/        immutable after finalize(): manifest.json, *.jsonl, *.npz, *.u8
results/processed/<run_id>/  derived statistics, regenerable from raw
"""
import datetime as dt
import hashlib
import json
import os
import platform
import stat
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RAW = os.path.join(ROOT, "results", "raw")
PROCESSED = os.path.join(ROOT, "results", "processed")


def code_fingerprint():
    """sha256 over every .py under src/deltabox (code version without git)."""
    h = hashlib.sha256()
    base = os.path.join(ROOT, "src", "deltabox")
    for d, _, files in sorted(os.walk(base)):
        for f in sorted(files):
            if f.endswith(".py"):
                p = os.path.join(d, f)
                h.update(os.path.relpath(p, base).encode())
                with open(p, "rb") as fh:
                    h.update(fh.read())
    return h.hexdigest()[:16]


class Run:
    def __init__(self, kind, config, simulated=False):
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.id = f"{stamp}_{kind}"
        self.dir = os.path.join(RAW, self.id)
        os.makedirs(self.dir, exist_ok=False)
        self.manifest = {
            "run_id": self.id, "kind": kind, "simulated": simulated,
            "started": dt.datetime.now().isoformat(timespec="milliseconds"),
            "host": {"platform": platform.platform(), "python": sys.version.split()[0],
                     "machine": platform.machine(), "processor": platform.processor()},
            "code_fingerprint": code_fingerprint(), "argv": sys.argv, "config": config, "files": {},
        }
        self._write_manifest()

    def path(self, name):
        return os.path.join(self.dir, name)

    def note(self, **kv):
        self.manifest.update(kv)
        self._write_manifest()

    def write_json(self, name, obj):
        with open(self.path(name), "w") as f:
            json.dump(obj, f, indent=1, default=str)

    def write_jsonl(self, name, rows):
        with open(self.path(name), "w") as f:
            for r in rows:
                f.write(json.dumps(r, default=str) + "\n")

    def _write_manifest(self):
        with open(self.path("manifest.json"), "w") as f:
            json.dump(self.manifest, f, indent=1, default=str)

    def finalize(self):
        """Hash every file, record it, then make the run directory read-only."""
        self.manifest["finished"] = dt.datetime.now().isoformat(timespec="milliseconds")
        for fn in sorted(os.listdir(self.dir)):
            if fn == "manifest.json":
                continue
            h = hashlib.sha256()
            with open(self.path(fn), "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            self.manifest["files"][fn] = {"sha256": h.hexdigest(), "bytes": os.path.getsize(self.path(fn))}
        self._write_manifest()
        for fn in os.listdir(self.dir):
            os.chmod(self.path(fn), stat.S_IREAD)
        return self.dir


def load_jsonl(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def processed_dir(run_id):
    d = os.path.join(PROCESSED, run_id)
    os.makedirs(d, exist_ok=True)
    return d
