"""Phase 009U: public checks of the committed raw evidence catalog and its 009M generator that need no private input.
Structure only plus the generator on a synthetic audit: this is NOT a reverification of the private raw archive
(that is test_evidence_resolver.py's regeneration test, which needs the local-only audit records and results/raw)."""
import hashlib
import importlib.util
import json
import os
import re

import pytest

from deltabox.provenance import evidence as EV

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN = os.path.join(ROOT, "results", "processed", "phase7_task009m_storage_resolver", "part3_resolver", "make_raw_catalog.py")
HEX64 = re.compile(r"[0-9a-f]{64}")


def _gen():
    spec = importlib.util.spec_from_file_location("gen_cat_public", GEN)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)                                       # reads nothing at import time
    return m


def test_catalog_structure_identities_only_and_canonical_form():
    text = open(EV.CATALOG, encoding="utf-8").read()
    cat = json.loads(text)
    assert text == json.dumps(cat, indent=1, sort_keys=False) + "\n"           # the generator's exact output form
    assert cat["schema"] == EV.CATALOG_SCHEMA and set(cat) == {"schema", "description", "source", "runs"}
    src = cat["source"]
    assert src["audit_records"] == "results/processed/storage_audit_20261106/raw_verification.jsonl"
    assert HEX64.fullmatch(src["audit_records_sha256"])
    cc = src["cross_check_with_run_manifests"]
    assert ":\\\\" not in text and ":/" not in text.replace("https:/", "")    # no drive or absolute locations
    runs = EV.load_catalog()
    assert list(runs) == sorted(runs) and len(runs) == 2
    n = 0
    for run, files in runs.items():
        assert files and list(files) == sorted(files) and "/" not in run and "\\" not in run, run
        for name, v in files.items():
            assert set(v) == {"size", "sha256"} and isinstance(v["size"], int) and v["size"] >= 0, (run, name)
            assert HEX64.fullmatch(v["sha256"]) and "\\" not in name and not name.startswith("/"), (run, name)
            n += 1
    assert n == 5 == cc["agree"] + cc["not_listed_in_run_manifest"]


def test_generator_targets_the_committed_catalog():
    m = _gen()
    assert os.path.normcase(m.OUT) == os.path.normcase(EV.CATALOG)
    assert os.path.relpath(m.AUDIT, ROOT).replace(os.sep, "/") == json.load(open(EV.CATALOG, encoding="utf-8"))[
        "source"]["audit_records"]


def _synthetic(tmp_path, records, manifests):
    m = _gen()
    m.ROOT = str(tmp_path)
    m.AUDIT = str(tmp_path / "audit.jsonl")
    with open(m.AUDIT, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    for run, man in manifests.items():
        os.makedirs(tmp_path / "results" / "raw" / run)
        (tmp_path / "results" / "raw" / run / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
    return m


def _rec(rel, b, **kw):
    return dict({"path": "X", "rel": rel, "size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "e_copies": 1,
                 "verified_on": "Y", "manifest_agrees": True}, **kw)


def test_generator_on_a_synthetic_audit(tmp_path):
    a, b = b"iq" * 100, b'{"k": 1}\n'
    recs = [_rec("results/raw/R2/iq.u8", a), _rec("results/raw/R1/sub/x.jsonl", b), _rec("results/raw/R2/log.txt", b)]
    m = _synthetic(tmp_path, recs, {"R2": {"files": {"iq.u8": {"sha256": hashlib.sha256(a).hexdigest(), "bytes": len(a)}}}})
    cat = json.loads(m.render())
    assert cat["schema"] == EV.CATALOG_SCHEMA and list(cat["runs"]) == ["R1", "R2"]
    assert cat["runs"]["R1"] == {"sub/x.jsonl": {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()}}
    assert list(cat["runs"]["R2"]) == ["iq.u8", "log.txt"]
    assert cat["source"]["cross_check_with_run_manifests"] == {"agree": 1, "not_listed_in_run_manifest": 2}
    assert cat["source"]["audit_records_sha256"] == hashlib.sha256(open(m.AUDIT, "rb").read()).hexdigest()
    assert "X" not in json.dumps(cat["runs"]) and "verified_on" not in m.render()          # no locations carried over


@pytest.mark.parametrize("recs,man,match", [
    ([_rec("results/raw/R/a", b"1", verified_on="")], {}, "unverified"),
    ([_rec("results/raw/R/a", b"1", manifest_agrees=False)], {}, "unverified"),
    ([_rec("results/raw/R/a", b"1"), _rec("results/raw/R/a", b"1")], {}, "duplicate"),
    ([_rec("results/raw/R/a", b"1")], {"R": {"files": {"a": {"sha256": "0" * 64}}}}, "disagrees"),
])
def test_generator_refuses_bad_audit_records(tmp_path, recs, man, match):
    m = _synthetic(tmp_path, recs, man)
    with pytest.raises(SystemExit, match=match):
        m.render()
