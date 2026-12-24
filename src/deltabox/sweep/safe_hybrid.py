"""Guarded launcher for the frozen hybrid sweep (Phase 008H).  cli_hybrid.py is a registered frozen file, so the
safety corrections live here and the sweep itself runs through the unchanged cli_hybrid.cmd_hybrid / render:

  1. driver gate: the tools folder must be the registered osmocom folder, its rtlsdr.dll must have the registered
     sha256 BEFORE loading, no other rtlsdr module may be loaded, and after loading the module Windows mapped must be
     that file with that hash (rtlsdr.dll_info, isolated).  Any failure stops before a receiver is opened.
  2. receiver roles default to the current port roles (USB-HUBA-P1, USB-HUBA-OUTER-P2) instead of the stale
     RX-A,RX-B; every role must exist in the registry and its WinUSB interface must be unclaimed.
  3. driver identity: the frozen run manifest records rtlsdr.dll_info (path, loaded module, sha256, isolation);
     this launcher additionally re-checks it after the run and writes its own record.
  4. receiver health: a reference-station check of each receiver before and after the sweep (fixed manual gain,
     read_sync snapshot, station 100.0 MHz at +200 kHz, strict >= 20 dB rule) and the per-window health analysis
     (sweep/health.py) after render.
Usage: python -m deltabox.sweep.safe_hybrid --dwell 0.05 --out-dir DIR [--budget-gb 0.25]"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
REGISTERED_TOOLS = os.path.join(ROOT, "drivers", "osmocom-2.0.3", "x64")
DEFAULT_RECEIVERS = "USB-HUBA-P1,USB-HUBA-OUTER-P2"
REF_CENTER_HZ, REF_STATION_HZ, REF_RATE = 99_800_000, 100_000_000, 1_024_000
REF_GAIN = {"USB-HUBA-P1": 77, "USB-HUBA-OUTER-P2": 125}      # the 005B/008F manual gains (0.1 dB)
FLOOR_BYTES = 3 * 2 ** 30


class GateError(SystemExit):
    pass


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def check_driver_file(tools, expected_sha):
    """Pre-load gate: registered folder and file hash.  Returns the absolute DLL path."""
    tools = os.path.abspath(tools)
    if os.path.normcase(tools) != os.path.normcase(REGISTERED_TOOLS):
        raise GateError(f"driver gate: tools folder {tools} is not the registered {REGISTERED_TOOLS}")
    dll = os.path.join(tools, "rtlsdr.dll")
    if not os.path.isfile(dll):
        raise GateError(f"driver gate: {dll} missing")
    h = sha256(dll)
    if h != expected_sha:
        raise GateError(f"driver gate: sha256 {h} != registered {expected_sha}")
    return dll


def check_loaded(info, dll, expected_sha):
    """Post-load gate on rtlsdr.dll_info(lib)."""
    if not info.get("isolated"):
        raise GateError(f"driver gate: not isolated: {info.get('rtlsdr_modules_in_process')}")
    if os.path.normcase(info.get("loaded_module_path") or "") != os.path.normcase(dll):
        raise GateError(f"driver gate: Windows mapped {info.get('loaded_module_path')}, expected {dll}")
    if info.get("sha256") != expected_sha:
        raise GateError(f"driver gate: loaded module sha256 {info.get('sha256')} != {expected_sha}")


def check_budget(budget_bytes, free_bytes):
    if free_bytes - budget_bytes < FLOOR_BYTES:
        raise GateError(f"disk gate: {free_bytes / 2**30:.2f} GiB free, budget {budget_bytes / 2**30:.2f} GiB, "
                        f"floor 3 GiB")


def ownership(roles):
    """WinUSB exclusive-handle test of every role's interface (no USB transfer)."""
    from ..devices import identity, registry
    reg = registry.load_registry().get("roles", {})
    topo = {t["port_path"]: t for t in identity.usb_topology()}
    out = {}
    for r in roles:
        port = reg.get(r)
        if port is None:
            raise GateError(f"role gate: {r} not in the registry")
        t = topo.get(port)
        if t is None:
            raise GateError(f"role gate: {r} ({port}) not present")
        claims = [identity.is_claimed(p)[0] for p in t["interface_paths"]]
        if not claims or any(claims):
            raise GateError(f"ownership gate: {r} interface claimed or missing ({claims})")
        out[r] = {"port_path": port, "claimed": claims}
    return out


def reference_check(lib, roles):
    """Each receiver at 99.8 MHz, fixed manual gain, one read_sync snapshot; the strict station rule."""
    from .. import cli_dual
    from ..devices import registry, rtlsdr
    resolved = registry.resolve_many(lib, roles)
    out = {}
    for r in roles:
        idx, port = resolved[r]
        dev = rtlsdr.Device(lib, idx)
        try:
            conf = dev.configure(REF_RATE, REF_CENTER_HZ, REF_GAIN.get(r, 77))
            snap = cli_dual.precheck_snapshot(lib, dev)
            st, car, pinned, station = cli_dual.snapshot_health(snap, REF_RATE, REF_STATION_HZ - REF_CENTER_HZ)
        finally:
            dev.close()
        out[r] = {"index": idx, "port_path": port, "gain_tenth_db": conf["gain_tenth_db"], "carrier_db": car,
                  "rms": st["rms"], "unique_values": st["unique_values"], "clip_frac": st["clip_frac"],
                  "pinned": bool(pinned), "station": bool(station), "healthy": bool(station and not pinned),
                  "snapshot_bytes": int(len(snap)), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return out


def hybrid_args(tools, receivers, dwell):
    """The frozen hybrid parser's defaults plus the 17 Oct settings; only tools, receivers and dwell vary."""
    from .. import cli_hybrid
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    cli_hybrid.register(sub)
    a = ap.parse_args(["hybrid", "--arch", "hybrid", "--receivers", receivers, "--rate", "1024000",
                       "--start", "88.0", "--stop", "108.0", "--step-khz", "100", "--direction", "bounce",
                       "--passes", "2", "--dwell", str(dwell), "--policy", "record", "--ready-margin-ms", "30",
                       "--gain", "auto", "--no-render"])
    a.tools = tools
    return a


def main(argv=None):
    from .. import cli_dual
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dwell", type=float, required=True)
    ap.add_argument("--receivers", default=DEFAULT_RECEIVERS)
    ap.add_argument("--tools", default=REGISTERED_TOOLS)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--budget-gb", type=float, default=0.25)
    a = ap.parse_args(argv)
    os.makedirs(a.out_dir, exist_ok=True)
    rec_path = os.path.join(a.out_dir, f"wrapper_record_{int(a.dwell * 1000)}ms.json")
    if os.path.exists(rec_path):
        raise GateError(f"{rec_path} exists: one run per dwell (no repeats)")
    roles = a.receivers.split(",")
    rec = {"utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dwell": a.dwell, "roles": roles,
           "argv": sys.argv, "stage": "gates"}
    try:
        check_budget(int(a.budget_gb * 1e9), shutil.disk_usage(ROOT).free)
        dll = check_driver_file(a.tools, cli_dual.OSMOCOM_SHA256)
        from ..devices import rtlsdr
        if rtlsdr.loaded_rtlsdr_modules():
            raise GateError(f"driver gate: rtlsdr already loaded: {rtlsdr.loaded_rtlsdr_modules()}")
        rec["ownership"] = ownership(roles)
        lib = rtlsdr.load_lib(os.path.abspath(a.tools))
        rec["driver_pre"] = rtlsdr.dll_info(lib)
        check_loaded(rec["driver_pre"], dll, cli_dual.OSMOCOM_SHA256)
        rec["stage"] = "reference_pre"
        rec["reference_pre"] = reference_check(lib, roles)
        bad = [r for r, v in rec["reference_pre"].items() if not v["healthy"]]
        if bad:
            raise GateError(f"pre-sweep reference check failed: {bad}")
        rec["stage"] = "sweep"
        raw_root = os.path.join(ROOT, "results", "raw")
        before = set(os.listdir(raw_root))
        from .. import cli_hybrid
        t0 = time.time()
        cli_hybrid.cmd_hybrid(hybrid_args(os.path.abspath(a.tools), a.receivers, a.dwell))
        rec["sweep_wall_s"] = time.time() - t0
        new = sorted(d for d in set(os.listdir(raw_root)) - before if "_hybrid_" in d)
        if len(new) != 1:
            raise GateError(f"expected one new hybrid run dir, found {new}")
        rec["run_id"] = new[0]
        man = json.load(open(os.path.join(raw_root, new[0], "manifest.json")))
        rec["driver_manifest"] = man.get("dll")
        check_loaded(man.get("dll") or {}, dll, cli_dual.OSMOCOM_SHA256)
        rec["stage"] = "reference_post"
        rec["reference_post"] = reference_check(lib, roles)
        rec["stage"] = "render"
        cli_hybrid.render(rec["run_id"])
        rec["stage"] = "health"
        from . import health
        h = health.analyse(rec["run_id"], rec)
        hp = os.path.join(a.out_dir, f"health_{int(a.dwell * 1000)}ms.json")
        with open(hp, "x") as f:
            json.dump(h, f, indent=1, default=str)
        rec["health_file"] = os.path.basename(hp)
        rec["stage"] = "done"
    except SystemExit as e:
        rec["stopped"] = str(e)
        raise
    finally:
        rec["utc_end"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(rec_path, "x") as f:
            json.dump(rec, f, indent=1, default=str)
        print(f"wrapper record: {rec_path} (stage {rec['stage']})")


if __name__ == "__main__":
    main()
