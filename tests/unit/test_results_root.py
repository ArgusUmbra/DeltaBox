"""Phase 011S: active results root (provenance/results_root.py), used explicitly by evidence, scripts and tests.

Synthetic roots in tmp_path only; subprocesses get their own LOCALAPPDATA so the operator's real configuration is
never read or written.  The real drives are not touched by these tests."""
import json
import os
import subprocess
import sys

import pytest

from deltabox.provenance import results_root as RR

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
NO_ENV = {}


def _root(tmp_path, name="ops", root_id=None):
    r = tmp_path / name / "DeltaBox" / "results"
    r.mkdir(parents=True)
    m = RR.new_marker(str(r), "test")
    if root_id:
        m["root_id"] = root_id
    (r / RR.MARKER).write_text(json.dumps(m), encoding="utf-8")
    return r, m


def _config(tmp_path, path, root_id, **kw):
    c = {"schema": RR.SCHEMA, "path": str(path), "root_id": root_id, **kw}
    p = tmp_path / "results_root.json"
    p.write_text(json.dumps(c), encoding="utf-8")
    return str(p)


def test_no_configuration_keeps_the_historical_repo_layout(tmp_path):
    cfg = str(tmp_path / "absent.json")
    assert RR.results_root(cfg, NO_ENV) == RR.REPO_RESULTS
    assert RR.bound_paths(cfg, NO_ENV) == (os.path.join(RR.REPO_RESULTS, "raw"), os.path.join(RR.REPO_RESULTS, "processed"))
    assert RR.status(cfg, NO_ENV)["mode"] == "repo_local"


def test_configured_root_with_matching_marker_is_active(tmp_path):
    r, m = _root(tmp_path)
    cfg = _config(tmp_path, r, m["root_id"])
    assert RR.results_root(cfg, NO_ENV) == str(r)
    assert RR.bound_paths(cfg, NO_ENV) == (str(r / "raw"), str(r / "processed"))
    s = RR.status(cfg, NO_ENV)
    assert s["ok"] and s["mode"] == "configured" and s["serial_checked"] is False


def test_missing_drive_is_an_explicit_error_and_never_falls_back_to_the_repo(tmp_path):
    cfg = _config(tmp_path, tmp_path / "unplugged" / "DeltaBox" / "results", "id-1")
    with pytest.raises(RR.StorageUnavailable, match="no fallback to C:"):
        RR.results_root(cfg, NO_ENV)
    raw, proc = RR.bound_paths(cfg, NO_ENV)
    assert not raw.startswith(RR.REPO_RESULTS) and raw.startswith(RR.UNUSABLE)
    with pytest.raises(OSError):
        os.makedirs(os.path.join(raw, "20990101_000000_x"))          # what provenance.runs.Run would do
    assert not (tmp_path / "unplugged").exists()


def test_missing_drive_binds_to_the_volume_guid_not_to_the_letter(tmp_path):
    cfg = _config(tmp_path, r"Q:\DeltaBox\results", "id-1",
                  volume_guid="\\\\?\\Volume{00000000-1111-2222-3333-444444444444}\\")
    raw, _ = RR.bound_paths(cfg, NO_ENV)
    assert raw == "\\\\?\\Volume{00000000-1111-2222-3333-444444444444}\\DeltaBox\\results\\raw"
    with pytest.raises(RR.StorageUnavailable):
        RR.results_root(cfg, NO_ENV)


def test_another_drive_under_the_same_letter_is_refused(tmp_path):
    r, _ = _root(tmp_path, root_id="someone-else")
    cfg = _config(tmp_path, r, "ours")
    with pytest.raises(RR.StorageIdentityMismatch, match="another root"):
        RR.results_root(cfg, NO_ENV)
    (r / RR.MARKER).unlink()
    with pytest.raises(RR.StorageIdentityMismatch, match="no identity marker"):
        RR.results_root(cfg, NO_ENV)


def test_volume_serial_mismatch_is_refused(tmp_path, monkeypatch):
    r, m = _root(tmp_path)
    cfg = _config(tmp_path, r, m["root_id"], volume_serial="0000ABCD")
    monkeypatch.setattr(RR, "volume_serial", lambda p: "1234ABCD")
    with pytest.raises(RR.StorageIdentityMismatch, match="volume serial"):
        RR.results_root(cfg, NO_ENV)
    monkeypatch.setattr(RR, "volume_serial", lambda p: "0000abcd")
    assert RR.results_root(cfg, NO_ENV) == str(r)


def test_environment_override_needs_a_marker(tmp_path):
    r, _ = _root(tmp_path)
    assert RR.results_root(None, {RR.ENV: str(r)}) == str(r)
    with pytest.raises(RR.StorageUnavailable):
        RR.results_root(None, {RR.ENV: str(tmp_path / "typo")})


def test_malformed_configuration_fails_closed(tmp_path):
    p = tmp_path / "results_root.json"
    p.write_text('{"schema": "other"}', encoding="utf-8")
    with pytest.raises(RR.StorageConfigError):
        RR.results_root(str(p), NO_ENV)
    assert RR.bound_paths(str(p), NO_ENV)[0].startswith(RR.UNUSABLE)


def _child(code, env_extra, tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in (RR.ENV, "DELTABOX_EVIDENCE_ROOTS")}
    env.update(LOCALAPPDATA=str(tmp_path / "lad"), PYTHONPATH=os.path.join(ROOT, "src"), **env_extra)
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)


def test_evidence_follows_the_active_root_while_frozen_runs_keeps_its_repo_default(tmp_path):
    r, _ = _root(tmp_path)
    p = _child("from deltabox.provenance import runs, evidence; print(runs.RAW); print(runs.PROCESSED); "
               "print(evidence.RAW); print(evidence.Resolver.__init__.__defaults__[1])", {RR.ENV: str(r)}, tmp_path)
    assert p.returncode == 0, p.stderr
    assert p.stdout.split() == [os.path.join(ROOT, "results", "raw"), os.path.join(ROOT, "results", "processed"),
                                str(r / "raw"), str(r / "raw")]


def test_frozen_005b_import_closure_does_not_load_the_storage_module(tmp_path):
    """provenance/__init__.py and runs.py are in the frozen 005B v0.2 Stage-2 manifest: results_root must stay out."""
    from deltabox.research import xdop_v02_analysis as A
    assert "src/deltabox/provenance/results_root.py" not in A.module_files()
    assert A.verify_manifest()[0], A.verify_manifest()[1]


def test_writing_under_a_missing_root_fails_and_writes_nothing_anywhere(tmp_path):
    lad = tmp_path / "lad" / "DeltaBox" / "local_only"
    lad.mkdir(parents=True)
    (lad / "results_root.json").write_text(json.dumps(
        {"schema": RR.SCHEMA, "path": str(tmp_path / "gone" / "results"), "root_id": "x"}), encoding="utf-8")
    code = ("import os\nfrom deltabox.provenance import results_root as RR\n"
            "try:\n    RR.require_dir('raw')\nexcept RR.StorageUnavailable as e:\n    print('UNAVAILABLE')\n"
            "raw = RR.bound_paths()[0]\n"
            "try:\n    os.makedirs(os.path.join(raw, '011s_missing_drive_probe'))\n    print('CREATED')\n"
            "except OSError as e:\n    print('REFUSED', type(e).__name__)\n")
    p = _child(code, {}, tmp_path)
    assert p.returncode == 0, p.stderr
    assert p.stdout.split() == ["UNAVAILABLE", "REFUSED", "FileNotFoundError"]
    assert not (tmp_path / "gone").exists()


def test_registered_evidence_with_the_root_missing_needs_an_explicit_archive(tmp_path):
    """Missing active root + no explicitly configured archive -> ArchiveUnavailable, never a C: path."""
    from deltabox.provenance import evidence as EV
    cat = {"R1": {"a.bin": {"size": 1, "sha256": "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d"}}}
    gone = os.path.join(RR.UNUSABLE, "raw")
    with pytest.raises(EV.ArchiveUnavailable):
        EV.Resolver(catalog=cat, local_root=gone, roots=[]).resolve_run("R1")
    arch = tmp_path / "Backup" / "DeltaBox" / "DBX_T" / "DeltaBox" / "results" / "raw" / "R1"
    arch.mkdir(parents=True)
    (arch / "a.bin").write_bytes(b"\x00")
    res = EV.Resolver(catalog=cat, local_root=gone, roots=[str(tmp_path / "Backup" / "DeltaBox")]).resolve_run("R1")
    assert res.origin == "archive" and res.dir == str(arch) and res.local_state == "absent"


def test_frozen_runs_module_is_still_byte_identical():
    from deltabox.research import xdop_v02_protocol as P
    assert P.verify_frozen() == []
