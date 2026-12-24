"""RESEARCH ONLY (Phase 5 Task 005B v0.2): sample-validity preflight and the gated capture wrapper.

Protocol v0.2 section 2.1 requires, before every session, the sample-validity checks of control protocol v2 (unique
values >= 2, clip fraction <= 0.001, mean 127.5 +- 2, full snapshot) on BOTH antenna receivers, the deaf-state check
and the disk rule.  The frozen recorder (cli_dual.cmd_dual_capture) gates those four conditions only for receivers
declared terminated, so they are enforced here, OUTSIDE the recorder:

  preflight   opens each receiver at the registered settings (never any other), takes the recorder's own 163 840-byte
              read_sync snapshot (cli_dual.precheck_snapshot), evaluates the conditions with the recorder's own
              functions (snapshot_health, low_input_conditions) and writes a single-use, short-lived preflight record.
              Nothing is written to results/raw/; no IQ is recorded.
  capture     refuses to start unless a fresh, unconsumed, passing preflight exists for this slot that is bound to the
              registered settings, the receivers' USB port paths, the driver identity and the current setup record;
              re-checks the driver and the port mapping, the schedule and the disk; consumes the preflight; then calls
              the unmodified cli_dual.cmd_dual_capture with the registered settings; afterwards it checks that the
              recorded run matches the preflight binding and appends the session ledger.
  admissible  (used by the analysis) a run is a v0.2 session only through a ledger entry whose preflight binding and
              timing verify against the run's own capture.json / manifest.json.  A run captured by calling
              dual-capture directly has no such entry and can never enter the analysis.

Fail-closed: any exception, missing, non-finite or ambiguous value, or mismatch is a failure.  The preflight never
changes a registered setting: it applies the registered values and only reports readbacks.

The two receivers report the same USB serial ('00000001'), so receiver identity is bound to the registry role and
the USB port path (plus product, tuner and serial as secondary fields).  A dongle physically swapped between ports
is not detectable from the hardware; the operator setup record (dongle labels) is the control for that.

All operator files live in gitignored locations: the setup record configs/xdop_v02_setup.local.json and the capture
state under results/processed/phase5_task005b_v02/capture/.  No location data are stored anywhere.

Usage (python -m deltabox.research.xdop_v02_capture <cmd>): setup-init, setup-check, preflight, gate-check, capture,
status.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sys

from ..provenance.runs import PROCESSED, RAW, ROOT
from . import xdop_v02_protocol as P

SETUP_PATH = os.path.join(ROOT, "configs", "xdop_v02_setup.local.json")
STATE_DIR = os.path.join(PROCESSED, "phase5_task005b_v02", "capture")
DRIVER_DIR = os.path.join(ROOT, "drivers", "osmocom-2.0.3", "x64")
PREFLIGHT_VALID_S = 600            # a preflight is usable for 10 min after it completes
SETUP_SCHEMA = "deltabox.xdop.v02.setup/1"
PREFLIGHT_SCHEMA = "deltabox.xdop.v02.preflight/1"
LEDGER_SCHEMA = "deltabox.xdop.v02.ledger/1"
OPERATOR_FIELDS = ("dongle_label", "antenna_id", "cable_id")
IDENT_RE = re.compile(r"^[A-Za-z0-9_.:#()/\- ]{1,96}$")
COORD_RE = re.compile(r"[-+]?\d{1,3}\.\d{3,}")    # anything that looks like a decimal coordinate is refused


class GateError(Exception):
    """A refusal.  kind: gate | schedule | schedule_deviation | frozen | setup."""

    def __init__(self, msg, kind="gate"):
        super().__init__(msg)
        self.kind = kind


# ===================================================================== small helpers
def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        raise GateError(f"timestamp without time zone: {s}")
    return t


def canon_sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _finite(*xs):
    try:
        return all(x is not None and math.isfinite(float(x)) for x in xs)
    except (TypeError, ValueError):
        return False


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, path)
    return path


def _read_json(path):
    with open(path) as f:
        return json.load(f)


def session_need_bytes(seconds=P.CAPTURE["seconds"], rate=P.CAPTURE["rate"]):
    from .. import cli_dual
    return cli_dual.capture_bytes(rate, seconds + 1.0) + int(cli_dual.OUTPUT_BYTES_PER_S * (seconds + 1.0))


def disk_check(free_bytes):
    need = session_need_bytes()
    ok = _finite(free_bytes) and free_bytes - need >= P.MIN_FREE_DURING_BYTES
    return {"free_bytes": free_bytes, "need_bytes": need, "min_free_during_bytes": P.MIN_FREE_DURING_BYTES,
            "required_free_before_bytes": need + P.MIN_FREE_DURING_BYTES, "ok": bool(ok)}


# ===================================================================== setup record (operator, gitignored)
def setup_template(reference_capture=None):
    """A v0.2 setup record with the receiver identifiers the recorder logged for the reference run; the operator
    fills dongle_label, antenna_id and cable_id per receiver and hub_id.  Identifiers only, no location."""
    rec = {"schema": SETUP_SCHEMA, "protocol_id": P.PROTOCOL_ID, "hub_id": None,
           "driver": {"path": os.path.relpath(os.path.join(DRIVER_DIR, "rtlsdr.dll"), ROOT).replace("\\", "/"),
                      "sha256": P.DRIVER_SHA256},
           "receivers": {lb: {"role": P.ROLE_OF[lb], "usb_port_path": None, "product": None, "tuner": None,
                              "serial": None, **{k: None for k in OPERATOR_FIELDS}} for lb in P.LABELS}}
    if reference_capture:
        for s in reference_capture.get("streams", []):
            lb = s.get("label")
            if lb in rec["receivers"] and s.get("role") == P.ROLE_OF[lb]:
                di = s.get("device_info", {})
                rec["receivers"][lb].update(usb_port_path=s.get("usb_port_path"), product=di.get("product"),
                                            tuner=di.get("tuner"), serial=di.get("serial"))
    return rec


def validate_setup(rec):
    """List of problems (empty = complete and acceptable).  Strict schema: no field outside it, identifier-like
    strings only, nothing resembling a coordinate."""
    probs = []
    if not isinstance(rec, dict):
        return ["setup record is not a JSON object"]
    allowed_top = {"schema", "protocol_id", "hub_id", "driver", "receivers", "updated_utc"}
    probs += [f"unexpected field '{k}'" for k in rec if k not in allowed_top]
    if rec.get("schema") != SETUP_SCHEMA:
        probs.append("schema mismatch")
    if rec.get("protocol_id") != P.PROTOCOL_ID:
        probs.append("protocol_id mismatch")
    drv = rec.get("driver") or {}
    if drv.get("sha256") != P.DRIVER_SHA256:
        probs.append("driver sha256 differs from the registered driver")
    recv = rec.get("receivers") or {}
    if set(recv) != set(P.LABELS):
        probs.append("receivers must be exactly ref and surv")
    fields = ("role", "usb_port_path", "product", "tuner", "serial") + OPERATOR_FIELDS

    def check_value(name, v):
        if not isinstance(v, str) or not v.strip():
            probs.append(f"{name} missing")
        elif not IDENT_RE.match(v):
            probs.append(f"{name} contains characters outside the identifier set")
        elif COORD_RE.search(v):
            probs.append(f"{name} looks like a coordinate; identifiers only")
    check_value("hub_id", rec.get("hub_id"))
    for lb in P.LABELS:
        r = recv.get(lb) or {}
        probs += [f"receivers.{lb}: unexpected field '{k}'" for k in r if k not in fields]
        for k in fields:
            check_value(f"receivers.{lb}.{k}", r.get(k))
        if r.get("role") != P.ROLE_OF.get(lb):
            probs.append(f"receivers.{lb}.role must be {P.ROLE_OF.get(lb)}")
    labels = [((recv.get(lb) or {}).get(k)) for lb in P.LABELS for k in ("usb_port_path", "dongle_label", "antenna_id")]
    if all(labels):
        for k in ("usb_port_path", "dongle_label", "antenna_id"):
            if recv["ref"][k] == recv["surv"][k]:
                probs.append(f"ref and surv share the same {k}")
    return probs


def load_setup(path=SETUP_PATH):
    if not os.path.exists(path):
        raise GateError(f"setup record {path} does not exist; run setup-init and fill it in")
    rec = _read_json(path)
    probs = validate_setup(rec)
    if probs:
        raise GateError("setup record incomplete or invalid: " + "; ".join(probs))
    return rec


def setup_sha(rec):
    return canon_sha({k: v for k, v in rec.items() if k != "updated_utc"})


# ===================================================================== hardware access (real or simulated)
class RealHardware:
    """Thin adapter over the established driver functions.  Touches the receivers; never used by the tests."""

    def __init__(self, driver_dir=DRIVER_DIR):
        from ..devices import rtlsdr
        self.rtlsdr = rtlsdr
        self.lib = rtlsdr.load_lib(driver_dir)
        self.log = None

    def dll_info(self):
        return self.rtlsdr.dll_info(self.lib)

    def resolve(self, roles):
        from ..devices import registry
        return registry.resolve_many(self.lib, list(roles))

    def free_bytes(self):
        return shutil.disk_usage(ROOT).free

    def measure(self, index, rate, freq, gain):
        """Open, configure at the given (registered) settings, snapshot, read back, close."""
        from .. import cli_dual
        if self.log is None:
            self.log = self.rtlsdr.DriverLog()
        d = self.rtlsdr.Device(self.lib, index)
        try:
            info = d.info()
            if gain not in info["gains_tenth_db"]:
                return {"info": info, "error": f"gain {gain} not in tuner table"}
            conf = cli_dual.configure_logged(self.lib, d, self.log, rate, freq, gain)
            snap = cli_dual.precheck_snapshot(self.lib, d)
            gain_now = self.lib.rtlsdr_get_tuner_gain(d.h)
            freq_now = self.lib.rtlsdr_get_center_freq(d.h)
        finally:
            d.close()
        return {"info": info, "conf": conf, "snap": snap, "gain_now": gain_now, "freq_now": freq_now}

    def close(self):
        if self.log is not None:
            self.log.close()
            self.log = None


# ===================================================================== preflight
def evaluate_receiver(label, port, m, rate=P.CAPTURE["rate"], freq=P.CAPTURE["freq"],
                      station_hz=P.CAPTURE["station_hz"]):
    """Verdict for one receiver from a measure() result.  Every check must positively pass."""
    from .. import cli_dual
    gain = P.GAIN_OF[label]
    fails = []
    out = {"label": label, "role": P.ROLE_OF[label], "usb_port_path": port, "requested": {"rate": rate, "freq": freq,
                                                                                       "gain_tenth_db": gain}}
    if not isinstance(m, dict) or m.get("error"):
        fails.append(f"measurement failed: {m.get('error') if isinstance(m, dict) else 'none'}")
        out.update(ok=False, failures=fails)
        return out
    info = m.get("info") or {}
    out["device"] = {k: info.get(k) for k in ("product", "serial", "tuner", "manufacturer")}
    if not str(info.get("tuner", "")).startswith("R820T"):
        fails.append(f"tuner {info.get('tuner')} is not R820T")
    conf = m.get("conf") or {}
    rb = {"actual_rate": conf.get("actual_rate"), "center_freq": conf.get("center_freq"),
          "gain_tenth_db": conf.get("gain_tenth_db"), "set_freq_rc": conf.get("set_freq_rc"),
          "tune_pll_not_locked": conf.get("tune_pll_not_locked"), "gain_readback": m.get("gain_now"),
          "freq_readback": m.get("freq_now")}
    out["readback"] = rb
    if not (rb["set_freq_rc"] == 0 and rb["center_freq"] == freq and rb["actual_rate"] == rate
            and rb["gain_tenth_db"] == gain and rb["gain_readback"] == gain and rb["freq_readback"] == freq):
        fails.append("settings readback differs from the registered settings")
    if rb["tune_pll_not_locked"] is not False:
        fails.append("PLL lock on the capture frequency not confirmed")
    snap = m.get("snap")
    try:
        n = 0 if snap is None else int(len(snap))
        if n == 0 or n % 2:
            raise ValueError(f"snapshot length {n}")
        st, car, pinned, station = cli_dual.snapshot_health(snap, rate, station_hz - freq)
        cond = cli_dual.low_input_conditions(st, n, cli_dual.PRECHECK_BYTES, dict(P.SAMPLE_VALIDITY))
    except Exception as e:                                         # fail closed on any evaluation problem
        fails.append(f"snapshot could not be evaluated: {type(e).__name__}: {e}")
        out.update(ok=False, failures=fails)
        return out
    out["snapshot"] = {"bytes": n, "requested_bytes": cli_dual.PRECHECK_BYTES}
    out["stats"] = {k: st.get(k) for k in ("unique_values", "clip_frac", "mean_i", "mean_q", "rms", "pct_iq_both_127_128",
                                           "power_dbfs")}
    out["conditions"] = cond
    out["carrier_db"], out["pinned"], out["station"] = car, bool(pinned), bool(station)
    if set(cond) != {"unique_values", "clip_frac", "mean_i", "mean_q", "snapshot_bytes"}:
        fails.append("sample-validity condition set incomplete")
    for k, v in cond.items():
        if not _finite(v.get("value")):
            fails.append(f"{k}: value unavailable or not finite")
        elif v.get("ok") is not True:
            fails.append(f"{k} = {v['value']} outside {v['limit']}")
    if not _finite(st.get("rms"), car):
        fails.append("rms or carrier unavailable")
    if pinned:
        fails.append("ADC floor (deaf state)")
    if not station:
        fails.append(f"station carrier {car:.1f} dB below the recorder's 20 dB rule")
    out.update(ok=not fails, failures=fails)
    return out


def run_preflight(slot, setup, hw, now=None, confirm_unchanged=False, weather=None, ntp=None):
    """Measure both receivers once and return the preflight record (not yet saved)."""
    now = now or utcnow()
    fails = []
    if slot not in P.SLOTS + (P.RESERVE,):
        raise GateError(f"unknown slot {slot}")
    ok_p, sha_p = P.verify_protocol()
    if not ok_p:
        fails.append(f"registered protocol text differs on disk (sha {sha_p[:12]})")
    if not confirm_unchanged:
        fails.append("operator has not confirmed the setup is unchanged since S1")
    if weather not in P.WEATHER:
        fails.append(f"weather category must be one of {P.WEATHER}")
    rec = {"schema": PREFLIGHT_SCHEMA, "id": f"{now.strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(4)}",
           "slot": slot, "created_utc": iso(now), "valid_until_utc": iso(now + dt.timedelta(seconds=PREFLIGHT_VALID_S)),
           "protocol_id": P.PROTOCOL_ID, "protocol_sha256": P.PROTOCOL_SHA256, "settings": dict(P.CAPTURE),
           "setup_sha256": setup_sha(setup), "operator_confirmed_unchanged": bool(confirm_unchanged),
           "weather": weather, "ntp": ntp, "receivers": {}}
    try:
        dll = hw.dll_info()
        rec["driver"] = {"sha256": dll.get("sha256"), "isolated": dll.get("isolated")}
        if not (dll.get("isolated") is True and dll.get("sha256") == P.DRIVER_SHA256):
            fails.append("driver identity check failed")
        resolved = hw.resolve([P.ROLE_OF[lb] for lb in P.LABELS])
        for lb in P.LABELS:
            role = P.ROLE_OF[lb]
            if role not in resolved:
                fails.append(f"{lb}: role {role} not resolved")
                continue
            idx, port = resolved[role]
            if port != setup["receivers"][lb]["usb_port_path"]:
                fails.append(f"{lb}: role {role} is on a different USB port than the setup record")
            try:
                m = hw.measure(idx, P.CAPTURE["rate"], P.CAPTURE["freq"], P.GAIN_OF[lb])
            except Exception as e:                                  # fail closed for this receiver, measure the other
                m = {"error": f"{type(e).__name__}: {e}"}
            r = evaluate_receiver(lb, port, m)
            r["device_index"] = idx
            for k in ("product", "tuner", "serial"):
                if r.get("device", {}).get(k) != setup["receivers"][lb][k]:
                    r["ok"] = False
                    r["failures"].append(f"{k} differs from the setup record")
            rec["receivers"][lb] = r
            fails += [f"{lb}: {x}" for x in r["failures"]]
        rec["disk"] = disk_check(hw.free_bytes())
        if not rec["disk"]["ok"]:
            fails.append("free disk below the session size plus the 5 GB reserve")
    except Exception as e:                                          # fail closed
        fails.append(f"preflight aborted: {type(e).__name__}: {e}")
    if set(rec["receivers"]) != set(P.LABELS):
        fails.append("not every receiver was measured")
    rec["failures"] = fails
    rec["ok"] = not fails
    rec["record_sha256"] = canon_sha({k: v for k, v in rec.items() if k != "record_sha256"})
    return rec


def save_preflight(rec, state_dir=STATE_DIR):
    return _write_json(os.path.join(state_dir, "preflight", f"{rec['id']}.json"), rec)


def latest_preflight(slot, state_dir=STATE_DIR):
    d = os.path.join(state_dir, "preflight")
    if not os.path.isdir(d):
        return None
    recs = [_read_json(os.path.join(d, f)) for f in sorted(os.listdir(d)) if f.endswith(".json")]
    recs = [r for r in recs if r.get("slot") == slot]
    return max(recs, key=lambda r: r.get("created_utc", "")) if recs else None


# ===================================================================== ledger (consumption, sessions)
def ledger_path(state_dir=STATE_DIR):
    return os.path.join(state_dir, "ledger.json")


def load_ledger(state_dir=STATE_DIR):
    p = ledger_path(state_dir)
    if not os.path.exists(p):
        return {"schema": LEDGER_SCHEMA, "protocol_sha256": P.PROTOCOL_SHA256, "consumed": [], "attempts": [],
                "refusals": [], "sessions": {}, "unseal_attempts": []}
    led = _read_json(p)
    if led.get("schema") != LEDGER_SCHEMA or led.get("protocol_sha256") != P.PROTOCOL_SHA256:
        raise GateError("ledger schema or protocol hash mismatch")
    for k in ("refusals", "unseal_attempts"):
        led.setdefault(k, [])
    return led


def save_ledger(led, state_dir=STATE_DIR):
    return _write_json(ledger_path(state_dir), led)


# ===================================================================== gate
def verify_preflight(rec, slot, setup, ledger, now=None):
    """Raise GateError unless rec is an intact, passing, unexpired, unconsumed preflight for this slot that is bound
    to the registered settings, the protocol, the driver and the current setup record."""
    now = now or utcnow()
    if rec is None:
        raise GateError(f"no preflight for {slot}")
    if rec.get("schema") != PREFLIGHT_SCHEMA:
        raise GateError("preflight schema mismatch")
    if rec.get("record_sha256") != canon_sha({k: v for k, v in rec.items() if k != "record_sha256"}):
        raise GateError("preflight record altered after it was written")
    if rec.get("ok") is not True or rec.get("failures"):
        raise GateError("preflight did not pass: " + "; ".join(rec.get("failures") or ["ok flag not set"]))
    if rec.get("slot") != slot:
        raise GateError(f"preflight is for {rec.get('slot')}, not {slot}")
    if rec.get("protocol_sha256") != P.PROTOCOL_SHA256 or rec.get("protocol_id") != P.PROTOCOL_ID:
        raise GateError("preflight bound to a different protocol")
    if rec.get("settings") != P.CAPTURE:
        raise GateError("preflight settings differ from the registered capture settings")
    if (rec.get("driver") or {}).get("sha256") != P.DRIVER_SHA256:
        raise GateError("preflight driver identity differs")
    if rec.get("setup_sha256") != setup_sha(setup):
        raise GateError("setup record changed since the preflight")
    if rec.get("operator_confirmed_unchanged") is not True:
        raise GateError("setup not confirmed unchanged")
    for lb in P.LABELS:
        r = (rec.get("receivers") or {}).get(lb) or {}
        if r.get("ok") is not True or r.get("role") != P.ROLE_OF[lb] \
                or r.get("usb_port_path") != setup["receivers"][lb]["usb_port_path"]:
            raise GateError(f"{lb}: preflight receiver binding invalid")
    t0, t1 = parse_iso(rec["created_utc"]), parse_iso(rec["valid_until_utc"])
    if (t1 - t0).total_seconds() != PREFLIGHT_VALID_S:
        raise GateError("preflight validity period altered")
    if now < t0:
        raise GateError("preflight is dated in the future (clock problem)")
    if now > t1:
        raise GateError(f"preflight expired at {rec['valid_until_utc']}; run a new preflight")
    if rec["id"] in ledger.get("consumed", []):
        raise GateError("preflight already used; every capture needs its own preflight")
    return True


def check_schedule(slot, ledger, now_local, replaces=None, yield_record=None):
    """Raise GateError (kind 'schedule', or 'schedule_deviation' when the registered day structure can no longer be
    met) unless starting `slot` now respects protocol section 2.1 / 2.4."""
    try:
        return _schedule_rules(slot, ledger, now_local, replaces, yield_record)
    except GateError as e:
        raise GateError(str(e), kind="schedule_deviation" if "schedule broken" in str(e) else "schedule") from None


def _schedule_rules(slot, ledger, now_local, replaces=None, yield_record=None):
    h = now_local.hour + now_local.minute / 60
    if not (P.WINDOW_LOCAL_H[0] <= h < P.WINDOW_LOCAL_H[1]):
        raise GateError("start time outside 08:00-22:00 local")
    if now_local.strftime("%Y%m%d") < P.FIRST_ADMISSIBLE_DATE:
        raise GateError("v0.2 sessions start on 2026-10-25 or later")
    sess = ledger.get("sessions", {})
    if slot in sess:
        raise GateError(f"{slot} already has a complete session")
    day = lambda s: sess[s]["start_local"][:10]                     # noqa: E731
    if slot == P.RESERVE:
        if replaces not in P.SLOTS:
            raise GateError("S7 needs --replaces <S1..S6>")
        if any(s not in sess for s in P.SLOTS):
            raise GateError("S7 is captured only after S1-S6")
        if yield_record is None or yield_record.get("protocol_sha256") != P.PROTOCOL_SHA256:
            raise GateError("S7 needs the gate-yield record (xdop_v02_analysis yield)")
        failing = [s for s, v in yield_record.get("sessions", {}).items() if s in P.SLOTS and not v.get("pass")]
        if failing != [replaces]:
            raise GateError(f"S7 replaces exactly one session failing the yield rule; failing: {failing}")
        return True
    i = P.SLOTS.index(slot)
    missing = [s for s in P.SLOTS[:i] if s not in sess]
    if missing:
        raise GateError(f"slots are captured in order; missing {missing}")
    today = now_local.strftime("%Y-%m-%d")
    if i % 2 == 1:                                                   # second session of a day
        first = P.SLOTS[i - 1]
        if day(first) != today:
            raise GateError(f"{slot} must be on the same day as {first} ({day(first)}); schedule broken - "
                            "a deviation must be logged before continuing")
        t_first = dt.datetime.fromisoformat(sess[first]["start_local"])
        if (now_local - t_first).total_seconds() < P.MIN_SPACING_S:
            raise GateError(f"{slot} must start >= 3 h after {first}")
    else:
        earlier = {day(s) for s in P.SLOTS[:i]}
        if today in earlier:
            raise GateError(f"{slot} starts a new day; {today} already holds sessions")
    return True


def capture_namespace(tools=DRIVER_DIR):
    """argparse Namespace for cli_dual.cmd_dual_capture with every registered value given explicitly (defaults of
    the unmodified dual-capture parser for everything the protocol does not name)."""
    from .. import cli_dual
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    cli_dual.register(sub)
    c = P.CAPTURE
    argv = ["dual-capture", "--ref-role", c["ref_role"], "--surv-role", c["surv_role"], "--rate", str(c["rate"]),
            "--freq", str(c["freq"]), "--station-hz", str(c["station_hz"]), "--ref-gain", str(c["ref_gain"]),
            "--surv-gain", str(c["surv_gain"]), "--buf-len", str(c["buf_len"]), "--buf-num", str(c["buf_num"]),
            "--warmup-s", str(c["warmup_s"]), "--record", c["record"], "--seconds", str(c["seconds"]),
            "--expect-sha256", P.DRIVER_SHA256, "--live-monitor"]
    ns = ap.parse_args(argv)
    ns.tools = tools
    return ns, argv


def verify_recorded_run(run_dir, pre):
    """Problems of a finished run against the preflight binding and the registered settings (empty = consistent)."""
    probs = []
    try:
        cap = _read_json(os.path.join(run_dir, "capture.json"))
        man = _read_json(os.path.join(run_dir, "manifest.json"))
    except (OSError, ValueError) as e:
        return [f"run files unreadable: {e}"]
    cfg = man.get("config", {})
    for k, v in P.CAPTURE.items():
        if cfg.get(k) != v:
            probs.append(f"manifest config {k} = {cfg.get(k)} (registered {v})")
    if cfg.get("expect_sha256") != P.DRIVER_SHA256:
        probs.append("manifest driver sha differs")
    if cap.get("recording_status") != "complete" or cap.get("early_stop") is not None:
        probs.append(f"recording {cap.get('recording_status')} early_stop {cap.get('early_stop')}")
    if not (cap.get("warmup") or {}).get("ok"):
        probs.append("warm-up not ok")
    dmin = cap.get("disk_free_min_during")
    if not _finite(dmin) or dmin < P.MIN_FREE_DURING_BYTES:
        probs.append(f"disk_free_min_during {dmin} below 5 GB")
    streams = {s.get("label"): s for s in cap.get("streams", []) if isinstance(s, dict)}
    for lb in P.LABELS:
        s, r = streams.get(lb), pre["receivers"][lb]
        if s is None:
            probs.append(f"{lb}: stream missing")
            continue
        if s.get("role") != r["role"] or s.get("usb_port_path") != r["usb_port_path"]:
            probs.append(f"{lb}: recorded receiver differs from the preflight (role/port)")
        di = s.get("device_info", {})
        for k in ("product", "serial", "tuner"):
            if di.get(k) != r["device"][k]:
                probs.append(f"{lb}: recorded {k} differs from the preflight")
        conf = s.get("configured", {})
        if conf.get("actual_rate") != P.CAPTURE["rate"] or conf.get("center_freq") != P.CAPTURE["freq"] \
                or conf.get("gain_tenth_db") != P.GAIN_OF[lb]:
            probs.append(f"{lb}: recorded settings differ")
        if not (s.get("precheck") or {}).get("ok"):
            probs.append(f"{lb}: recorder precheck not ok")
    try:
        t_run = dt.datetime.fromisoformat(man["started"]).astimezone(dt.timezone.utc)
        t_pre, t_end = parse_iso(pre["created_utc"]), parse_iso(pre["valid_until_utc"])
        if not (t_pre <= t_run <= t_end):
            probs.append("run started outside the preflight validity window")
    except (KeyError, ValueError, GateError) as e:
        probs.append(f"run start time not verifiable: {e}")
    return probs


def gated_capture(slot, hw, capture_fn, setup_path=SETUP_PATH, state_dir=STATE_DIR, now=None, now_local=None,
                  replaces=None, yield_record=None, preflight_id=None, out=print):
    """The only sanctioned way to record a v0.2 session.  Returns the ledger session entry.  Every refusal is
    logged in the ledger (refusals) before it is raised; every recorder call is logged as an attempt."""
    now = now or utcnow()
    now_local = now_local or dt.datetime.now()
    try:
        led = load_ledger(state_dir)
        pre = _pre_capture_checks(slot, hw, setup_path, state_dir, led, now, now_local, replaces, yield_record,
                                  preflight_id)
    except GateError as e:
        try:
            led = load_ledger(state_dir)
            led["refusals"].append({"slot": slot, "time_utc": iso(now), "time_local": now_local.isoformat(timespec="seconds"),
                                    "kind": e.kind, "reason": str(e), "replaces": replaces})
            save_ledger(led, state_dir)
        except GateError:
            pass
        raise
    led["consumed"].append(pre["id"])                                # single use, consumed before streaming
    save_ledger(led, state_dir)
    ns, argv = capture_namespace()
    attempt = {"slot": slot, "preflight_id": pre["id"], "start_utc": iso(now),
               "start_local": now_local.isoformat(timespec="seconds"), "argv": argv, "replaces": replaces}
    err, kind = None, None
    try:
        capture_fn(ns)
    except SystemExit as e:                                          # the recorder's own refusals / early stops
        err, kind = f"recorder exit: {e}", "recorder_refusal_or_early_stop"
    except KeyboardInterrupt:                                        # a failed attempt, never a pause
        err, kind = "interrupted by operator", "operator_interrupt"
    attempt["run_id"] = getattr(ns, "_run_id", None)
    run_dir = getattr(ns, "_run_dir", None)
    probs = [err] if err else []
    if run_dir is None:
        probs.append("recorder created no run")
        kind = kind or "no_run"
    else:
        bind = verify_recorded_run(run_dir, pre)
        probs += bind
        if bind and kind is None:
            kind = "binding_or_recording_mismatch"
    attempt["problems"] = probs
    attempt["complete"] = not probs
    attempt["kind"] = "complete" if not probs else kind
    led = load_ledger(state_dir)
    led["attempts"].append(attempt)
    if not probs:
        man_sha = hashlib.sha256(open(os.path.join(run_dir, "manifest.json"), "rb").read()).hexdigest()
        entry = dict(attempt, manifest_sha256=man_sha, weather=pre.get("weather"), ntp=pre.get("ntp"),
                     role=P.roles()[replaces or slot])
        led["sessions"][slot] = entry
    save_ledger(led, state_dir)
    out(f"{slot}: run {attempt['run_id']} complete {attempt['complete']}" + ("" if not probs else f" problems {probs}"))
    return led["sessions"].get(slot)


def _pre_capture_checks(slot, hw, setup_path, state_dir, led, now, now_local, replaces, yield_record, preflight_id):
    try:
        setup = load_setup(setup_path)
    except GateError as e:
        raise GateError(str(e), kind="setup") from None
    pre = latest_preflight(slot, state_dir) if preflight_id is None else \
        _read_json(os.path.join(state_dir, "preflight", f"{preflight_id}.json"))
    verify_preflight(pre, slot, setup, led, now)
    check_schedule(slot, led, now_local, replaces, yield_record)
    ok_p, _ = P.verify_protocol()
    if not ok_p:
        raise GateError("registered protocol text differs on disk")
    frozen = P.verify_frozen()
    if frozen:
        raise GateError("frozen Phase 4 recorder / detector files differ from the approved reference: "
                        + "; ".join(frozen), kind="frozen")
    dll = hw.dll_info()                                              # live re-check, no device opened
    if not (dll.get("isolated") is True and dll.get("sha256") == P.DRIVER_SHA256):
        raise GateError("driver identity changed since the preflight")
    resolved = hw.resolve([P.ROLE_OF[lb] for lb in P.LABELS])
    for lb in P.LABELS:
        if resolved.get(P.ROLE_OF[lb], (None, None))[1] != pre["receivers"][lb]["usb_port_path"]:
            raise GateError(f"{lb}: USB port mapping changed since the preflight")
    dk = disk_check(hw.free_bytes())
    if not dk["ok"]:
        raise GateError("free disk below the session size plus the 5 GB reserve")
    return pre


def capture_log(ledger):
    """Summary of every attempt, refusal and schedule deviation (for status and the final report)."""
    att = ledger.get("attempts", [])
    ref = ledger.get("refusals", [])
    return {"attempts": [{k: a.get(k) for k in ("slot", "run_id", "start_local", "kind", "complete", "problems")}
                         for a in att],
            "failed_attempts": sum(1 for a in att if not a.get("complete")),
            "operator_interrupts": sum(1 for a in att if a.get("kind") == "operator_interrupt"),
            "refusals_by_kind": {k: sum(1 for r in ref if r.get("kind") == k) for k in sorted({r.get("kind") for r in ref})},
            "schedule_deviations": [r for r in ref if r.get("kind") == "schedule_deviation"],
            "unseal_attempts": ledger.get("unseal_attempts", [])}


def admissible(slot, ledger, raw_root=RAW, state_dir=STATE_DIR):
    """(ok, problems) for the analysis: is this ledger session a gated v0.2 capture?"""
    e = ledger.get("sessions", {}).get(slot)
    if e is None:
        return False, [f"{slot}: no gated session"]
    probs = []
    rid = e.get("run_id") or ""
    if rid[:8] < P.FIRST_ADMISSIBLE_DATE:
        probs.append(f"{slot}: run {rid} predates v0.2 (historical recordings are excluded)")
    if e.get("preflight_id") not in ledger.get("consumed", []):
        probs.append(f"{slot}: preflight not recorded as consumed")
    try:
        pre = _read_json(os.path.join(state_dir, "preflight", f"{e['preflight_id']}.json"))
        if pre.get("record_sha256") != canon_sha({k: v for k, v in pre.items() if k != "record_sha256"}) or not pre.get("ok"):
            probs.append(f"{slot}: preflight record invalid")
        run_dir = os.path.join(raw_root, rid)
        probs += [f"{slot}: {p}" for p in verify_recorded_run(run_dir, pre)]
        man_sha = hashlib.sha256(open(os.path.join(run_dir, "manifest.json"), "rb").read()).hexdigest()
        if man_sha != e.get("manifest_sha256"):
            probs.append(f"{slot}: manifest.json changed since capture")
    except (OSError, ValueError, KeyError) as ex:
        probs.append(f"{slot}: {ex}")
    return not probs, probs


# ===================================================================== CLI
def _ntp_status():
    import subprocess
    try:
        r = subprocess.run(["w32tm", "/query", "/status"], capture_output=True, text=True, timeout=10)
        keep = ("Leap Indicator", "Stratum", "Last Successful Sync Time", "Source")
        return {ln.split(":", 1)[0].strip(): ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines()
                if ln.split(":", 1)[0].strip() in keep}
    except Exception as e:
        return {"error": str(e)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m deltabox.research.xdop_v02_capture")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup-init", help="write the setup template (refuses to overwrite)")
    sub.add_parser("setup-check", help="validate the setup record (no hardware)")
    p = sub.add_parser("preflight", help="HARDWARE: sample-validity preflight of both receivers (no recording)")
    p.add_argument("--slot", required=True)
    p.add_argument("--weather", required=True, choices=P.WEATHER)
    p.add_argument("--confirm-unchanged", action="store_true", help="setup unchanged since S1 (operator statement)")
    p = sub.add_parser("gate-check", help="verify the latest preflight and the schedule without hardware")
    p.add_argument("--slot", required=True)
    p.add_argument("--replaces")
    p = sub.add_parser("capture", help="HARDWARE: gated 600 s v0.2 session")
    p.add_argument("--slot", required=True)
    p.add_argument("--replaces")
    p.add_argument("--i-have-operator-approval", action="store_true", required=True)
    sub.add_parser("status", help="ledger summary (no hardware)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "setup-init":
            if os.path.exists(SETUP_PATH):
                raise GateError(f"{SETUP_PATH} exists; edit it instead")
            ref = os.path.join(RAW, P.REFERENCE_RUN, "capture.json")
            tpl = setup_template(_read_json(ref) if os.path.exists(ref) else None)
            print(_write_json(SETUP_PATH, tpl))
            print("fill hub_id and, per receiver, dongle_label / antenna_id / cable_id (identifiers only)")
        elif a.cmd == "setup-check":
            rec = _read_json(SETUP_PATH)
            probs = validate_setup(rec)
            print("setup OK, sha256 " + setup_sha(rec) if not probs else "setup INCOMPLETE: " + "; ".join(probs))
            return 0 if not probs else 1
        elif a.cmd == "preflight":
            setup = load_setup()
            hw = RealHardware()
            try:
                rec = run_preflight(a.slot, setup, hw, confirm_unchanged=a.confirm_unchanged, weather=a.weather,
                                    ntp=_ntp_status())
            finally:
                hw.close()
            path = save_preflight(rec)
            for lb, r in rec["receivers"].items():
                print(f"  {lb}: {'ok' if r['ok'] else 'FAIL'} " + "; ".join(r.get("failures", [])))
            print(f"preflight {rec['id']} {'PASS' if rec['ok'] else 'FAIL'}; valid until {rec['valid_until_utc']}; {path}")
            for f in rec["failures"]:
                print("  - " + f)
            return 0 if rec["ok"] else 1
        elif a.cmd == "gate-check":
            setup = load_setup()
            led = load_ledger()
            verify_preflight(latest_preflight(a.slot), a.slot, setup, led)
            yr = _yield_record()
            check_schedule(a.slot, led, dt.datetime.now(), a.replaces, yr)
            print(f"gate OK for {a.slot} (hardware port and driver re-check happen at capture)")
        elif a.cmd == "capture":
            from .. import cli_dual
            hw = RealHardware()
            gated_capture(a.slot, hw, cli_dual.cmd_dual_capture, replaces=a.replaces, yield_record=_yield_record())
        elif a.cmd == "status":
            led = load_ledger()
            for s in P.SLOTS + (P.RESERVE,):
                e = led["sessions"].get(s)
                print(f"  {s} {P.roles().get(s, 'reserve'):11s} " + (f"{e['run_id']} {e['start_local']}" if e else "-"))
            log = capture_log(led)
            print(f"  attempts {len(led['attempts'])} (failed {log['failed_attempts']}, operator interrupts "
                  f"{log['operator_interrupts']}), preflights consumed {len(led['consumed'])}")
            for a in log["attempts"]:
                print(f"    {a['slot']} {a['start_local']} {a['kind']} {a['run_id']}")
            print(f"  refusals by kind {log['refusals_by_kind']}")
            for d in log["schedule_deviations"]:
                print(f"  SCHEDULE DEVIATION {d['slot']} {d['time_local']}: {d['reason']}")
    except GateError as e:
        print(f"REFUSED: {e}")
        return 2
    return 0


def _yield_record():
    p = os.path.join(PROCESSED, "phase5_task005b_v02", "yield.json")
    return _read_json(p) if os.path.exists(p) else None


if __name__ == "__main__":
    sys.exit(main())
