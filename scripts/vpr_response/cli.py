"""011A-M1 command line (offline, read-only on sessions; outputs created exclusively in OUT).

  python -m vpr_response.cli kotlin-ref FIXTURE_DIR OUT/kotlin_reference.json
  python -m vpr_response.cli analyse SESSION OUT [--baseline BES_SESSION] [--select FROM:TO ...] [--select-s T0:T1 ...]

analyse: verifies the session seal; validates the demodulator on RX-A; derives RX-B audio (only if VALIDATED); compares
RX-A/RX-B per slot with negative controls; builds one sealed dossier per selection (sample or second ranges of the
recorded L2 audio); seals OUT."""
import argparse
import json
import os
import sys

import importlib.util

from . import adjacent, dossier, occupancy, rxb_audio, schemas, select, similarity, validate_demod
from .evidence import Session


def _health_rules():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "receiver_health_rules.py")
    spec = importlib.util.spec_from_file_location("receiver_health_rules", p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _w(p, obj):
    with open(p, "x", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, default=str)


def analyse(session_dir, out, baseline=None, selections=(), selections_s=()):
    os.makedirs(out, exist_ok=False)
    s = Session(session_dir)
    _w(os.path.join(out, "schemas.json"), {"definitions": schemas.DEFINITIONS, "sha256": schemas.DEFINITIONS_SHA256,
                                           "definitions_m1_1": schemas.DEFINITIONS_M1_1, "sha256_m1_1": schemas.DEFINITIONS_M1_1_SHA256,
                                           "statuses": schemas.STATUSES, "audio_levels": schemas.AUDIO_LEVELS, "tool": schemas.VERSION})
    v = validate_demod.validate(s)
    _w(os.path.join(out, "demod_validation.json"), v)
    derived, sim = [], None
    if v["verdict"] == "VALIDATED" and s.iq_window("RX-B"):
        rec = rxb_audio.derive(s, v, out)
        derived.append(rec)
        sim = similarity.compare(s, rxb_audio.load_derived(out))
        _w(os.path.join(out, "similarity.json"), sim)
    h = dossier.health(session_dir, baseline)
    _w(os.path.join(out, "receiver_health_summary.json"), h)
    rules = _health_rules().assess(session_dir, baseline) if s.has("blocks_A.jsonl") and s.has("blocks_B.jsonl") else None
    if rules is not None:
        _w(os.path.join(out, "receiver_health_rules.json"), rules)
    adj = None
    if v["verdict"] == "VALIDATED" and s.iq_window("RX-A") and s.iq_window("RX-B"):
        runs, _ = validate_demod.runs_from_index(s.audio_index())
        wa = s.iq_window("RX-A")
        window_slots = [r[0] for r in runs if r[1] >= wa[0] and r[2] <= wa[1]]
        adj = adjacent.run(s, window_slots)
        adj["v2"] = adjacent.run_v2(s, window_slots)
        _w(os.path.join(out, "adjacent_channel.json"), adj)
    occ = None
    if s.iq_window("RX-A") or s.iq_window("RX-B"):
        occ = occupancy.run(s, health_rules=rules)          # fragment_class/2, beside /1 (no decision uses it yet)
        _w(os.path.join(out, "fragment_class_v2.json"), occ)
    rate = s.audio_rate()
    sels = [tuple(map(int, x.split(":"))) for x in selections] + \
           [tuple(int(round(float(t) * rate)) for t in x.split(":")) for x in selections_s]
    os.makedirs(os.path.join(out, "dossiers"))
    index = []
    for a, b in sels:
        ev = select.select(s, a, b, created_by="ANALYST_DEMONSTRATION")
        d = dossier.build(s, ev, v, sim, h, [{"file": "derived/rx_b_redemod.derivation.json"}] if derived else [],
                          health_rules=rules, adjacent=adj, occupancy=occ)
        _w(os.path.join(out, "dossiers", f"dossier_{ev['event_id']}.json"), d)
        index.append({"event_id": ev["event_id"], "selection": ev["selection"], "slots": ev["n_slots"],
                      "questions": {k: x["status"] for k, x in d["questions"].items()},
                      "questions_m1_1": {k: x["status"] for k, x in d["questions_m1_1"].items()},
                      "fragment_classes": {s_: c["class"] for s_, c in d["fragment_classes"].items()},
                      "fragment_classes_v2": {s_: (c.get("fragment_class_v2") or {}).get("class")
                                              for s_, c in d["fragment_classes"].items()},
                      "contradictions": [c["slot"] for c in d["contradictions"]],
                      "questions_m1_4": {k: x["status"] for k, x in d.get("questions_m1_4", {}).items()},
                      "statements_m1_4": [x["label"] for x in d.get("statements_m1_4", {}).values()],
                      "contradictions_m1_4": [c["slot"] for c in d.get("contradictions_m1_4", [])]})
    _w(os.path.join(out, "dossier_index.json"), index)
    covers = dossier.seal_dir(out)
    return {"session": s.run_id, "seal_sha256": s.seal_sha256, "validation": v["verdict"], "dossiers": index, "sealed_files": len(covers)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("kotlin-ref"); k.add_argument("fixture"); k.add_argument("out")
    a = sub.add_parser("analyse"); a.add_argument("session"); a.add_argument("out"); a.add_argument("--baseline")
    a.add_argument("--select", action="append", default=[]); a.add_argument("--select-s", action="append", default=[])
    ns = ap.parse_args(argv)
    if ns.cmd == "kotlin-ref":
        r = validate_demod.check_kotlin_reference(ns.fixture)
        _w(ns.out, r)
        print(json.dumps(r))
        return 0 if r["verdict"] == "PASS" else 1
    r = analyse(ns.session, ns.out, ns.baseline, ns.select, ns.select_s)
    print(json.dumps(r, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
