"""Active results root: where results/raw and results/processed live (schema deltabox.storage.results_root/1, 011S).

Storage roles: C: holds source, Git and small build artefacts; the SanDisk operations drive (on Windows today: D:) is
the canonical ACTIVE results root; the BACKUP drive holds independently verified archive copies only.

Which root is active:
  1. DELTABOX_RESULTS_ROOT (environment): an explicit root directory.  It must already carry the marker file.
  2. else %LOCALAPPDATA%/DeltaBox/local_only/results_root.json (operator-local, never committed):
        {"schema": "deltabox.storage.results_root/1", "path": "X:\\\\DeltaBox\\\\results", "root_id": "<uuid4>",
         "volume_guid": "\\\\\\\\?\\\\Volume{...}\\\\", "volume_serial": "XXXXXXXX"}
  3. else (no configuration at all, e.g. a clean clone or CI): the repository's own results/ folder - the
     historical layout.  mode = "repo_local".
Identity, never a drive letter alone: a configured root is accepted only when <root>/.deltabox_results_root.json holds
the configured root_id and, on Windows, the volume serial of the root's volume equals the configured one.

No silent fallback: when a configured root is missing or fails identity, results_root() raises StorageUnavailable /
StorageIdentityMismatch, and bound_paths() points at the configured volume by its volume GUID
(\\\\?\\Volume{...}\\...), never at C: and never at whatever volume now carries the letter: every read or write
through them fails with FileNotFoundError until the right volume is back, and nothing is created elsewhere.

Used EXPLICITLY (provenance.evidence, scripts, tests, new tools).  It is deliberately NOT wired into
provenance/__init__.py or provenance/runs.py: both files are in the frozen 005B v0.2 Stage-2 import manifest
(research/xdop_v02_analysis.verify_manifest) and runs.py is byte-pinned (FROZEN_PINS), so the historical
provenance.runs.RAW / PROCESSED defaults (repo results/) are unchanged and frozen code keeps them.

Historical archive copies (the BACKUP drive) are reached only through provenance.evidence with an explicitly
configured archive root (DELTABOX_EVIDENCE_ROOTS or evidence_roots.json) and are only ever opened for reading.
Serials are compared, never printed: status() reports booleans only."""
import ctypes
import json
import os
import uuid

SCHEMA = "deltabox.storage.results_root/1"
MARKER = ".deltabox_results_root.json"
MARKER_SCHEMA = "deltabox.storage.results_root_marker/1"
ENV = "DELTABOX_RESULTS_ROOT"
LOCAL_CONFIG = os.path.join(os.environ.get("LOCALAPPDATA", ""), "DeltaBox", "local_only", "results_root.json")
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
REPO_RESULTS = os.path.join(REPO_ROOT, "results")


class StorageError(Exception):
    pass


class StorageConfigError(StorageError):
    pass


class StorageUnavailable(StorageError):
    pass


class StorageIdentityMismatch(StorageUnavailable):
    pass


def volume_serial(path):
    """Volume serial (8 hex digits, upper case) of the volume holding path; None when unknown or not Windows."""
    if os.name != "nt":
        return None
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive:
        return None
    root = drive + "\\"
    serial = ctypes.c_uint32(0)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(ctypes.c_wchar_p(root), None, 0, ctypes.byref(serial),
                                                      None, None, None, 0)
    return f"{serial.value:08X}" if ok else None


def load_config(config_path=None, environ=None):
    """-> dict with mode "env" | "configured" | "repo_local".  Raises StorageConfigError on a malformed config."""
    environ = os.environ if environ is None else environ
    env = environ.get(ENV)
    if env:
        return {"mode": "env", "path": os.path.abspath(env), "root_id": None, "volume_guid": None,
                "volume_serial": None, "source": ENV}
    path = LOCAL_CONFIG if config_path is None else config_path
    if not os.path.isfile(path):
        return {"mode": "repo_local", "path": REPO_RESULTS, "root_id": None, "volume_guid": None,
                "volume_serial": None, "source": "default (no configuration)"}
    try:
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError) as e:
        raise StorageConfigError(f"results-root configuration unreadable ({e.__class__.__name__})") from None
    if c.get("schema") != SCHEMA:
        raise StorageConfigError(f"unsupported results-root configuration schema {c.get('schema')!r}")
    if c.get("mode") == "repo_local":
        return {"mode": "repo_local", "path": REPO_RESULTS, "root_id": None, "volume_guid": None,
                "volume_serial": None, "source": "configuration (repo_local)"}
    for k in ("path", "root_id"):
        if not c.get(k):
            raise StorageConfigError(f"results-root configuration lacks {k!r}")
    return {"mode": "configured", "path": c["path"], "root_id": c["root_id"], "volume_guid": c.get("volume_guid"),
            "volume_serial": c.get("volume_serial"), "source": "configuration"}


def read_marker(root):
    p = os.path.join(root, MARKER)
    try:
        with open(p, encoding="utf-8") as f:
            m = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"schema": None}
    return m


def check(cfg, path=None):
    """-> (ok, reason) for cfg at path (default the configured path).  Never raises for an absent root."""
    root = cfg["path"] if path is None else path
    if cfg["mode"] == "repo_local":
        return True, "repository-local results (no external root configured)"
    if not os.path.isdir(root):
        return False, "results root not reachable (drive not connected?)"
    m = read_marker(root)
    if m is None:
        return False, "results root has no identity marker"
    if m.get("schema") != MARKER_SCHEMA:
        return False, "results root identity marker unreadable or of another schema"
    if cfg["root_id"] is not None and m.get("root_id") != cfg["root_id"]:
        return False, "results root identity marker belongs to another root"
    if cfg["volume_serial"]:
        vs = volume_serial(root)
        if vs is not None and vs.upper() != str(cfg["volume_serial"]).upper():
            return False, "volume serial of the results root differs from the configuration"
    return True, "identity verified (marker root_id" + (" + volume serial)" if cfg["volume_serial"] else ")")


def _guid_path(cfg):
    """The configured root addressed by volume GUID instead of drive letter (None when not configured)."""
    g = cfg.get("volume_guid")
    if not g:
        return None
    rest = os.path.splitdrive(cfg["path"])[1].lstrip("\\/")
    return g.rstrip("\\") + "\\" + rest


def status(config_path=None, environ=None):
    cfg = load_config(config_path, environ)
    ok, reason = check(cfg)
    return {"schema": SCHEMA, "mode": cfg["mode"], "source": cfg["source"], "root": cfg["path"], "ok": ok,
            "reason": reason, "volume_bound": bool(cfg.get("volume_guid")), "serial_checked": bool(cfg["volume_serial"])}


def results_root(config_path=None, environ=None):
    """Verified active results root.  Raises StorageUnavailable / StorageIdentityMismatch, never falls back."""
    cfg = load_config(config_path, environ)
    ok, reason = check(cfg)
    if ok:
        return cfg["path"]
    g = _guid_path(cfg)
    if g is not None and check(cfg, g)[0]:
        return g                                        # the right volume, mounted under another letter
    exc = StorageIdentityMismatch if os.path.isdir(cfg["path"]) else StorageUnavailable
    raise exc(f"DeltaBox results root {cfg['path']!r} unusable: {reason}. Connect the operations drive, or set "
              f"{ENV} explicitly; there is no fallback to C:.")


def require_dir(*parts, config_path=None, environ=None):
    """<verified root>/<parts...> (not created)."""
    return os.path.join(results_root(config_path, environ), *parts)


def bound_paths(config_path=None, environ=None):
    """(raw, processed) for provenance.runs.RAW / PROCESSED.  Never raises for an absent drive (see module doc)."""
    try:
        cfg = load_config(config_path, environ)
    except StorageConfigError:
        cfg = None
    if cfg is None:
        base = UNUSABLE
    else:
        try:
            base = results_root(config_path, environ)
        except StorageUnavailable:
            base = _guid_path(cfg) or UNUSABLE
    return os.path.join(base, "raw"), os.path.join(base, "processed")


# A path that cannot exist or be created (no such device): used when no identity-bound path is available.
UNUSABLE = "\\\\?\\DeltaBox-results-root-unavailable\\results" if os.name == "nt" else \
    "/proc/deltabox-results-root-unavailable/results"


def new_marker(root, label):
    """Marker dict for a NEW results root (written by the operator-run setup tool, never by library code)."""
    return {"schema": MARKER_SCHEMA, "root_id": str(uuid.uuid4()), "label": label,
            "layout": {"raw": "raw/<run_id>", "processed": "processed/<task or run_id>"},
            "note": "Identity marker of a DeltaBox results root. Do not copy it to another drive."}
