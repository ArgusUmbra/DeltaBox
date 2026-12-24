"""Phase 009M part 3: generate configs/evidence/raw_catalog_v1.json, the identity catalog of the registered historical
RF evidence under results/raw (schema deltabox.evidence.raw_catalog/1).
Source: the 2026-11-06 storage audit records (results/processed/storage_audit_20261106/raw_verification.jsonl), in
which every file was hashed and its backup copy independently reread with equal size and SHA-256.  Each
entry is cross-checked against the run's own manifest.json "files" record where that lists the file (an independent
capture-time hash).  The catalog holds run ids, file names, sizes and SHA-256 only: no drive letters, volume names or
serials, no locations.
  python make_raw_catalog.py [--check]"""
import hashlib
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
AUDIT = os.path.join(ROOT, "results", "processed", "storage_audit_20261106", "raw_verification.jsonl")
OUT = os.path.join(ROOT, "configs", "evidence", "raw_catalog_v1.json")


def render():
    with open(AUDIT, "rb") as f:
        audit_sha = hashlib.sha256(f.read()).hexdigest()
    runs, cross = {}, {"agree": 0, "disagree": [], "not_in_run_manifest": 0}
    for line in open(AUDIT, encoding="utf-8"):
        r = json.loads(line)
        if not r["verified_on"] or r["manifest_agrees"] is False:
            raise SystemExit(f"unverified audit record: {r['rel']}")
        _, _, run, *name = r["rel"].split("/")
        name = "/".join(name)
        files = runs.setdefault(run, {})
        if name in files:
            raise SystemExit(f"duplicate audit record: {r['rel']}")
        files[name] = {"size": r["size"], "sha256": r["sha256"]}
    for run, files in runs.items():
        mp = os.path.join(ROOT, "results", "raw", run, "manifest.json")
        try:
            man = json.load(open(mp, encoding="utf-8")).get("files", {})
        except (OSError, ValueError):
            man = {}
        for name, v in files.items():
            m = man.get(name) if isinstance(man, dict) else None
            if not isinstance(m, dict) or "sha256" not in m:
                cross["not_in_run_manifest"] += 1
            elif m["sha256"] == v["sha256"] and m.get("bytes", v["size"]) == v["size"]:
                cross["agree"] += 1
            else:
                cross["disagree"].append(f"{run}/{name}")
    if cross["disagree"]:
        raise SystemExit(f"catalog disagrees with run manifests: {cross['disagree'][:5]}")
    cat = {"schema": "deltabox.evidence.raw_catalog/1",
           "description": "Registered historical RF evidence under results/raw: identity = (run id, file name, size, "
                          "SHA-256).  Resolved by deltabox.provenance.evidence; locations are never recorded here.",
           "source": {"audit_records": "results/processed/storage_audit_20261106/raw_verification.jsonl",
                      "audit_records_sha256": audit_sha,
                      "basis": "file hashed, backup copy independently reread: equal size and SHA-256",
                      "cross_check_with_run_manifests": {"agree": cross["agree"],
                                                         "not_listed_in_run_manifest": cross["not_in_run_manifest"]}},
           "runs": {k: dict(sorted(v.items())) for k, v in sorted(runs.items())}}
    return json.dumps(cat, indent=1, sort_keys=False) + "\n"


def main(check=False):
    text = render()
    if check:
        same = open(OUT, encoding="utf-8").read() == text
        print("identical" if same else "DIFFERS")
        return 0 if same else 1
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "x", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv))
