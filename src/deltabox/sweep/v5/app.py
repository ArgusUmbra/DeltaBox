"""Delta Box v5 - simple Start / Stop recording (SIMULATED receivers only until a hardware protocol is authorised).

    python -m deltabox.sweep.v5.app drives              which drives can record, and why others cannot
    python -m deltabox.sweep.v5.app start --simulate    record (simulated receivers) until Stop
    python -m deltabox.sweep.v5.app stop                stop a running recording gracefully

The user never types a path: the recording drive is found automatically (a USB thumb drive or a microSD card in a
USB reader; never the system drive or the evidence archive).  With several drives the user picks one by number once;
the choice is remembered (by the volume's serial number, so a changed drive letter does not matter).  Before
recording, the drive's free space and sustained write speed are checked.  On Stop the recording is finalised and
every file is read back and verified against its checksum.  Everything technical (segment length, spool, reserve,
write-test duration, thresholds) is optional, in an advanced settings JSON (--advanced FILE).
Hardware (`start` without --simulate) is refused in this version: no frozen, authorised v5 hardware protocol exists."""
import argparse
import json
import os
import sys
import time

from . import removable as RM
from . import supervisor as SUP

DEFAULTS = {"cycles": 10**6, "seg_s": 60.0, "spool_mode": "reference", "spool_cap_mb": 250, "reserve_mb": 512,
            "write_test_s": 10.0, "write_factor": 1.25, "content": "noise:1", "iq_ring_mb": 64}


def control_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "DeltaBox", "v5_control")


def stop_file():
    return os.path.join(control_dir(), "STOP")


def fallback_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "DeltaBox", "v5_sessions_index")


def _settings(path):
    s = dict(DEFAULTS)
    if path:
        s.update(json.load(open(path, encoding="utf-8")))
    return s


def _say(msg):
    print(msg, flush=True)


def cmd_drives(provider=None):
    vols = RM.discover(provider)
    for v in vols:
        tag = "can record" if v["compatible"] else "cannot record: " + "; ".join(v["reasons"])
        _say(f"  {v['letter']}  {v['label'] or '(no label)':<16} {v['kind']:<22} {v['free_bytes'] / 1e9:7.1f} GB free  - {tag}")
    return vols


def cmd_start(simulate, advanced=None, provider=None, prefs=None, chooser=None, ask=input, minutes=None,
              hardware_authorisation=None, sink_factory=None, storage_model=None, fallback=None, stop_path=None):
    s = _settings(advanced)
    if minutes is not None:
        s["cycles"] = max(1, int(minutes * 60 / (402 * 0.025)))
    if not simulate and not hardware_authorisation:
        _say("Recording from the receivers is not enabled in this version (no authorised hardware protocol). "
             "Use --simulate.")
        return None
    prefs = prefs or RM.Preferences()
    vols = RM.discover(provider)

    def pick(ok):
        _say("Several drives can record:")
        for i, v in enumerate(ok, 1):
            _say(f"  {i}) {v['label'] or '(no label)'} ({v['letter']}, {v['kind']}, {v['free_bytes'] / 1e9:.1f} GB free)")
        while True:
            a = ask("Record to which drive? ").strip()
            if a.isdigit() and 1 <= int(a) <= len(ok):
                return ok[int(a) - 1]

    try:
        vol, how = RM.choose(vols, prefs, chooser or pick)
    except LookupError as e:
        _say(str(e))
        return None
    if how == "CHOSEN":
        prefs.remember(vol)
    folder = RM.session_folder(vol["root"])
    data_rate = 2 * 1_024_000 * 2 + 0.45e6 + (2.03e6 if s["spool_mode"] == "extract" else 0)
    ring_s = s["iq_ring_mb"] * 2**20 / (1_024_000 * 2)
    _say(f"Checking {vol['label'] or vol['letter']} ...")
    wt = RM.sustained_write_test(folder, seconds=s["write_test_s"], sink_factory=sink_factory)
    j = RM.judge_write_test(wt, data_rate, ring_s * 0.9, s["write_factor"])
    if not j["ok"]:
        _say(f"This drive is not fast enough to record safely ({wt['mb_per_s']:.1f} MB/s, longest pause "
             f"{wt['max_stall_ms'] / 1e3:.1f} s; needs {j['required_mb_per_s']:.1f} MB/s). Nothing was recorded.")
        return {"refused": "storage", "write_test": wt, "judge": j}
    stp = stop_path or stop_file()
    os.makedirs(os.path.dirname(stp), exist_ok=True)
    if os.path.exists(stp):
        os.remove(stp)                                    # a stale stop request from an earlier session
    hours = (vol["free_bytes"] - s["reserve_mb"] * 2**20) / data_rate / 3600
    _say(f"Recording to {vol['label'] or vol['letter']} (room for about {hours:.1f} h). Stop with: app stop")
    summ = SUP.run_session(folder, s["cycles"], label="session", content=s["content"], seg_s=s["seg_s"],
                           # the destination is the chosen removable volume; the system-drive exception exists only
                           # for an injected volume provider (tests, where the "removable" volume is a temp folder)
                           allow_system_drive=provider is not None, reserve_override=s["reserve_mb"] * 2**20,
                           preflight_test_bytes=0, preflight_cycles=60,
                           spool_mode=s["spool_mode"], spool_cap_bytes=s["spool_cap_mb"] * 2**20,
                           iq_ring_bytes=s["iq_ring_mb"] * 2**20, quiet=True, stop_file=stp,
                           volume_watch={"root": vol["root"], "serial": vol["serial"],
                                         # injected provider (tests): its volumes are folders; the serial is theirs
                                         "provider": (lambda root: vol["serial"]) if provider is not None else None}, fallback_dir=fallback or fallback_dir(),
                           storage_model=storage_model, source="sim" if simulate else "rtlsdr",
                           hardware_authorisation=hardware_authorisation, write_test=wt)
    v = SUP.finalize_and_verify(summ["session_dir"])
    ok = v["verified"] and summ["fail"] is None
    _say(("Recording saved and verified: " if ok else "Recording stopped with a problem: ")
         + f"{summ['session_dir']} ({v['bytes'] / 1e9:.2f} GB, {v['files_verified']} files"
         + ("" if summ["fail"] is None else f"; {summ['fail']}") + ")")
    return {"summary": summ, "verify": v, "volume": vol, "how": how, "write_test": wt, "judge": j}


def cmd_stop(stop_path=None):
    p = stop_path or stop_file()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(str(time.time()))
    _say("Stop requested; the recording will be finalised and verified.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("drives")
    st = sub.add_parser("start")
    st.add_argument("--simulate", action="store_true")
    st.add_argument("--minutes", type=float, default=None)
    st.add_argument("--advanced", default=None, help="optional JSON of technical settings")
    sub.add_parser("stop")
    a = ap.parse_args(argv)
    if a.cmd == "drives":
        cmd_drives()
    elif a.cmd == "start":
        cmd_start(a.simulate, a.advanced, minutes=a.minutes)
    else:
        cmd_stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
