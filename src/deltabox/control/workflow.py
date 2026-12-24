"""Phase 4 Task 003C operator workflow:  deltabox-bench control <command>

  list                   the four configurations and which have a valid capture
  show T1                required receiver connections for one configuration
  setup                  enter / revise the physical setup (antenna, cable, position, terminator, receiver labels)
  preflight T1           driver, receivers, gains, disk space and setup checks (opens the receivers; no streaming)
  run T1                 show connections -> operator types the configuration id -> preflight -> warm-up + 60 s capture
  status                 every 003C capture found, its control gate and whether it is primary or a repeat
  analyze                control analysis + report of whatever has been captured (new output directory each time)
  identify               unplug one receiver to learn whether it is REFERENCE A or SURVEILLANCE B (read-only)

One configuration per 'run'; nothing proceeds to the next configuration automatically.  A capture never starts
without the operator typing the configuration id.  Ctrl+C stops a capture safely: both streams are cancelled, the
partial run directory is kept unfinalized and is ignored by the analysis.
"""
import os
import shutil

from ..provenance.runs import RAW, ROOT
from . import protocol as PR

DRIVER_DIR = os.path.join(ROOT, "drivers", "osmocom-2.0.3", "x64")


def confirm(cid, ask=input):
    """True only if the operator types the configuration id; EOF / Ctrl+C / anything else is a refusal."""
    try:
        ans = ask(f"Type {cid} to confirm the receivers are connected exactly as shown (anything else cancels): ")
    except (EOFError, KeyboardInterrupt):
        return False
    return ans.strip().upper() == cid


def preflight(p, cid, setup, driver_dir=DRIVER_DIR, hardware=True, free_bytes=None):
    """List of (check, ok, detail).  hardware=False skips everything that touches the driver or the receivers."""
    from .. import cli_dual
    checks = [("protocol", True, f"{p['protocol_id']} sha256 {p['_sha256'][:16]}")]
    miss = PR.missing_setup(setup)
    checks.append(("physical setup recorded", not miss, "complete" if not miss else "missing: " + "; ".join(miss)))
    cap = p["capture"]
    try:
        free = shutil.disk_usage(RAW if os.path.isdir(RAW) else ROOT).free if free_bytes is None else free_bytes
        need = cli_dual.check_capture_request(cap["seconds"], cap["rate"], free, cli_dual.MAX_SECONDS_STREAM)
        checks.append(("disk space", True, f"{free / 2**30:.1f} GiB free, capture needs {need / 2**20:.0f} MiB"))
    except SystemExit as e:
        checks.append(("disk space", False, str(e)))
    if not hardware:
        return checks
    from ..devices import registry, rtlsdr
    try:
        lib = rtlsdr.load_lib(driver_dir)
        dll = rtlsdr.dll_info(lib)
        ok = dll["isolated"] and dll["sha256"] == cli_dual.OSMOCOM_SHA256
        checks.append(("driver", ok, f"{dll['path']} sha256 {dll['sha256'][:12]} isolated {dll['isolated']}"))
    except OSError as e:
        checks.append(("driver", False, f"cannot load rtlsdr.dll from {driver_dir}: {e}"))
        return checks
    try:
        resolved = registry.resolve_many(lib, [cap["ref_role"], cap["surv_role"]])
    except (KeyError, LookupError) as e:
        checks.append(("receivers connected", False, str(e)))
        return checks
    checks.append(("receivers connected", True, ", ".join(f"{r} -> index {i}" for r, (i, _) in resolved.items())))
    for lb in PR.LABELS:
        role, gain = cap[f"{lb}_role"], cap[f"{lb}_gain"]
        idx, port = resolved[role]
        try:
            d = rtlsdr.Device(lib, idx)
            try:
                info = d.info()
            finally:
                d.close()
        except OSError as e:
            checks.append((f"{lb} receiver opens", False, f"{role}: {e}"))
            continue
        ok = info["tuner"].startswith("R820T") and gain in info["gains_tenth_db"]
        checks.append((f"{lb} receiver ({role})", ok, f"{info['product']} serial {info['serial']} tuner {info['tuner']}, "
                                                      f"gain {gain / 10:.1f} dB {'in' if ok else 'NOT in'} table; port {port}"))
    return checks


def print_checks(checks, out=print):
    for name, ok, detail in checks:
        out(f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}")
    return all(ok for _, ok, _ in checks)


def previous_captures(p, cid, raw_root=RAW):
    from ..analysis import control_003c as AN
    return [x["run_id"] for x in AN.discover(p, raw_root) if x["config_id"] == cid]


def run(p, cid, ask=input, out=print, capture_fn=None, preflight_fn=None, setup_path=PR.SETUP, driver_dir=DRIVER_DIR,
        warmup_s=None, session="S1", raw_root=RAW):
    """One configuration, start to finish.  Returns an exit code (0 complete, 1 failed, 2 cancelled, 130 interrupted)."""
    setup = PR.load_setup(setup_path)
    if PR.missing_setup(setup):
        out("The physical setup has not been fully recorded yet; it is stored once and copied into every capture.")
        setup = PR.write_setup(PR.ask_setup(ask, out, setup), setup_path)
        if PR.missing_setup(setup):
            out("Setup still incomplete: " + "; ".join(PR.missing_setup(setup)) + ". Nothing was recorded.")
            return 2
    out("")
    out(PR.format_connections(p, cid, setup))
    prev = previous_captures(p, cid, raw_root)
    if prev:
        out(f"\n  Note: {len(prev)} earlier {cid} capture(s) exist ({', '.join(prev)}). The first valid one stays the "
            f"primary; a new one is analysed as a repeat.")
    out("")
    if not confirm(cid, ask):
        out("Cancelled: nothing was recorded.")
        return 2
    confirmed = cid
    try:
        notes = ask("Operator notes for this capture (optional, Enter to skip): ").strip()
    except (EOFError, KeyboardInterrupt):
        notes = ""
    out("\nPreflight:")
    checks = (preflight_fn or preflight)(p, cid, setup, driver_dir)
    if not print_checks(checks, out):
        out(f"\nPREFLIGHT FAILED for {cid}: nothing was recorded. Fix the item(s) marked FAIL and run again.")
        return 1
    block = PR.experiment_block(p, cid, setup, notes, session, confirmed)
    ns = PR.capture_namespace(p, cid, block, driver_dir, warmup_s)
    if capture_fn is None:
        from ..cli_dual import cmd_dual_capture as capture_fn
    out(f"\nStarting {cid}: {ns.warmup_s:g} s warm-up, then {ns.seconds:g} s capture. Ctrl+C stops safely.\n")
    try:
        capture_fn(ns)
    except KeyboardInterrupt:
        out(f"\nINTERRUPTED: {cid} capture stopped by the operator. Streams were cancelled; the partial run "
            f"{getattr(ns, '_run_id', '(not created)')} is kept, unfinalized, and will be ignored by the analysis. "
            f"Run 'control run {cid}' again when ready.")
        return 130
    except SystemExit as e:
        out(f"\nCAPTURE FAILED ({cid}): {e}")
        if getattr(ns, "_run_id", None):
            out(f"Run directory kept for diagnosis: {ns._run_dir}")
        return 1
    rid = getattr(ns, "_run_id", None)
    from ..analysis import control_003c as AN
    g = AN.gate(p, rid, cid, raw_root)
    if g["status"] == "VALID":
        out(f"\n{cid} CAPTURE COMPLETE: run {rid}. Control gate VALID"
            + (f" (warnings: {'; '.join(g['warnings'])})" if g["warnings"] else "") + ".")
    else:
        out(f"\n{cid} CAPTURE FINISHED BUT NOT VALID: run {rid}. Reasons: {'; '.join(g['reasons'])}. "
            f"The run is kept; repeat {cid}.")
        return 1
    left = [c for c in PR.CONFIG_IDS if c != cid and not any(
        AN.gate(p, r, c, raw_root)["status"] == "VALID" for r in previous_captures(p, c, raw_root))]
    out("Remaining configurations: " + (", ".join(left) if left else "none - run 'control analyze'") +
        ". Nothing starts automatically.")
    return 0


# ------------------------------------------------------------------ CLI
def _protocol():
    return PR.load_protocol()


def cmd_control(a):
    p = _protocol()
    if a.action == "list":
        from ..analysis import control_003c as AN
        found = AN.discover(p)
        gates = {x["run_id"]: AN.gate(p, x["run_id"], x["config_id"], manifest=x["manifest"]) for x in found}
        AN.select_primary(found, gates)
        for cid in PR.CONFIG_IDS:
            c = p["configurations"][cid]
            prim = [r for r, g in gates.items() if g["config_id"] == cid and g.get("role") == "primary"]
            print(f"{cid}  {c['title']:34s} ref={c['inputs']['ref']:10s} surv={c['inputs']['surv']:10s} "
                  f"{'captured: ' + prim[0] if prim else 'not captured'}")
        return
    if a.action == "setup":
        PR.write_setup(PR.ask_setup(current=PR.load_setup()))
        print(f"saved {PR.SETUP}")
        return
    if a.action == "status":
        from ..analysis import control_003c as AN
        found = AN.discover(p)
        gates = {x["run_id"]: AN.gate(p, x["run_id"], x["config_id"], manifest=x["manifest"]) for x in found}
        AN.select_primary(found, gates)
        if not found:
            print("no 003C capture yet")
        for x in found:
            g = gates[x["run_id"]]
            print(f"{x['run_id']}  {x['config_id']}  {g['status']:7s} {g.get('role', ''):8s} "
                  f"{'; '.join(g['reasons'] + g['warnings'])}")
        return
    if a.action == "analyze":
        from ..analysis import control_003c as AN
        runs = dict(kv.split("=", 1) for kv in a.runs.split(",")) if a.runs else None
        out, res = AN.analyse(p, runs=runs, with_delay_doppler=not a.no_delay_doppler)
        print(f"status: {res['status']}")
        for k, c in res["comparisons"].items():
            print(f"  {k}: {c['outcome']}")
        print(f"report: {os.path.join(out, 'control_report.md')}")
        return
    if a.action == "identify":
        from . import identify
        identify.cmd_identify(p)
        return
    if not a.experiment:
        raise SystemExit(f"'control {a.action}' needs a configuration: T0, T1, T2 or T3")
    try:
        cid, _ = PR.select(p, a.experiment)
    except ValueError as e:
        raise SystemExit(str(e))
    if a.action == "show":
        print(PR.format_connections(p, cid, PR.load_setup()))
    elif a.action == "preflight":
        ok = print_checks(preflight(p, cid, PR.load_setup(), a.driver_dir))
        print("PREFLIGHT OK" if ok else "PREFLIGHT FAILED")
        if not ok:
            raise SystemExit(1)
    elif a.action == "run":
        try:
            rc = run(p, cid, driver_dir=a.driver_dir, warmup_s=a.warmup_s, session=a.session)
        except KeyboardInterrupt:                      # before streaming (setup prompts, preflight): nothing recorded
            print("\nCancelled before the capture started: nothing was recorded.")
            rc = 2
        if rc:
            raise SystemExit(rc)


def register(sub):
    sp = sub.add_parser("control", help="Phase 4 Task 003C: controlled RF source-isolation experiment (T0-T3)",
                        description=__doc__, formatter_class=__import__("argparse").RawDescriptionHelpFormatter)
    sp.add_argument("action", choices=["list", "show", "setup", "preflight", "run", "status", "analyze", "identify"])
    sp.add_argument("experiment", nargs="?", metavar="CONFIG", help="T0, T1, T2 or T3 (show / preflight / run)")
    sp.add_argument("--driver-dir", default=DRIVER_DIR, help="folder with the established osmocom rtlsdr.dll")
    sp.add_argument("--warmup-s", type=float, default=None, help="override the protocol's 300 s warm-up (recorded)")
    sp.add_argument("--session", default="S1", help="label grouping one set of T0-T3 captures")
    sp.add_argument("--runs", help="analyze: explicit primaries, e.g. T0=<run_id>,T3=<run_id>")
    sp.add_argument("--no-delay-doppler", action="store_true", help="analyze: skip the 003B pipeline on T2/T3")
    sp.set_defaults(func=cmd_control)
