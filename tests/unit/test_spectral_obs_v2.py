"""Phase 009L: spectral_obs_v2 (schema deltabox.sweep.spectral_obs/2) - sample-loss step metadata consistent with
attribution_v2's authoritative rule.  Synthetic simulated runs only (the original test's own helper); v1
(spectral_obs.py, pinned) and attribution_v2.py are unchanged and are run alongside for comparison."""
import importlib.util
import json
import os
import shutil

import numpy as np
import pytest

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import spectral_obs as SO1
from deltabox.sweep import spectral_obs_v2 as SO2

from test_spectral_obs import RATE, _sim_run  # noqa: E402  (the original test module's helper)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GEN = os.path.join(ROOT, "results", "processed", "phase7_task009l_stall_specobs", "part5_specobs", "make_spectral_obs_v2.py")


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    t = tmp_path_factory.mktemp("so2")
    run, att = _sim_run(t, drop={0: [(1.2, 3000)]})
    return run, att, t


def _variant(base, name, delay_s=None, mutate=None):
    run, att, t = base
    c = t / name
    shutil.copytree(run, c / "run")
    if delay_s is not None:
        d0 = json.load(open(os.path.join(att, "attribution_summary.json")))["discontinuities"]["S0"][0]
        tl = c / "run" / "timeline_S0.npz"
        z = dict(np.load(tl))
        i = int(np.argmin(np.abs(z["cb_time"] - d0["t_host_after"])))
        z["cb_time"] = z["cb_time"].copy()
        z["cb_time"][i] = d0["t_host_after"] + delay_s if not callable(delay_s) else delay_s(d0, z, i)
        np.savez(tl, **z)
    AV.analyse(str(c / "run"), str(c / "attr"), None)
    if mutate:
        mutate(c / "attr")
    return str(c / "run"), str(c / "attr"), c


def _both(run, att, c):
    s1, r1 = SO1.process(run, att, str(c / "o1"))
    s2, r2 = SO2.process(run, att, str(c / "o2"))
    ev = [json.loads(x) for x in open(os.path.join(att, "events_v2.jsonl"))]
    return s1, r1, s2, r2, {e["seq"] for e in ev if e["discontinuity"]}


def test_generated_module_equals_its_rederivation():
    spec = importlib.util.spec_from_file_location("gen_so2", GEN)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert open(os.path.join(ROOT, "src", "deltabox", "sweep", "spectral_obs_v2.py"), encoding="utf-8").read() == m.render()


@pytest.mark.parametrize("delay_ms", [0, 1, 2, 3, 5, 8, 12, 20])
def test_flagged_slots_always_list_their_steps_for_any_callback_delay(base, delay_ms):
    run, att, c = _variant(base, f"d{delay_ms}", delay_ms / 1e3)
    s1, r1, s2, r2, flagged = _both(run, att, c)
    assert flagged
    for r in r2:                                                          # v2: consistent by construction, every delay
        if r.get("executed"):
            assert r["sample_loss"]["discontinuity"] == bool(r["sample_loss"]["steps"])
            assert (r["seq"] in flagged) == bool(r["sample_loss"]["steps"])
    acc = s2["step_accounting"]
    assert acc["unattached_steps"] == [] and acc["unique_steps"] == acc["attached_steps"] >= 1
    ids = {st["id"] for r in r2 if r.get("executed") for st in r["sample_loss"]["steps"]}
    assert ids == set(acc["slots_by_step"])                               # no duplicate ids, none omitted
    v1_ok = all(r["sample_loss"]["discontinuity"] and r["sample_loss"]["steps_ms"] for r in r1 if r["seq"] in flagged)
    assert v1_ok == (acc["records_with_v1_v2_step_difference"] == 0)      # v1 fails exactly where the rules differ


def test_rf_measurements_and_quality_states_are_unchanged_from_v1(base):
    run, att, c = _variant(base, "eq", 0.005)
    s1, r1, s2, r2, _ = _both(run, att, c)
    assert len(r1) == len(r2) and s1["quality_counts"] == s2["quality_counts"]
    for a, b in zip(r1, r2):
        assert (a["quality"], a["quality_basis"], a["measurement"], a.get("frequency"), a.get("timing")) == \
               (b["quality"], b["quality_basis"], b["measurement"], b.get("frequency"), b.get("timing"))
        if a.get("executed"):
            assert a["sample_loss"]["discontinuity"] == b["sample_loss"]["discontinuity"]
            assert b["sample_loss"]["steps_ms_v1_rule"] == a["sample_loss"]["steps_ms"]
    assert s2["schema"] == "deltabox.sweep.spectral_obs/2" and os.path.exists(c / "o2" / "spectral_obs_v2.jsonl")


def _first_flagged_s0(att):
    ev = [json.loads(x) for x in open(os.path.join(att, "events_v2.jsonl"))]
    return min((e for e in ev if e["rx"] == "S0" and e["discontinuity"]), key=lambda e: e["seq"])


def _controlled_step(base, phase_s=1e-3, lost_samples=3000):
    """011A-M1.2: the base run is a real-time simulation, so where its injected loss lands relative to the slot
    schedule depends on host scheduling.  Observed under load: the first flagged slot's margin edge fell 0.42 ms BEFORE
    the reported loss callback (unloaded +0.4 to +1.8 ms), so "delaying" that callback to the edge moved it earlier and
    the step was re-localised two slots later; under heavier load the loss fell between S0 slots and no slot was
    flagged at all.  Here the recorded S0 loss is removed (SimStream records ideal arrival times, so the host-time
    residual is constant plus the cumulative loss) and the same loss is re-inserted the way SimStream records one (every
    later callback arrives lost/rate later; bytes unchanged) at the audio-valid S0 slot nearest the original loss.  The
    step localiser reports one callback of the step's plateau (localise_steps: tie order), so the clock is then shifted
    until the REPORTED arrival lies exactly phase_s before that slot's margin edge.  The tested geometry is then the
    same on every host.  Production rules (DISC_MARGIN_S, attribution_v2, spectral_obs v1/v2) are untouched."""
    run0, att0, t = base
    ev = [json.loads(x) for x in open(os.path.join(att0, "events_v2.jsonl"))]
    c = t / "controlled_step"
    shutil.copytree(run0, c / "run")
    tl = c / "run" / "timeline_S0.npz"
    z = dict(np.load(tl))
    cb = z["cb_time"].astype(np.float64)
    resid = cb - z["cb_bytes"] / 2.0 / RATE
    jumps = np.flatnonzero(np.diff(resid) > 1e-4)
    t_loss = cb[jumps[0] + 1] if len(jumps) else cb[len(cb) // 2]
    cb = cb - (resid - resid[0])                                             # no loss anywhere
    cand = [e for e in ev if e["rx"] == "S0" and e["audio_valid"] and cb[40] < e["t_end"] < cb[-40]]
    target = min(cand, key=lambda e: abs(e["t_end"] - t_loss))
    arrive = target["t_end"] + AV.DISC_MARGIN_S - phase_s
    cb[int(np.searchsorted(cb, arrive)):] += lost_samples / RATE
    for i in range(4):
        z["cb_time"] = cb
        np.savez(tl, **z)
        att = str(c / f"attr{i}")
        AV.analyse(str(c / "run"), att, None)
        d0 = json.load(open(os.path.join(att, "attribution_summary.json")))["discontinuities"]["S0"]
        err = arrive - d0[0]["t_host_after"]
        if abs(err) < 1e-9:
            break
        cb = cb + err
    assert len(d0) == 1 and abs(err) < 1e-9 and _first_flagged_s0(att)["seq"] == target["seq"]
    return str(c / "run"), att, c


def test_exact_margin_boundary_and_just_beyond(base):
    base = _controlled_step(base)
    run0, att0, _ = base
    first = _first_flagged_s0(att0)
    edge = first["t_end"] + AV.DISC_MARGIN_S
    for name, f in (("edge", lambda d0, z, i: edge), ("beyond", lambda d0, z, i: edge + 1e-4)):
        run, att, c = _variant(base, name, f)
        s1, r1, s2, r2, flagged = _both(run, att, c)
        rec = next(r for r in r2 if r["seq"] == first["seq"])
        assert first["seq"] in flagged and rec["sample_loss"]["steps"]       # flagged and listed in both cases
        assert rec["sample_loss"]["steps"][0]["relation"] == ("inside" if name == "edge" else "callback_after_slot")
        v1 = next(r for r in r1 if r["seq"] == first["seq"])
        assert bool(v1["sample_loss"]["steps_ms"]) == (name == "edge")       # v1 point rule loses it just beyond


def test_multiple_and_simultaneous_loss_events(tmp_path):
    run, att = _sim_run(tmp_path, drop={0: [(0.9, 3000), (1.6, 3000)], 1: [(1.2, 3000)]})
    s2, r2 = SO2.process(run, att, str(tmp_path / "o2"))
    acc = s2["step_accounting"]
    disc = json.load(open(os.path.join(att, "attribution_summary.json")))["discontinuities"]
    assert acc["unique_steps"] == sum(len(v) for v in disc.values()) >= 3
    # 009N: a step may fall while its receiver is not listening (between its windows, beyond the margin); attribution_v2
    # then flags no slot, and v2 must list it as unattached.  Expected mapping derived independently from events_v2.
    ev = [json.loads(x) for x in open(os.path.join(att, "events_v2.jsonl"))]
    M = AV.DISC_MARGIN_S
    expect = {f"{rx}:{d['callback_index']}": sorted(e["seq"] for e in ev if e["rx"] == rx and e["t_start"] - M <= d["t_host_after"]
                                                    and d["t_host_before"] <= e["t_end"] + M)
              for rx, v in disc.items() for d in v}
    assert acc["slots_by_step"] == {k: v for k, v in sorted(expect.items()) if v}
    assert acc["unattached_steps"] == sorted(k for k, v in expect.items() if not v)
    assert {(e["rx"], e["seq"]) for e in ev if e["discontinuity"]} == \
           {(k.split(":")[0], s) for k, v in expect.items() for s in v}                             # flags fully explained
    for r in r2:
        if r.get("executed"):
            assert all(st["id"].startswith(r["rx"] + ":") for st in r["sample_loss"]["steps"])   # no cross-receiver
            ts = [st["t_host_after"] for st in r["sample_loss"]["steps"]]
            assert ts == sorted(ts)                                                              # deterministic order
    s2b, r2b = SO2.process(run, att, str(tmp_path / "o2b"))
    assert s2b["chain_head_sha256"] == s2["chain_head_sha256"]                                   # repeatable


@pytest.mark.parametrize("damage", ["step_removed", "flag_removed"])
def test_damaged_attribution_inputs_fail_explicitly(base, damage):
    def mutate(a):
        if damage == "step_removed":
            p = a / "attribution_summary.json"
            s = json.load(open(p))
            s["discontinuities"]["S0"] = []
            json.dump(s, open(p, "w"))
        else:
            p = a / "events_v2.jsonl"
            ev = [json.loads(x) for x in open(p)]
            for e in ev:
                if e["discontinuity"]:
                    e["discontinuity"] = False
                    break
            open(p, "w").write("".join(json.dumps(e) + "\n" for e in ev))
    run, att, c = _variant(base, damage, None, mutate)
    with pytest.raises(SO1.IncompatibleInput, match="discontinuity"):
        SO2.process(run, att, str(c / "o2"))
    assert not os.path.exists(c / "o2")                                    # nothing written on failure
