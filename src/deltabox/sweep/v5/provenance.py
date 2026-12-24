"""Recording provenance of a v5 session (Phases 009G/009H): is it a real-hardware recording or a synthetic fixture?

Phase 009F root cause: hw_run (v1) passed the protocol's `mock_content` ("noise:1") as the session content for every
run, hardware included, because supervisor.run_session requires a synthetic content spec; config.json of the real
A1 recording therefore claimed synthetic content and reconcile_stream compared real IQ with synthetic noise.

classify(session_dir) decides from the acquisition RECORDS, never from the content field alone:
  HARDWARE   config source "rtlsdr" AND acquisition_start.json backend "rtlsdr" with the registered driver sha256, the
             registered roles at their registered port paths and an ownership record, receivers_opened true, and no
             simulation-only discarded segment.  A hw_run_v2 session (provenance.json present) must then have
             config content null, config supervisor / acquisition_entry naming one KNOWN_ENTRIES pair (v2 or v3), an
             acquisition_start.json gain_policy record, and provenance.json saying HARDWARE, backend rtlsdr,
             content_spec null, the same entries and a protocol sha256 - or, for a session recorded by hw_run v1 (no
             provenance.json), the content must be exactly the protocol's mock_content with hw_run.json dry_run_mock
             false: the documented v1 legacy pattern, reported
  SYNTHETIC  config source "SIMULATED (no receiver)" (no acquisition_start.json) or "mock-rtlsdr" (backend
             mock-rtlsdr), with a synthetic content spec (noise:/tiled:); with provenance.json (hw_run_v2 dry run) it
             must say SYNTHETIC with that content spec and the entries config.json names
Anything else (unknown source, a backend that contradicts the source, a hardware session claiming synthetic content
outside the legacy rule, a synthetic session with a hardware driver record, missing records) raises ProvenanceError.
Read only."""
import json
import os

REGISTERED_DRIVER_SHA256 = "7f61e3b5e949781c19d6c82432ad35503fa2e9df5e5968ecf2fc339c0b4af3d3"
PROVENANCE_SCHEMA = "deltabox.sweep.provenance/2"
V2_ENTRIES = {"supervisor": "supervisor_v2/3", "acquisition_entry": "deltabox.sweep.v5.acquisition_v2.main"}
V3_ENTRIES = {"supervisor": "supervisor_v3/1", "acquisition_entry": "deltabox.sweep.v5.acquisition_v3.main"}
KNOWN_ENTRIES = (V2_ENTRIES, V3_ENTRIES)              # exact pairs only; a mixed pair is refused
SYNTHETIC_PREFIXES = ("noise:", "tiled:")


class ProvenanceError(Exception):
    pass


def _load(p):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None


def _entries(cfg, prov):
    pair = {k: cfg.get(k) for k in V2_ENTRIES}
    if pair not in KNOWN_ENTRIES:
        raise ProvenanceError(f"unknown supervisor / acquisition entry pair {pair}")
    if {k: prov.get(k) for k in V2_ENTRIES} != pair:
        raise ProvenanceError(f"provenance.json entries {[prov.get(k) for k in V2_ENTRIES]} differ from config {pair}")


def classify(sdir, registered_roles=None, registered_driver_sha256=REGISTERED_DRIVER_SHA256):
    cfg = _load(os.path.join(sdir, "config.json"))
    if cfg is None:
        raise ProvenanceError("config.json missing")
    a0 = _load(os.path.join(sdir, "acquisition_start.json"))
    prov = _load(os.path.join(sdir, "provenance.json"))
    hwr = _load(os.path.join(sdir, "hw_run.json"))
    src, content = cfg.get("source"), cfg.get("content")
    jr = os.path.join(sdir, "journal_recorder.jsonl")
    discarded = os.path.exists(jr) and any('"SEGMENT_DISCARDED_SIM_VERIFIED"' in line for line in open(jr, encoding="utf-8"))
    notes = []
    if src == "rtlsdr":
        if a0 is None or a0.get("backend") != "rtlsdr":
            raise ProvenanceError(f"source rtlsdr but acquisition backend is {None if a0 is None else a0.get('backend')}")
        if (a0.get("driver") or {}).get("sha256") != registered_driver_sha256:
            raise ProvenanceError("hardware session without the registered driver sha256")
        roles = {r: v.get("port_path") for r, v in (a0.get("roles") or {}).items()}
        if not roles or (registered_roles is not None and roles != registered_roles):
            raise ProvenanceError(f"hardware roles/ports differ from the registry: {roles}")
        if not a0.get("ownership"):
            raise ProvenanceError("hardware session without an ownership record")
        if cfg.get("receivers_opened") is not True:
            raise ProvenanceError("hardware session config does not record receivers_opened")
        if discarded:
            raise ProvenanceError("hardware session contains simulation-discarded segments")
        if prov is not None:
            if prov.get("schema") != PROVENANCE_SCHEMA or prov.get("recording_type") != "HARDWARE" \
                    or prov.get("content_spec") is not None or prov.get("backend") != "rtlsdr":
                raise ProvenanceError(f"provenance.json contradicts the hardware records: {prov}")
            if content is not None:
                raise ProvenanceError(f"hardware session config carries a content spec {content!r}")
            _entries(cfg, prov)
            if not (a0.get("gain_policy") or {}).get("version"):
                raise ProvenanceError("hardware session without a gain_policy record")
            if not prov.get("protocol_sha256"):
                raise ProvenanceError("hardware provenance.json without a protocol sha256")
        else:
            legacy = (hwr is not None and hwr.get("dry_run_mock") is False and isinstance(content, str)
                      and content == (hwr.get("mock_content_recorded") or "noise:1") and hwr.get("protocol_sha256"))
            if not legacy:
                raise ProvenanceError("hardware session without provenance.json and not the documented hw_run v1 pattern")
            notes.append(f"LEGACY hw_run v1: config content {content!r} was the protocol's mock_content passed for a "
                         f"hardware run (009F root cause); ignored - the acquisition records establish HARDWARE")
        return {"recording_type": "HARDWARE", "source": src, "backend": "rtlsdr", "driver_sha256": a0["driver"]["sha256"],
                "roles": roles, "content_spec": None, "notes": notes, "provenance_file": prov is not None}
    if src in ("SIMULATED (no receiver)", "mock-rtlsdr"):
        if not (isinstance(content, str) and content.startswith(SYNTHETIC_PREFIXES)):
            raise ProvenanceError(f"synthetic session with non-synthetic content {content!r}")
        if src == "mock-rtlsdr" and (a0 is None or a0.get("backend") != "mock-rtlsdr"):
            raise ProvenanceError("mock-rtlsdr source without a mock backend record")
        if src != "mock-rtlsdr" and a0 is not None:
            raise ProvenanceError(f"simulated source but an acquisition backend record exists ({a0.get('backend')})")
        if a0 is not None and (a0.get("driver") or {}).get("sha256"):
            raise ProvenanceError("synthetic session carries a hardware driver record")
        if cfg.get("receivers_opened"):
            raise ProvenanceError("synthetic session records receivers_opened")
        if prov is not None and (prov.get("schema") != PROVENANCE_SCHEMA or prov.get("recording_type") != "SYNTHETIC"
                                 or prov.get("content_spec") != content):
            raise ProvenanceError(f"provenance.json contradicts the synthetic records: {prov}")
        if prov is not None:
            _entries(cfg, prov)
        return {"recording_type": "SYNTHETIC", "source": src, "backend": None if a0 is None else a0.get("backend"),
                "content_spec": content, "notes": notes, "provenance_file": prov is not None}
    raise ProvenanceError(f"unknown session source {src!r}")
