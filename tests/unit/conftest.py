"""Local-only evidence guard (Phase 009U).  Three existing checks need inputs that are deliberately kept out of Git
(private or binary local evidence).  For exactly those checks, and only when a named input is ABSENT, the check is
skipped with the missing input in the reason; when the inputs are present the original test runs unchanged, so a
mismatched or corrupted input still fails.  Nothing else is intercepted.  The test files themselves are not edited
(test_evidence_resolver.py is pinned by SHA256SUMS_009M).  Public structural checks of the catalog are in
test_evidence_catalog_public.py."""
import json
import os

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROTOCOL = "results/processed/phase7_task009a_v5_safety_audit_stage_a/part8_protocol/HW_PROTOCOL_V5_STAGE_A_DBX-DESK-02.json"
LOCAL_ONLY_PINS = ("drivers/osmocom-2.0.3/x64/rtlsdr.dll",                                   # binary, *.dll ignored
                   "results/processed/phase6_task008k_dbx_desk_02_calibration/setup/SETUP_RECORD_DBX-DESK-02.json",
                   "results/processed/phase7_task009a_v5_safety_audit_stage_a/part8_protocol/evaluate_v5_stage_a.py")
AUDIT = "results/processed/storage_audit_20261106/raw_verification.jsonl"                    # holds absolute paths
RAW = "results/raw"


# --- Synthetic driver stand-in.  The registered driver is a locally built binary that cannot be rebuilt to the same bytes,
# so a fresh clone does not have it.  Only when it is ABSENT, the registered path and hash are pointed (in memory, for
# this pytest process) at a small text file.  The production gates then run unchanged on real bytes and a real hash.
# When the driver is present nothing is replaced, and a wrong driver still fails.  See docs/TESTING.md.
DRIVER = LOCAL_ONLY_PINS[0]
STAND_IN = "tests/unit/data/synthetic_driver/rtlsdr.dll"


def _use_driver_stand_in():
    import hashlib
    from deltabox import cli_dual
    from deltabox.research import xdop_v02_protocol as P
    from deltabox.sweep import safe_hybrid as SH
    with open(os.path.join(ROOT, STAND_IN), "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    P.DRIVER_PATH, P.DRIVER_SHA256, cli_dual.OSMOCOM_SHA256 = STAND_IN, sha, sha
    SH.REGISTERED_TOOLS = os.path.dirname(os.path.join(ROOT, *STAND_IN.split("/")))


SYNTHETIC_DRIVER = not os.path.exists(os.path.join(ROOT, DRIVER))
if SYNTHETIC_DRIVER:                                                 # before any test module binds the constants
    _use_driver_stand_in()


def pytest_report_header(config):
    return "registered driver: " + ("ABSENT, synthetic stand-in in use (docs/TESTING.md)" if SYNTHETIC_DRIVER else "present")


def _registered_manifest():
    """The recorded Stage 2 manifest names the original driver binary.  Without it, require every other field to match."""
    if not SYNTHETIC_DRIVER:
        return None
    from deltabox.research import xdop_v02_analysis as A
    other = [p for p in A.lockdown() if p != "manifest: driver_binary differs"]
    if other:                                                        # anything else that differs is a real failure
        pytest.fail(f"registered manifest or gates differ beyond the absent driver: {other}")
    return f"needs the original {DRIVER}; every other registered pin, rule, approval and version was checked and matches"


def _absent(rels):
    return [r for r in rels if not os.path.isfile(os.path.join(ROOT, r))]


def _raw_archive_absent():
    """None if the local-only raw archive may be present (the original test runs).  Otherwise the description of what is
    absent: no catalog file outside Git's tracked results/raw metadata exists, and some run folders are missing.  Every
    catalog file that IS present must have its catalog size, else the check fails (corruption is never skipped)."""
    import subprocess
    from deltabox.provenance import evidence as EV
    runs = EV.load_catalog()                                         # a malformed catalog raises: never skipped
    absent_runs = [r for r in runs if not os.path.isdir(os.path.join(EV.RAW, r))]
    if not absent_runs:
        return None
    try:
        cmd = ["git", "-c", "safe.directory=" + ROOT.replace(os.sep, "/"), "-C", ROOT, "ls-files", "-z", "--", RAW]
        out = subprocess.run(cmd, capture_output=True, check=True, timeout=60).stdout     # read-only query
    except (OSError, subprocess.SubprocessError):
        return None                                                  # cannot tell tracked from local-only: run it
    tracked = {p for p in out.decode("utf-8").split("\0") if p}
    present = [(f"{RAW}/{r}/{n}", v) for r, fs in runs.items() for n, v in fs.items()
               if os.path.isfile(os.path.join(EV.RAW, r, n))]
    if any(rel not in tracked for rel, _ in present):
        return None                                                  # local-only files exist: the archive is present
    wrong = [rel for rel, v in present if os.path.getsize(os.path.join(ROOT, rel)) != v["size"]]
    if wrong:
        pytest.fail(f"tracked raw metadata differs in size from the catalog: {wrong[:5]}")
    n = sum(len(fs) for fs in runs.values())
    return (f"local-only raw archive absent under {RAW}: {len(absent_runs)} of {len(runs)} run folders and "
            f"{n - len(present)} of {n} catalog files are not in this checkout; the {len(present)} Git-tracked "
            f"metadata files present were size-checked against the catalog and match")


def _pinned_files():
    missing = _absent(LOCAL_ONLY_PINS)
    if not missing:
        return None
    from deltabox.sweep.v5 import hw_run as HW1
    with open(os.path.join(ROOT, PROTOCOL), encoding="utf-8") as f:   # the committed protocol: absent or bad fails
        P = json.load(f)
    bad = HW1._pins_ok(P, ROOT)
    other = [b for b in bad if b not in [(m, "missing") for m in missing]]
    if other:                                                        # every pin that is present must still match
        pytest.fail(f"pins mismatched or missing besides the local-only inputs: {other}")
    return (f"local-only pinned inputs absent: {', '.join(missing)}; the other "
            f"{len(P['source_pins']) - len(missing)} pins were checked and match")


def _catalog_regeneration():
    from deltabox.provenance import evidence as EV
    EV.load_catalog()                                                # a malformed catalog raises: never skipped
    if _absent([AUDIT]):
        return f"private audit records absent: {AUDIT} (regeneration against the private raw archive not reverified)"
    raw = _raw_archive_absent()                                      # the generator also cross-checks run manifests
    if not raw:
        return None
    import hashlib
    with open(os.path.join(ROOT, AUDIT), "rb") as f:                 # present audit records must be the catalogued ones
        sha = hashlib.sha256(f.read()).hexdigest()
    with open(EV.CATALOG, encoding="utf-8") as f:
        want = json.load(f)["source"]["audit_records_sha256"]
    if sha != want:
        pytest.fail(f"{AUDIT} is present but its SHA-256 {sha} is not the catalogued {want}")
    return f"{raw}; the audit records present match the catalogued SHA-256 (regeneration not reverified)"


GUARDS = {("test_bes_cab_stabilization.py", "test_frozen_code_and_registered_gates_are_untouched"): _registered_manifest,
          ("test_results_root.py", "test_frozen_005b_import_closure_does_not_load_the_storage_module"):
              _registered_manifest,
          ("test_v5_explicit_entries.py", "test_pinned_files_are_unchanged"): _pinned_files,
          ("test_evidence_resolver.py", "test_real_catalog_regenerates_identically_and_holds_identities_only"):
              _catalog_regeneration,
          ("test_evidence_resolver.py", "test_real_catalog_agrees_with_present_local_files_by_size"): _raw_archive_absent}


def pytest_runtest_setup(item):
    guard = GUARDS.get((item.path.name, item.originalname))
    reason = guard() if guard else None
    if reason:
        pytest.skip(reason)
