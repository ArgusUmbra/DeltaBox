"""Phase 009H: generates src/deltabox/sweep/v5/{supervisor_v2,acquisition_v2}.py from the PINNED v1 functions
(supervisor.run_session, acquisition.main) by exact, marked text replacements.  The pinned files are only read.

Why a generated copy: supervisor.run_session starts the acquisition process at its module-level name
`acquisition.main`, and acquisition.main constructs rtl_source.RtlBackend / MockBackend inline.  Neither can be
steered to another backend without rebinding names (what 009G did).  The v2 entries are therefore versioned copies
whose ONLY differences from v1 are the replacements below (every replaced line carries a "# v2" marker or sits in a
"# ---- v2 begin/end" block); every helper they call is imported from the pinned modules, unchanged.
tests/unit/test_v5_explicit_entries.py re-derives the copies from the pinned sources and asserts they are identical.
  python make_explicit_v2_entries.py [--check]"""
import inspect
import os
import sys
import textwrap

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from deltabox.sweep.v5 import acquisition as A1      # noqa: E402
from deltabox.sweep.v5 import supervisor as S1       # noqa: E402

SUP_REPL = [
    ("                expected_gains=None, mock_gains=None):\n",
     "                expected_gains=None, mock_gains=None, gain_policy=None):  # v2\n"),
    ('''    if source == "rtlsdr":
        from .rtl_source import check_authorisation
        check_authorisation(hardware_authorisation)       # before anything is created; marks the run as attempted
    elif source not in ("sim", "mock-rtlsdr"):
        raise ValueError(f"unknown source {source}")
    if not content.startswith(("noise:", "tiled:")):
        raise NotImplementedError("simulated / mock content must be noise:<seed> or tiled:<file>")
''',
     '''    # ---- v2 begin: every configuration check first (fails closed, consumes no attempt), then authorisation
    check_config(source, content, expected_gains, gain_policy, mock_gains, sim_discard_verified, faults)
    if source == "rtlsdr":
        from .rtl_source import check_authorisation
        check_authorisation(hardware_authorisation)       # before anything is created; marks the run as attempted
    # ---- v2 end
'''),
    ('''           "receivers_opened": source == "rtlsdr"}
''',
     '''           "receivers_opened": source == "rtlsdr", "supervisor": VERSION_V2, "acquisition_entry": A2.ENTRY,  # v2
           "gain_policy": gain_policy}  # v2
'''),
    ("                   mock_end_at=mock_end_at, expected_gains=expected_gains, mock_gains=mock_gains)\n",
     "                   mock_end_at=mock_end_at, expected_gains=expected_gains, mock_gains=mock_gains,  # v2\n"
     "                   gain_policy=gain_policy)  # v2\n"),
    ('    procs["acquisition"] = ctx.Process(target=acquisition.main, args=(acq_cfg,), name="v5-acquisition", daemon=False)\n',
     '    procs["acquisition"] = ctx.Process(target=A2.main, args=(acq_cfg,), name="v5-acquisition", daemon=False)  # v2\n'),
]

ACQ_REPL = [
    ('        content = Content(cfg["content"], L.buf_len, cfg.get("tile_bytes", 8 * 2**20))\n',
     '        content = None if cfg["content"] is None else Content(cfg["content"], L.buf_len, cfg.get("tile_bytes", 8 * 2**20))  # v2\n'),
    ('''        if kind == "sim":
            lib = sim.SimLib(faults=rfaults)
            log = sim.SimLog(lib)
            devs = [sim.SimDev(lib, r) for r in range(R)]
        else:
            from . import rtl_source as RS
            if kind == "mock-rtlsdr":
                backend = RS.MockBackend(content, rate, rfaults, cfg.get("mock_stall_at"), end_at=cfg.get("mock_end_at"),
                                         gains=cfg.get("mock_gains"), expected_gains=cfg.get("expected_gains"))
            elif kind == "rtlsdr":                        # pragma: no cover - hardware, refused without authorisation
                backend = RS.RtlBackend(rate, expected_gains=cfg.get("expected_gains"))   # authorisation: supervisor
            else:
                raise ValueError(f"unknown source {kind}")
            info = backend.open()                         # receivers opened ONCE, owned until session end
            _write_json(cfg, "acquisition_start.json", info)
            lib, log, devs = backend.lib, backend.log, backend.devs
''',
     '''        # ---- v2 begin: explicit backend selection (no name rebinding); unsupported configurations fail closed
        backend = make_backend(kind, cfg, content, rate, rfaults)
        if backend is None:
            lib = sim.SimLib(faults=rfaults)
            log = sim.SimLog(lib)
            devs = [sim.SimDev(lib, r) for r in range(R)]
        else:
            info = backend.open()                         # receivers opened ONCE, owned until session end
            _write_json(cfg, "acquisition_start.json", info)
            lib, log, devs = backend.lib, backend.log, backend.devs
        # ---- v2 end
'''),
    ('''        kill_at = (cfg.get("faults") or {}).get("acq_kill_at_window")
''',
     '''        kill_at = (cfg.get("faults") or {}).get("acq_kill_at_window")
        inject = {int(k): float(v) for k, v in ((cfg.get("faults") or {}).get("slot_delay_ms") or {}).items()}  # v2
'''),
    ('''                _sleep_until(t_s)
                lat = (time.perf_counter() - t_s) * 1e3
''',
     '''                _sleep_until(t_s)
                if inject and seq_global in inject:  # dry-run test fault (delayed wake), refused for hardware  # v2
                    _sleep_until(t_s + inject[seq_global] / 1e3)  # v2
                lat = (time.perf_counter() - t_s) * 1e3
'''),
]

SUP_HEAD = '''"""Session supervisor with explicit versioned dependencies (Phases 009H/009I).  GENERATED by
results/processed/phase7_task009h_corrected_hw_path/part2_supervisor/make_explicit_v2_entries.py - do not edit.

run_session is a copy of the pinned supervisor.run_session whose only differences are the "# v2" lines:
  - check_config(): every configuration check runs FIRST and fails closed (unsupported source; hardware with a
    content spec, without predeclared gains for every role or without gain_policy; mock / sim without a synthetic
    content spec; sim with gains or a gain policy; simulation-discard outside sim), so a misconfiguration never
    consumes the one-attempt authorisation; then rtl_source.check_authorisation, unchanged, for hardware
  - the acquisition process is started at acquisition_v2.main, named explicitly here (no module rebinding)
  - config.json records the supervisor version, the acquisition entry and the gain policy; hardware sessions
    record content null (009F root cause: v1 recorded the protocol's mock_content)
All other code, including receiver ownership, ordered shutdown, monitor restart budget, drain deadlines, volume
watch and the final counters, is v1's text; every helper is imported from the pinned supervisor."""
import datetime as dt
import json
import multiprocessing as mp
import os
import time
import uuid

import psutil

from .. import clock_anchor as CA
from . import RUN_SCHEMA, VERSION
from . import acquisition_v2 as A2
from . import gain_policy as GP
from . import monitor, recorder
from . import shm as SH
from . import storage as STO
from .journal import Journal
from .supervisor import BACKOFF_S, finalize_and_verify, utc_uncertainty, w32tm_status, write_manifest  # noqa: F401

VERSION_V2 = "supervisor_v2/3"
SYNTHETIC = ("noise:", "tiled:")


def check_config(source, content, expected_gains, gain_policy, mock_gains, sim_discard_verified, faults=None):
    if source not in ("sim", "mock-rtlsdr", "rtlsdr"):
        raise ValueError(f"unsupported source {source!r}")
    if source == "rtlsdr":
        if set(faults or {}) - A2.HARDWARE_FAULTS:
            raise ValueError(f"test faults {sorted(set(faults) - A2.HARDWARE_FAULTS)} are refused for hardware")
        if content is not None:
            raise ValueError("hardware sessions carry no content spec (content must be None)")
        if mock_gains is not None:
            raise ValueError("mock_gains given for a hardware session")
    elif not (isinstance(content, str) and content.startswith(SYNTHETIC)):
        raise ValueError("simulated / mock content must be noise:<seed> or tiled:<file>")
    if source == "sim":
        if gain_policy is not None or expected_gains is not None:
            raise ValueError("the simulated source takes no gains and no gain policy")
    else:
        GP.validate_policy(gain_policy)
        from .rtl_source_v2 import ROLES
        if not expected_gains or set(expected_gains) != set(ROLES):
            raise ValueError("a predeclared gain is required for every registered role")
    if sim_discard_verified and source != "sim":
        raise ValueError("simulation-discard is for the simulated source only")


'''

ACQ_HEAD = '''"""Acquisition process (P0) with explicit backend selection (Phases 009H/009I).  GENERATED by
results/processed/phase7_task009h_corrected_hw_path/part2_supervisor/make_explicit_v2_entries.py - do not edit.

main is a copy of the pinned acquisition.main whose only differences are the "# v2" lines: the backend is chosen
by make_backend() below from an explicit table - nothing in another module is rebound - and a hardware session has
no content spec.  Threads, scheduling, stream watchdog, per-window hook, ordered stop, reference_end, backend close
on every failure, and the shared-memory lifetime rule are v1's text; every helper is imported from the pinned
acquisition module.
  source "sim"         simulated tuners and streams (synthetic; no backend, no gains)
  source "mock-rtlsdr" rtl_source_v2.MockBackendFixedGain (synthetic content, the fixed-gain record and gate)
  source "rtlsdr"      rtl_source_v2.RtlBackendFixedGain (hardware; never run in 009H)
  anything else, or a missing / invalid gain policy for a receiver backend: ValueError before any receiver opens
Dry-run test fault (009I): faults["slot_delay_ms"] {global slot seq: ms} delays that slot's wake deterministically
(a synthetic late wake for the timing-scoring tests); refused for hardware here and in supervisor_v2.check_config."""
import collections
import os
import threading
import time

from .. import sim
from ..hybrid_v2 import plan_sweep
from . import gain_policy as GP
from . import rtl_source as RS                        # RtlUsbSource (the stream thread), unchanged
from . import rtl_source_v2 as RS2
from . import shm as SH
from .acquisition import Probe, TunerWorkerV5, SimUsbSource, _finalize, _sleep_until, _write_json  # noqa: F401
from .source_sim import Content

VERSION = "acquisition_v2/3"
ENTRY = "deltabox.sweep.v5.acquisition_v2.main"
BACKENDS = {"mock-rtlsdr": RS2.MockBackendFixedGain, "rtlsdr": RS2.RtlBackendFixedGain}
HARDWARE_FAULTS = {"monitor_crash_at_window"}        # the frozen A3 worker-failure experiment; nothing else on hardware


def make_backend(kind, cfg, content, rate, rfaults):
    if kind == "sim":
        if cfg.get("gain_policy") is not None:
            raise ValueError("the simulated source takes no gain policy")
        return None
    if kind not in BACKENDS:
        raise ValueError(f"unsupported source {kind!r}")
    pol = GP.validate_policy(cfg.get("gain_policy"))
    if kind == "mock-rtlsdr":
        return RS2.MockBackendFixedGain(content, rate, rfaults, cfg.get("mock_stall_at"), end_at=cfg.get("mock_end_at"),
                                        gains=cfg.get("mock_gains"), expected_gains=cfg.get("expected_gains"),
                                        policy=pol)
    if content is not None:
        raise ValueError("hardware backend with a content spec")
    if set(cfg.get("faults") or {}) - HARDWARE_FAULTS:
        raise ValueError(f"test faults {sorted(set(cfg['faults']) - HARDWARE_FAULTS)} are refused for hardware")
    return RS2.RtlBackendFixedGain(rate, expected_gains=cfg.get("expected_gains"), policy=pol)   # pragma: no cover


'''


def body(fn, repl):
    src = textwrap.dedent(inspect.getsource(fn))
    for a, b in repl:
        if src.count(a) != 1:
            raise SystemExit(f"replacement anchor not found exactly once in {fn.__qualname__}: {a[:70]!r}")
        src = src.replace(a, b)
    return src


def render():
    return {"supervisor_v2.py": SUP_HEAD + body(S1.run_session, SUP_REPL),
            "acquisition_v2.py": ACQ_HEAD + body(A1.main, ACQ_REPL)}


def main(check=False):
    out = os.path.join(ROOT, "src", "deltabox", "sweep", "v5")
    bad = []
    for name, text in render().items():
        p = os.path.join(out, name)
        if check:
            if open(p, encoding="utf-8").read() != text:
                bad.append(name)
        else:
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            print("wrote", p)
    if check:
        print("identical" if not bad else f"DIFFER: {bad}")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv))
