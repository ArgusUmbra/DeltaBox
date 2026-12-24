"""Phase 008C: Baseline Environment Scan v1.  SIMULATED data only: a synthetic recording in the real
deltabox-dual-iq/1 format with simulated receiver-health metadata, written to pytest's tmp_path (never to results/).
The per-CPI stage is replaced by a deterministic simulated fixture except in the frozen-chain equivalence test, which
runs the real frozen chain on a synthetic scene."""
import copy
import json
import os
import stat
import subprocess
import sys

import numpy as np
import pytest

from deltabox.bes import canon, measure as MS, scan as SC, setup as SU, store
from deltabox.capture import dualfile as DF
from deltabox.dsp import fmsim as S
from deltabox.dsp import rem as M

RAW_FS = 1_024_000
BUF = 16384
PORTS = {"ref": "SIM#USB(1)#USB(1)", "surv": "SIM#USB(1)#USB(2)"}
ROLES = {"ref": "SIM-HUB-P1", "surv": "SIM-HUB-P2"}


_IQ = {}


def _iq(seconds, seed):
    """Synthetic FM station at +200 kHz as raw u8 IQ (generated once per session: the generator is slow)."""
    if (seconds, seed) not in _IQ:
        n = int(seconds * RAW_FS) // BUF * BUF
        _IQ[(seconds, seed)] = S.to_u8(S.receive(S.program(3), n, RAW_FS, carrier_hz=200_000, snr_db=30, seed=seed),
                                       dc=(0.3, -0.2))
    return _IQ[(seconds, seed)]


def make_run(raw_root, rid="20990101_000000_dual_capture_6s_1024000", seconds=6.0, gains=(77, 125), drop_precheck=False,
             ports=PORTS):
    """Synthetic dual capture with the metadata fields the recorder writes, plus frozen-monitor-like sync rows."""
    run = os.path.join(raw_root, rid)
    os.makedirs(run)
    streams, files = [], {}
    for (lb, seed), g in zip((("ref", 1), ("surv", 2)), gains):
        u = _iq(seconds, seed)
        u.tofile(os.path.join(run, f"iq_{lb}.u8"))
        nb = len(u) // BUF
        b = np.arange(1, nb + 1) * BUF
        DF.write_buffer_csv(os.path.join(run, f"buffers_{lb}.csv"), DF.buffer_table(b, 0.01 + b / 2 / RAW_FS, 0.0))
        st = {"label": lb, "function": "reference" if lb == "ref" else "surveillance", "role": ROLES[lb],
              "device_index": 0 if lb == "surv" else 1, "usb_port_path": ports[lb], "input": "antenna",
              "device_info": {"manufacturer": "Realtek", "product": "RTL2838UHIDIR", "serial": "00000001",
                              "tuner": "R820T", "rtl_xtal_hz": 28_800_000, "freq_correction_ppm": 0},
              "configured": {"actual_rate": RAW_FS, "set_freq_rc": 0, "center_freq": 99_800_000, "gain_tenth_db": g,
                             "tune_pll_not_locked": False},
              "requested_gain_tenth_db": g, "tuner_agc": "off (manual gain mode)", "rtl_agc": "off",
              "setup_warnings": [], "precheck": {"ok": True, "health": "STATION_OK", "pinned": False, "clip_frac": 0.0,
                                                 "carrier_db": 30.0, "after_warmup": True,
                                                 "gain_readback_tenth_db": g, "freq_readback_hz": 99_800_000},
              "sample_rate": RAW_FS, "center_freq_hz": 99_800_000, "station_hz": 100_000_000,
              "station_offset_hz": 200_000, "buf_len": BUF, "buf_num": 32, "cancel_call_s": 0.01 + seconds,
              "read_async_rc": 0, "ram_overflow": False,
              "recording": {"status": "complete", "rejected_bytes": 0, "unwritten_bytes": 0, "counters_agree": True}}
        if drop_precheck:
            st.pop("precheck")
        streams.append(st)
    nblk = int(seconds / 0.05) - 2
    g = np.random.default_rng(0)
    rows = []
    for k in range(nblk):
        dh, e, ph = 2000.0 + 0.001 * k, 0.004 * g.standard_normal(), 0.004 * g.standard_normal()
        rows.append({"k": k, "p": 1000 + 25_600 * k, "t_s": 0.5 + 0.05 * k, "D_hat": dh, "D_meas": dh + e, "innov": e,
                     "phase_resid": ph, "Phi_meas": 0.3 * k + ph, "cfo_hat": 1.0, "valid": True, "status": "confident",
                     "state": "tracking", "p2f_db": 30.0, "pred_abs": 0.998, "oracle_abs": 0.998})
    with open(os.path.join(run, "live_sync_rows.jsonl"), "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    live = {"config": {"rate": RAW_FS, "offset_hz": 200_000, "block_s": 0.05}, "events": [],
            "summary": {"blocks": nblk, "valid_blocks": nblk, "monitor_data_gaps": 0, "gap_raw_samples": 0,
                        "skipped_blocks": 0, "buffer_dropped_protected": {"ref": 0, "surv": 0}}}
    with open(os.path.join(run, "live_sync.json"), "w") as f:
        json.dump(live, f)
    meta = {"run_id": rid, "started_wall": "2099-01-01T00:00:00.000", "stopped_s": seconds, "recording_status": "complete",
            "first_callback_skew_ms": 1.0, "timing_caveat": "simulated", "warmup": {"ok": True},
            "live_monitor": {"process": {"producer_dropped_bytes": {"ref": 0, "surv": 0}}}, "streams": streams}
    DF.write_capture_json(os.path.join(run, "capture.json"), meta)
    for fn in sorted(os.listdir(run)):
        files[fn] = {"sha256": DF.sha256_file(os.path.join(run, fn)), "bytes": os.path.getsize(os.path.join(run, fn))}
    man = {"run_id": rid, "kind": "dual_capture_simulated", "simulated": True, "code_fingerprint": "sim",
           "dll": {"sha256": "simulated"}, "recording_status": "complete", "files": files,
           "streams": {lb: {"stop_reason": None} for lb in ("ref", "surv")}}
    with open(os.path.join(run, "manifest.json"), "w") as f:
        json.dump(man, f)
    return rid


def setup_rec(**over):
    rec = {"schema": SU.SCHEMA, "hub_id": "SIM-HUB", "antenna_placement_id": "SIM-PLACEMENT-1",
           "receiver_placement_id": "SIM-RX-PLACEMENT-1", "sweep_config_id": "SIM-FIXED-99800000",
           "antenna_separation_declared": "NOT-DECLARED",
           "receivers": {lb: {"role": ROLES[lb], "usb_port_path": PORTS[lb], "dongle_label": f"SIM-SDR-{lb}",
                              "antenna_id": f"SIM-ANT-{lb}", "cable_id": f"SIM-CABLE-{lb}"} for lb in ("ref", "surv")}}
    rec.update(over)
    return rec


def fake_cpi(shift=0.0, n=70, assessable=True):
    """Simulated per-CPI fixture: deterministic REM-like records (stands in for the 15 s/CPI frozen chain)."""
    def fn(run_dir, starts, z_map, fp_hash, workers):
        recs, bs = [], []
        for i in range(n):
            meas = {m: round(-40.0 + shift + 0.1 * ((i * 7) % 11), 3) for m in M.BASELINE_METRICS}
            recs.append({"schema": M.SCHEMA, "fingerprint": fp_hash,
                         "interval": {"run_id": os.path.basename(run_dir), "stream_time_s": [2.0 * i, 2.0 * i + 2.0],
                                      "blocks": [40 * i, 40 * i + 39], "sync_mode": "smooth", "started_wall": None},
                         "quality": {"assessable": assessable, "reasons": [] if assessable else ["simulated"]},
                         "measured": meas, "modeled": {}, "hypothetical": {}, "baseline": None})
            bs.append([1e-8, 2e-8, 1e-8])
        return recs, bs, [-1, 0, 1]
    return fn


@pytest.fixture
def env(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    rid = make_run(str(raw))
    return {"raw": str(raw), "rid": rid, "bes": str(tmp_path / "bes"), "tmp": tmp_path}


def do_scan(env, rec=None, rid=None, bes=None, cpi=None):
    return SC.scan(rid or env["rid"], rec or setup_rec(), raw_root=env["raw"], bes_root=bes or env["bes"],
                   cpi_fn=cpi or fake_cpi())


# ===================================================================== setup record
def test_setup_validation_refuses_coordinates_unknown_fields_and_gaps():
    from deltabox.research import xdop_v02_capture as XC                   # copies must equal the 005B gate's rule
    assert (SU.COORD_RE.pattern, SU.IDENT_RE.pattern) == (XC.COORD_RE.pattern, XC.IDENT_RE.pattern)
    assert SU.validate(setup_rec()) == []
    bad = setup_rec(antenna_placement_id="0.00000 0.00000")               # synthetic coordinate-shaped value
    assert any("coordinate" in p for p in SU.validate(bad))
    assert any("antenna_placement_id" in p for p in SU.validate(setup_rec(antenna_placement_id="0.00000, 0.00000")))
    assert any("unexpected field" in p for p in SU.validate(setup_rec(gps="x")))
    r = setup_rec()
    r["receivers"]["surv"]["antenna_id"] = None
    assert any("antenna_id missing" in p for p in SU.validate(r))
    with pytest.raises(SC.ScanError):
        SC.scan("x", bad, raw_root=".", bes_root=".")


# ===================================================================== determinism, repeat behaviour
def test_deterministic_snapshot_from_a_fixed_recording(env):
    s1, i1 = do_scan(env, bes=os.path.join(env["tmp"], "bes_a"))
    s2, i2 = do_scan(env, bes=os.path.join(env["tmp"], "bes_b"))
    assert s1["bes_id"] == s2["bes_id"] and i1["event"] == i2["event"] == "CREATED"
    for n in store.FILES + ("SHA256SUMS.txt",):
        a = open(os.path.join(i1["dir"], n), "rb").read()
        assert a == open(os.path.join(i2["dir"], n), "rb").read(), n


def test_repeated_scan_is_recorded_as_reproduced_and_never_rewritten(env):
    s1, i1 = do_scan(env)
    before = {n: open(os.path.join(i1["dir"], n), "rb").read() for n in store.FILES}
    s2, i2 = do_scan(env)
    assert i2["event"] == "REPRODUCED" and s2["bes_id"] == s1["bes_id"]
    assert {n: open(os.path.join(i1["dir"], n), "rb").read() for n in store.FILES} == before
    reg = store.read_registry(env["bes"])
    assert [e["event"] for e in reg] == ["CREATED", "REPRODUCED"]
    assert store.verify_registry(env["bes"])["ok"]


# ===================================================================== configuration changes
def test_receiver_or_placement_change_requires_a_new_baseline(env):
    s1, _ = do_scan(env)
    s2, _ = do_scan(env, rec=setup_rec(antenna_placement_id="SIM-PLACEMENT-2"))
    assert s1["fingerprint"]["hash"] != s2["fingerprint"]["hash"] and s1["bes_id"] != s2["bes_id"]
    assert s2["comparison"]["status"] == "NO_PRIOR_BES_WITH_THIS_FINGERPRINT"      # never compared across a change
    rid2 = make_run(env["raw"], rid="20990102_000000_dual_capture_6s_1024000", gains=(77, 166))
    s3, _ = do_scan(env, rid=rid2)
    assert s3["fingerprint"]["hash"] != s1["fingerprint"]["hash"]                  # gain change
    bl = M.Baseline(s1["fingerprint"]["hash"])
    with pytest.raises(ValueError, match="recalibration required"):
        bl.add({"fingerprint": s3["fingerprint"]["hash"], "quality": {"assessable": True}})
    s4, _ = do_scan(env, rec=setup_rec(sweep_config_id="SIM-FIXED-OTHER"))
    assert s4["fingerprint"]["hash"] != s1["fingerprint"]["hash"]                  # sweep configuration change


def test_setup_not_matching_the_recording_is_not_fit(env):
    r = setup_rec()
    r["receivers"]["surv"]["usb_port_path"] = "SIM#USB(9)"
    s, _ = do_scan(env, rec=r)
    assert s["checks"]["setup_matches_recording"] is False and s["verdict"] == "NOT_FIT"


def test_antenna_separation_is_never_inferred_from_usb_identity(env):
    rid2 = make_run(env["raw"], rid="20990103_000000_dual_capture_6s_1024000",
                    ports={"ref": "SIM#USB(3)", "surv": "SIM#USB(4)"})
    r = setup_rec()
    r["receivers"]["ref"]["usb_port_path"], r["receivers"]["surv"]["usb_port_path"] = "SIM#USB(3)", "SIM#USB(4)"
    s1, _ = do_scan(env)
    s2, _ = do_scan(env, rec=r, rid=rid2)
    for s in (s1, s2):
        assert s["setup"]["record"]["antenna_separation_declared"] == "NOT-DECLARED"
        assert s["fingerprint"]["fields"]["antenna_setup"]["antenna_separation_declared"] == "NOT-DECLARED"
        assert "never inferred" in s["setup"]["antenna_separation"]
    assert s1["fingerprint"]["fields"]["antenna_setup"] == s2["fingerprint"]["fields"]["antenna_setup"]
    assert s1["fingerprint"]["fields"]["receivers"] != s2["fingerprint"]["fields"]["receivers"]


# ===================================================================== missing metrics, unavailable hardware
def test_missing_metrics_are_marked_unavailable_and_never_pass(env):
    rid2 = make_run(env["raw"], rid="20990104_000000_dual_capture_6s_1024000", drop_precheck=True)
    s, _ = do_scan(env, rid=rid2)
    rx = s["quality"]["receivers"]["ref"]
    assert rx["center_frequency"]["readback"]["status"] == MS.UNAVAILABLE
    assert rx["gain_tenth_db"]["readback"]["status"] == MS.UNAVAILABLE
    assert s["checks"]["frequency_readback_matches"] is None and s["checks"]["gain_readback_matches"] is None
    assert s["verdict"] == "NOT_FIT"
    assert any("unavailable: frequency_readback_matches" in r for r in s["verdict_reasons"])
    assert any("usb_transfer_errors" in x for x in s["uncertainty_and_limitations"]["unavailable_metrics"])
    assert s["measured"]["spectral_line_count"]["status"] == MS.UNAVAILABLE


def test_insufficient_baseline_is_reported_not_filled(env):
    s, _ = do_scan(env, cpi=fake_cpi(n=20))
    assert s["baseline"] is None and s["baseline_status"] == "INSUFFICIENT_BASELINE"
    assert s["verdict"] == "NOT_FIT" and s["baseline_not_ready_reasons"]


def test_scan_never_loads_the_receiver_driver_or_retunes(env, tmp_path):
    script = tmp_path / "probe.py"
    script.write_text(
        "import json, sys\n"
        f"sys.path[:0] = [{os.path.join(os.path.dirname(__file__))!r}]\n"
        "import test_bes_v1 as T\n"
        "from deltabox.bes import scan as SC\n"
        "if __name__ == '__main__':\n"
        f"    SC.scan({env['rid']!r}, T.setup_rec(), raw_root={env['raw']!r}, bes_root={str(tmp_path / 'b')!r},"
        " cpi_fn=T.fake_cpi())\n"
        "    print(json.dumps(sorted(m for m in sys.modules if m.startswith('deltabox.devices') or m == 'ctypes')))\n")
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    r = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=os.path.join(root, "src")), timeout=600)
    assert r.returncode == 0, r.stderr
    mods = json.loads(r.stdout.strip().splitlines()[-1])
    assert not [m for m in mods if m.startswith("deltabox.devices")]
    pkg = os.path.join(root, "src", "deltabox")
    for sub in ("bes", "cab"):
        for fn in os.listdir(os.path.join(pkg, sub)):
            if fn.endswith(".py"):
                src = open(os.path.join(pkg, sub, fn), encoding="utf-8").read()
                for forbidden in ("deltabox.devices", "from ..devices", "import rtlsdr", "set_center_freq",
                                  "set_sample_rate", "set_tuner_gain", "RealHardware", "read_async("):
                    assert forbidden not in src, (sub, fn, forbidden)


# ===================================================================== immutability and hashes
def test_snapshot_records_are_immutable(env):
    s, info = do_scan(env)
    p = os.path.join(info["dir"], "bes_snapshot.json")
    assert not os.stat(p).st_mode & stat.S_IWRITE
    with pytest.raises(PermissionError):
        open(p, "ab")
    loaded = store.load(env["bes"], s["bes_id"])
    with pytest.raises(TypeError):
        loaded["verdict"] = "FIT"
    with pytest.raises(TypeError):
        loaded["baseline"]["metrics"]["coherence_db"]["median"] = 0.0
    with pytest.raises(store.Immutable):
        store.write(env["bes"], s["bes_id"], b"{}", b"", "x", {})


def test_hash_verification_passes_and_detects_tampering(env):
    s, info = do_scan(env)
    assert store.verify(env["bes"], s["bes_id"])["ok"]
    p = os.path.join(info["dir"], "rem_records.jsonl")
    os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
    with open(p, "ab") as f:
        f.write(b"{}\n")
    r = store.verify(env["bes"], s["bes_id"])
    assert not r["ok"] and any("rem_records.jsonl" in x for x in r["problems"])
    s2, _ = do_scan(env, rec=setup_rec(antenna_placement_id="SIM-PLACEMENT-2"))
    reg = store.registry_path(env["bes"])
    lines = open(reg, encoding="utf-8").read().splitlines()
    open(reg, "w", encoding="utf-8").write("\n".join([lines[0].replace("CREATED", "CREATEd")] + lines[1:]) + "\n")
    assert any("hash chain broken" in x for x in store.verify(env["bes"], s2["bes_id"])["problems"])
    with pytest.raises(store.Immutable):
        do_scan(env, rec=setup_rec(antenna_placement_id="SIM-PLACEMENT-3"))


def test_registry_entry_must_match_the_snapshot_it_names(env):
    s, _ = do_scan(env)
    reg = store.registry_path(env["bes"])
    e = json.loads(open(reg, encoding="utf-8").read().splitlines()[0])
    e["snapshot_sha256"] = "0" * 64                                          # tail line: the chain alone cannot see it
    open(reg, "w", encoding="utf-8").write(canon.dumps(e) + "\n")
    assert any("registry entry" in x for x in store.verify(env["bes"], s["bes_id"])["problems"])


def test_raw_that_does_not_match_its_manifest_stops_the_scan(env):
    p = os.path.join(env["raw"], env["rid"], "buffers_ref.csv")
    with open(p, "a") as f:
        f.write("\n")
    with pytest.raises(SC.ScanError, match="manifest"):
        do_scan(env)
    assert not os.path.exists(env["bes"])


# ===================================================================== timestamps, sync metadata, verdict rules
def test_timestamps_and_synchronisation_metadata(env):
    s, _ = do_scan(env)
    sess = s["session"]
    assert sess["measurement_start_wall"] == "2099-01-01T00:00:00.000"
    assert sess["measurement_end_wall"] == "2099-01-01T00:00:06.000"
    assert "time zone not recorded" in sess["timebase"]["wall_clock"]
    sy = s["quality"]["sync"]
    assert sy["framework"].startswith("dsp.live.LiveSync")
    assert sy["validity"]["measured_valid_fraction"] == 1.0
    assert sy["clock_drift"]["relative_clock_ppm"] == pytest.approx(0.001 / 0.05 / 512_000 * 1e6, rel=2e-3)
    assert s["quality"]["streams"]["ref"]["integrity"]["sha256_matches_manifest"] is True
    for r in [json.loads(l) for l in open(os.path.join(env["bes"], s["bes_id"], "rem_records.jsonl"))]:
        assert r["interval"]["stream_time_s"][0] < r["interval"]["stream_time_s"][1]


def test_verdict_rules_table():
    rules = SC.load_config()[0]["rules"]
    ok = {"a": True}
    assert SC.evaluate(rules, ok, 0.95, True, 80)[0] == "FIT"
    assert SC.evaluate(rules, ok, 0.70, True, 80)[0] == "FIT_WITH_CAVEATS"
    assert SC.evaluate(rules, ok, 0.95, False, 40)[0] == "FIT_WITH_CAVEATS"
    assert SC.evaluate(rules, ok, 0.95, False, 20)[0] == "NOT_FIT"
    assert SC.evaluate(rules, {"a": False}, 0.99, True, 90)[0] == "NOT_FIT"
    assert SC.evaluate(rules, {"a": None}, 0.99, True, 90)[0] == "NOT_FIT"


def test_drift_against_a_prior_bes_of_the_same_fingerprint_is_advisory(env):
    # Phase 008E policy 1.1 (expected values changed by design): an exceedance is PROVISIONAL, never established
    # drift, never a baseline invalidation or an automatic new-BES recommendation; physical change is UNKNOWN
    s1, _ = do_scan(env)
    rid2 = make_run(env["raw"], rid="20990105_000000_dual_capture_6s_1024000")
    s2, _ = do_scan(env, rid=rid2, cpi=fake_cpi(shift=3.0))
    assert s2["fingerprint"]["hash"] == s1["fingerprint"]["hash"]
    c = s2["comparison"]
    assert c["status"] == "PROVISIONAL_THRESHOLD_EXCEEDED" and c["prior_bes_id"] == s1["bes_id"]
    assert c["threshold_status"] == "PROVISIONAL_NOT_VALIDATED" and c["drift_established"] is False
    assert c["baseline_invalidated"] is False and c["physical_change_status"] == "UNKNOWN"
    assert all(isinstance(c["metrics"][m]["robust_z"], float) for m in c["flags"])   # raw scores preserved
    assert store.verify(env["bes"], s1["bes_id"])["ok"]                    # the prior BES is untouched


# ===================================================================== frozen chain and validation gates
def test_bes_cpi_stage_reproduces_the_frozen_chain_exactly(monkeypatch):
    from deltabox.analysis import broadcast_003b as B3
    from deltabox.dsp import cpi as P
    from deltabox.dsp import discriminate as D
    from deltabox.dsp import sourcesim as SS
    from deltabox.research import xdop_v02_protocol as PR
    c, _ = SS.scene(seed=4, n=int(0.5 * B3.FS), prog_kw=dict(n_tones=32))
    c = dict(c, n0=0, N=len(c["s"]), k0=0, nblk=10, D_first=0.0, D_last=0.0, mode="smooth")
    monkeypatch.setattr(P, "build", lambda *a, **k: c)
    rows = [{"k": k, "pred_abs": 0.99} for k in range(40)]
    run = {"src": {"surv": None, "ref": None}, "rows": rows, "events": [], "run_id": "synthetic", "fs": B3.FS,
           "settings": {"started_wall": None}}
    z = 30.0
    rec, b, taus = MS.cpi_job(0, run=run, z=z, fp_hash="f", T=0.5)
    ex = D.explain(c, B3.FS, B3.CFG)
    q = dict(B3.ref_quality(c), coherence=0.99, valid=True)
    feats, summ = D.classify(ex, z, D.self_ambiguity(c, B3.FS, dtau=48), unassessable=D.assess_quality(ex, q, B3.CFG))
    direct = canon.plain(M.record(ex, dict(summ, _features=feats, _max_neg=D.max_stat(ex, "negative")), None, q,
                                  {"run_id": "synthetic"}, "f"))
    assert rec["modeled"] == direct["modeled"] and rec["measured"] == direct["measured"]
    assert rec["quality"] == direct["quality"]
    assert b == canon.plain(np.asarray(ex["b"], float))
    assert PR.verify_frozen() == []


def test_bes_never_touches_validation_gates_or_registered_records(env):
    from deltabox.research import xdop_v02_analysis as AN
    before = (AN.lockdown(), AN.approval_status())
    do_scan(env)
    assert (AN.lockdown(), AN.approval_status()) == before
    written = sorted(p.relative_to(env["tmp"]).parts[0] for p in env["tmp"].rglob("*") if p.is_file())
    assert set(written) <= {"raw", "bes"}
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for sub in ("bes", "cab"):
        for fn in os.listdir(os.path.join(root, "src", "deltabox", sub)):
            if fn.endswith(".py"):
                src = open(os.path.join(root, "src", "deltabox", sub, fn), encoding="utf-8").read()
                for forbidden in ("stage_validate", "stage_calibrate", "UNSEAL", "unseal", "confirmatory",
                                  "xdop_v02_analysis"):
                    assert forbidden not in src, (sub, fn, forbidden)
