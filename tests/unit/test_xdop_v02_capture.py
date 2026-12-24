"""Phase 5 Task 005B v0.2 capture gate - simulated hardware only.  The preflight must fail closed, bind to the
registered settings / receivers / driver / setup record, expire, be single-use, and the capture wrapper must never
call the recorder without it."""
import copy
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess

import numpy as np
import pytest

from deltabox import cli_dual
from deltabox.provenance.runs import ROOT
from deltabox.research import xdop_v02_capture as CAP
from deltabox.research import xdop_v02_protocol as P

PORTS = {"ref": "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(1)", "surv": "PCIROOT(0)#PCI(0000)#USBROOT(0)#USB(4)"}
T_LOCAL = dt.datetime(2026, 10, 25, 10, 0, 0)


def utc(t_local):
    return t_local.astimezone(dt.timezone.utc)


def snapshot(kind="ok", n=cli_dual.PRECHECK_BYTES, seed=1):
    """Interleaved uint8 IQ: noise plus the station carrier at +200 kHz (healthy), or a failure mode."""
    g = np.random.default_rng(seed)
    m = n // 2
    t = np.arange(m) / P.CAPTURE["rate"]
    x = 12 * np.exp(2j * np.pi * 200_000 * t) + 3 * (g.standard_normal(m) + 1j * g.standard_normal(m))
    amp, off = 1.0, 0.0
    if kind == "clip":
        amp = 20.0
    if kind == "offset":
        off = 3.0
    iq = np.empty(2 * m)
    iq[0::2], iq[1::2] = amp * x.real + 127.5 + off, amp * x.imag + 127.5 + off
    raw = np.clip(np.round(iq), 0, 255).astype(np.uint8)
    if kind == "pinned":
        raw = np.where(g.random(2 * m) < 0.5, 127, 128).astype(np.uint8)
    if kind == "short":
        raw = raw[: n // 2]
    if kind == "empty":
        raw = raw[:0]
    return raw


class FakeHW:
    def __init__(self, kinds=None, ports=None, sha=P.DRIVER_SHA256, free=40 * 10 ** 9, readback=None, pll=False,
                 raise_on=None):
        self.kinds = kinds or {}
        self.ports = dict(PORTS, **(ports or {}))
        self.sha, self.free, self.readback, self.pll, self.raise_on = sha, free, readback or {}, pll, raise_on
        self.measured = []

    def dll_info(self):
        return {"sha256": self.sha, "isolated": True}

    def resolve(self, roles):
        inv = {P.ROLE_OF[lb]: lb for lb in P.LABELS}
        return {r: (i, self.ports[inv[r]]) for i, r in enumerate(roles)}

    def free_bytes(self):
        return self.free

    def measure(self, index, rate, freq, gain):
        lb = "ref" if gain == P.GAIN_OF["ref"] else "surv"
        self.measured.append((lb, rate, freq, gain))
        if self.raise_on == lb:
            raise OSError("usb_open error -5")
        g = self.readback.get(lb, gain)
        conf = {"actual_rate": rate, "set_freq_rc": 0, "center_freq": freq, "gain_tenth_db": g,
                "tune_pll_not_locked": self.pll}
        return {"info": {"product": "RTL2838UHIDIR", "serial": "00000001", "tuner": "R820T", "manufacturer": "Realtek",
                         "gains_tenth_db": [0, 77, 125, 496]},
                "conf": conf, "snap": snapshot(self.kinds.get(lb, "ok")), "gain_now": g, "freq_now": freq}


def make_setup(**over):
    rec = CAP.setup_template({"streams": [
        {"label": lb, "role": P.ROLE_OF[lb], "usb_port_path": PORTS[lb],
         "device_info": {"product": "RTL2838UHIDIR", "tuner": "R820T", "serial": "00000001"}} for lb in P.LABELS]})
    rec["hub_id"] = "HUB-A"
    for i, lb in enumerate(P.LABELS):
        rec["receivers"][lb].update(dongle_label=f"RX-{'AB'[i]}", antenna_id=f"ANT-{i + 1}", cable_id=f"CBL-{i + 1}")
    rec.update(over)
    return rec


@pytest.fixture
def env(tmp_path):
    setup = make_setup()
    sp = tmp_path / "setup.local.json"
    sp.write_text(json.dumps(setup))
    return {"setup": setup, "setup_path": str(sp), "state": str(tmp_path / "state"), "raw": str(tmp_path / "raw")}


def preflight(env, hw=None, now=None, slot="S1", **kw):
    kw.setdefault("confirm_unchanged", True)
    kw.setdefault("weather", "clear")
    rec = CAP.run_preflight(slot, env["setup"], hw or FakeHW(), now=now or utc(T_LOCAL), **kw)
    CAP.save_preflight(rec, env["state"])
    return rec


# ===================================================================== registered values
def test_registered_settings_match_the_frozen_capture_block_and_policy():
    with open(os.path.join(ROOT, "configs", "control_003c_protocol_v2.json")) as f:
        p = json.load(f)
    cap = p["capture"]
    for k in ("ref_role", "surv_role", "rate", "freq", "station_hz", "ref_gain", "surv_gain", "buf_len", "buf_num",
              "warmup_s", "live_monitor", "record"):
        assert P.CAPTURE[k] == cap[k], k
    pol = p["control_gate"]["terminated_input_low_level"]
    assert P.SAMPLE_VALIDITY == {k: pol[k] for k in P.SAMPLE_VALIDITY}
    assert P.DRIVER_SHA256 == cli_dual.OSMOCOM_SHA256 and P.CAPTURE["seconds"] == cli_dual.MAX_SECONDS_STREAM


def test_capture_namespace_uses_the_unmodified_recorder_with_registered_values():
    ns, argv = CAP.capture_namespace()
    assert ns.func is cli_dual.cmd_dual_capture and ns.cmd == "dual-capture"
    for k, v in P.CAPTURE.items():
        assert getattr(ns, k) == v, k
    assert ns.expect_sha256 == P.DRIVER_SHA256 and ns.abort_monitor_lapses == 3 and ns.writer_buffer_s == 30.0


# ===================================================================== preflight
def test_healthy_preflight_passes_and_is_bound(env):
    hw = FakeHW()
    rec = preflight(env, hw)
    assert rec["ok"] and not rec["failures"]
    assert sorted(m[0] for m in hw.measured) == ["ref", "surv"]
    assert all(m[1] == P.CAPTURE["rate"] and m[2] == P.CAPTURE["freq"] and m[3] == P.GAIN_OF[m[0]] for m in hw.measured)
    for lb in P.LABELS:
        r = rec["receivers"][lb]
        assert r["usb_port_path"] == PORTS[lb] and set(r["conditions"]) == {"unique_values", "clip_frac", "mean_i",
                                                                           "mean_q", "snapshot_bytes"}
        assert all(v["ok"] for v in r["conditions"].values())
    assert rec["settings"] == P.CAPTURE and rec["setup_sha256"] == CAP.setup_sha(env["setup"])
    assert CAP.verify_preflight(rec, "S1", env["setup"], CAP.load_ledger(env["state"]), utc(T_LOCAL))


@pytest.mark.parametrize("hw_kw, expect", [
    (dict(kinds={"surv": "pinned"}), "ADC floor"),
    (dict(kinds={"ref": "clip"}), "clip_frac"),
    (dict(kinds={"surv": "offset"}), "mean_"),
    (dict(kinds={"ref": "short"}), "snapshot_bytes"),
    (dict(kinds={"ref": "empty"}), "snapshot could not be evaluated"),
    (dict(readback={"surv": 124}), "readback differs"),
    (dict(pll=True), "PLL lock"),
    (dict(raise_on="ref"), "measurement failed"),
    (dict(sha="0" * 64), "driver identity"),
    (dict(ports={"surv": "PCIROOT(0)#USB(9)"}), "different USB port"),
    (dict(free=6 * 10 ** 9), "free disk"),
])
def test_preflight_fails_closed(env, hw_kw, expect):
    rec = preflight(env, FakeHW(**hw_kw))
    assert not rec["ok"] and any(expect in f for f in rec["failures"]), rec["failures"]
    with pytest.raises(CAP.GateError):
        CAP.verify_preflight(rec, "S1", env["setup"], CAP.load_ledger(env["state"]), utc(T_LOCAL))


def test_measure_exception_is_a_failure_not_a_crash(env):
    class Boom(FakeHW):
        def measure(self, *a):
            raise RuntimeError("driver crashed")

    class NoPorts(FakeHW):
        def resolve(self, roles):
            raise LookupError("USB-HUBA-P1 is not connected")
    rec = preflight(env, Boom())
    assert not rec["ok"] and sum("measurement failed: RuntimeError" in f for f in rec["failures"]) == 2
    rec = preflight(env, NoPorts())
    assert not rec["ok"] and any("preflight aborted: LookupError" in f for f in rec["failures"])
    assert any("not every receiver was measured" in f for f in rec["failures"])


def test_operator_statements_are_required(env):
    rec = preflight(env, confirm_unchanged=False, weather="sunny")
    assert not rec["ok"]
    assert any("not confirmed" in f for f in rec["failures"]) and any("weather" in f for f in rec["failures"])


def test_unique_values_condition_uses_the_registered_limit():
    raw = np.full(cli_dual.PRECHECK_BYTES, 100, np.uint8)
    r = CAP.evaluate_receiver("ref", PORTS["ref"], dict(FakeHW().measure(0, P.CAPTURE["rate"], P.CAPTURE["freq"], 77), snap=raw))
    assert not r["ok"] and not r["conditions"]["unique_values"]["ok"] and not r["conditions"]["mean_i"]["ok"]


# ===================================================================== gate on the preflight record
def test_expired_future_altered_and_rebound_preflights_are_refused(env):
    rec = preflight(env)
    led = CAP.load_ledger(env["state"])
    t0 = utc(T_LOCAL)
    CAP.verify_preflight(rec, "S1", env["setup"], led, t0 + dt.timedelta(seconds=CAP.PREFLIGHT_VALID_S))
    for when, msg in ((t0 + dt.timedelta(seconds=CAP.PREFLIGHT_VALID_S + 1), "expired"),
                      (t0 - dt.timedelta(seconds=5), "future")):
        with pytest.raises(CAP.GateError, match=msg):
            CAP.verify_preflight(rec, "S1", env["setup"], led, when)
    bad = copy.deepcopy(rec)
    bad["receivers"]["surv"]["usb_port_path"] = "X"
    with pytest.raises(CAP.GateError, match="altered"):
        CAP.verify_preflight(bad, "S1", env["setup"], led, t0)
    resealed = copy.deepcopy(rec)
    resealed["settings"]["surv_gain"] = 124
    resealed["record_sha256"] = CAP.canon_sha({k: v for k, v in resealed.items() if k != "record_sha256"})
    with pytest.raises(CAP.GateError, match="settings differ"):
        CAP.verify_preflight(resealed, "S1", env["setup"], led, t0)
    longer = copy.deepcopy(rec)
    longer["valid_until_utc"] = CAP.iso(t0 + dt.timedelta(hours=5))
    longer["record_sha256"] = CAP.canon_sha({k: v for k, v in longer.items() if k != "record_sha256"})
    with pytest.raises(CAP.GateError, match="validity period"):
        CAP.verify_preflight(longer, "S1", env["setup"], led, t0)
    with pytest.raises(CAP.GateError, match="not S2"):
        CAP.verify_preflight(rec, "S2", env["setup"], led, t0)
    changed = make_setup()
    changed["receivers"]["surv"]["antenna_id"] = "ANT-9"
    with pytest.raises(CAP.GateError, match="setup record changed"):
        CAP.verify_preflight(rec, "S1", changed, led, t0)
    with pytest.raises(CAP.GateError, match="already used"):
        CAP.verify_preflight(rec, "S1", env["setup"], dict(led, consumed=[rec["id"]]), t0)
    with pytest.raises(CAP.GateError, match="no preflight"):
        CAP.verify_preflight(None, "S1", env["setup"], led, t0)


# ===================================================================== gated capture
def fake_recorder(env, t_local, port_override=None, status="complete", raise_exit=False):
    calls = []

    def capture(ns):
        calls.append(ns)
        rid = t_local.strftime("%Y%m%d_%H%M%S") + "_dual_capture_600s_1024000"
        d = os.path.join(env["raw"], rid)
        os.makedirs(d)
        ns._run_id, ns._run_dir = rid, d
        if raise_exit:
            raise SystemExit("pre-capture health check failed; nothing streamed")
        cfg = {k: getattr(ns, k) for k in P.CAPTURE}
        cfg["expect_sha256"] = ns.expect_sha256
        man = {"run_id": rid, "started": (t_local + dt.timedelta(seconds=1)).isoformat(timespec="milliseconds"),
               "config": cfg, "files": {}}
        streams = [{"label": lb, "role": P.ROLE_OF[lb], "usb_port_path": (port_override or {}).get(lb, PORTS[lb]),
                    "device_info": {"product": "RTL2838UHIDIR", "serial": "00000001", "tuner": "R820T"},
                    "configured": {"actual_rate": ns.rate, "center_freq": ns.freq, "gain_tenth_db": P.GAIN_OF[lb]},
                    "precheck": {"ok": True}} for lb in P.LABELS]
        cap = {"recording_status": status, "early_stop": None, "warmup": {"ok": True},
               "disk_free_min_during": 30 * 10 ** 9, "streams": streams}
        for name, obj in (("manifest.json", man), ("capture.json", cap)):
            with open(os.path.join(d, name), "w") as f:
                json.dump(obj, f)
    return capture, calls


def gated(env, slot, t_local, hw=None, capture=None, **kw):
    return CAP.gated_capture(slot, hw or FakeHW(), capture, setup_path=env["setup_path"], state_dir=env["state"],
                             now=utc(t_local), now_local=t_local, out=lambda *a: None, **kw)


def test_capture_runs_only_after_a_valid_preflight_and_consumes_it(env):
    cap, calls = fake_recorder(env, T_LOCAL)
    with pytest.raises(CAP.GateError, match="no preflight"):
        gated(env, "S1", T_LOCAL, capture=cap)
    assert not calls
    rec = preflight(env, now=utc(T_LOCAL))
    entry = gated(env, "S1", T_LOCAL + dt.timedelta(seconds=30), capture=cap)
    assert len(calls) == 1 and entry["preflight_id"] == rec["id"] and entry["role"] == "validation"
    led = CAP.load_ledger(env["state"])
    assert rec["id"] in led["consumed"] and led["sessions"]["S1"]["run_id"] == entry["run_id"]
    with pytest.raises(CAP.GateError, match="already used"):
        gated(env, "S1", T_LOCAL + dt.timedelta(seconds=60), capture=cap)
    assert len(calls) == 1
    ok, probs = CAP.admissible("S1", led, env["raw"], env["state"])
    assert ok, probs


def test_capture_refused_when_hardware_changed_after_preflight(env):
    cap, calls = fake_recorder(env, T_LOCAL)
    preflight(env, now=utc(T_LOCAL))
    with pytest.raises(CAP.GateError, match="port mapping changed"):
        gated(env, "S1", T_LOCAL, hw=FakeHW(ports={"ref": "PCIROOT(0)#USB(7)"}), capture=cap)
    with pytest.raises(CAP.GateError, match="driver identity changed"):
        gated(env, "S1", T_LOCAL, hw=FakeHW(sha="1" * 64), capture=cap)
    with pytest.raises(CAP.GateError, match="free disk"):
        gated(env, "S1", T_LOCAL, hw=FakeHW(free=7 * 10 ** 9), capture=cap)
    with pytest.raises(CAP.GateError, match="expired"):
        gated(env, "S1", T_LOCAL + dt.timedelta(minutes=11), capture=cap)
    assert not calls and CAP.load_ledger(env["state"])["consumed"] == []


def test_recorded_run_must_match_the_preflight(env):
    cap, calls = fake_recorder(env, T_LOCAL, port_override={"surv": "PCIROOT(0)#USB(5)"})
    preflight(env, now=utc(T_LOCAL))
    assert gated(env, "S1", T_LOCAL, capture=cap) is None
    led = CAP.load_ledger(env["state"])
    assert "S1" not in led["sessions"] and any("role/port" in p for p in led["attempts"][-1]["problems"])


def test_recorder_refusal_leaves_the_slot_open(env):
    cap, _ = fake_recorder(env, T_LOCAL, raise_exit=True)
    preflight(env, now=utc(T_LOCAL))
    assert gated(env, "S1", T_LOCAL, capture=cap) is None
    led = CAP.load_ledger(env["state"])
    assert led["attempts"][-1]["complete"] is False and "recorder exit" in led["attempts"][-1]["problems"][0]


def test_tampered_or_historical_sessions_are_not_admissible(env):
    cap, _ = fake_recorder(env, T_LOCAL)
    preflight(env, now=utc(T_LOCAL))
    entry = gated(env, "S1", T_LOCAL, capture=cap)
    led = CAP.load_ledger(env["state"])
    man = os.path.join(env["raw"], entry["run_id"], "manifest.json")
    with open(man, "a") as f:
        f.write(" ")
    ok, probs = CAP.admissible("S1", led, env["raw"], env["state"])
    assert not ok and any("manifest.json changed" in p for p in probs)
    hist = copy.deepcopy(led)
    hist["sessions"]["S1"]["run_id"] = "20261023_000002_dual_capture_60s_1024000"
    ok, probs = CAP.admissible("S1", hist, env["raw"], env["state"])
    assert not ok and any("predates v0.2" in p for p in probs)
    assert CAP.admissible("S2", led, env["raw"], env["state"])[0] is False


# ===================================================================== schedule
def _led(**sessions):
    return {"sessions": {s: {"start_local": t.isoformat(timespec="seconds")} for s, t in sessions.items()}}


def test_schedule_rules():
    d1 = dt.datetime(2026, 10, 25, 9, 0)
    CAP.check_schedule("S1", _led(), d1)
    for t in (dt.datetime(2026, 10, 25, 7, 59), dt.datetime(2026, 10, 25, 22, 0)):
        with pytest.raises(CAP.GateError, match="08:00-22:00"):
            CAP.check_schedule("S1", _led(), t)
    with pytest.raises(CAP.GateError, match="2026-10-25"):
        CAP.check_schedule("S1", _led(), dt.datetime(2026, 10, 24, 12, 0))
    with pytest.raises(CAP.GateError, match="in order"):
        CAP.check_schedule("S2", _led(), d1)
    with pytest.raises(CAP.GateError, match=">= 3 h"):
        CAP.check_schedule("S2", _led(S1=d1), d1 + dt.timedelta(hours=2, minutes=59))
    CAP.check_schedule("S2", _led(S1=d1), d1 + dt.timedelta(hours=3))
    with pytest.raises(CAP.GateError, match="same day"):
        CAP.check_schedule("S2", _led(S1=d1), d1 + dt.timedelta(days=1))
    two = _led(S1=d1, S2=d1 + dt.timedelta(hours=4))
    with pytest.raises(CAP.GateError, match="new day"):
        CAP.check_schedule("S3", two, d1 + dt.timedelta(hours=8))
    CAP.check_schedule("S3", two, d1 + dt.timedelta(days=2))
    with pytest.raises(CAP.GateError, match="already has"):
        CAP.check_schedule("S1", two, d1 + dt.timedelta(days=2))


def test_reserve_session_rules():
    base = dt.datetime(2026, 10, 25, 9, 0)
    full = _led(**{s: base + dt.timedelta(days=i // 2, hours=4 * (i % 2)) for i, s in enumerate(P.SLOTS)})
    later = base + dt.timedelta(days=4)
    yr = {"protocol_sha256": P.PROTOCOL_SHA256, "sessions": {s: {"pass": s != "S3"} for s in P.SLOTS}}
    CAP.check_schedule("S7", full, later, "S3", yr)
    with pytest.raises(CAP.GateError, match="--replaces"):
        CAP.check_schedule("S7", full, later, None, yr)
    with pytest.raises(CAP.GateError, match="exactly one"):
        CAP.check_schedule("S7", full, later, "S2", yr)
    two = {"protocol_sha256": P.PROTOCOL_SHA256, "sessions": {s: {"pass": s not in ("S2", "S3")} for s in P.SLOTS}}
    with pytest.raises(CAP.GateError, match="exactly one"):
        CAP.check_schedule("S7", full, later, "S3", two)
    with pytest.raises(CAP.GateError, match="yield record"):
        CAP.check_schedule("S7", full, later, "S3", None)
    with pytest.raises(CAP.GateError, match="after S1-S6"):
        CAP.check_schedule("S7", _led(S1=base), later, "S3", yr)


# ===================================================================== setup record
def test_setup_record_is_strict_and_location_free():
    assert CAP.validate_setup(make_setup()) == []
    tpl = CAP.setup_template()
    probs = CAP.validate_setup(tpl)
    assert any("hub_id missing" in p for p in probs) and any("antenna_id missing" in p for p in probs)
    bad = make_setup()
    bad["receivers"]["ref"]["antenna_id"] = "12.34567, -65.43210"
    assert any("coordinate" in p or "identifier set" in p for p in CAP.validate_setup(bad))
    bad = make_setup(site={"note": "x"})
    assert any("unexpected field 'site'" in p for p in CAP.validate_setup(bad))
    bad = make_setup()
    bad["receivers"]["surv"]["notes"] = "attic"
    assert any("unexpected field 'notes'" in p for p in CAP.validate_setup(bad))
    bad = make_setup()
    bad["receivers"]["surv"]["antenna_id"] = bad["receivers"]["ref"]["antenna_id"]
    assert any("share the same antenna_id" in p for p in CAP.validate_setup(bad))


def test_operator_files_are_gitignored():
    for p in (CAP.SETUP_PATH, os.path.join(CAP.STATE_DIR, "ledger.json"),
              os.path.join(CAP.STATE_DIR, "preflight", "x.json")):
        r = subprocess.run(["git", "check-ignore", "-q", os.path.relpath(p, ROOT)], cwd=ROOT)
        assert r.returncode == 0, p


# ===================================================================== frozen Phase 4 recorder and detector
def test_frozen_files_match_their_pins_with_line_endings_normalised():
    assert P.verify_frozen() == []
    assert len(P.FROZEN_PINS) == 26 and "src/deltabox/cli_dual.py" in P.FROZEN_PINS
    for rel, sha in P.FROZEN_PINS.items():
        with open(os.path.join(ROOT, rel), "rb") as f:
            raw = f.read()
        assert hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == sha, rel


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_pins_are_the_git_blobs_of_the_phase4_commit():
    for rel, sha in P.FROZEN_PINS.items():
        r = subprocess.run(["git", "show", f"{P.FROZEN_REF_COMMIT}:{rel}"], cwd=ROOT, capture_output=True)
        if r.returncode != 0:
            pytest.skip(f"commit {P.FROZEN_REF_COMMIT} not available")
        assert hashlib.sha256(r.stdout).hexdigest() == sha, rel


def test_pin_check_detects_a_change_and_crlf_alone_is_not_a_change(tmp_path):
    root = tmp_path / "root"
    for rel in list(P.FROZEN_PINS) + [P.DRIVER_PATH]:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(os.path.join(ROOT, rel), dst)
    assert P.verify_frozen(str(root)) == []
    f = root / "src/deltabox/cli_dual.py"
    data = f.read_bytes().replace(b"\r\n", b"\n")
    f.write_bytes(data.replace(b"\n", b"\r\n"))                      # CRLF checkout: same content
    assert P.verify_frozen(str(root)) == []
    f.write_bytes(data.replace(b"MIN_FREE_BYTES = 3 * 2**30", b"MIN_FREE_BYTES = 1 * 2**30"))
    assert P.verify_frozen(str(root)) == ["changed since 6459ca5: src/deltabox/cli_dual.py"]
    (root / P.DRIVER_PATH).write_bytes(b"not the driver")
    assert any("driver binary differs" in x for x in P.verify_frozen(str(root)))


def test_capture_refused_and_logged_when_frozen_code_changed(env, monkeypatch):
    cap, calls = fake_recorder(env, T_LOCAL)
    preflight(env, now=utc(T_LOCAL))
    monkeypatch.setattr(P, "verify_frozen", lambda root=None: ["changed since 6459ca5: src/deltabox/cli_dual.py"])
    with pytest.raises(CAP.GateError, match="frozen Phase 4") as ei:
        gated(env, "S1", T_LOCAL, capture=cap)
    assert ei.value.kind == "frozen" and not calls
    led = CAP.load_ledger(env["state"])
    assert led["refusals"][-1]["kind"] == "frozen" and led["consumed"] == []


# ===================================================================== attempt and refusal log
def test_every_refusal_and_attempt_is_logged_with_its_kind(env):
    cap, _ = fake_recorder(env, T_LOCAL)
    with pytest.raises(CAP.GateError):
        gated(env, "S1", T_LOCAL, capture=cap)                        # no preflight
    preflight(env, now=utc(T_LOCAL), slot="S2")
    with pytest.raises(CAP.GateError) as ei:
        gated(env, "S2", T_LOCAL, capture=cap)                        # valid preflight, but out of order
    assert ei.value.kind == "schedule"
    led = CAP.load_ledger(env["state"])
    assert [r["kind"] for r in led["refusals"]] == ["gate", "schedule"]

    def interrupted(ns):
        cap(ns)
        raise KeyboardInterrupt
    preflight(env, now=utc(T_LOCAL))
    assert gated(env, "S1", T_LOCAL, capture=interrupted) is None
    led = CAP.load_ledger(env["state"])
    a = led["attempts"][-1]
    assert a["kind"] == "operator_interrupt" and a["complete"] is False and "S1" not in led["sessions"]
    log = CAP.capture_log(led)
    assert log["failed_attempts"] == 1 and log["operator_interrupts"] == 1
    assert log["refusals_by_kind"] == {"gate": 1, "schedule": 1}


def test_schedule_deviation_is_classified_and_logged(env):
    led = {"sessions": {"S1": {"start_local": dt.datetime(2026, 10, 25, 9, 0).isoformat(timespec="seconds")}},
           "attempts": [], "refusals": []}
    with pytest.raises(CAP.GateError) as ei:
        CAP.check_schedule("S2", led, dt.datetime(2026, 10, 26, 13, 0))
    assert ei.value.kind == "schedule_deviation"
    led["refusals"].append({"slot": "S2", "kind": ei.value.kind, "reason": str(ei.value), "time_local": "x"})
    assert len(CAP.capture_log(led)["schedule_deviations"]) == 1
