"""SYNTHETIC fixtures only: Phase 4 Task 003C controlled RF source-isolation preparation.

Configuration selection and validation, receiver-role mapping, operator confirmation, capture metadata, raw-IQ
integrity (control gate), terminated-input handling, the receiver-null spectral statistics, the predeclared
comparisons A-D, corrupt / missing files, safe interruption, reproducible output.  No hardware, no real recording.
"""
import argparse
import copy
import json
import os

import numpy as np
import pytest

from deltabox import cli_dual
from deltabox.analysis import control_003c as AN
from deltabox.capture import dualfile as DF
from deltabox.control import protocol as PR
from deltabox.control import workflow as WF
from deltabox.dsp import fmsim as S
from deltabox.dsp import rxnull as R

RATE = 1_024_000
OFF = 200_000
SECONDS = 3
SETUP = {"assemblies": {"REF": {"antenna": "dipole A", "cable": "RG58 5 m #1", "position": "roof east"},
                        "SURV": {"antenna": "dipole B", "cable": "RG58 5 m #2", "position": "roof west"}},
         "terminators": {"1": "TERM-1", "2": "TERM-2"}, "receivers": {"ref": "SDR-A", "surv": "SDR-B"}, "site": "lab"}


@pytest.fixture(scope="module")
def proto(tmp_path_factory):
    """The frozen protocol with the duration / persistence settings scaled to 3 s fixtures (a separate file)."""
    p = json.load(open(PR.PROTOCOL))
    p["control_gate"]["min_duration_s"] = 2.5
    p["analysis"]["persistence_block_s"] = 1.0
    path = tmp_path_factory.mktemp("proto") / "protocol.json"
    path.write_text(json.dumps(p))
    return PR.load_protocol(str(path))


@pytest.fixture(scope="module")
def fm():
    return 40.0 * S.receive(S.program(17), SECONDS * RATE, RATE, carrier_hz=OFF, seed=1)


def chan(seed, fm=None, tones=(), sigma=3.0, fm_gain=1.0):
    g = np.random.default_rng(seed)
    n = SECONDS * RATE
    x = sigma * (g.standard_normal(n) + 1j * g.standard_normal(n))
    if fm is not None:
        x = x + fm_gain * fm
    t = np.arange(n) / RATE
    for f, a in tones:
        x = x + a * np.exp(2j * np.pi * f * t)
    return S.to_u8(x, scale=1.0)


def write_run(raw_root, rid, p, cid, iq, block=None, cfg_over=None, finalize=True, simulated=True, live=None,
              cap_over=None, prechecks=None):
    """A capture directory in the deltabox-dual-iq/1 + manifest layout written by cli_dual / provenance.Run."""
    d = os.path.join(raw_root, rid)
    os.makedirs(d)
    cap = {k: v for k, v in p["capture"].items() if not k.startswith("_")}
    block = block or PR.experiment_block(p, cid, SETUP, "fixture", "S1", cid)
    inputs = p["configurations"][cid]["inputs"]
    streams = []
    for lb in ("ref", "surv"):
        raw = iq[lb]
        raw.tofile(os.path.join(d, f"iq_{lb}.u8"))
        ends = np.arange(cap["buf_len"], len(raw) + 1, cap["buf_len"])
        rows = DF.buffer_table(ends, ends / 2 / RATE + 0.01, 0.0)
        DF.write_buffer_csv(os.path.join(d, f"buffers_{lb}.csv"), rows)
        sha = DF.sha256_file(os.path.join(d, f"iq_{lb}.u8"))
        streams.append({"label": lb, "function": PR.FUNCTION[lb], "role": cap[f"{lb}_role"], "usb_port_path": f"PORT-{lb}",
                        "input": inputs[lb], "device_info": {"serial": "00000001", "tuner": "R820T"},
                        "configured": {"gain_tenth_db": cap[f"{lb}_gain"]}, "tuner_agc": "off (manual gain mode)",
                        "rtl_agc": "off", "precheck": (prechecks or {}).get(lb) or
                        {"health": "TERMINATED_OK" if inputs[lb] == "terminator" else "STATION_OK"},
                        "sample_rate": RATE, "center_freq_hz": cap["freq"], "station_hz": cap["station_hz"],
                        "station_offset_hz": OFF, "buf_len": cap["buf_len"], "buf_num": cap["buf_num"],
                        "cancel_call_s": SECONDS + 0.02,
                        "recording": {"mode": "stream", "status": "complete", "sha256_streamed": sha,
                                      "bytes_written": int(len(raw))}})
    DF.write_capture_json(os.path.join(d, "capture.json"),
                          {"run_id": rid, "started_wall": "2026-10-21T10:00:00", "recording_status": "complete",
                           "early_stop": None, "warmup": {"ok": True}, "first_callback_skew_ms": 1.0,
                           "control_experiment": block, "streams": streams, **(cap_over or {})})
    json.dump(live or {"summary": {"blocks": 0, "valid_blocks": 0},
                       "events": [{"type": "acquisition_failed"}] * 5}, open(os.path.join(d, "live_sync.json"), "w"))
    open(os.path.join(d, "live_sync_rows.jsonl"), "w").close()
    cfg = dict(cap, inputs=dict(inputs), control_experiment=block, **(cfg_over or {}))
    man = {"run_id": rid, "kind": "dual_capture", "simulated": simulated, "started": "2026-10-21T10:00:00",
           "code_fingerprint": "fixture", "config": cfg, "files": {}}
    if finalize:
        man["finished"] = "2026-10-21T10:06:00"
        for fn in sorted(os.listdir(d)):
            man["files"][fn] = {"sha256": DF.sha256_file(os.path.join(d, fn)), "bytes": os.path.getsize(os.path.join(d, fn))}
    json.dump(man, open(os.path.join(d, "manifest.json"), "w"), indent=1)
    return d


# spurs of the fixture "hardware": a reference-chain spur, a surveillance-chain spur, a line that needs the reference
# antenna to be connected (T1 only), a line carried by the SURV antenna assembly (T3 surv, T2 ref)
SP_REF, SP_SURV, SP_T1, SP_ASM = (-310_000.0, 1.0), (-150_000.0, 1.0), (-250_000.0, 1.0), (420_000.0, 1.0)


@pytest.fixture(scope="module")
def four(tmp_path_factory, proto, fm):
    raw = str(tmp_path_factory.mktemp("raw"))
    write_run(raw, "20261021_100000_dual_capture_60s_1024000", proto, "T0",
              {"ref": chan(1, tones=[SP_REF]), "surv": chan(2, tones=[SP_SURV])})
    write_run(raw, "20261021_101000_dual_capture_60s_1024000", proto, "T1",
              {"ref": chan(3, fm, [SP_REF]), "surv": chan(4, tones=[SP_SURV, SP_T1])})
    write_run(raw, "20261021_102000_dual_capture_60s_1024000", proto, "T2",
              {"ref": chan(5, fm, [SP_REF, SP_ASM], fm_gain=0.6), "surv": chan(6, fm, [SP_SURV])})
    write_run(raw, "20261021_103000_dual_capture_60s_1024000", proto, "T3",
              {"ref": chan(7, fm, [SP_REF]), "surv": chan(8, fm, [SP_SURV, SP_ASM], fm_gain=0.6)})
    return raw


# ------------------------------------------------------------------ configuration selection and validation
def test_protocol_selection_and_validation(proto):
    real = PR.load_protocol()
    assert len(real["_sha256"]) == 64
    assert PR.select(real, " t1 ")[0] == "T1"
    for bad in ("T4", "", None, "1"):
        with pytest.raises(ValueError):
            PR.select(real, bad)
    bad = copy.deepcopy({k: v for k, v in real.items() if not k.startswith("_")})
    bad["configurations"]["T1"]["connections"]["surv"] = "assembly:SURV"            # contradicts 'terminator'
    with pytest.raises(ValueError):
        PR.validate_protocol(bad)
    bad = copy.deepcopy({k: v for k, v in real.items() if not k.startswith("_")})
    bad["configurations"]["T2"]["connections"]["surv"] = "assembly:SURV"            # same assembly on both receivers
    with pytest.raises(ValueError):
        PR.validate_protocol(bad)
    bad = copy.deepcopy({k: v for k, v in real.items() if not k.startswith("_")})
    bad["configurations"]["T0"]["delay_doppler_analysis"] = True                    # terminated -> classifier: never
    with pytest.raises(ValueError):
        PR.validate_protocol(bad)


def test_capture_settings_match_established_recordings():
    p = PR.load_protocol()
    c = p["capture"]
    assert (c["ref_role"], c["surv_role"], c["ref_gain"], c["surv_gain"]) == ("USB-HUBA-P1", "USB-HUBA-OUTER-P2", 77, 125)
    assert (c["freq"], c["station_hz"], c["rate"], c["seconds"], c["warmup_s"]) == (99_800_000, 100_000_000, 1_024_000, 60.0, 300.0)
    assert c["live_monitor"] and c["record"] == "stream"
    for cid in PR.CONFIG_IDS:
        ns = PR.capture_namespace(p, cid, {"config_id": cid}, "DRV")
        defaults = PR.dual_capture_defaults()
        assert set(defaults) - {"cmd"} <= set(vars(ns))                               # every dual-capture option set
        assert ns.inputs == p["configurations"][cid]["inputs"] and ns.tools == "DRV"
        assert (ns.ref_gain, ns.surv_gain, ns.ref_role, ns.surv_role) == (77, 125, "USB-HUBA-P1", "USB-HUBA-OUTER-P2")
        assert ns.expect_sha256 == cli_dual.OSMOCOM_SHA256 and ns.seconds == 60.0 and ns.warmup_s == 300.0
    assert PR.capture_namespace(p, "T0", {}, "DRV", warmup_s=0).warmup_s == 0.0


# ------------------------------------------------------------------ physical receiver-role mapping
def test_connection_tables_swap_assemblies_only():
    p = PR.load_protocol()
    tab = {cid: {r["label"]: r for r in PR.connection_table(p, cid, SETUP)} for cid in PR.CONFIG_IDS}
    for cid in PR.CONFIG_IDS:                          # USB roles and gains never change with the configuration
        assert tab[cid]["ref"]["usb_role"] == "USB-HUBA-P1" and tab[cid]["surv"]["usb_role"] == "USB-HUBA-OUTER-P2"
        assert tab[cid]["ref"]["gain_db"] == 7.7 and tab[cid]["surv"]["gain_db"] == 12.5
    assert tab["T3"]["ref"]["item"] == "assembly:REF" and tab["T3"]["surv"]["item"] == "assembly:SURV"
    assert tab["T2"]["ref"]["item"] == "assembly:SURV" and tab["T2"]["surv"]["item"] == "assembly:REF"
    assert tab["T1"]["ref"]["item"] == "assembly:REF" and tab["T1"]["surv"]["item"] == "terminator:2"
    assert {tab["T0"]["ref"]["item"], tab["T0"]["surv"]["item"]} == {"terminator:1", "terminator:2"}
    assert "dipole B" in tab["T2"]["ref"]["connect"] and "roof west" in tab["T2"]["ref"]["connect"]
    txt = PR.format_connections(p, "T1", SETUP)
    assert "TERM-2" in txt and "Not connected: the SURV antenna assembly" in txt


def test_setup_completeness_and_entry(tmp_path):
    assert PR.missing_setup(SETUP) == []
    partial = copy.deepcopy(SETUP)
    partial["assemblies"]["SURV"]["position"] = " "
    assert len(PR.missing_setup(partial)) == 1 and len(PR.missing_setup(None)) == len(PR.SETUP_FIELDS)
    answers = iter([f"v{i}" for i in range(len(PR.SETUP_FIELDS))] + ["site x"])
    s = PR.ask_setup(lambda q: next(answers), lambda *a: None)
    assert PR.missing_setup(s) == [] and s["site"] == "site x"
    w = PR.write_setup(s, str(tmp_path / "setup.json"))
    assert w["revision"] == 1 and PR.load_setup(str(tmp_path / "setup.json"))["assemblies"]["REF"]["antenna"] == "v0"


# ------------------------------------------------------------------ operator confirmation, workflow, metadata
def _setup_file(tmp_path):
    path = str(tmp_path / "setup.json")
    PR.write_setup(SETUP, path)
    return path


def _answers(*xs):
    it = iter(xs)
    return lambda q: next(it)


def test_confirmation_rules():
    assert WF.confirm("T1", lambda q: "t1 ")
    for typed in ("T0", "", "yes", "T1x"):
        assert not WF.confirm("T1", lambda q, t=typed: t)

    def eof(q):
        raise EOFError

    def intr(q):
        raise KeyboardInterrupt
    assert not WF.confirm("T1", eof) and not WF.confirm("T1", intr)


def test_run_never_captures_without_confirmation(tmp_path, proto):
    calls = []
    rc = WF.run(proto, "T1", ask=_answers("T3"), out=lambda *a: None, capture_fn=calls.append,
                preflight_fn=lambda *a: [("x", True, "")], setup_path=_setup_file(tmp_path), raw_root=str(tmp_path))
    assert rc == 2 and calls == []


def test_run_stops_on_failed_preflight(tmp_path, proto):
    calls, msgs = [], []
    rc = WF.run(proto, "T0", ask=_answers("T0", ""), out=msgs.append, capture_fn=calls.append,
                preflight_fn=lambda *a: [("receivers connected", False, "RX missing")], setup_path=_setup_file(tmp_path),
                raw_root=str(tmp_path))
    assert rc == 1 and calls == [] and any("PREFLIGHT FAILED" in m for m in msgs)


def test_run_records_metadata_and_validates(tmp_path, proto):
    raw = str(tmp_path / "raw")
    os.makedirs(raw)
    msgs, seen = [], []

    def fake_capture(ns):                              # stands in for cli_dual.cmd_dual_capture
        seen.append(ns)
        ns._run_id = "20261021_110000_dual_capture_60s_1024000"
        ns._run_dir = write_run(raw, ns._run_id, proto, "T0", {"ref": chan(11), "surv": chan(12)},
                                block=ns.control_experiment)
    rc = WF.run(proto, "T0", ask=_answers("T0", "terminators hand-tight"), out=msgs.append, capture_fn=fake_capture,
                preflight_fn=lambda *a: [("x", True, "")], setup_path=_setup_file(tmp_path), raw_root=raw)
    assert rc == 0 and len(seen) == 1
    b = seen[0].control_experiment
    assert b["protocol_sha256"] == proto["_sha256"] and b["config_id"] == "T0" and b["inputs"] == {"ref": "terminator", "surv": "terminator"}
    assert b["operator_notes"] == "terminators hand-tight" and b["operator_confirmation"]["typed"] == "T0"
    assert b["connections"]["surv"]["item"] == "terminator:2" and "TERM-2" in b["connections"]["surv"]["description"]
    assert b["setup"]["assemblies"]["REF"]["cable"] == "RG58 5 m #1" and b["connections"]["ref"]["receiver_label"] == "SDR-A"
    assert any("T0 CAPTURE COMPLETE" in m for m in msgs) and any("Remaining configurations: T1, T2, T3" in m for m in msgs)
    man = json.load(open(os.path.join(raw, seen[0]._run_id, "manifest.json")))
    assert man["config"]["control_experiment"]["config_id"] == "T0" and "iq_ref.u8" in man["files"]


def test_run_interrupted_is_safe(tmp_path, proto):
    msgs = []

    def interrupted(ns):
        ns._run_id = "20261021_120000_dual_capture_60s_1024000"
        raise KeyboardInterrupt
    rc = WF.run(proto, "T3", ask=_answers("T3", ""), out=msgs.append, capture_fn=interrupted,
                preflight_fn=lambda *a: [("x", True, "")], setup_path=_setup_file(tmp_path), raw_root=str(tmp_path))
    assert rc == 130 and any("INTERRUPTED" in m and "unfinalized" in m for m in msgs)

    def failed(ns):
        raise SystemExit("pre-capture health check failed; nothing streamed.")
    rc = WF.run(proto, "T3", ask=_answers("T3", ""), out=msgs.append, capture_fn=failed,
                preflight_fn=lambda *a: [("x", True, "")], setup_path=_setup_file(tmp_path), raw_root=str(tmp_path))
    assert rc == 1 and any("CAPTURE FAILED" in m for m in msgs)


def test_warmup_cancels_streams_on_ctrl_c(monkeypatch):
    """cli_dual.warm_up: a KeyboardInterrupt while streaming still cancels and joins both streams."""
    from deltabox.streaming import stream as STM
    events = []

    class FakeStream:
        def __init__(self, dev, **kw):
            self.dev = dev
            self._thread = type("T", (), {"is_alive": staticmethod(lambda: True)})()
            self.overflow = False

        def start(self, wait_first=True):
            events.append(("start", self.dev.name))

        def stop(self):
            events.append(("stop", self.dev.name))
    lib = argparse.Namespace(rtlsdr_cancel_async=lambda h: events.append(("cancel", h)))
    devs = {lb: argparse.Namespace(name=lb, h=lb) for lb in ("ref", "surv")}
    monkeypatch.setattr(STM, "AsyncStream", FakeStream)

    def ctrl_c(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli_dual.time, "sleep", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        cli_dual.warm_up(lib, devs, None, 300.0, RATE, 16384, 32)
    assert {("cancel", "ref"), ("cancel", "surv"), ("stop", "ref"), ("stop", "surv")} <= set(events)


# ------------------------------------------------------------------ raw IQ integrity, corrupt / missing files
def test_gate_valid_terminated_capture(tmp_path, proto):
    rid = "20261021_130000_dual_capture_60s_1024000"
    write_run(str(tmp_path), rid, proto, "T0", {"ref": chan(21), "surv": chan(22)})
    g = AN.gate(proto, rid, "T0", str(tmp_path))
    assert g["status"] == "VALID", g["reasons"]          # no station on terminated inputs is not a failure
    assert g["verification"]["surv"]["sha256_matches_manifest"] and g["verification"]["surv"]["sha256_matches_streamed"]
    s = AN.sync_metrics(os.path.join(str(tmp_path), rid), "T0", proto)
    assert s["valid_blocks"] == 0 and "as expected" in s["reading"] and "not an instrument failure" in s["reading"]


@pytest.mark.parametrize("damage, expect", [
    ("flip_iq", "SHA-256 or size differs"), ("truncate_iq", "SHA-256 or size differs"),
    ("delete_iq", "iq_surv.u8 missing"), ("corrupt_capture", "capture.json unreadable"),
    ("unfinalized", "not finalized"), ("gain_changed", "surv_gain"), ("inputs_changed", "inputs"),
    ("pinned", "pinned at the ADC floor"), ("protocol_changed", "protocol file changed"),
    ("sync_rows_changed", "live_sync_rows.jsonl")])
def test_gate_rejects_damaged_or_mismatched(tmp_path, proto, damage, expect):
    rid = "20261021_140000_dual_capture_60s_1024000"
    surv = chan(32)
    cid = "T0"
    if damage == "pinned":                             # antenna-connected chain: the ADC floor still gates (T3)
        surv, cid = np.tile(np.array([127, 128], np.uint8), SECONDS * RATE), "T3"
    over = {"surv_gain": 166} if damage == "gain_changed" else None
    block = None
    if damage == "protocol_changed":
        block = PR.experiment_block(proto, "T0", SETUP)
        block["protocol_sha256"] = "0" * 64
    d = write_run(str(tmp_path), rid, proto, cid, {"ref": chan(31), "surv": surv}, block=block, cfg_over=over,
                  finalize=damage != "unfinalized")
    if damage == "flip_iq":
        with open(os.path.join(d, "iq_surv.u8"), "r+b") as f:
            f.seek(1000)
            b = f.read(1)
            f.seek(1000)
            f.write(bytes([b[0] ^ 1]))
    elif damage == "truncate_iq":
        with open(os.path.join(d, "iq_surv.u8"), "r+b") as f:
            f.truncate(2 * RATE * SECONDS - 16384)
    elif damage == "delete_iq":
        os.remove(os.path.join(d, "iq_surv.u8"))
    elif damage == "corrupt_capture":
        open(os.path.join(d, "capture.json"), "w").write("{not json")
    elif damage == "inputs_changed":
        c = json.load(open(os.path.join(d, "capture.json")))
        c["streams"][1]["input"] = "antenna"
        json.dump(c, open(os.path.join(d, "capture.json"), "w"))
    elif damage == "sync_rows_changed":
        open(os.path.join(d, "live_sync_rows.jsonl"), "w").write('{"k": 0}\n')
    g = AN.gate(proto, rid, cid, str(tmp_path))
    assert g["status"] == "INVALID" and any(expect in r for r in g["reasons"]), g["reasons"]


def test_primary_is_first_valid_capture(tmp_path, proto):
    raw = str(tmp_path)
    write_run(raw, "20261021_150000_dual_capture_60s_1024000", proto, "T0", {"ref": chan(41), "surv": chan(42)},
              finalize=False)
    write_run(raw, "20261021_151000_dual_capture_60s_1024000", proto, "T0", {"ref": chan(43), "surv": chan(44)})
    write_run(raw, "20261021_152000_dual_capture_60s_1024000", proto, "T0", {"ref": chan(45), "surv": chan(46)})
    found = AN.discover(proto, raw)
    gates = {x["run_id"]: AN.gate(proto, x["run_id"], x["config_id"], raw, x["manifest"]) for x in found}
    prim = AN.select_primary(found, gates)
    assert prim == {"T0": "20261021_151000_dual_capture_60s_1024000"}
    assert [gates[x["run_id"]]["role"] for x in found] == ["excluded", "primary", "repeat"]


# ------------------------------------------------------------------ receiver-null spectral statistics
def test_no_false_lines_in_noise_and_tone_measured(proto):
    prm = proto["analysis"]
    for seed in range(3):
        raw = chan(100 + seed, sigma=2.0)
        res = R.analyse_channel(raw, RATE, OFF, prm, antenna=False)
        assert res["lines"] == [], res["lines"]
        assert not res["b26"]["detected"]
        expect = 10 * np.log10(2 * 2.0 ** 2 / RATE / R.FULL_SCALE)        # white noise density, dBFS/Hz
        assert abs(res["noise_floor_dbfs_hz"] - expect) < 0.5
    a = 0.5                                                              # tone power 0.25 LSB^2
    raw = chan(200, sigma=2.0, tones=[(-123_456.0, a), (OFF + 26_500.0, a)])
    res = R.analyse_channel(raw, RATE, OFF, prm, antenna=False)
    ln = R.match(-123_456.0, res["lines"], 500)
    assert ln is not None and ln["recurrent"] and ln["persistence"] == 1.0
    assert abs(ln["power_dbfs"] - 10 * np.log10(a ** 2 / R.FULL_SCALE)) < 1.6      # Hann scalloping <= 1.4 dB
    assert res["b26"]["detected"] and len(res["b26_lines"]) == 1
    assert res["b26"]["excess_density_dbfs_hz"] > res["b26"]["neighbour_dbfs_hz"] - 20


def test_pilot_sideline_is_broadcast_prediction():
    assert R.pilot_sideline(OFF + 19_000 + 200, OFF) == 1 and R.pilot_sideline(OFF - 38_000, OFF) == -2
    assert R.pilot_sideline(OFF + 300, OFF) == 0                         # the carrier itself
    assert R.pilot_sideline(OFF + 26_500, OFF) is None and R.pilot_sideline(OFF + 6 * 19_000, OFF) is None


def test_channel_extraction_gain_links_scales():
    assert abs(AN.channel_gain_db()) < 0.5


# ------------------------------------------------------------------ predeclared comparisons
def test_full_analysis_on_fixture_and_reproducible(four, proto, tmp_path):
    out1, r1 = AN.analyse(proto, raw_root=four, out_root=str(tmp_path), figures=True, stamp="a")
    out2, r2 = AN.analyse(proto, raw_root=four, out_root=str(tmp_path), figures=False, stamp="b")
    with pytest.raises(FileExistsError):                                 # an earlier analysis is never overwritten
        AN.analyse(proto, raw_root=four, out_root=str(tmp_path), figures=False, stamp="a")
    j1 = json.load(open(os.path.join(out1, "control_analysis.json")))
    j2 = json.load(open(os.path.join(out2, "control_analysis.json")))
    j1.pop("generated"), j2.pop("generated")
    assert j1 == j2
    assert r1["data_kind"] == "synthetic" and r1["status"] == "ALL FOUR CONFIGURATIONS ANALYSED"
    assert r1["delay_doppler"] == {}                                     # never on fixtures; never on T0/T1
    rep = open(os.path.join(out1, "control_report.md"), encoding="utf-8").read()
    assert "SYNTHETIC TEST FIXTURE" in rep and "Nothing in this report is a passive-radar detection" in rep
    assert all(os.path.isfile(os.path.join(out1, fn)) for fn in ("fig_spectra_ref.png", "fig_spectra_surv.png", "fig_b26_zoom.png"))
    A = r1["comparisons"]["A"]
    lab = {(it["chain"], round(it["f_hz"] / 1e3)): it["label"] for it in A["items"]}
    assert lab[("surv", -150)] == "RECEIVER_SYSTEM" and lab[("ref", -310)] == "RECEIVER_SYSTEM"
    assert lab[("surv", -250)] == "NEEDS_REFERENCE_ANTENNA_CONNECTED"
    assert all(v["leakage"] == "NO_LEAKAGE_ABOVE_THRESHOLD" and v["termination"] == "TERMINATION_CONSISTENT"
               for v in r1["termination"].values())
    C = {(it["t3_chain"], round(it["f_hz"] / 1e3)): it["label"] for it in r1["comparisons"]["C"]["lines"]}
    assert C[("ref", -310)] == "FOLLOWS_RECEIVER_CHAIN" and C[("surv", -150)] == "FOLLOWS_RECEIVER_CHAIN"
    assert C[("surv", 420)] == "FOLLOWS_ANTENNA_ASSEMBLY"
    assert r1["comparisons"]["B"]["outcome"] == "UNASSESSABLE"            # needs the 003B pipeline on T3
    assert r1["comparisons"]["D"]["outcome"] == "PENDING"


def test_analysis_without_captures_reports_pending(tmp_path, proto):
    out, r = AN.analyse(proto, raw_root=str(tmp_path / "none"), out_root=str(tmp_path), stamp="x")
    assert r["status"] == "003C PREPARED - AWAITING HARDWARE CAPTURES" and r["missing"] == list(PR.CONFIG_IDS)
    assert all(c["outcome"] == "PENDING" for c in r["comparisons"].values())


def _dd(n, with_b26, dens=-80.0, ref_n=0, s_ul=-90.0, r_ul=-95.0, ref_dens=-85.0):
    """Pooled 003B per-CPI summaries as delay_doppler() produces them (SYNTHETIC numbers)."""
    ch = lambda hit, d, ul: {"feature": hit, "labels": [], "stat_db": 3.0 if hit else 0.5, "threshold_db": 2.5,
                             "excess_density_dbfs_hz": d if hit else None, "upper_limit_density_dbfs_hz": ul}
    return {"runs": ["R"], "per_cpi": [{"assessable": True, "suppression_db": 26.0, "distinct": 0, "control_exceedances": 0,
                                        "unrelated_ref": None, "b26_feature": i < with_b26,
                                        "b26_excess_density_dbfs_hz": dens if i < with_b26 else None,
                                        "b26_chain": {"surv": ch(i < with_b26, dens, s_ul), "ref": ch(i < ref_n, ref_dens, r_ul)}}
                                       for i in range(n)],
            "mirror_null": {"cpis_with_mirror_distinct": 0, "mirror_distinct": 0}}


def _per_t1(detected, density, upper):
    return {"T1": {"channels": {"surv": {"b26": {"excess_db": 2.0 if detected else 0.1, "threshold_db": 1.0,
                                                  "detected": detected, "excess_density_dbfs_hz": density,
                                                  "upper_limit_density_dbfs_hz": upper}, "b26_lines": []}}},
            "T3": {}}


@pytest.mark.parametrize("detected, density, upper, n_b26, expect", [
    (True, -82.0, -90.0, 15, "PRESENT_WITHOUT_SURVEILLANCE_ANTENNA"),
    (False, None, -95.0, 15, "NEEDS_SURVEILLANCE_ANTENNA_INPUT"),
    (False, None, -84.0, 15, "UNRESOLVED"),                  # terminated limit too high to exclude the T3 level
    (True, -95.0, -99.0, 15, "UNRESOLVED"),                  # present, but far too weak to account for T3
    (True, -82.0, -90.0, 3, "NOT_REPRODUCED_IN_T3")])
def test_comparison_B_rules(detected, density, upper, n_b26, expect, proto):
    r = AN.compare_B(_per_t1(detected, density, upper), {"T3": _dd(28, n_b26, dens=-80.0)}, {}, proto["analysis"])
    assert r["outcome"] == expect
    if expect == "NEEDS_SURVEILLANCE_ANTENNA_INPUT":
        assert "does NOT identify an external transmitter" in r["reading"]
    few = AN.compare_B(_per_t1(True, -82.0, -90.0), {"T3": _dd(9, 9)}, {}, proto["analysis"])
    assert few["outcome"] == "INSUFFICIENT_CPIS"
    ex = AN.compare_B(_per_t1(True, -82.0, -90.0), {"T3": _dd(28, 15)}, {"T1/surv": {"termination": "TERMINATION_SUSPECT"}},
                      proto["analysis"])
    assert ex["outcome"] == "EXCLUDED"


def test_comparison_C_b26_rules(four, proto):
    per, arrays = {}, {}
    for cid, rid in (("T2", "20261021_102000_dual_capture_60s_1024000"), ("T3", "20261021_103000_dual_capture_60s_1024000")):
        per[cid], arrays[cid] = AN.analyse_capture(proto, rid, cid, four)
    t3 = _dd(28, 20, dens=-80.0)                      # B26 in T3 surveillance residual only
    C = lambda t2: AN.compare_C(per, arrays, {"T3": t3, "T2": t2}, proto["analysis"])["b26"]["outcome"]
    # an assembly-borne B26 would reach the reference chain at -80 + 7.7 - 12.5 = -84.8 dBFS/Hz
    assert C(_dd(28, 20, r_ul=-95.0)) == "FOLLOWS_RECEIVER_CHAIN"
    assert C(_dd(28, 20, r_ul=-86.0)) == "INSUFFICIENT_SENSITIVITY"          # reference limit too close to -84.8
    assert C(_dd(28, 0, ref_n=20, s_ul=-90.0)) == "FOLLOWS_ANTENNA_ASSEMBLY"
    assert C(_dd(28, 0, ref_n=20, s_ul=-70.0)) == "INSUFFICIENT_SENSITIVITY"  # surveillance limit too high to call absent
    assert C(_dd(28, 20, ref_n=20)) == "PRESENT_IN_BOTH"
    assert C(_dd(28, 0, s_ul=-90.0, r_ul=-95.0)) == "NOT_REPEATED"
    assert C(_dd(6, 6)) == "INSUFFICIENT_CPIS"
    t3_both = _dd(28, 20, ref_n=20)
    assert AN.compare_C(per, arrays, {"T3": t3_both, "T2": t3}, proto["analysis"])["b26"]["outcome"] == "PRESENT_IN_BOTH_IN_T3"


def test_comparison_D_consistency():
    hist = {"run_id": "H", "cpis": 174, "suppression_db": list(np.linspace(22, 29, 174)), "cpis_with_distinct": 10,
            "cpis_with_control_exceed": 20, "cpis_with_b26": 101, "mirror_cpis": 174, "cpis_with_mirror_distinct": 4}
    same = AN.compare_D({"T3": _dd(28, 16)}, hist)
    assert same["outcome"] == "COMPLETED" and [r["result"] for r in same["rows"]] == ["CONSISTENT"] * 5
    dd = _dd(28, 1)
    for x in dd["per_cpi"]:
        x["suppression_db"] = 15.0
    diff = AN.compare_D({"T3": dd}, hist)
    res = {r["metric"]: r["result"] for r in diff["rows"]}
    assert res["suppression (broadcast model), median dB"] == "DIFFERENT"
    assert res["assessable CPIs with the B26 band feature"] == "DIFFERENT"
    assert AN.compare_D({}, hist)["outcome"] == "PENDING"
    assert AN.compare_D({"T3": _dd(6, 3)}, hist)["outcome"] == "INSUFFICIENT_CPIS"


def test_pooling_keeps_every_valid_capture():
    a, b = _dd(4, 2), _dd(7, 1)
    a["run_id"], b["run_id"] = "R1", "R2"
    a["mirror_null"] = {"cpis": 4, "cpis_with_mirror_distinct": 1}
    b["mirror_null"] = {"cpis": 7, "cpis_with_mirror_distinct": 0}
    pl = AN.pool([a, None, b])
    s = AN.dd_summary(pl)
    assert pl["runs"] == ["R1", "R2"] and s["cpis"] == 11 and s["cpis_with_b26"] == 3
    assert pl["mirror_null"] == {"cpis": 11, "cpis_with_mirror_distinct": 1} and AN.pool([None]) is None


# ------------------------------------------------------------------ insufficient CPI coverage (analysis 1.1)
def _row(k, ok):
    return {"k": k, "p": 1000 + 25_600 * k, "valid": ok, "status": "confident" if ok else "unresolved",
            "state": "tracking" if ok else "measurement_failed"}


def _gate(accepted, invalid, longest, rid="R"):
    return {"run_id": rid, "valid_cpis": accepted, "rejected": {"invalid_block": invalid} if invalid else {},
            "verified": {"live_sync_rows.jsonl": True}, "per_cpi": [], "mirror_null": None,
            "reading": "NO_ACCEPTED_CPI: no synchronised 2 s CPI passed the 003B validity gate" if not accepted else None,
            "cpi_gate": {"candidate_positions": accepted + invalid, "accepted": accepted,
                         "rejected_by_reason": {"invalid_block": invalid} if invalid else {},
                         "required_consecutive_blocks": 80, "cpi_blocks": 40, "guard_blocks": 20, "grid_hop_blocks": 40,
                         "longest_valid_run_blocks": longest}}


def test_longest_valid_run_counts_contiguous_valid_blocks():
    ok = [True] * 5 + [False] + [True] * 52 + [False, False] + [True] * 3
    rows = [_row(k, v) for k, v in enumerate(ok)]
    assert AN.longest_valid_run(rows) == 52
    assert AN.longest_valid_run(rows[::-1]) == 52                       # order of the rows file does not matter
    gap = [_row(k, True) for k in range(10)] + [_row(k, True) for k in range(15, 30)]   # skipped blocks 10-14
    assert AN.longest_valid_run(gap) == 15
    assert AN.longest_valid_run([]) == 0
    weak = [dict(_row(k, True), status="weak") if k == 3 else _row(k, True) for k in range(8)]
    assert AN.longest_valid_run(weak) == 4                              # valid flag alone is not enough (block_ok)


def test_pool_keeps_cpi_gate_accounting():
    pl = AN.pool([_gate(0, 28, 107, "T2a"), None, _gate(0, 28, 52, "T2b")])
    assert pl["valid_cpis"] == 0 and pl["per_cpi"] == []
    assert pl["rejected"] == {"invalid_block": 56}
    assert set(pl["cpi_gate"]) == {"T2a", "T2b"} and pl["cpi_gate"]["T2b"]["longest_valid_run_blocks"] == 52
    s = AN.dd_summary(pl)
    assert s["cpis"] == 0 and s["assessable"] == 0 and s["b26_chain"]["surv"]["fraction"] is None
    assert AN.dd_summary(None) is None                                  # pipeline not run: no summary at all


def test_zero_cpis_is_insufficient_cpis_not_unassessable(four, proto):
    """The 003C T2/T3 situation: valid captures, 003B pipeline run, no CPI passes the gate -> protocol v2 requires
    INSUFFICIENT_CPIS (repeat), never UNASSESSABLE / PENDING, and the follow-up must say so."""
    per, arrays = {}, {}
    for cid, rid in (("T2", "20261021_102000_dual_capture_60s_1024000"), ("T3", "20261021_103000_dual_capture_60s_1024000")):
        per[cid], arrays[cid] = AN.analyse_capture(proto, rid, cid, four)
    per["T1"] = _per_t1(False, None, -111.7)["T1"]
    dd = {"T2": AN.pool([_gate(0, 28, 107, "T2run")]), "T3": AN.pool([_gate(0, 28, 52, "T3run")])}
    hist = {"run_id": "H", "cpis": 174, "suppression_db": [25.0] * 174, "cpis_with_distinct": 10,
            "cpis_with_control_exceed": 7, "cpis_with_b26": 104, "mirror_cpis": 174, "cpis_with_mirror_distinct": 4}
    B = AN.compare_B(per, dd, {}, proto["analysis"])
    C = AN.compare_C(per, arrays, dd, proto["analysis"])["b26"]
    D = AN.compare_D(dd, hist, proto["analysis"]["delay_doppler"]["min_assessable_cpis"])
    assert B["outcome"] == C["outcome"] == D["outcome"] == "INSUFFICIENT_CPIS"
    assert B["repeat"] == ["T3"] and D["repeat"] == ["T3"] and sorted(C["repeat"]) == ["T2", "T3"]
    ev = " ".join(B["evidence"])
    assert "T3 has 0 assessable 2 s CPIs (< 10)" in ev and "invalid_block 28" in ev
    assert "longest valid stretch 52 blocks, 80 consecutive valid blocks required" in ev
    fu = AN.follow_ups({"A": {"outcome": "COMPLETED"}, "B": B, "C": {"b26": C}, "D": D})
    assert any("repeat T3" in x and "B, C (B26), D" in x for x in fu)
    assert any("repeat T2" in x and "C (B26)" in x for x in fu)
    assert not any("No rule-driven follow-up" in x for x in fu)


@pytest.mark.parametrize("n_assessable, n_cpis, expect", [(0, 0, "INSUFFICIENT_CPIS"), (0, 12, "INSUFFICIENT_CPIS"),
                                                          (9, 12, "INSUFFICIENT_CPIS"), (10, 12, "COMPLETED")])
def test_insufficient_threshold_counts_assessable_cpis(n_assessable, n_cpis, expect):
    """Boundary: the protocol counts ASSESSABLE CPIs (003B quality gate), pooled; exactly 10 is enough."""
    hist = {"run_id": "H", "cpis": 174, "suppression_db": list(np.linspace(22, 29, 174)), "cpis_with_distinct": 10,
            "cpis_with_control_exceed": 20, "cpis_with_b26": 101, "mirror_cpis": 174, "cpis_with_mirror_distinct": 4}
    dd = _dd(n_cpis, 0)
    for i, x in enumerate(dd["per_cpi"]):
        x["assessable"] = i < n_assessable
    assert AN.compare_D({"T3": dd}, hist)["outcome"] == expect


def test_pipeline_not_run_stays_unassessable_and_missing_stays_pending(proto):
    per = dict(_per_t1(False, None, -111.7), T3={"x": 1})
    assert AN.compare_B(per, {}, {}, proto["analysis"])["outcome"] == "UNASSESSABLE"
    assert AN.compare_B({"T1": per["T1"]}, {}, {}, proto["analysis"])["outcome"] == "PENDING"
    assert AN.compare_D({}, {"run_id": "H"})["outcome"] == "PENDING"


def test_delay_doppler_reports_gate_accounting(monkeypatch, proto):
    from deltabox.analysis import broadcast_003b as B3
    rows = [_row(k, k % 10 != 9) for k in range(400)]                  # one failed block every 0.5 s
    monkeypatch.setattr(B3, "verify_all", lambda rids: {r: {"verified": {"iq_ref.u8": True}} for r in rids})
    monkeypatch.setattr(B3, "_run", lambda rid: {"rows": rows, "events": []})
    out = AN.delay_doppler(proto, "RUN")
    g = out["cpi_gate"]
    assert out["valid_cpis"] == 0 and out["reading"].startswith("NO_ACCEPTED_CPI: no synchronised 2 s CPI")
    assert g["accepted"] == 0 and g["rejected_by_reason"] == {"invalid_block": g["candidate_positions"]}         and g["candidate_positions"] > 0
    assert g["longest_valid_run_blocks"] == 9 and g["required_consecutive_blocks"] == 80


def test_report_shows_gate_table_and_insufficient(four, proto, tmp_path):
    out, r = AN.analyse(proto, raw_root=four, out_root=str(tmp_path), figures=False, stamp="z")
    dd = {"T2": AN.pool([_gate(0, 28, 107, "T2run")]), "T3": AN.pool([_gate(0, 28, 52, "T3run")])}
    r["delay_doppler"] = {c: dict(v, summary=AN.dd_summary(v)) for c, v in dd.items()}
    r["comparisons"]["B"] = AN.compare_B(r["per_capture"], dd, r["termination"], proto["analysis"])
    r["comparisons"]["D"] = AN.compare_D(dd, {"run_id": "H", "cpis": 1, "suppression_db": [1.0]})
    r["follow_ups"] = AN.follow_ups(r["comparisons"])
    from deltabox.analysis import control_003c_report as REP
    path = os.path.join(out, "check.md")
    REP.write_report(path, r, [])
    rep = open(path, encoding="utf-8").read()
    assert "**B: INSUFFICIENT_CPIS**" in rep and "**D: INSUFFICIENT_CPIS**" in rep
    assert "| T3 | `T3run` | 28 | 0 | invalid_block 28 | 52 | 80 (40 CPI + 2 x 20 guard) |" in rep
    assert "Longest valid stretch" in rep and "repeat T3 under protocol v2" in rep


def test_terminated_input_never_classified(proto):
    for cid in ("T0", "T1"):
        assert not proto["configurations"][cid]["delay_doppler_analysis"]
        assert not proto["configurations"][cid]["sync_expected"]
    assert all(proto["configurations"][c]["delay_doppler_analysis"] for c in ("T2", "T3"))


def test_live_monitor_on_terminated_noise_does_not_lock():
    """The live synchroniser (kept on in every configuration) fails acquisition cleanly on noise and keeps up."""
    from deltabox.dsp.live import LiveSync
    n = 2 * RATE
    pair = {"ref": chan(301)[:2 * n], "surv": chan(302)[:2 * n]}
    ls = LiveSync(RATE, OFF, diagnostics=False)
    got = {"ref": 0, "surv": 0}
    while min(got.values()) < n:
        for lb in got:
            got[lb] = min(n, got[lb] + 51_200)
        ls.poll(pair, dict(got))
    while ls.poll(pair, dict(got)):
        pass
    sm = ls.summary()
    assert sm["valid_blocks"] == 0 and any(e["type"] == "acquisition_failed" for e in ls.cs.events)




# ------------------------------------------------------------------ Task 003C-A: terminated-input low level (protocol /2)
V1_SHA256 = "316ef00186178263802b456a925991aedf6fc354271ebb3ae3cd9a011175a920"
OBSERVED_T0 = {"ref": (0.478, 99.41, 4), "surv": (0.480, 99.41, 4)}   # rms, mid %, unique: failed T0 attempt 20261021_000001


@pytest.fixture(scope="module")
def proto_v1(tmp_path_factory):
    p = json.load(open(PR.PROTOCOL_V1))
    p["control_gate"]["min_duration_s"] = 2.5
    p["analysis"]["persistence_block_s"] = 1.0
    path = tmp_path_factory.mktemp("proto1") / "protocol.json"
    path.write_text(json.dumps(p))
    return PR.load_protocol(str(path))


def floor_iq(seed, n=SECONDS * RATE, tail=0.005):
    """A terminated input at the protocol gains: ~99 % of bytes 127/128, a few 126/129 (RMS ~0.5 LSB, 4 values)."""
    g = np.random.default_rng(seed)
    return g.choice(np.array([126, 127, 128, 129], np.uint8), size=2 * n, p=[tail, 0.5 - tail, 0.5 - tail, tail])


CONF_OK = {"set_freq_rc": 0, "center_freq": 99_800_000, "actual_rate": RATE, "gain_tenth_db": 77,
           "tune_pll_not_locked": False}


def decide(snap, input_kind, policy, conf=None, gain_now=77, freq_now=99_800_000, nbytes=None):
    """cli_dual's pre-check path on a snapshot (no hardware): snapshot_health -> precheck_decision."""
    st, car, pinned, station = cli_dual.snapshot_health(snap, RATE, OFF)
    return cli_dual.precheck_decision(dict(CONF_OK, **(conf or {})), st, station, pinned, RATE, 99_800_000, 77,
                                      gain_now, freq_now, input_kind, policy,
                                      len(snap) if nbytes is None else nbytes, cli_dual.PRECHECK_BYTES), pinned


SNAP_N = cli_dual.PRECHECK_BYTES // 2


def test_protocol_v1_kept_and_v2_is_a_new_revision():
    v1, v2 = PR.load_protocol(PR.PROTOCOL_V1), PR.load_protocol()
    assert v1["_sha256"] == V1_SHA256 and v1["protocol_id"] == "deltabox.003c.control/1"
    assert v2["protocol_id"] == "deltabox.003c.control/2" and v2["_sha256"] != V1_SHA256
    assert v2["supersedes"]["sha256"] == V1_SHA256 and v2["supersedes"]["protocol_id"] == v1["protocol_id"]
    for k in ("capture", "configurations", "selection", "analysis", "comparisons", "exploratory", "never"):
        assert v2[k] == v1[k], k                                         # only the gate changed
    g1, g2 = dict(v1["control_gate"]), dict(v2["control_gate"])
    assert "terminated_input_low_level" not in g1
    g2.pop("terminated_input_low_level"), g1.pop("_rules"), g2.pop("_rules")
    assert g1 == g2
    bad = copy.deepcopy({k: v for k, v in v2.items() if not k.startswith("_")})
    del bad["control_gate"]["terminated_input_low_level"]["min_unique_values"]
    with pytest.raises(ValueError):
        PR.validate_protocol(bad)


def test_low_input_policy_strictly_per_receiver_and_configuration(proto_v1):
    p = PR.load_protocol()
    got = {cid: {lb: PR.low_input_policy(p, cid, lb) is not None for lb in PR.LABELS} for cid in PR.CONFIG_IDS}
    assert got == {"T0": {"ref": True, "surv": True}, "T1": {"ref": False, "surv": True},
                   "T2": {"ref": False, "surv": False}, "T3": {"ref": False, "surv": False}}
    assert all(PR.low_input_policy(proto_v1, c, lb) is None for c in PR.CONFIG_IDS for lb in PR.LABELS)
    for cid in PR.CONFIG_IDS:
        ns = PR.capture_namespace(p, cid, PR.experiment_block(p, cid, SETUP), "DRV")
        assert {lb: v is not None for lb, v in ns.low_input_policy.items()} == got[cid]
        assert ns.control_experiment["low_input_exception"] == got[cid]
        assert ns.control_experiment["protocol_id"] == "deltabox.003c.control/2"
    pol = PR.low_input_policy(p, "T0", "ref")
    assert pol["classification"] == "EXPECTED_LOW_INPUT_LEVEL" and pol["protocol_id"] == "deltabox.003c.control/2"


def test_plain_dual_capture_has_no_low_input_policy():
    d = PR.dual_capture_defaults()
    assert "low_input_policy" not in d and "inputs" not in d                  # ordinary captures: /1 rules only


def test_precheck_t0_both_terminated_low_rms_passes_with_recorded_exception():
    p = PR.load_protocol()
    for k, lb in enumerate(("ref", "surv")):
        snap = floor_iq(50 + k, n=SNAP_N)
        (ok, label, exc), pinned = decide(snap, "terminator", PR.low_input_policy(p, "T0", lb))
        st = cli_dual.snapshot_health(snap, RATE, OFF)[0]
        rms, mid, uniq = OBSERVED_T0[lb]
        assert pinned and st["unique_values"] == uniq and abs(st["rms"] - rms) < 0.1 and st["pct_iq_both_127_128"] > 90
        assert ok and label == "TERMINATED_EXPECTED_LOW_INPUT_LEVEL"
        assert exc["applied"] and exc["classification"] == "EXPECTED_LOW_INPUT_LEVEL" and exc["failed_conditions"] == []
        assert exc["adc_floor_rule"]["pinned"] is True and exc["adc_floor_rule"]["rms"] == st["rms"]   # kept, not reset
        assert exc["deaf_state_excluded"] is False and exc["healthy_antenna_signal"] is False
        assert exc["signal_class"] == "EXPECTED_EXPERIMENTAL_CONDITION" and label not in ("STATION_OK", "PASS")
        assert set(exc["conditions"]) == {"unique_values", "clip_frac", "mean_i", "mean_q", "snapshot_bytes"}


def test_precheck_v1_behaviour_reproduced_without_policy():
    """No policy (protocol /1, plain dual-capture): a terminated receiver at the ADC floor still fails (2026-10-21)."""
    (ok, label, exc), pinned = decide(floor_iq(60, n=SNAP_N), "terminator", None)
    assert pinned and not ok and label == "ADC_FLOOR" and exc is None


def test_precheck_t1_reference_antenna_and_terminated_surveillance(fm):
    p = PR.load_protocol()
    (ok, label, exc), pinned = decide(chan(61, fm)[:cli_dual.PRECHECK_BYTES], "antenna",
                                      PR.low_input_policy(p, "T1", "ref"))
    assert ok and label == "STATION_OK" and exc is None and not pinned
    (ok, label, exc), _ = decide(floor_iq(62, n=SNAP_N), "terminator", PR.low_input_policy(p, "T1", "surv"))
    assert ok and label == "TERMINATED_EXPECTED_LOW_INPUT_LEVEL" and exc["applied"]


def test_precheck_t1_reference_unexpectedly_low_fails():
    p = PR.load_protocol()
    pol = PR.low_input_policy(p, "T1", "ref")
    assert pol is None
    (ok, label, exc), pinned = decide(floor_iq(63, n=SNAP_N), "antenna", pol)
    assert pinned and not ok and label == "ADC_FLOOR" and exc is None
    (ok, label, _), pinned = decide(chan(64, sigma=3.0)[:cli_dual.PRECHECK_BYTES], "antenna", pol)  # no station
    assert not pinned and not ok and label == "STATION_WEAK_OR_ABSENT"


@pytest.mark.parametrize("cid", ["T2", "T3"])
@pytest.mark.parametrize("lb", ["ref", "surv"])
def test_precheck_t2_t3_low_input_still_enforced(cid, lb):
    p = PR.load_protocol()
    assert PR.low_input_policy(p, cid, lb) is None
    (ok, label, exc), pinned = decide(floor_iq(65, n=SNAP_N), "antenna", None)
    assert pinned and not ok and label == "ADC_FLOOR" and exc is None
    # even a policy handed in by mistake never applies to a receiver declared 'antenna'
    (ok, _, exc), _ = decide(floor_iq(65, n=SNAP_N), "antenna", PR.low_input_policy(p, "T0", lb))
    assert not ok and exc is None


def _clipped(seed):
    a = floor_iq(seed, n=SNAP_N)
    a[::500] = 0                                           # 0.2 % of the bytes at the ADC rail
    return a


@pytest.mark.parametrize("make, nbytes, failed", [
    (lambda: _clipped(70), None, "clip_frac"),
    (lambda: np.full(cli_dual.PRECHECK_BYTES, 127, np.uint8), None, "unique_values"),        # stuck output
    (lambda: floor_iq(72, n=SNAP_N // 2), None, "snapshot_bytes"),                           # short read
    (lambda: floor_iq(73, n=SNAP_N), 0, "snapshot_bytes"),                                    # nothing read
])
def test_precheck_terminated_invalid_samples_fail(make, nbytes, failed):
    p = PR.load_protocol()
    (ok, label, exc), pinned = decide(make(), "terminator", PR.low_input_policy(p, "T0", "surv"), nbytes=nbytes)
    assert not ok and not exc["applied"] and not exc["sample_validity_ok"] and failed in exc["failed_conditions"]
    assert exc["adc_floor_rule"]["pinned"] is pinned       # ADC-floor result kept as measured
    # rail values lift the RMS off the floor: such a snapshot is not 'pinned' but is still refused
    assert label == ("TERMINATED_ADC_FLOOR_INVALID" if pinned else "TERMINATED_SAMPLES_INVALID")
    (ok_v1, _, exc_v1), _ = decide(make(), "terminator", None, nbytes=nbytes)
    assert exc_v1 is None                                  # protocol /1 path unchanged (no validity record)


def test_low_input_conditions_mean_off_midscale():
    p = PR.load_protocol()
    pol = PR.low_input_policy(p, "T0", "surv")
    st = cli_dual.snapshot_health(floor_iq(71, n=SNAP_N) - np.uint8(3), RATE, OFF)[0]
    c = cli_dual.low_input_conditions(st, cli_dual.PRECHECK_BYTES, cli_dual.PRECHECK_BYTES, pol)
    assert not c["mean_i"]["ok"] and not c["mean_q"]["ok"] and c["unique_values"]["ok"]


@pytest.mark.parametrize("conf, gain_now, freq_now", [
    ({"tune_pll_not_locked": True}, 77, 99_800_000), ({"actual_rate": 2_048_000}, 77, 99_800_000),
    ({"set_freq_rc": -1}, 77, 99_800_000), ({"gain_tenth_db": 125}, 77, 99_800_000),
    ({}, 125, 99_800_000), ({}, 77, 100_000_000), ({"center_freq": 100_000_000}, 77, 99_800_000)])
def test_precheck_hardware_and_settings_failures_not_excused(conf, gain_now, freq_now):
    p = PR.load_protocol()
    (ok, label, exc), _ = decide(floor_iq(80, n=SNAP_N), "terminator", PR.low_input_policy(p, "T0", "ref"),
                                 conf=conf, gain_now=gain_now, freq_now=freq_now)
    assert exc["applied"] and not ok                      # samples acceptable, settings are not: still FAIL


# ---- post-capture control gate under protocol /2
def test_gate_t0_both_terminated_at_floor_valid_and_labelled(tmp_path, proto):
    rid = "20261021_230000_dual_capture_60s_1024000"
    write_run(str(tmp_path), rid, proto, "T0", {"ref": floor_iq(90), "surv": floor_iq(91)})
    g = AN.gate(proto, rid, "T0", str(tmp_path))
    assert g["status"] == "VALID", g["reasons"]
    for lb in ("ref", "surv"):
        v = g["verification"][lb]
        assert v["pinned_segments"] == SECONDS and v["rms_max"] < 0.75             # original ADC metrics preserved
        assert v["signal_class"] == "EXPECTED_LOW_INPUT_LEVEL"
        li = v["low_input"]
        assert li["exception_applied"] and li["pinned_segments"] == SECONDS and li["invalid_segments"] == []
        assert li["deaf_state_excluded"] is False and li["healthy_antenna_signal"] is False
        assert li["protocol_id"] == "deltabox.003c.control/2"
        assert any(w.startswith(f"{lb}: {SECONDS} of {SECONDS} segment(s) at the ADC floor: EXPECTED_LOW_INPUT_LEVEL")
                   for w in g["warnings"])


def test_gate_t0_under_v1_still_invalid(tmp_path, proto_v1):
    rid = "20261021_230500_dual_capture_60s_1024000"
    write_run(str(tmp_path), rid, proto_v1, "T0", {"ref": floor_iq(92), "surv": floor_iq(93)})
    g = AN.gate(proto_v1, rid, "T0", str(tmp_path))
    assert g["status"] == "INVALID" and sum("pinned at the ADC floor" in r for r in g["reasons"]) == 2
    assert g["verification"]["ref"]["low_input"] is None


def test_gate_t1_reference_antenna_surveillance_terminated(tmp_path, proto, fm):
    raw = str(tmp_path)
    write_run(raw, "20261021_231000_dual_capture_60s_1024000", proto, "T1", {"ref": chan(94, fm), "surv": floor_iq(95)})
    g = AN.gate(proto, "20261021_231000_dual_capture_60s_1024000", "T1", raw)
    assert g["status"] == "VALID", g["reasons"]
    assert g["verification"]["ref"]["signal_class"] == "ANTENNA_SIGNAL" and g["verification"]["ref"]["low_input"] is None
    assert g["verification"]["surv"]["signal_class"] == "EXPECTED_LOW_INPUT_LEVEL"
    write_run(raw, "20261021_231500_dual_capture_60s_1024000", proto, "T1", {"ref": floor_iq(96), "surv": floor_iq(97)})
    g = AN.gate(proto, "20261021_231500_dual_capture_60s_1024000", "T1", raw)
    assert g["status"] == "INVALID"
    assert any(r.startswith("ref:") and "pinned at the ADC floor" in r for r in g["reasons"])
    assert not any(r.startswith("surv:") for r in g["reasons"])


@pytest.mark.parametrize("cid", ["T2", "T3"])
@pytest.mark.parametrize("lb", ["ref", "surv"])
def test_gate_t2_t3_low_input_still_invalid(tmp_path, proto, fm, cid, lb):
    iq = {"ref": chan(98, fm), "surv": chan(99, fm)}
    iq[lb] = floor_iq(100)
    rid = "20261021_232000_dual_capture_60s_1024000"
    write_run(str(tmp_path), rid, proto, cid, iq)
    g = AN.gate(proto, rid, cid, str(tmp_path))
    assert g["status"] == "INVALID"
    assert any(r.startswith(f"{lb}:") and "pinned at the ADC floor" in r for r in g["reasons"])
    assert all(v["low_input"] is None and v["signal_class"] == "ANTENNA_SIGNAL" for v in g["verification"].values())


def _segment_bad(kind):
    a = floor_iq(110)
    seg = 2 * RATE                                          # the second 1 s segment is damaged
    if kind == "clip":
        a[seg:2 * seg:200] = 255
    elif kind == "stuck":
        a[seg:2 * seg] = 127
    elif kind == "offset":
        a[seg:2 * seg] = a[seg:2 * seg] - np.uint8(5)
    return a


@pytest.mark.parametrize("kind, failed", [("clip", "clip_frac"), ("stuck", "unique_values"), ("offset", "mean_i")])
def test_gate_terminated_invalid_samples_invalid(tmp_path, proto, kind, failed):
    rid = "20261021_233000_dual_capture_60s_1024000"
    write_run(str(tmp_path), rid, proto, "T0", {"ref": floor_iq(111), "surv": _segment_bad(kind)})
    g = AN.gate(proto, rid, "T0", str(tmp_path))
    assert g["status"] == "INVALID"
    assert any(r.startswith("surv:") and "sample validity" in r and failed in r for r in g["reasons"]), g["reasons"]
    li = g["verification"]["surv"]["low_input"]
    assert [b["segment"] for b in li["invalid_segments"]] == [1] and failed in li["invalid_segments"][0]["failed"]
    assert not li["exception_applied"]
    assert g["verification"]["ref"]["low_input"]["exception_applied"]           # per receiver


@pytest.mark.parametrize("damage, expect", [
    ("early_stop", "stopped early"), ("incomplete", "recording incomplete"), ("flip_iq", "SHA-256 or size differs"),
    ("short", "recorded <"), ("unfinalized", "not finalized"), ("aborted", "capture aborted")])
def test_gate_terminated_stream_and_integrity_failures_not_excused(tmp_path, proto, damage, expect):
    rid = "20261021_234000_dual_capture_60s_1024000"
    cap = ({"early_stop": ["surv"], "early_stop_reason": "stream_ended:surv(dev_lost)"} if damage == "early_stop" else
           {"recording_status": "incomplete"} if damage == "incomplete" else None)
    n = 2 * RATE if damage == "short" else SECONDS * RATE                      # 2 s < min_duration_s (2.5 s)
    d = write_run(str(tmp_path), rid, proto, "T0", {"ref": floor_iq(120, n=n), "surv": floor_iq(121, n=n)},
                  cap_over=cap, finalize=damage != "unfinalized")
    if damage == "flip_iq":
        with open(os.path.join(d, "iq_ref.u8"), "r+b") as f:
            f.seek(4000)
            b = f.read(1)
            f.seek(4000)
            f.write(bytes([b[0] ^ 1]))
    elif damage == "aborted":
        man = json.load(open(os.path.join(d, "manifest.json")))
        man["aborted"] = "pre-capture health check failed"
        json.dump(man, open(os.path.join(d, "manifest.json"), "w"))
    g = AN.gate(proto, rid, "T0", str(tmp_path))
    assert g["status"] == "INVALID" and any(expect in r for r in g["reasons"]), g["reasons"]


def test_workflow_t0_at_floor_completes_with_metadata(tmp_path, proto):
    raw = str(tmp_path / "raw")
    os.makedirs(raw)
    msgs, seen = [], []
    pre = {"health": "TERMINATED_EXPECTED_LOW_INPUT_LEVEL", "pinned": True, "rms": 0.48,
           "terminated_input_exception": {"applied": True, "classification": "EXPECTED_LOW_INPUT_LEVEL"}}

    def fake_capture(ns):                              # stands in for cli_dual.cmd_dual_capture
        seen.append(ns)
        ns._run_id = "20261021_235000_dual_capture_60s_1024000"
        ns._run_dir = write_run(raw, ns._run_id, proto, "T0", {"ref": floor_iq(130), "surv": floor_iq(131)},
                                block=ns.control_experiment, prechecks={"ref": pre, "surv": pre})
    rc = WF.run(proto, "T0", ask=_answers("T0", ""), out=msgs.append, capture_fn=fake_capture,
                preflight_fn=lambda *a: [("x", True, "")], setup_path=_setup_file(tmp_path), raw_root=raw)
    assert rc == 0 and any("T0 CAPTURE COMPLETE" in m and "EXPECTED_LOW_INPUT_LEVEL" in m for m in msgs), msgs
    ns = seen[0]
    assert set(ns.low_input_policy) == {"ref", "surv"} and all(ns.low_input_policy.values())
    g = AN.gate(proto, ns._run_id, "T0", raw)
    assert g["verification"]["ref"]["precheck_low_input_exception"]["applied"]
    out, res = AN.analyse(proto, raw_root=raw, out_root=str(tmp_path / "out"), figures=False, stamp="t0")
    assert res["primary"] == {"T0": ns._run_id}
    rep = open(os.path.join(out, "control_report.md"), encoding="utf-8").read()
    assert "Terminated-input low-level rule (protocol revision 2)" in rep and "EXPECTED_LOW_INPUT_LEVEL" in rep


def test_precheck_terminated_above_floor_still_ok_and_validated():
    p = PR.load_protocol()
    (ok, label, exc), pinned = decide(chan(140, sigma=3.0)[:cli_dual.PRECHECK_BYTES], "terminator",
                                      PR.low_input_policy(p, "T0", "ref"))
    assert not pinned and ok and label == "TERMINATED_OK"
    assert exc["sample_validity_ok"] and not exc["applied"] and exc["classification"] is None
