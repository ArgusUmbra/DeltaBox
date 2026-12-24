"""Role names (RX-A, RX-B) bound to physical USB port paths, resolved to librtlsdr indices at run time."""
import json
import os

from . import identity
from .rtlsdr import enumerate_devices

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
REGISTRY = os.path.join(ROOT, "configs", "devices.json")


def load_registry():
    if os.path.isfile(REGISTRY):
        with open(REGISTRY) as f:
            return json.load(f)
    return {"roles": {}}


def discover(lib):
    topo = identity.usb_topology()
    mapping, evidence = identity.map_indices(lib, topo)
    reg = load_registry()
    by_port = {v: k for k, v in reg.get("roles", {}).items()}
    devs = enumerate_devices(lib)
    for d in devs:
        d["port_path"] = mapping.get(d["index"])
        d["role"] = by_port.get(d["port_path"])
        t = next((t for t in topo if t["port_path"] == d["port_path"]), None)
        if t:
            d["usb"] = {k: t[k] for k in ("interface_id", "composite_id", "service", "driver_version",
                                          "driver_provider", "location_paths", "chain")}
    return {"devices": devs, "topology": topo, "probe_evidence": evidence, "registry": reg}


def write_default_registry(found):
    """Assign RX-A/RX-B by sorted port path if no registry exists (never overwrites)."""
    if os.path.isfile(REGISTRY):
        return False
    ports = sorted(d["port_path"] for d in found["devices"] if d["port_path"])
    roles = {f"RX-{chr(65 + i)}": p for i, p in enumerate(ports)}
    with open(REGISTRY, "w") as f:
        json.dump({"roles": roles, "note": "Identity = physical USB port path (EEPROM serials are duplicated). "
                   "Keep each dongle in the same hub port, or re-run discover."}, f, indent=1)
    return True


def resolve(lib, role):
    """Return (index, port_path) for a role, or raise."""
    reg = load_registry()
    port = reg.get("roles", {}).get(role)
    if port is None:
        raise KeyError(f"role {role} not in {REGISTRY}; run 'deltabox-bench discover'")
    mapping, _ = identity.map_indices(lib, identity.usb_topology())
    for idx, p in mapping.items():
        if p == port:
            return idx, port
    raise LookupError(f"{role} ({port}) is not connected")


def resolve_many(lib, roles):
    """Resolve several roles with ONE probe (must run before any of them is opened)."""
    reg = load_registry()
    mapping, _ = identity.map_indices(lib, identity.usb_topology())
    by_port = {p: i for i, p in mapping.items()}
    out = {}
    for role in roles:
        port = reg.get("roles", {}).get(role)
        if port is None:
            raise KeyError(f"role {role} not in {REGISTRY}; run 'deltabox-bench discover'")
        if port not in by_port:
            raise LookupError(f"{role} ({port}) is not connected")
        out[role] = (by_port[port], port)
    return out
