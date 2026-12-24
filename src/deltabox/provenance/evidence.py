"""Archive-aware resolution of registered historical RF evidence (schema deltabox.provenance.evidence/1, Phase 009M).

A registered run is identified by its run id and, per file, by (name, size, SHA-256) in configs/evidence/
raw_catalog_v1.json - never by a drive letter or a fixed path.  resolve_run() returns ONE directory in which every
catalog file of the run is present with its registered size and SHA-256:
  1. the local original results/raw/<run_id>, when it holds every catalog file;
  2. otherwise the first complete copy in an evidence archive root (backup sets: <root>/<set>/DeltaBox/results/raw/
     <run_id>, <root>/<set>/evidence/DeltaBox/..., or <root>/[DeltaBox/]results/raw/<run_id>), read in place.
Rules: a local or archive file whose size or SHA-256 differs from the catalog is an error (EvidenceMismatch), never
skipped over or substituted; an unregistered run or file is NotRegistered; no complete copy is EvidenceMissing; no
reachable archive root when one is needed is ArchiveUnavailable.  Files are only opened for reading: nothing is
written, copied back to C: or modified, in the archive or locally.
Archive roots, in order of precedence: the DELTABOX_EVIDENCE_ROOTS environment variable (os.pathsep-separated);
else %LOCALAPPDATA%/DeltaBox/local_only/evidence_roots.json (a JSON list); else discovery of <drive>:/Backup/DeltaBox
on every mounted drive (Windows).  Any drive may hold a root (C:, the operational drive, the backup drive): identity
comes from the catalog hashes, so no drive letter is a permanent identifier.
run_dir(run_id) is the integration entry point: a registered run resolves as above; a run that is not in the
catalog (e.g. a new capture) keeps the historical behaviour, results/raw/<run_id>, unverified."""
import hashlib
import json
import os
import string
from dataclasses import dataclass, field

from .results_root import bound_paths
from .runs import ROOT

RAW = bound_paths()[0]          # 011S: registered runs are looked up first under the ACTIVE results root

SCHEMA = "deltabox.provenance.evidence/1"
CATALOG_SCHEMA = "deltabox.evidence.raw_catalog/1"
CATALOG = os.path.join(ROOT, "configs", "evidence", "raw_catalog_v1.json")
ENV_ROOTS = "DELTABOX_EVIDENCE_ROOTS"
LOCAL_CONFIG = os.path.join(os.environ.get("LOCALAPPDATA", ""), "DeltaBox", "local_only", "evidence_roots.json")


class EvidenceError(Exception):
    pass


class NotRegistered(EvidenceError):
    pass


class AmbiguousEvidence(EvidenceError):
    pass


class EvidenceMismatch(EvidenceError):
    pass


class EvidenceMissing(EvidenceError):
    pass


class ArchiveUnavailable(EvidenceError):
    pass


def _no_duplicates(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise AmbiguousEvidence(f"catalog lists {k!r} more than once")
        d[k] = v
    return d


def load_catalog(path=CATALOG):
    with open(path, encoding="utf-8") as f:
        cat = json.load(f, object_pairs_hook=_no_duplicates)
    if cat.get("schema") != CATALOG_SCHEMA:
        raise EvidenceError(f"unsupported catalog schema {cat.get('schema')!r}")
    return cat["runs"]


def archive_roots():
    env = os.environ.get(ENV_ROOTS)
    if env is not None:
        return [r for r in env.split(os.pathsep) if r]
    if os.path.isfile(LOCAL_CONFIG):
        with open(LOCAL_CONFIG, encoding="utf-8") as f:
            return list(json.load(f))
    if os.name == "nt":
        return [p for p in (f"{c}:\\Backup\\DeltaBox" for c in string.ascii_uppercase) if os.path.isdir(p)]
    return []


@dataclass
class Resolution:
    run_id: str
    dir: str
    origin: str                                   # "local" | "archive"
    files: int
    bytes: int
    local_state: str                              # "complete" | "partial" | "absent"
    checked: list = field(default_factory=list)   # directories examined, in order


class Resolver:
    def __init__(self, catalog=None, local_root=RAW, roots=None):
        self.catalog = load_catalog() if catalog is None else catalog
        self.local_root = local_root
        self.roots = roots
        self._sha = {}

    def files(self, run_id):
        try:
            return self.catalog[run_id]
        except KeyError:
            raise NotRegistered(f"run {run_id!r} is not in the evidence catalog") from None

    def _hash(self, p):
        st = os.stat(p)
        key = (os.path.normcase(os.path.abspath(p)), st.st_size, st.st_mtime_ns)
        if key not in self._sha:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for b in iter(lambda: f.read(1 << 22), b""):
                    h.update(b)
            self._sha[key] = h.hexdigest()
        return self._sha[key]

    def _check(self, d, files):
        """-> (names present and verified, names present but different)."""
        ok, bad = [], []
        for name, v in files.items():
            p = os.path.join(d, *name.split("/"))
            if not os.path.isfile(p):
                continue
            if os.path.getsize(p) != v["size"] or self._hash(p) != v["sha256"]:
                bad.append(name)
            else:
                ok.append(name)
        return ok, bad

    def _archive_dirs(self, run_id):
        roots = archive_roots() if self.roots is None else self.roots
        live = [r for r in roots if os.path.isdir(r)]
        if not live:
            raise ArchiveUnavailable(f"run {run_id!r} needs the evidence archive, but no archive root is reachable "
                                     f"(configured: {len(roots)})")
        out = []
        for r in live:
            out += [os.path.join(r, "results", "raw", run_id), os.path.join(r, "DeltaBox", "results", "raw", run_id)]
            for s in sorted(os.listdir(r)):
                out += [os.path.join(r, s, "DeltaBox", "results", "raw", run_id),
                        os.path.join(r, s, "evidence", "DeltaBox", "results", "raw", run_id)]
        return [d for d in out if os.path.isdir(d)]

    def resolve_run(self, run_id):
        files = self.files(run_id)
        size = sum(v["size"] for v in files.values())
        checked = []
        local = os.path.join(self.local_root, run_id)
        state = "absent"
        if os.path.isdir(local):
            ok, bad = self._check(local, files)
            checked.append(local)
            if bad:
                raise EvidenceMismatch(f"local original of {run_id!r} differs from the catalog: {sorted(bad)[:5]}")
            if len(ok) == len(files):
                return Resolution(run_id, local, "local", len(files), size, "complete", checked)
            state = "partial"
        for d in self._archive_dirs(run_id):
            ok, bad = self._check(d, files)
            checked.append(d)
            if bad:
                raise EvidenceMismatch(f"archive copy of {run_id!r} differs from the catalog: {sorted(bad)[:5]}")
            if len(ok) == len(files):
                return Resolution(run_id, d, "archive", len(files), size, state, checked)
        raise EvidenceMissing(f"no complete verified copy of {run_id!r} (local {state}, {len(checked)} location(s) "
                              f"checked)")


_default = None


def default_resolver():
    global _default
    if _default is None:
        _default = Resolver()
    return _default


def run_dir(run_id, resolver=None):
    """Directory to read run_id from.  Registered runs: verified local original or archive copy (see module doc).
    Unregistered runs: results/raw/<run_id>, unchanged historical behaviour."""
    r = resolver or default_resolver()
    if run_id not in r.catalog:
        return os.path.join(r.local_root, run_id)
    return r.resolve_run(run_id).dir
