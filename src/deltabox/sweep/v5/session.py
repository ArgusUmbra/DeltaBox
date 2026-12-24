"""Run a v5 continuous session (SIMULATED SOURCES ONLY) and optionally reconcile it.

  python -m deltabox.sweep.v5.session --evidence-root PATH --cycles N [--content noise:1 | tiled:<iq file>]
         [--allow-system-drive] [--reserve-gib X] [--spool extract|reference] [--sim-discard-verified]
         [--fault KEY=VALUE ...] [--reconcile]
--evidence-root has no default.  Paths under X:\\Backup are refused; the system drive is refused unless
--allow-system-drive is given (simulation only).  --source mock-rtlsdr runs the hardware stream path on a mock
librtlsdr; the real receiver source is not offered here (it needs a frozen, authorised protocol)."""
import argparse
import json
import sys

from . import reconcile_stream as RS
from . import recover as RV
from . import supervisor as SUP


def _val(v):
    for t in (int, float):
        try:
            return t(v)
        except ValueError:
            pass
    return v


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--evidence-root", required=True)
    ap.add_argument("--cycles", type=int, required=True)
    ap.add_argument("--label", default="sim")
    ap.add_argument("--content", default="noise:1")
    ap.add_argument("--source", default="sim", choices=["sim", "mock-rtlsdr"])
    ap.add_argument("--allow-system-drive", action="store_true")
    ap.add_argument("--reserve-gib", type=float, default=None)
    ap.add_argument("--preflight-test-mb", type=int, default=64)
    ap.add_argument("--seg-s", type=float, default=60.0)
    ap.add_argument("--spool", default="reference", choices=["reference", "extract"])
    ap.add_argument("--spool-cap-mb", type=int, default=250)
    ap.add_argument("--sim-discard-verified", action="store_true")
    ap.add_argument("--fault", action="append", default=[])
    ap.add_argument("--stop-after-s", type=float, default=None)
    ap.add_argument("--force-stop-after-s", type=float, default=None)
    ap.add_argument("--drops", default=None, help='JSON {"0": [[t_s, samples], ...]}')
    ap.add_argument("--reconcile", action="store_true", help="streaming reconciliation into SESSION/reconcile_stream")
    a = ap.parse_args(argv)
    faults = {k: _val(v) for k, v in (f.split("=", 1) for f in a.fault)}
    s = SUP.run_session(a.evidence_root, a.cycles, label=a.label, content=a.content, seg_s=a.seg_s,
                        allow_system_drive=a.allow_system_drive,
                        reserve_override=None if a.reserve_gib is None else int(a.reserve_gib * 2**30),
                        preflight_test_bytes=a.preflight_test_mb * 2**20, spool_mode=a.spool,
                        spool_cap_bytes=a.spool_cap_mb * 2**20, sim_discard_verified=a.sim_discard_verified,
                        faults=faults, drops=json.loads(a.drops) if a.drops else None, stop_after_s=a.stop_after_s,
                        force_stop_after_s=a.force_stop_after_s, source=a.source)
    if s["fail"] in ("FAIL_FORCED_SHUTDOWN", "FAIL_RECORDER_DIED", "FAIL_DISK_FULL", "FAIL_WRITE_ERROR", "FAIL_STORAGE_LOST"):
        print(json.dumps({"recovery": RV.recover(s["session_dir"])["status"]}))
    print(json.dumps({"verify": SUP.finalize_and_verify(s["session_dir"])["verified"]}))
    if a.reconcile:
        import os
        r = RS.reconcile_stream(s["session_dir"], os.path.join(s["session_dir"], "reconcile_stream"))
        print(json.dumps({k: r[k] for k in ("availability", "accounting", "mismatches", "verdict_integrity")}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
