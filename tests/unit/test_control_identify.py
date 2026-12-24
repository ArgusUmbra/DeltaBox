"""SYNTHETIC fixtures only: 'control identify' physical receiver identification.

A scripted USB scanner replaces the PnP query; no receiver is opened, nothing is recorded.
"""
import hashlib
import json
import os

import pytest

from deltabox.control import identify as ID
from deltabox.control import protocol as PR

REF = "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(1)"
SURV = "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(4)"
OTHER = "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(3)"
REGISTRY = {"roles": {"RX-A": REF, "USB-HUBA-P1": REF, "USB-HUBB-P4": OTHER, "USB-HUBA-OUTER-P2": SURV}}
SETUP = {"receivers": {"ref": "REF-SDR-A", "surv": "SURV-SDR-B"}}
# sanitized stand-in for the operator-local (git-ignored) configs/control_003c_setup.json
SETUP_FIXTURE = os.path.join(os.path.dirname(__file__), "..", "fixtures", "control_003c_setup.sanitized.json")


@pytest.fixture(scope="module")
def proto():
    return PR.load_protocol()


def topo(*ports):
    return [{"interface_id": f"USB\\VID_0BDA&PID_2838&MI_00\\{i}", "port_path": pp, "interface_paths": []}
            for i, pp in enumerate(ports)]


class Scanner:
    """Returns the topology for the current step; the step advances each time the operator answers a prompt."""
    def __init__(self, steps):
        self.steps, self.i, self.calls = steps, 0, 0

    def __call__(self):
        self.calls += 1
        return self.steps[min(self.i, len(self.steps) - 1)]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run(proto, steps, answers, busy=(), registry=REGISTRY, guarded=()):
    sc, clk, lines = Scanner(steps), Clock(), []
    it = iter(answers)

    def ask(prompt):
        lines.append(prompt)
        sc.i += 1
        try:
            return next(it)
        except StopIteration:
            raise EOFError

    rc = ID.run_identify(proto, registry, SETUP, ask=ask, out=lines.append, scan_fn=sc, busy_fn=lambda t: list(busy),
                         guarded=guarded, sleep=clk.sleep, clock=clk)
    return rc, "\n".join(lines), sc


@pytest.mark.parametrize("unplug, port, other", [("ref", REF, "SURVEILLANCE B"), ("surv", SURV, "REFERENCE A")])
def test_identifies_unplugged_receiver_and_verifies_reconnect(proto, unplug, port, other):
    left = SURV if unplug == "ref" else REF
    rc, text, _ = run(proto, [topo(REF, SURV), topo(left), topo(REF, SURV)], ["", ""])
    assert rc == 0
    assert f"The unplugged receiver is {ID.UNIT_NAME[unplug]}" in text
    assert f"still connected is {other}" in text
    assert f"IDENTIFIED: the unit you unplugged is {ID.UNIT_NAME[unplug]}" in text
    assert "RECONNECTED: the original USB topology is restored" in text
    assert ("REF-SDR-A" if unplug == "ref" else "SURV-SDR-B") in text


def test_baseline_shows_both_receivers_with_roles(proto):
    _, text, _ = run(proto, [topo(REF, SURV)], ["q"])
    assert "REFERENCE A" in text and "USB-HUBA-P1" in text and "RX-A" in text
    assert "SURVEILLANCE B" in text and "USB-HUBA-OUTER-P2" in text


def test_slow_removal_is_waited_for(proto):
    sc_steps = [topo(REF, SURV), topo(REF, SURV), topo(SURV), topo(REF, SURV)]
    sc, clk, lines = Scanner(sc_steps), Clock(), []
    answers = iter(["", ""])

    def ask(prompt):
        sc.i = 1 if sc.i == 0 else 3
        return next(answers)

    def scan():                                  # removal shows up only on the second rescan
        r = sc()
        if sc.i == 1 and sc.calls >= 3:
            sc.i = 2
        return r

    rc = ID.run_identify(proto, REGISTRY, SETUP, ask=ask, out=lines.append, scan_fn=scan, busy_fn=lambda t: [],
                         sleep=clk.sleep, clock=clk)
    assert rc == 0 and "REFERENCE A" in "\n".join(lines)


def test_refuses_while_capture_running(proto):
    rc, text, sc = run(proto, [topo(REF, SURV)], [], busy=["receiver at X is in use by another program (error 5)"])
    assert rc == 1 and "REFUSED: a capture may be running" in text
    assert "Unplug" not in text and sc.calls == 1


@pytest.mark.parametrize("after, why", [
    (topo(), "2 receivers disappeared"),
    (topo(REF, SURV, OTHER), "appeared at " + OTHER),
    (topo(SURV, OTHER), "appeared at " + OTHER),                     # moved to another port
    (topo(REF, SURV), "no receiver disappeared"),
])
def test_unexpected_topology_change_claims_nothing(proto, after, why):
    rc, text, _ = run(proto, [topo(REF, SURV), after, topo(REF, SURV)], ["", ""])
    assert rc == 1
    assert "UNEXPECTED USB TOPOLOGY CHANGE" in text and why in text
    assert "The unplugged receiver is" not in text and "IDENTIFIED" not in text
    assert "RECONNECTED" in text                                    # still guided back to the original topology


@pytest.mark.parametrize("start, why", [
    (topo(REF), "SURVEILLANCE B (USB-HUBA-OUTER-P2"),
    (topo(REF, SURV, OTHER), "unexpected receiver(s) at " + OTHER),
    (topo(REF, REF), "more than one receiver reports USB port"),
    (topo(REF, None), "without a USB port path"),
])
def test_ambiguous_or_wrong_baseline_refused(proto, start, why):
    rc, text, _ = run(proto, [start], [""])
    assert rc == 1 and "CANNOT IDENTIFY" in text and why in text and "Unplug" not in text


def test_ambiguous_registry_refused(proto):
    reg = {"roles": dict(REGISTRY["roles"], **{"USB-HUBA-OUTER-P2": REF})}
    rc, text, _ = run(proto, [topo(REF, SURV)], [""], registry=reg)
    assert rc == 1 and "map to the same USB port" in text
    reg = {"roles": {"USB-HUBA-P1": REF}}
    rc, text, _ = run(proto, [topo(REF, SURV)], [""], registry=reg)
    assert rc == 1 and "USB-HUBA-OUTER-P2 (surveillance) has no USB port" in text


def test_ambiguous_identity_during_rescan(proto):
    rc, text, _ = run(proto, [topo(REF, SURV), topo(SURV, SURV), topo(REF, SURV)], ["", ""])
    assert rc == 1 and "more than one receiver reports USB port" in text and "IDENTIFIED" not in text


@pytest.mark.parametrize("bad, why", [
    (topo(SURV), "missing " + REF),                                 # not plugged back in
    (topo(SURV, OTHER), "unexpected " + OTHER),                     # plugged into a different port
])
def test_failed_reconnection(proto, bad, why):
    rc, text, _ = run(proto, [topo(REF, SURV), topo(SURV), bad], ["", "", "q"])
    assert rc == 1
    assert "The unplugged receiver is REFERENCE A" in text
    assert "RECONNECTION NOT VERIFIED" in text and why in text
    assert "Original topology NOT restored" in text and "IDENTIFIED" not in text


def test_reconnection_retry_succeeds(proto):
    rc, text, _ = run(proto, [topo(REF, SURV), topo(SURV), topo(SURV, OTHER), topo(REF, SURV)], ["", "", ""])
    assert rc == 0 and "RECONNECTION NOT VERIFIED" in text and "IDENTIFIED" in text


def test_reconnect_waits_for_slow_enumeration(proto):
    sc, clk, lines = Scanner([topo(REF, SURV), topo(SURV), topo(SURV), topo(REF, SURV)]), Clock(), []
    answers = iter(["", ""])

    def ask(prompt):
        sc.i += 1
        return next(answers)

    def scan():
        r = sc()
        if sc.i == 2 and clk.t > 3.0:                               # re-enumeration finishes after ~3 s
            sc.i = 3
        return r

    rc = ID.run_identify(proto, REGISTRY, SETUP, ask=ask, out=lines.append, scan_fn=scan, busy_fn=lambda t: [],
                         sleep=clk.sleep, clock=clk)
    assert rc == 0 and "RECONNECTION NOT VERIFIED" not in "\n".join(lines)


def test_cancel_and_eof(proto):
    rc, text, _ = run(proto, [topo(REF, SURV)], ["q"])
    assert rc == 2 and "Cancelled" in text
    rc, text, _ = run(proto, [topo(REF, SURV), topo(SURV)], [""])   # EOF at the reconnect prompt
    assert rc == 1 and "Stopped before the reconnection was verified" in text


def test_setup_fixture_is_complete():
    with open(SETUP_FIXTURE, encoding="utf-8") as f:
        assert PR.missing_setup(json.load(f)) == []


def test_never_modifies_protocol_setup_registry(proto, tmp_path):
    files = [PR.PROTOCOL_V1, PR.PROTOCOL, SETUP_FIXTURE]
    before = {f: hashlib.sha256(open(f, "rb").read()).hexdigest() for f in files}
    rc, text, _ = run(proto, [topo(REF, SURV), topo(SURV), topo(REF, SURV)], ["", ""], guarded=files)
    assert rc == 0 and "WARNING" not in text
    assert before == {f: hashlib.sha256(open(f, "rb").read()).hexdigest() for f in files}


def test_reports_guarded_file_change(proto, tmp_path):
    f = tmp_path / "x.json"
    f.write_text("{}")
    sc_steps = [topo(REF, SURV), topo(SURV), topo(REF, SURV)]

    def scan_and_touch(_s=Scanner(sc_steps)):
        f.write_text(json.dumps({"changed": True}))
        return _s()

    lines, clk = [], Clock()
    ans = iter(["", ""])
    ID.run_identify(proto, REGISTRY, SETUP, ask=lambda _: next(ans), out=lines.append, scan_fn=scan_and_touch,
                    busy_fn=lambda t: [], guarded=[str(f)], sleep=clk.sleep, clock=clk)
    assert any("WARNING: x.json changed" in ln for ln in lines)


def test_cli_registers_identify():
    import argparse
    from deltabox.control import workflow as WF
    ap = argparse.ArgumentParser()
    WF.register(ap.add_subparsers())
    a = ap.parse_args(["control", "identify"])
    assert a.action == "identify" and a.experiment is None
