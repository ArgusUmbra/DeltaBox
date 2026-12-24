"""Phase 009M: deltabox.provenance.evidence - archive-aware resolution of registered RF evidence.  Synthetic local and
archive trees (tmp_path) plus read-only checks of the real catalog."""
import hashlib
import importlib.util
import os

import pytest

from deltabox.provenance import evidence as EV

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN = os.path.join(ROOT, "results", "processed", "phase7_task009m_storage_resolver", "part3_resolver", "make_raw_catalog.py")
RUN = "20990101_000000_settle_SYN_2048000"
FILES = {"manifest.json": b'{"run_id": "syn"}', "retunes.jsonl": b'{"k": 1}\n', "iq.u8": bytes(range(256)) * 64}


def _cat(files=FILES, run=RUN):
    return {run: {n: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()}}


def _write(d, files=FILES):
    os.makedirs(d, exist_ok=True)
    for n, b in files.items():
        with open(os.path.join(d, n), "wb") as f:
            f.write(b)
    return d


def _tree(root):
    return sorted((os.path.relpath(os.path.join(dp, f), root), os.path.getsize(os.path.join(dp, f)),
                   os.stat(os.path.join(dp, f)).st_mtime_ns) for dp, _, fn in os.walk(root) for f in fn)


@pytest.fixture
def env(tmp_path):
    local, arch = tmp_path / "raw", tmp_path / "Backup" / "DeltaBox"
    os.makedirs(local)
    os.makedirs(arch)
    return str(local), str(arch)


def _archive_copy(arch, set_name="DBX_TEST_1", files=FILES, layout="DeltaBox"):
    parts = [arch, set_name] + (["evidence"] if layout == "evidence" else []) + ["DeltaBox", "results", "raw", RUN]
    return _write(os.path.join(*parts), files)


def test_complete_local_original_is_used_without_needing_the_archive(env):
    local, _ = env
    _write(os.path.join(local, RUN))
    r = EV.Resolver(_cat(), local_root=local, roots=[]).resolve_run(RUN)
    assert (r.origin, r.dir, r.local_state, r.files) == ("local", os.path.join(local, RUN), "complete", 3)


@pytest.mark.parametrize("layout", ["DeltaBox", "evidence"])
def test_absent_local_resolves_to_archive_copy_read_in_place(env, layout):
    local, arch = env
    d = _archive_copy(arch, layout=layout)
    before_a, before_l = _tree(arch), _tree(local)
    r = EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)
    assert (r.origin, r.dir, r.local_state) == ("archive", d, "absent")
    assert _tree(arch) == before_a and _tree(local) == before_l            # nothing modified, nothing copied back


def test_partial_local_run_resolves_whole_run_from_one_archive_directory(env):
    local, arch = env
    _write(os.path.join(local, RUN), {k: v for k, v in FILES.items() if k != "iq.u8"})   # bulk removed, metadata kept
    d = _archive_copy(arch)
    r = EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)
    assert (r.origin, r.dir, r.local_state) == ("archive", d, "partial")
    assert all(os.path.isfile(os.path.join(r.dir, n)) for n in FILES)


@pytest.mark.parametrize("damage", ["flip", "truncate"])
def test_mismatched_local_original_is_rejected_never_replaced_by_the_archive(env, damage):
    local, arch = env
    bad = dict(FILES)
    bad["iq.u8"] = (b"\x01" + FILES["iq.u8"][1:]) if damage == "flip" else FILES["iq.u8"][:-1]
    _write(os.path.join(local, RUN), bad)
    _archive_copy(arch)
    with pytest.raises(EV.EvidenceMismatch, match="local original"):
        EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)


def test_mismatched_archive_copy_is_rejected_even_if_another_set_is_good(env):
    local, arch = env
    bad = dict(FILES, **{"retunes.jsonl": b'{"k": 2}\n'})
    _archive_copy(arch, "DBX_A", bad)
    _archive_copy(arch, "DBX_B")
    with pytest.raises(EV.EvidenceMismatch, match="archive copy"):
        EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)


def test_incomplete_or_absent_archive_copy_is_missing(env):
    local, arch = env
    with pytest.raises(EV.EvidenceMissing):
        EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)
    _archive_copy(arch, files={k: v for k, v in FILES.items() if k != "iq.u8"})
    with pytest.raises(EV.EvidenceMissing):
        EV.Resolver(_cat(), local_root=local, roots=[arch]).resolve_run(RUN)


def test_disconnected_or_unconfigured_archive_fails_safely(env, tmp_path):
    local, _ = env
    for roots in ([], [str(tmp_path / "Z_not_mounted" / "Backup" / "DeltaBox")]):
        with pytest.raises(EV.ArchiveUnavailable):
            EV.Resolver(_cat(), local_root=local, roots=roots).resolve_run(RUN)


def test_unregistered_run_keeps_historical_path_and_is_not_resolved(env):
    local, _ = env
    res = EV.Resolver(_cat(), local_root=local, roots=[])
    with pytest.raises(EV.NotRegistered):
        res.resolve_run("20990101_000001_new_capture")
    assert EV.run_dir("20990101_000001_new_capture", res) == os.path.join(local, "20990101_000001_new_capture")


def test_catalog_with_duplicate_entries_or_wrong_schema_is_rejected(tmp_path):
    p = tmp_path / "cat.json"
    p.write_text('{"schema": "deltabox.evidence.raw_catalog/1", "runs": {"r": {}, "r": {}}}')
    with pytest.raises(EV.AmbiguousEvidence):
        EV.load_catalog(str(p))
    p.write_text('{"schema": "other/9", "runs": {}}')
    with pytest.raises(EV.EvidenceError):
        EV.load_catalog(str(p))


def test_archive_roots_come_from_configuration_not_a_fixed_drive_letter(monkeypatch, tmp_path):
    monkeypatch.setenv(EV.ENV_ROOTS, os.pathsep.join([str(tmp_path / "a"), str(tmp_path / "b")]))
    assert EV.archive_roots() == [str(tmp_path / "a"), str(tmp_path / "b")]
    monkeypatch.setenv(EV.ENV_ROOTS, "")
    assert EV.archive_roots() == []                                    # explicitly none: archive unavailable


def test_analyze_settle_reads_through_the_resolver(monkeypatch):
    from deltabox import cli_ext

    seen = []

    def fake(run_id, resolver=None):
        seen.append((run_id, resolver))
        raise EV.ArchiveUnavailable("probe")
    monkeypatch.setattr(EV, "run_dir", fake)
    with pytest.raises(EV.ArchiveUnavailable):
        cli_ext.analyze_settle("x_settle_y", out_dir="unused", resolver="R")
    assert seen == [("x_settle_y", "R")]


def test_real_catalog_regenerates_identically_and_holds_identities_only():
    spec = importlib.util.spec_from_file_location("gen_cat", GEN)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert open(EV.CATALOG, encoding="utf-8").read() == m.render()
    text = open(EV.CATALOG, encoding="utf-8").read()
    assert ":\\\\" not in text and ":/" not in text.replace("https:/", "")    # no drive or absolute locations
    runs = EV.load_catalog()
    assert len(runs) == 2 and sum(len(v) for v in runs.values()) == 5


def test_real_catalog_agrees_with_present_local_files_by_size():
    runs = EV.load_catalog()
    for run, files in runs.items():
        for name, v in files.items():
            p = os.path.join(EV.RAW, run, name)
            if os.path.exists(p):                                          # bulk may be archived-only later
                assert os.path.getsize(p) == v["size"], p
        assert os.path.isdir(os.path.join(EV.RAW, run))                     # run folders and metadata stay local
