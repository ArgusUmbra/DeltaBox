"""Phase 4 Task 003C: controlled RF source-isolation experiment - definitions (no hardware access).

The frozen protocol (configs/control_003c_protocol.json) declares the four hardware configurations T0-T3, the capture
settings (identical to the Phase 3 / 003B recordings), the analysis parameters and the predeclared comparisons.  Its
SHA-256 is written into every 003C capture.  The operator's physical setup (antenna/cable identities, positions,
terminator and receiver labels) lives in configs/control_003c_setup.json and is copied into every capture.

Connections are declared per receiver ROLE (ref = USB-HUBA-P1, surv = USB-HUBA-OUTER-P2): 'terminator:<n>' or
'assembly:<REF|SURV>', where an assembly is an antenna together with its cable, named after the receiver it feeds in
the normal configuration.  T2 swaps the assemblies at the SDR connectors; USB ports, roles and gains never change.
"""
import argparse
import datetime as dt
import hashlib
import json
import os

from ..provenance.runs import ROOT

PROTOCOL_V1 = os.path.join(ROOT, "configs", "control_003c_protocol.json")       # frozen, kept unchanged
PROTOCOL = os.path.join(ROOT, "configs", "control_003c_protocol_v2.json")       # Task 003C-A: active revision
LOW_INPUT_KEYS = ("classification", "midscale_lsb", "max_mean_offset_lsb", "min_unique_values", "max_clip_fraction",
                  "require_full_snapshot")
SETUP = os.path.join(ROOT, "configs", "control_003c_setup.json")
CONFIG_IDS = ("T0", "T1", "T2", "T3")
LABELS = ("ref", "surv")
FUNCTION = {"ref": "reference", "surv": "surveillance"}

SETUP_FIELDS = [
    (("assemblies", "REF", "antenna"), "Reference antenna (type / identifier)"),
    (("assemblies", "REF", "cable"), "Reference cable (type, length, identifier)"),
    (("assemblies", "REF", "position"), "Reference antenna position (place, height, orientation)"),
    (("assemblies", "SURV", "antenna"), "Surveillance antenna (type / identifier)"),
    (("assemblies", "SURV", "cable"), "Surveillance cable (type, length, identifier)"),
    (("assemblies", "SURV", "position"), "Surveillance antenna position (place, height, orientation)"),
    (("terminators", "1"), "Terminator #1 identifier (50 ohm SMA male; fitted to the reference SDR in T0)"),
    (("terminators", "2"), "Terminator #2 identifier (50 ohm SMA male; fitted to the surveillance SDR in T0 and T1)"),
    (("receivers", "ref"), "Physical label of the reference SDR (the one in USB port role USB-HUBA-P1)"),
    (("receivers", "surv"), "Physical label of the surveillance SDR (the one in USB port role USB-HUBA-OUTER-P2)"),
]


def load_protocol(path=PROTOCOL):
    """Parsed protocol plus '_sha256' (of the file bytes) and '_path'.  Raises ValueError if inconsistent."""
    with open(path, "rb") as f:
        b = f.read()
    p = json.loads(b)
    validate_protocol(p)
    p["_sha256"] = hashlib.sha256(b).hexdigest()
    p["_path"] = path
    return p


def validate_protocol(p):
    confs = p.get("configurations", {})
    if tuple(sorted(confs)) != CONFIG_IDS:
        raise ValueError(f"protocol must define exactly {CONFIG_IDS}")
    for cid, c in confs.items():
        for lb in LABELS:
            inp, con = c["inputs"][lb], c["connections"][lb]
            if inp not in ("antenna", "terminator"):
                raise ValueError(f"{cid}/{lb}: input must be 'antenna' or 'terminator'")
            if (inp == "terminator") != con.startswith("terminator:"):
                raise ValueError(f"{cid}/{lb}: connection {con!r} contradicts input {inp!r}")
            if inp == "antenna" and con not in ("assembly:REF", "assembly:SURV"):
                raise ValueError(f"{cid}/{lb}: unknown assembly {con!r}")
        if c["connections"]["ref"] == c["connections"]["surv"]:
            raise ValueError(f"{cid}: one item cannot be connected to both receivers")
        if c["delay_doppler_analysis"] and "terminator" in c["inputs"].values():
            raise ValueError(f"{cid}: terminated inputs are never passed to the delay-Doppler classifier")
    low = (p.get("control_gate") or {}).get("terminated_input_low_level")
    if low is not None and [k for k in LOW_INPUT_KEYS if k not in low]:
        raise ValueError(f"terminated_input_low_level lacks {[k for k in LOW_INPUT_KEYS if k not in low]}")
    return True


def low_input_policy(p, cid, label):
    """The protocol's terminated-input low-level rule if it applies to this receiver in this configuration, else None.
    Only revision 2+ defines the rule, and only receivers the configuration declares 'terminator' get it."""
    low = (p.get("control_gate") or {}).get("terminated_input_low_level")
    if low is None or p["configurations"][cid]["inputs"][label] != "terminator":
        return None
    return dict({k: low[k] for k in LOW_INPUT_KEYS}, protocol_id=p["protocol_id"])


def select(p, config_id):
    """(configuration id, its definition).  Accepts 't1', ' T1 ' etc.; anything else raises ValueError."""
    cid = str(config_id or "").strip().upper()
    if cid not in p["configurations"]:
        raise ValueError(f"unknown configuration {config_id!r}: choose one of {', '.join(CONFIG_IDS)}")
    return cid, p["configurations"][cid]


# ------------------------------------------------------------------ operator setup (physical identities)
def _get(d, path):
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def _put(d, path, v):
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = v


def missing_setup(setup):
    """Prompts of the setup fields that are absent or empty."""
    return [q for path, q in SETUP_FIELDS if not str(_get(setup or {}, path) or "").strip()]


def load_setup(path=SETUP):
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return json.load(f)


def write_setup(setup, path=SETUP):
    setup = dict(setup, updated=dt.datetime.now().isoformat(timespec="seconds"),
                 revision=int(setup.get("revision", 0)) + 1)
    with open(path, "w") as f:
        json.dump(setup, f, indent=1)
    return setup


def ask_setup(ask=input, out=print, current=None):
    """Interactive entry of every setup field (Enter keeps the current value)."""
    setup = json.loads(json.dumps(current or {}))
    out("Physical setup for the 003C control experiment (recorded in every capture).")
    for path, q in SETUP_FIELDS:
        cur = _get(setup, path)
        v = ask(f"  {q}" + (f" [{cur}]" if cur else "") + ": ").strip()
        if v or not cur:
            _put(setup, path, v)
    setup.setdefault("site", "")
    v = ask("  Site / room description (optional)" + (f" [{setup['site']}]" if setup["site"] else "") + ": ").strip()
    if v:
        setup["site"] = v
    return setup


# ------------------------------------------------------------------ connections
def describe(con, setup):
    kind, key = con.split(":")
    if kind == "terminator":
        ident = _get(setup or {}, ("terminators", key)) or "?"
        return f"50-ohm SMA terminator #{key} ({ident}) screwed directly onto the SDR antenna port"
    a = _get(setup or {}, ("assemblies", key)) or {}
    return (f"{key} antenna assembly: antenna {a.get('antenna') or '?'}, cable {a.get('cable') or '?'}, "
            f"position {a.get('position') or '?'}")


def connection_table(p, cid, setup=None):
    """One row per receiver role: what must be connected to it in configuration cid."""
    c = p["configurations"][cid]
    cap = p["capture"]
    rows = []
    for lb in LABELS:
        rows.append({"label": lb, "function": FUNCTION[lb], "usb_role": cap[f"{lb}_role"],
                     "receiver": _get(setup or {}, ("receivers", lb)) or "?",
                     "gain_db": cap[f"{lb}_gain"] / 10, "input": c["inputs"][lb], "item": c["connections"][lb],
                     "connect": describe(c["connections"][lb], setup)})
    return rows


def format_connections(p, cid, setup=None):
    c = p["configurations"][cid]
    cap = p["capture"]
    lines = [f"{cid} - {c['title']}", f"  Purpose: {c['purpose']}", ""]
    for r in connection_table(p, cid, setup):
        lines.append(f"  {r['function'].upper():12s} SDR  (USB port role {r['usb_role']}, receiver label "
                     f"'{r['receiver']}', gain {r['gain_db']:.1f} dB)")
        lines.append(f"      <- {r['connect']}")
    unused = [k for k in ("assembly:REF", "assembly:SURV") if k not in c["connections"].values()]
    for k in unused:
        lines.append(f"  Not connected: the {k.split(':')[1]} antenna assembly (leave the antenna in place; "
                     f"disconnect its cable at the SDR end only)")
    lines += ["", f"  Unchanged: both SDRs stay in their USB ports; {cap['freq'] / 1e6:.3f} MHz, "
                  f"{cap['rate']} S/s, manual gain, AGC off; {cap['warmup_s']:g} s warm-up, {cap['seconds']:g} s capture."]
    return "\n".join(lines)


# ------------------------------------------------------------------ capture arguments and metadata
def experiment_block(p, cid, setup, notes="", session="S1", confirmed_text=None):
    """The 'control_experiment' metadata stored in the capture's manifest config and capture.json."""
    c = p["configurations"][cid]
    return {"protocol_id": p["protocol_id"], "protocol_sha256": p["_sha256"], "config_id": cid, "title": c["title"],
            "session": session, "inputs": dict(c["inputs"]),
            "connections": {r["label"]: {"item": r["item"], "description": r["connect"], "receiver_label": r["receiver"],
                                         "usb_role": r["usb_role"]} for r in connection_table(p, cid, setup)},
            "setup": setup, "operator_notes": notes or "",
            "operator_confirmation": {"typed": confirmed_text, "at": dt.datetime.now().isoformat(timespec="seconds")},
            "sync_expected": c["sync_expected"], "delay_doppler_analysis": c["delay_doppler_analysis"],
            "low_input_exception": {lb: low_input_policy(p, cid, lb) is not None for lb in LABELS}}


def dual_capture_defaults():
    """Every dual-capture option at its command-line default (keeps this module in step with cli_dual)."""
    from .. import cli_dual
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    cli_dual.register(sub)
    return vars(ap.parse_args(["dual-capture"]))


def capture_namespace(p, cid, block, tools, warmup_s=None):
    """argparse.Namespace for cli_dual.cmd_dual_capture: protocol capture settings over the dual-capture defaults."""
    a = dual_capture_defaults()
    a.pop("cmd", None)
    for k, v in p["capture"].items():
        if not k.startswith("_"):
            a[k] = v
    if warmup_s is not None:
        a["warmup_s"] = float(warmup_s)
    a.update(tools=tools, inputs=dict(p["configurations"][cid]["inputs"]), control_experiment=block,
             low_input_policy={lb: low_input_policy(p, cid, lb) for lb in LABELS})
    return argparse.Namespace(**a)


def config_mismatches(p, cid, manifest_config, capture_inputs=None):
    """Differences between a capture's recorded settings and the protocol (empty list = matches)."""
    out = []
    for k, v in p["capture"].items():
        if k.startswith("_") or k == "warmup_s":
            continue
        got = manifest_config.get(k)
        if got != v and not (isinstance(v, float) and isinstance(got, (int, float)) and float(got) == v):
            out.append(f"{k}: recorded {got!r}, protocol {v!r}")
    exp = manifest_config.get("control_experiment") or {}
    if exp.get("config_id") != cid:
        out.append(f"config_id: recorded {exp.get('config_id')!r}, expected {cid!r}")
    want = p["configurations"][cid]["inputs"]
    for src, inputs in (("manifest", manifest_config.get("inputs")), ("capture", capture_inputs)):
        if inputs is not None and dict(inputs) != dict(want):
            out.append(f"inputs ({src}): recorded {inputs}, configuration {want}")
    return out
