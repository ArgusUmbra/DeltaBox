from collections import defaultdict
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import verify_android_gate4 as gate


def timing(seconds=100, late=(2,), gap=30_000_001):
    rows = [[63, 30., 1., 0, 0] for _ in range(seconds)]
    events = []
    for k in late:
        rows[k][1:4] = [round(gap / 1e6, 3), 1., 1]
        events.append(dict(t_callback_ns=k*10**9+100_000_000, gap_ns=gap))
    return dict(stats=dict(first_callback_ns=0, last_callback_ns=seconds*10**9-1,
                           max_callback_gap_ns=gap, callbacks=seconds*63),
                delivery_timing=dict(schema="deltabox.delivery_timing/2", seconds=seconds,
                    late_threshold_ms=30, per_second_capacity=7500, late_total=len(events),
                    per_second_overflow=dict(overflow=False, callbacks=0, late=0, capacity=7500,
                                             max_second_index=seconds-1),
                    per_second=dict(columns=["callbacks","max_gap_ms","min_gap_ms","late","max_ring_fill_bytes"],rows=rows),
                    late_callback_events=dict(events=events, overflow=False, overflow_count=0, capacity=64,
                                              threshold_ms=30, total_observed=len(events), recorded=len(events))))


@pytest.mark.parametrize("late,gap,ok", [
    ((),30_000_000,True), ((2,),30_000_001,True), ((2,),80_000_000,True),
    ((2,),80_000_001,False), ((2,4),31_000_000,True), ((2,3),31_000_000,False),
    ((2,4,6),31_000_000,False)])
def test_delivery_limits(late, gap, ok):
    errors = []
    assert gate.late_seconds(timing(late=late, gap=gap), errors) == list(late)
    assert (not errors) == ok


@pytest.mark.parametrize("failed,expected", [([2,3],False),([2,3,4],True),([2,4,6],False)])
def test_consecutive_retunes(failed,expected):
    timeline = [dict(slot=i,status="RETUNE_FAILED" if i in failed else "OK",
                     planned_hz=100, readback_hz=100, t_request_ns=i*200_000_000) for i in range(1,10)]
    errors = []
    gate.exclusions("RX-A",timeline,{},[],300,defaultdict(set),errors)
    assert bool(errors) == expected


def test_untrusted_seal_and_legacy_subset(tmp_path):
    import json
    d = tmp_path/"old"
    d.mkdir()
    m = d/"manifest.json"
    m.write_text('{"host":{"app_version_code":33}}')
    seal = d/"seal.json"
    seal.write_text(json.dumps(dict(schema="deltabox.android.session_seal/1", run_id=d.name,
        covers={m.name:dict(bytes=m.stat().st_size, sha256=gate.digest(m))})))
    assert gate.verify(d,"0"*64)["verification"] == "UNVERIFIED"
    assert "unsupported" in gate.verify(d,gate.digest(seal))["limitations"][0]
    m.write_text("{}")
    assert "integrity" in gate.verify(d,gate.digest(seal))["limitations"][0]


@pytest.mark.parametrize("build", [34, 35, 36, 37, 38, 39, 40])
def test_build_dispatch_requires_authenticated_supported_bes(tmp_path, monkeypatch, build):
    import json
    d = tmp_path / "dispatch"
    d.mkdir()
    manifest = d / "manifest.json"
    manifest.write_text(json.dumps(dict(host=dict(app_version_code=build), bes_acquisition={})))
    seal = d / "seal.json"
    seal.write_text(json.dumps(dict(schema="deltabox.android.session_seal/1", run_id=d.name,
        covers={manifest.name: dict(bytes=manifest.stat().st_size, sha256=gate.digest(manifest))})))
    calls = []

    def strict(*args, **kwargs):
        calls.append(build)
        raise ValueError("incomplete scientific evidence")

    monkeypatch.setattr(gate.m4.D, "verify", strict)
    report = gate.verify(d, gate.digest(seal))
    assert calls == ([build] if build in (35, 36, 37, 38, 39) else [])
    assert report["verification"] == "UNVERIFIED"


def test_missing_and_overflow():
    for field in ("late_callback_events", "per_second_overflow"):
        rx = timing()
        rx["delivery_timing"][field]["overflow"] = True
        errors = []
        gate.late_seconds(rx, errors)
        assert errors
        del rx["delivery_timing"][field]
        with pytest.raises(KeyError):
            gate.late_seconds(rx, [])
    rx = timing()
    rx["delivery_timing"]["per_second"]["rows"][2].pop()
    with pytest.raises(ValueError):
        gate.late_seconds(rx, [])


def test_half_open_intersections_and_forged_model():
    reasons = defaultdict(set)
    timeline = [dict(slot=i, status="OK", readback_hz=100, planned_hz=100,
                     t_request_ns=i*500_000_000) for i in range(7)]
    for role in gate.ROLES:
        gate.exclusions(role,timeline,dict(first_callback_ns=0,last_callback_ns=4*10**9),
                        [1],100,reasons,[])
    assert set(reasons) == {2,3}
    derived = dict(exclusions={i:sorted(v) for i,v in reasons.items()},late_seconds={},coverage={})
    model = dict(acquisition_exclusions=dict(excluded_slots={"99":["fake"]},late_seconds_by_role={}),frequencies=[])
    assert not gate.compare(model,derived)["exclusions"]
    assert set(derived["exclusions"]) == {2,3}


@pytest.mark.parametrize("power", [-145., -30., 0., 40.])
def test_environment_is_not_coverage(power):
    dual = [dict(slot=i, shared_valid=True, power_diff_db=power) for i in range(1,11)]
    measures = {r:[dict(slot=i,hz=100,robust_cof=power) for i in range(1,11)] for r in gate.ROLES}
    _,n,v = gate.coverage([100],10,measures,dual,{})
    assert n == 10 and gate.decide([],[],{},10,v) == "ELIGIBLE"
    assert gate.decide(["recording loss"],[],{},10,v) == "INELIGIBLE"
    assert gate.decide([],[],{1,2},100,v) == "ELIGIBLE_WITH_WARNINGS"
    assert gate.decide([],[],{1,2,3},100,v) == "INELIGIBLE"
    _,_,v = gate.coverage([100],10,measures,dual[:2],{})
    assert gate.decide([],[],{},10,v) == "INELIGIBLE"
