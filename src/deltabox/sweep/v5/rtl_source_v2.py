"""v5 receiver backends with the fixed predeclared gain policy (Phases 009G/009H, gain_policy/2).  rtl_source (v1) is
pinned by the frozen Stage A protocol and is unchanged; its gates, identities, stream thread and mock library are
reused, not modified.

apply_fixed_gain(lib, dev, role, ...) is the ONE gain step, shared by the hardware and the mock backend:
  manual gain mode; set the predeclared gain; applied = readback; clipping / level preflight (benchmarks.retune
  .clip_stats at every policy probe); readback again; gain_policy.gate(...) -> the record, or the backend's gate
  error (the backend then closes every receiver; nothing streams).

RtlBackendFixedGain (hardware; NEVER RUN in 009G/009H): v1 RtlBackend.open's sequence - driver file and loaded-
module gates, WinUSB ownership BEFORE loading the driver, registry roles at registered ports, open once, start
reference health, rate gate - with v1's pick_gain_band / check_gain replaced by apply_fixed_gain.
MockBackendFixedGain: the same interface and record over GainMockLib (rtl_source.MockLib plus tuner-gain state,
deterministic preflight levels and injectable gain faults), so the shared gain step runs its real code in tests."""
import ctypes as C

import numpy as np

from .. import sim
from ...benchmarks import retune as RT
from . import gain_policy as GP
from . import rtl_source as RS1

ROLES = RS1.ROLES
MOCK_TABLE = (0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197)


def apply_fixed_gain(lib, dev, role, expected, policy, table, err, clock=None):
    import time
    clock = clock or time.perf_counter
    t0 = clock()
    lib.rtlsdr_set_tuner_gain_mode(dev.h, 1)
    want = (expected or {}).get(role)
    rc = lib.rtlsdr_set_tuner_gain(dev.h, want) if want is not None else None
    applied = lib.rtlsdr_get_tuner_gain(dev.h)
    scan = {}
    for f in policy["probe_hz"]:
        rcf = lib.rtlsdr_set_center_freq(dev.h, f)
        scan[f] = dict(RT.clip_stats(lib, dev), rc=rcf) if rcf == 0 else {"rc": rcf}
    after = lib.rtlsdr_get_tuner_gain(dev.h)
    s = clock() - t0
    rec = {"applied": applied, "set_gain_rc": rc, "applied_after": after, "table": list(table), "safety_scan": scan,
           "preflight_s": s, "preflight_rf_bytes": GP.preflight_rf_bytes(policy)}
    rec["decision"] = GP.gate(role, applied, list(table), expected, scan, policy, err, applied_after=after, preflight_s=s)
    return rec


class GainMockLib(RS1.MockLib):
    """MockLib with tuner-gain state.  levels {freq_hz: rms}: the preflight read_sync returns a deterministic
    +-rms pattern about 127.4 (default rms 10; large values clip).  gain_faults {handle: {"applied": g}} makes the
    tuner apply g instead of the requested gain; {handle: {"after_reads": n, "to": g}} changes it after n reads."""

    def __init__(self, content, rate=1_024_000, sim_faults=None, stall_at=None, tuner_gains=MOCK_TABLE, end_at=None,
                 levels=None, gain_faults=None):
        super().__init__(content, rate, sim_faults, stall_at, tuner_gains=tuner_gains, end_at=end_at)
        self.gain, self.levels, self.gain_faults = {}, {int(k): v for k, v in (levels or {}).items()}, gain_faults or {}

    def rtlsdr_set_tuner_gain(self, h, g):
        if g not in self.gains:
            return -1
        self.gain[h] = (self.gain_faults.get(h) or {}).get("applied", g)
        return 0

    def rtlsdr_get_tuner_gain(self, h):
        return self.gain.get(h, 0)

    def rtlsdr_read_sync(self, h, buf, n, got):
        self.calls["read_sync"] += 1
        a = float(self.levels.get(self.rtlsdr_get_center_freq(h), 10.0))
        x = np.empty(n)
        x[0::2], x[1::2] = 127.4 + a, 127.4 - a
        data = np.clip(np.rint(x), 0, 255).astype(np.uint8)
        C.memmove(buf, data.ctypes.data, n)
        got._obj.value = n
        fault = self.gain_faults.get(h) or {}
        if "after_reads" in fault and self.calls["read_sync"] >= fault["after_reads"]:
            self.gain[h] = fault["to"]
        return 0


class MockBackendFixedGain:
    kind = "mock-rtlsdr"

    def __init__(self, content, rate=1_024_000, sim_faults=None, stall_at=None, roles=ROLES, end_at=None, gains=None,
                 expected_gains=None, policy=GP.DEFAULT, levels=None, gain_faults=None):
        self.expected, self.policy = expected_gains, GP.validate_policy(policy)
        faults = dict(gain_faults or {})
        for i, r in enumerate(roles):                    # mock_gains: what the tuner applies instead (a fault)
            if gains and expected_gains and gains.get(r) != expected_gains.get(r):
                faults.setdefault(i, {"applied": gains[r]})
        self.lib = GainMockLib(content, rate, sim_faults, stall_at, MOCK_TABLE, end_at, levels, faults)
        self.log = sim.SimLog(self.lib.tuner)
        self.roles, self.rate = roles, rate
        self.devs = []

    def open(self):
        self.devs = [RS1._Dev(self.lib, r, index=r, port=f"MOCK-PORT-{r}") for r in range(len(self.roles))]
        self.lib.opened += [d.h for d in self.devs]
        rec = {"version": GP.VERSION, "mode": GP.MODE, "policy": self.policy, "roles": {}}
        try:
            for d, r in zip(self.devs, self.roles):
                rec["roles"][r] = dict(apply_fixed_gain(self.lib, d, r, self.expected, self.policy, self.lib.gains,
                                                        RuntimeError), mock=True)
        except BaseException:
            self.close()                                  # nothing stays open after a failed start
            raise
        return {"backend": self.kind, "roles": {self.roles[d.h]: {"index": d.index, "port_path": d.port} for d in self.devs},
                "driver": {"mock": True}, "gains_tenth_db": {r: v["applied"] for r, v in rec["roles"].items()},
                "reference_start": self.reference("start"), "gain_policy": rec}

    def reference(self, label):
        return {self.roles[d.h]: {"healthy": True, "mock": True, "label": label} for d in self.devs}

    def close(self):
        self.lib.closed += [d.h for d in self.devs]
        self.devs = []


class RtlBackendFixedGain(RS1.RtlBackend):          # pragma: no cover - hardware path, never run (009G/009H)
    kind = "rtlsdr"

    def __init__(self, rate=1_024_000, roles=ROLES, tools=None, expected_gains=None, policy=GP.DEFAULT):
        super().__init__(rate, roles, tools, expected_gains=None, gain_tolerance_steps=0)   # v1 check_gain unused
        self.expected, self.policy = expected_gains, GP.validate_policy(policy)
        if not expected_gains or set(expected_gains) != set(roles):
            raise ValueError("FIXED_PREDECLARED needs a predeclared gain for every role")

    def open(self):
        from ... import cli_dual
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
        rec = {"version": GP.VERSION, "mode": GP.MODE, "policy": self.policy, "roles": {}}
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
                rec["roles"][r] = apply_fixed_gain(self.lib, d, r, self.expected, self.policy,
                                                   d.info()["gains_tenth_db"], SHY.GateError)
                gains[r], conf[r] = rec["roles"][r]["applied"], c
        except BaseException:
            self.close()                                  # nothing stays open after a failed start
            raise
        return {"backend": self.kind, "ownership": own, "driver": info,
                "roles": {r: {"index": resolved[r][0], "port_path": resolved[r][1]} for r in self.roles},
                "gains_tenth_db": gains, "configure": conf, "reference_start": ref, "gain_policy": rec}
