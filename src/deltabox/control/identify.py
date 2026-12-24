"""Phase 4 Task 003C operator utility:  deltabox-bench control identify

Tells the operator which physical RTL-SDR dongle is the REFERENCE (A) and which is the SURVEILLANCE (B) receiver.
Both V3 dongles report the same EEPROM serial, so a receiver's identity is its USB port path (devices/identity.py);
the frozen protocol binds ref -> ref_role and surv -> surv_role, configs/devices.json binds each role to a port path.

  1. refuse if a capture (or anything else) holds a receiver, or another Delta Box command is running
  2. show both receivers with their USB port roles
  3. the operator unplugs the USB connection of ONE receiver
  4. rescan: exactly one of the two protocol ports must have disappeared, nothing else may change
  5. report REFERENCE A or SURVEILLANCE B
  6. the operator reconnects it to the SAME port; rescan until the original topology is back

Read-only: PnP queries and a momentary exclusive-open probe of the WinUSB interfaces.  No receiver is opened through
librtlsdr, nothing is recorded, and the protocol, setup and device registry files are hashed before and after to show
they were not touched.
"""
import hashlib
import os
import time

from . import protocol as PR

UNIT_NAME = {"ref": "REFERENCE A", "surv": "SURVEILLANCE B"}
POLL_S = 0.5
UNPLUG_TIMEOUT_S = 10.0
RECONNECT_TIMEOUT_S = 15.0


class IdentifyError(Exception):
    """A condition under which no identification may be claimed."""


# ------------------------------------------------------------------ pure logic (no hardware)
def protocol_ports(p, registry):
    """{'ref': (role, port_path), 'surv': (role, port_path)} from the protocol roles and the device registry."""
    roles = registry.get("roles", {})
    out = {}
    for lb in PR.LABELS:
        role = p["capture"][f"{lb}_role"]
        port = roles.get(role)
        if not port:
            raise IdentifyError(f"role {role} ({PR.FUNCTION[lb]}) has no USB port in configs/devices.json; "
                                f"run 'deltabox-bench discover'")
        out[lb] = (role, port)
    if out["ref"][1] == out["surv"][1]:
        raise IdentifyError(f"reference role {out['ref'][0]} and surveillance role {out['surv'][0]} map to the same "
                            f"USB port {out['ref'][1]}; the receivers cannot be told apart")
    return out


def present_ports(topology):
    """Sorted port paths of the present receivers.  Raises if any receiver has no port path or two share one."""
    ports = [t.get("port_path") for t in topology]
    if any(not pp for pp in ports):
        ids = [t.get("interface_id", "?") for t in topology if not t.get("port_path")]
        raise IdentifyError(f"receiver(s) without a USB port path: {', '.join(ids)}; identity is ambiguous")
    dup = sorted({pp for pp in ports if ports.count(pp) > 1})
    if dup:
        raise IdentifyError(f"more than one receiver reports USB port {', '.join(dup)}; identity is ambiguous")
    return sorted(ports)


def check_baseline(ports, roles):
    """The starting topology must be exactly the two protocol receivers."""
    want = {pp for _, pp in roles.values()}
    have = set(ports)
    problems = []
    for lb, (role, pp) in roles.items():
        if pp not in have:
            problems.append(f"{UNIT_NAME[lb]} ({role}, {pp}) is not connected")
    extra = sorted(have - want)
    if extra:
        problems.append(f"unexpected receiver(s) at {', '.join(extra)} (not a protocol role); disconnect them first")
    if problems:
        raise IdentifyError("; ".join(problems))


def identify_unplugged(before, after, roles):
    """Label ('ref' or 'surv') of the single protocol receiver that disappeared between two scans, else raise."""
    gone, new = sorted(set(before) - set(after)), sorted(set(after) - set(before))
    if new:
        raise IdentifyError(f"receiver(s) appeared at {', '.join(new)} while one was meant to be unplugged")
    if not gone:
        raise IdentifyError("no receiver disappeared")
    if len(gone) > 1:
        raise IdentifyError(f"{len(gone)} receivers disappeared ({', '.join(gone)}); unplug exactly ONE")
    match = [lb for lb, (_, pp) in roles.items() if pp == gone[0]]
    if len(match) != 1:
        raise IdentifyError(f"the receiver that disappeared ({gone[0]}) is not a single protocol role")
    return match[0]


def restored(before, after):
    """(ok, problems): the topology must be exactly the original one - same ports, nothing moved."""
    missing, extra = sorted(set(before) - set(after)), sorted(set(after) - set(before))
    problems = [f"missing {pp}" for pp in missing] + [f"unexpected {pp}" for pp in extra]
    return not problems, problems


def role_of(port, registry):
    return sorted(r for r, pp in registry.get("roles", {}).items() if pp == port)


def file_hashes(paths):
    out = {}
    for path in paths:
        try:
            with open(path, "rb") as f:
                out[path] = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            out[path] = None
    return out


# ------------------------------------------------------------------ hardware-facing checks (read-only)
def scan():
    from ..devices import identity
    return identity.usb_topology()


def busy_reasons(topology=None):
    """Why a capture may be running: a receiver interface held open, or another Delta Box command process."""
    from ..devices import identity
    reasons = []
    for t in topology if topology is not None else scan():
        for path in t.get("interface_paths") or []:
            claimed, err = identity.is_claimed(path)
            if claimed:
                reasons.append(f"receiver at {t['port_path']} is in use by another program (error {err})")
    try:
        import psutil
        me = {os.getpid(), os.getppid()}
        for pr in psutil.process_iter(["pid", "cmdline"]):
            cmd = " ".join(pr.info.get("cmdline") or [])
            if pr.info["pid"] not in me and "deltabox.cli" in cmd:
                reasons.append(f"Delta Box command running: pid {pr.info['pid']} ({cmd[-80:]})")
    except ImportError:
        pass
    return reasons


# ------------------------------------------------------------------ operator flow
def _poll(scan_fn, done, timeout_s, sleep=time.sleep, clock=time.monotonic):
    """Rescan until done(ports) or timeout; returns the last ports seen (PnP removal/arrival takes a moment)."""
    end = clock() + timeout_s
    while True:
        ports = present_ports(scan_fn())
        if done(ports) or clock() >= end:
            return ports
        sleep(POLL_S)


def _ask(ask, prompt):
    try:
        return ask(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return None


def _show(ports, roles, registry, setup, out):
    label = {pp: lb for lb, (_, pp) in roles.items()}
    for pp in ports:
        lb = label.get(pp)
        name = UNIT_NAME.get(lb, "UNKNOWN")
        tag = (setup.get("receivers") or {}).get(lb, "") if lb else ""
        out(f"  {name:15s} USB port role {', '.join(role_of(pp, registry)) or '(none)'}"
            + (f"  [label: {tag}]" if tag else ""))
        out(f"  {'':15s} {pp}")


def _reconnect(before, scan_fn, ask, out, sleep, clock, what):
    """Ask for reconnection, rescan until the original topology is back or the operator gives up.  True if restored."""
    if _ask(ask, f"\nReconnect {what} to the SAME USB port it came from, then press Enter: ") is None:
        out("Stopped before the reconnection was verified.")
        return False
    while True:
        try:
            after = _poll(scan_fn, lambda pp: restored(before, pp)[0], RECONNECT_TIMEOUT_S, sleep, clock)
        except IdentifyError as e:
            ok, problems = False, [str(e)]
        else:
            ok, problems = restored(before, after)
        if ok:
            out("RECONNECTED: the original USB topology is restored (both receivers on their original ports).")
            return True
        out("RECONNECTION NOT VERIFIED: " + "; ".join(problems) + ".")
        out("  A receiver in a different port takes a different role; it must go back to its original port.")
        if _ask(ask, "Fix the connection, press Enter to rescan, or type Q to stop: ") in (None, "q", "Q"):
            out("Original topology NOT restored. Do not run a 003C capture until 'control identify' or "
                "'control preflight' shows both receivers on their roles.")
            return False


def run_identify(p, registry, setup, ask=input, out=print, scan_fn=scan, busy_fn=busy_reasons, guarded=(),
                 sleep=time.sleep, clock=time.monotonic):
    """Exit code: 0 identified and restored, 1 refused / unexpected / ambiguous / not restored, 2 cancelled."""
    hashes = file_hashes(guarded)
    try:
        rc = _identify(p, registry, setup, ask, out, scan_fn, busy_fn, sleep, clock)
    finally:
        changed = [os.path.basename(k) for k, v in file_hashes(guarded).items() if v != hashes[k]]
        if changed:
            out(f"WARNING: {', '.join(changed)} changed while identify was running (identify never writes them).")
    return rc


def _identify(p, registry, setup, ask, out, scan_fn, busy_fn, sleep, clock):
    try:
        roles = protocol_ports(p, registry)
        topo = scan_fn()
        busy = busy_fn(topo)
        if busy:
            out("REFUSED: a capture may be running.\n  " + "\n  ".join(busy))
            out("Wait for it to finish (or stop it) and run 'control identify' again.")
            return 1
        before = present_ports(topo)
        out("No capture running; no receiver is in use.\n\nDetected receivers:")
        _show(before, roles, registry, setup, out)
        check_baseline(before, roles)
    except IdentifyError as e:
        out(f"\nCANNOT IDENTIFY: {e}.")
        return 1

    if _ask(ask, "\nUnplug the USB connection of ONE receiver (either one), then press Enter "
                 "(type Q to cancel): ") in (None, "q", "Q"):
        out("Cancelled: nothing was changed.")
        return 2
    try:
        after = _poll(scan_fn, lambda pp: pp != before, UNPLUG_TIMEOUT_S, sleep, clock)
        sleep(POLL_S)                                   # one more scan: catch a second, slower removal
        after = present_ports(scan_fn())
        lb = identify_unplugged(before, after, roles)
    except IdentifyError as e:
        out(f"\nUNEXPECTED USB TOPOLOGY CHANGE: {e}. No identification is claimed.")
        _reconnect(before, scan_fn, ask, out, sleep, clock, "every unplugged receiver")
        return 1

    role, port = roles[lb]
    tag = (setup.get("receivers") or {}).get(lb, "")
    out(f"\nThe unplugged receiver is {UNIT_NAME[lb]} ({PR.FUNCTION[lb]} SDR, USB port role {role})."
        + (f"\n  Setup label: {tag}" if tag else "") + f"\n  Port: {port}")
    other = "surv" if lb == "ref" else "ref"
    out(f"  The receiver still connected is {UNIT_NAME[other]}.")
    if not _reconnect(before, scan_fn, ask, out, sleep, clock, f"the {UNIT_NAME[lb]} receiver"):
        return 1
    out(f"\nIDENTIFIED: the unit you unplugged is {UNIT_NAME[lb]}. Nothing was recorded; protocol, receiver "
        f"settings and recordings are unchanged.")
    return 0


def cmd_identify(p):
    from ..devices import registry as REG
    guarded = [PR.PROTOCOL_V1, PR.PROTOCOL, PR.SETUP, REG.REGISTRY]
    try:
        rc = run_identify(p, REG.load_registry(), PR.load_setup() or {}, guarded=guarded)
    except KeyboardInterrupt:
        print("\nStopped. Check that both receivers are on their original USB ports before any capture.")
        rc = 2
    if rc:
        raise SystemExit(rc)
