"""python -m deltabox.bes setup-template RUN_ID | scan RUN_ID --setup FILE | verify BES_ID | show BES_ID"""
import argparse
import json
import os
import sys

from ..provenance.runs import RAW
from . import canon, scan as SC, setup as SU, store


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m deltabox.bes", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("setup-template", help="print an identifier-only setup template for a recording")
    p.add_argument("run_id")
    p = sub.add_parser("scan", help="BES v1 on one existing dual capture (read-only on RAW)")
    p.add_argument("run_id")
    p.add_argument("--setup", required=True, help="identifier-only BES setup record (JSON)")
    p = sub.add_parser("verify", help="recompute hashes, content address and registry chain")
    p.add_argument("bes_id")
    p = sub.add_parser("show", help="print a snapshot's verdict and key facts")
    p.add_argument("bes_id")
    a = ap.parse_args(argv)
    if a.cmd == "setup-template":
        with open(os.path.join(RAW, a.run_id, "capture.json"), encoding="utf-8") as f:
            print(json.dumps(SU.template(json.load(f)), indent=1))
    elif a.cmd == "scan":
        with open(a.setup, encoding="utf-8") as f:
            rec = json.load(f)
        try:
            snap, info = SC.scan(a.run_id, rec)
        except (SC.ScanError, store.Immutable) as e:
            print("REFUSED:", e)
            return 2
        print(info["event"], snap["bes_id"], snap["verdict"], "->", info["dir"])
    elif a.cmd == "verify":
        r = store.verify(SC.BES_ROOT, a.bes_id)
        print(json.dumps(r, indent=1))
        return 0 if r["ok"] else 1
    else:
        s = store.load(SC.BES_ROOT, a.bes_id)
        keys = ("schema", "method_version", "bes_id", "verdict", "verdict_reasons", "baseline_status", "checks",
                "check_status")                                  # method 1.0 snapshots have no schema 1.1 fields
        print(json.dumps({k: canon.plain(s[k]) for k in keys if k in s}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
