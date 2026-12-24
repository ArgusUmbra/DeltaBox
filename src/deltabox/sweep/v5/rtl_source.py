"""v5 receiver backends for the acquisition process (P0): the RTL-SDR Blog V3 hardware path and a mock of it.

NO HARDWARE HAS BEEN OPENED WITH THIS CODE.  The hardware backend exists so that it can be reviewed and later
validated under a frozen, separately authorised protocol; supervisor.run_session refuses it unless an authorisation
naming a frozen protocol file and its sha256 is passed (no such v5 protocol exists yet).

RtlBackend (hardware, not run): the registered gates and identities used by v4, unchanged and imported:
  - safe_hybrid.check_driver_file / check_loaded: the registered osmocom 2.0.3 rtlsdr.dll (sha256 pinned in cli_dual)
  - safe_hybrid.ownership: WinUSB exclusive-handle test of each role's interface, BEFORE loading the driver
  - registry.resolve_many: roles USB-HUBA-P1 / USB-HUBA-OUTER-P2 -> device index by registered USB port path
  - rtlsdr.Device: open once per session (receivers stay owned until session end), configure 1.024 MS/s
  - benchmarks.retune.pick_gain_band: gain chosen ONCE per session and fixed (recorded)
  - a reference snapshot (99.8 MHz, safe_hybrid.REF_* settings, cli_dual.precheck_snapshot / snapshot_health) taken
    on the OPEN device at session start and end (v4 closed and reopened the receivers for it)
MockBackend: the same interface over MockLib, a pure-Python stand-in for the librtlsdr calls used here
(rtlsdr_read_async delivers deterministic content from a thread through the real ctypes callback type; retunes
delegate to sim.SimLib).  It exercises RtlUsbSource's real callback path without a radio.

RtlUsbSource: one thread per receiver running rtlsdr_read_async with a ctypes callback whose body is
SimUsbSource's (timestamp first, recorder gate, one memmove into the shared IQ ring, one timeline struct, counter
publish); a hard failure cancels the stream (rtlsdr_cancel_async) instead of overwriting unrecorded data."""
import ctypes as C
import threading
import time

from .. import sim
from ...devices.rtlsdr import CB_TYPE
from . import shm as SH

ROLES = ("USB-HUBA-P1", "USB-HUBA-OUTER-P2")
HARD_FAIL = ("FAIL_RECORDER_BACKPRESSURE", "FAIL_DISK_FULL", "FAIL_WRITE_ERROR", "FAIL_RECORDER_DIED",
             "FAIL_FORCED_SHUTDOWN", "FAIL_STORAGE_LOST")


class HardwareNotAuthorised(Exception):
    pass


# ---------------------------------------------------------------------------------------------- the stream thread
class RtlUsbSource(threading.Thread):
    def __init__(self, L, rx, lib, dev_h, buf_len=16384, buf_num=32):
        super().__init__(daemon=True, name=f"usb-rtl-{rx}")
        self.L, self.rx, self.lib, self.h = L, rx, lib, dev_h
        self.buf_len, self.buf_num = buf_len, buf_num
        self.f = {k: L.idx[f"{k}_{rx}"] for k in SH.RX_FIELDS}
        self.hard = {SH.STATES[k] for k in HARD_FAIL if k in SH.STATES}
        self.base = L.iq[rx].ctypes.data
        self.rc = None
        self.cancelled = False
        self._cb = CB_TYPE(self._callback)               # kept referenced for the stream's lifetime

    def _callback(self, buf, length, ctx):
        L, st, f = self.L, self.L.status, self.f
        now = time.perf_counter()
        cap = L.iq_cap
        w = int(st[f["w_bytes"]])
        unread = w + length - int(st[f["rec_bytes"]])
        ucb = int(st[f["w_cb"]]) + 1 - int(st[f["rec_cb"]])
        if unread > SH.HIGH_WATER * cap or ucb > SH.HIGH_WATER * L.tl_cap or st[L.idx["fail_code"]] in self.hard:
            if unread > SH.HIGH_WATER * cap or ucb > SH.HIGH_WATER * L.tl_cap:
                L.fail("FAIL_RECORDER_BACKPRESSURE")
            st[f["refused_transfers"]] += 1
            if not self.cancelled:
                self.cancelled = True
                self.lib.rtlsdr_cancel_async(self.h)
            return
        if unread / cap > st[f["fill_max"]]:
            st[f["fill_max"]] = unread / cap
        i = w % cap
        n1 = min(length, cap - i)
        C.memmove(self.base + i, buf, n1)
        if n1 < length:
            C.memmove(self.base, C.cast(C.addressof(buf.contents) + n1, C.c_void_p), length - n1)
        j = int(st[f["w_cb"]])
        e = L.tl[self.rx][j % L.tl_cap]
        e["bytes"], e["t"], e["t_ideal"] = w + length, now, float("nan")    # no ideal time on hardware
        st[f["w_bytes"]] = w + length
        st[f["w_cb"]] = j + 1
        body = (time.perf_counter() - now) * 1e3
        if body > st[f["cb_body_ms_max"]]:
            st[f["cb_body_ms_max"]] = body
        if body > 1.0:
            st[f["cb_body_over_1ms"]] += 1

    def run(self):
        self.lib.rtlsdr_reset_buffer(self.h)
        self.rc = self.lib.rtlsdr_read_async(self.h, self._cb, None, self.buf_num, self.buf_len)
        st = self.L.status
        st[self.f["stream_rc"]] = self.rc if self.rc is not None else -9999
        if not self.cancelled:
            # read_async returned although nobody cancelled it: device removed, USB error or driver failure.  The
            # session stops under an explicit state; every byte delivered before this point is in the ring.
            st[self.f["stream_ended_unexpectedly"]] = 1
            self.L.fail("FAIL_RECEIVER_LOST")
        st[self.f["stopped"]] = 1

    def stop(self, timeout=5.0):
        if not self.cancelled:
            self.cancelled = True
            self.lib.rtlsdr_cancel_async(self.h)
        self.join(timeout)


# ---------------------------------------------------------------------------------------------- mock librtlsdr
class MockLib:
    """The librtlsdr calls RtlBackend / RtlUsbSource / TunerWorkerV5 use, without hardware.  Handles are ints.
    rtlsdr_read_async blocks (as the real call does) and invokes the ctypes callback with transfer k's content at
    T_start + (k + 1) * buf_len / 2 / rate; stall_at=(t_s, dur_s) delays delivery (a USB stall); end_at={handle: t_s}
    makes read_async return -5 (as librtlsdr does on a USB error / removed device) without a cancel."""

    def __init__(self, content, rate=1_024_000, sim_faults=None, stall_at=None, tuner_gains=(0, 37, 77, 125, 166, 197),
                 end_at=None):
        self.content, self.rate = content, rate
        self.tuner = sim.SimLib(faults=sim_faults or {})
        self.gains = list(tuner_gains)
        self.cancel = {}
        self.stall_at = stall_at
        self.opened, self.closed = [], []
        self.calls = {"read_async": 0, "read_sync": 0}
        self.end_at = {int(k): v for k, v in (end_at or {}).items()}

    # tuning (delegated: SimLib models api time, rc faults, readback, settle)
    def rtlsdr_set_center_freq(self, h, f):
        return self.tuner.rtlsdr_set_center_freq(h, f)

    def rtlsdr_get_center_freq(self, h):
        return self.tuner.rtlsdr_get_center_freq(h)

    def rtlsdr_set_sample_rate(self, h, r):
        self.rate = r
        return 0

    def rtlsdr_get_sample_rate(self, h):
        return self.rate

    def rtlsdr_set_tuner_gain_mode(self, h, m):
        return 0

    def rtlsdr_set_tuner_gain(self, h, g):
        return 0

    def rtlsdr_set_agc_mode(self, h, m):
        return 0

    def rtlsdr_reset_buffer(self, h):
        return 0

    def rtlsdr_cancel_async(self, h):
        self.cancel[h] = True
        return 0

    def rtlsdr_read_sync(self, h, buf, n, got):
        self.calls["read_sync"] += 1
        data = self.content.span(h, 0, n)                 # held: its buffer must outlive the copy
        C.memmove(buf, data.ctypes.data, n)
        got._obj.value = n if hasattr(got, "_obj") else n
        return 0

    def rtlsdr_read_async(self, h, cb, ctx, buf_num, buf_len):
        self.calls["read_async"] += 1
        self.cancel[h] = False
        cb_s = buf_len / 2 / self.rate
        t0 = time.perf_counter()
        k = 0
        buf = (C.c_ubyte * buf_len)()
        while not self.cancel.get(h):
            if h in self.end_at and time.perf_counter() - t0 >= self.end_at[h]:
                return -5
            t_ideal = t0 + (k + 1) * cb_s
            if self.stall_at and t_ideal - t0 >= self.stall_at[0]:
                t_ideal += self.stall_at[1]
            d = t_ideal - time.perf_counter()
            if d > 0:
                time.sleep(d)
            if self.cancel.get(h):
                break
            data = self.content.chunk(h, k)               # 009A fix: hold the array while its address is used
            C.memmove(buf, data.ctypes.data, buf_len)     # (a temporary could be freed before the copy)
            cb(C.cast(buf, C.POINTER(C.c_ubyte)), buf_len, ctx)
            k += 1
        return 0


class _Dev:
    def __init__(self, lib, h, index=None, port=None):
        self.lib, self.h, self.index, self.port = lib, h, index, port


# ---------------------------------------------------------------------------------------------- backends
def check_gain(role, g, table, expected, tol, err):
    """Predeclared-gain gate: the session gain chosen by pick_gain_band must be within `tol` steps of the tuner's gain
    table from the expected value (008V: P1 37, OUTER-P2 87 in every run); otherwise the setup or RF environment
    has changed and the run stops before streaming."""
    if not expected or role not in expected:
        return
    if g not in table or expected[role] not in table or abs(table.index(g) - table.index(expected[role])) > tol:
        raise err(f"gain gate: {role} picked {g}, expected {expected[role]} +- {tol} step(s)")


class MockBackend:
    kind = "mock-rtlsdr"

    def __init__(self, content, rate=1_024_000, sim_faults=None, stall_at=None, roles=ROLES, end_at=None, gains=None,
                 expected_gains=None, gain_tolerance_steps=1):
        self.gains_mock = gains or {r: 77 for r in roles}
        self.expected_gains, self.gain_tol = expected_gains, gain_tolerance_steps
        self.lib = MockLib(content, rate, sim_faults, stall_at, end_at=end_at,
                           tuner_gains=(0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197))
        self.log = sim.SimLog(self.lib.tuner)
        self.roles, self.rate = roles, rate
        self.devs = []

    def open(self):
        self.devs = [_Dev(self.lib, r, index=r, port=f"MOCK-PORT-{r}") for r in range(len(self.roles))]
        self.lib.opened += [d.h for d in self.devs]
        for r in self.roles:
            check_gain(r, self.gains_mock[r], self.lib.gains, self.expected_gains, self.gain_tol, RuntimeError)
        return {"backend": self.kind, "roles": {self.roles[d.h]: {"index": d.index, "port_path": d.port} for d in self.devs},
                "driver": {"mock": True}, "gains_tenth_db": dict(self.gains_mock),
                "reference_start": self.reference("start")}

    def reference(self, label):
        return {self.roles[d.h]: {"healthy": True, "mock": True, "label": label} for d in self.devs}

    def close(self):
        self.lib.closed += [d.h for d in self.devs]
        self.devs = []


class RtlBackend:                                         # pragma: no cover - hardware path, never run (009A)
    kind = "rtlsdr"

    def __init__(self, rate=1_024_000, roles=ROLES, tools=None, expected_gains=None, gain_tolerance_steps=1):
        from .. import safe_hybrid as SHY
        self.SHY = SHY
        self.rate, self.roles = rate, roles
        self.expected_gains, self.gain_tol = expected_gains, gain_tolerance_steps
        self.tools = tools or SHY.REGISTERED_TOOLS
        self.lib = self.log = None
        self.devs = []

    def open(self):
        from ... import cli_dual
        from ...benchmarks import retune as R
        from ...devices import registry, rtlsdr
        SHY = self.SHY
        dll = SHY.check_driver_file(self.tools, cli_dual.OSMOCOM_SHA256)
        if rtlsdr.loaded_rtlsdr_modules():
            raise SHY.GateError("driver gate: rtlsdr already loaded")
        own = SHY.ownership(list(self.roles))
        self.lib = rtlsdr.load_lib(self.tools)
        info = rtlsdr.dll_info(self.lib)
        SHY.check_loaded(info, dll, cli_dual.OSMOCOM_SHA256)
        resolved = registry.resolve_many(self.lib, list(self.roles))
        self.log = rtlsdr.DriverLog()
        gains, ref, conf = {}, {}, {}
        try:
            for r in self.roles:
                d = rtlsdr.Device(self.lib, resolved[r][0])
                d.port = resolved[r][1]
                self.devs.append(d)
            ref = self.reference("start")
            bad = [r for r, v in ref.items() if not v["healthy"]]
            if bad:
                raise SHY.GateError(f"reference gate: {bad} unhealthy at session start")
            for r, d in zip(self.roles, self.devs):
                c = d.configure(self.rate, 98_000_000, None)
                if c["actual_rate"] != self.rate:
                    raise SHY.GateError(f"rate gate: {r} runs at {c['actual_rate']} S/s, not {self.rate}")
                g, _ = R.pick_gain_band(self.lib, d, log=self.log)
                gains[r] = g
                conf[r] = c
                check_gain(r, g, d.info()["gains_tenth_db"], self.expected_gains, self.gain_tol, SHY.GateError)
        except BaseException:
            self.close()                                  # nothing stays open after a failed start
            raise
        return {"backend": self.kind, "ownership": own, "driver": info,
                "roles": {r: {"index": resolved[r][0], "port_path": resolved[r][1]} for r in self.roles},
                "gains_tenth_db": gains, "configure": conf, "reference_start": ref}

    def reference(self, label):
        from ... import cli_dual
        SHY = self.SHY
        out = {}
        for r, d in zip(self.roles, self.devs):
            conf = d.configure(SHY.REF_RATE, SHY.REF_CENTER_HZ, SHY.REF_GAIN.get(r, 77))
            snap = cli_dual.precheck_snapshot(self.lib, d)
            st, car, pinned, station = cli_dual.snapshot_health(snap, SHY.REF_RATE, SHY.REF_STATION_HZ - SHY.REF_CENTER_HZ)
            out[r] = {"label": label, "gain_tenth_db": conf["gain_tenth_db"], "carrier_db": car, "rms": st["rms"],
                      "pinned": bool(pinned), "station": bool(station), "healthy": bool(station and not pinned)}
        return out

    def close(self):
        for d in self.devs:
            try:
                d.close()
            except Exception:
                pass
        self.devs = []
        if self.log is not None:
            try:
                self.log.close()                          # restores stderr
            except Exception:
                pass
            self.log = None


def check_authorisation(auth):
    """Hardware is refused unless ALL of these hold (009A; freezing a protocol is not authorising a run):
      auth = {"protocol": path, "sha256": hex, "record": path, "run": run_id}
      - the protocol file exists, its sha256 equals auth["sha256"], schema deltabox.sweep.protocol/v5, status FROZEN
      - the authorisation record (written by the operator, never by the software) is JSON with
        protocol_sha256 == the protocol's sha256, authorised_by_operator == true, and auth["run"] listed in "runs"
        and in the protocol's runs
      - the run has not been attempted before: no file <record>.used.<run> exists (one attempt per run); the marker
        is created here, before any receiver is opened
    Returns the parsed protocol."""
    import hashlib
    import json
    import os
    if not auth or not all(auth.get(k) for k in ("protocol", "sha256", "record", "run")):
        raise HardwareNotAuthorised("hardware source refused: protocol, sha256, operator record and run are required")
    p = auth["protocol"]
    if not os.path.isfile(p):
        raise HardwareNotAuthorised(f"hardware source refused: protocol {p} not found")
    h = hashlib.sha256(open(p, "rb").read()).hexdigest()
    if h != auth["sha256"]:
        raise HardwareNotAuthorised("hardware source refused: protocol sha256 mismatch")
    d = json.load(open(p, encoding="utf-8"))
    if d.get("schema") != "deltabox.sweep.protocol/v5" or not str(d.get("status", "")).startswith("FROZEN"):
        raise HardwareNotAuthorised("hardware source refused: not a frozen v5 hardware protocol")
    rp = auth["record"]
    if not os.path.isfile(rp):
        raise HardwareNotAuthorised("hardware source refused: no operator authorisation record")
    rec = json.load(open(rp, encoding="utf-8"))
    if rec.get("protocol_sha256") != h or rec.get("authorised_by_operator") is not True:
        raise HardwareNotAuthorised("hardware source refused: the record does not authorise this protocol")
    runs = {r["id"] for r in d.get("runs", [])}
    if auth["run"] not in rec.get("runs", []) or auth["run"] not in runs:
        raise HardwareNotAuthorised(f"hardware source refused: run {auth['run']} not authorised")
    used = f"{rp}.used.{auth['run']}"
    if os.path.exists(used):
        raise HardwareNotAuthorised(f"hardware source refused: run {auth['run']} was already attempted")
    with open(used, "x", encoding="utf-8") as f:
        f.write(json.dumps({"run": auth["run"], "protocol_sha256": h}))
    return d
