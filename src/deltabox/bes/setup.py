"""BES setup record: operator-declared identifiers only (receivers, hub, antennas, cables, placements, sweep).

Nothing resembling a coordinate is accepted (the 005B v0.2 capture gate's rule, reused unchanged).  Physical antenna
separation is an operator declaration; it is NEVER inferred from USB device identity or port paths (both RTL-SDR V3
dongles report serial 00000001, so identity is the USB port path, which says nothing about where antennas are).
"""
import re

from . import canon

# Verbatim copies of the 005B v0.2 capture gate's patterns (research.xdop_v02_capture).  Copied, not imported: the
# research package must stay isolated from everything outside it.  test_bes_v1 asserts they remain identical.
IDENT_RE = re.compile(r"^[A-Za-z0-9_.:#()/\- ]{1,96}$")
COORD_RE = re.compile(r"[-+]?\d{1,3}\.\d{3,}")

SCHEMA = "deltabox.bes.setup/1"
LABELS = ("ref", "surv")
RECEIVER_FIELDS = ("role", "usb_port_path", "dongle_label", "antenna_id", "cable_id")
TOP_FIELDS = ("hub_id", "antenna_placement_id", "receiver_placement_id", "sweep_config_id",
              "antenna_separation_declared")
OPTIONAL_TOP = ("declared_by", "derived_from")


def template(capture_meta=None):
    rec = {"schema": SCHEMA, **{k: None for k in TOP_FIELDS},
           "receivers": {lb: {k: None for k in RECEIVER_FIELDS} for lb in LABELS}}
    for s in (capture_meta or {}).get("streams", []):
        if s.get("label") in LABELS:
            rec["receivers"][s["label"]].update(role=s.get("role"), usb_port_path=s.get("usb_port_path"))
    return rec


def validate(rec):
    """List of problems (empty = acceptable).  Strict schema, identifier strings only, no coordinates."""
    if not isinstance(rec, dict):
        return ["setup record is not a JSON object"]
    probs = [f"unexpected field '{k}'" for k in rec if k not in ("schema", "receivers") + TOP_FIELDS + OPTIONAL_TOP]
    if rec.get("schema") != SCHEMA:
        probs.append("schema mismatch")

    def check(name, v):
        if not isinstance(v, str) or not v.strip():
            probs.append(f"{name} missing")
        elif not IDENT_RE.match(v):
            probs.append(f"{name} contains characters outside the identifier set")
        elif COORD_RE.search(v):
            probs.append(f"{name} looks like a coordinate; identifiers only")

    for k in TOP_FIELDS:
        check(k, rec.get(k))
    for k in OPTIONAL_TOP:
        if k in rec:
            check(k, rec[k])
    recv = rec.get("receivers")
    if not isinstance(recv, dict) or set(recv) != set(LABELS):
        probs.append("receivers must be exactly ref and surv")
        return probs
    for lb in LABELS:
        r = recv[lb] if isinstance(recv[lb], dict) else {}
        probs += [f"receivers.{lb}: unexpected field '{k}'" for k in r if k not in RECEIVER_FIELDS]
        for k in RECEIVER_FIELDS:
            check(f"receivers.{lb}.{k}", r.get(k))
    return probs


def against_recording(rec, capture_meta):
    """Declared roles / USB ports must equal what the recorder logged (a mismatch means the wrong setup record)."""
    probs = []
    got = {s.get("label"): s for s in capture_meta.get("streams", [])}
    for lb in LABELS:
        d, s = rec["receivers"][lb], got.get(lb, {})
        for k in ("role", "usb_port_path"):
            if d.get(k) != s.get(k):
                probs.append(f"receivers.{lb}.{k}: declared value differs from the recording")
    return probs


def sha(rec):
    return canon.sha(rec)
