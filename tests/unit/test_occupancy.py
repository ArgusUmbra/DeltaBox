"""011A-M1.3: fragment_class/2 (RF occupancy) on synthetic IQ.  Nothing touches recorded evidence."""
import inspect
import os
import sys

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(__file__))
from vpr_response import evidence, fmref, occupancy as O  # noqa: E402

import occ_synth as Y  # noqa: E402

N = 150_000                      # about one slot's valid IQ at 1.024 MS/s
P = fmref.FmParams()
OK = {"RX-A": "HEALTHY", "RX-B": "HEALTHY"}


@pytest.fixture(scope="module")
def tm():
    """noise template of a session: 16 noise slots and 4 slots with a strong neighbour on the raster"""
    rng = np.random.default_rng(11)
    zs = [Y.noise(N, rng) for _ in range(16)] + [Y.fm(N, rng, o, 15.0) + Y.noise(N, rng) for o in (-4e5, -2e5, 2e5, 4e5)]
    return O.template([O.psd(z, P.in_rate)[1] for z in zs])


def _m(z, tm, raw=None):
    return O.measure(z, P.in_rate, tm, P, raw)


def _two(za, zb, tm, health=OK, shared=None):
    return O.decide({"RX-A": _m(za, tm) if za is not None else None, "RX-B": _m(zb, tm) if zb is not None else None},
                    health, shared)


def test_receiver_noise_is_noise_only_and_reads_zero(tm):
    rng = np.random.default_rng(1)
    d = _two(Y.noise(N, rng), Y.noise(N, rng), tm)
    assert d["class"] == "NOISE_ONLY" and d["occupied_receivers"] == []
    for r in ("RX-A", "RX-B"):
        e = O.measure(Y.noise(N, rng), P.in_rate, tm, P)
        assert abs(e["energy_db"]) < 0.3 and e["energy_ci95_db"][1] <= O.NOISE_DB


def test_energy_tracks_the_injected_level(tm):
    """a signal at L dB relative to the noise in 150 kHz raises the centre band by 10 log10(1 + 10^(L/10)); the FM
    spectrum is not flat over +-75 kHz, so the expectation holds to about 1 dB"""
    rng = np.random.default_rng(2)
    for L in (-3.0, 0.0, 6.0, 20.0):
        e = _m(Y.fm(N, rng, 0, L) + Y.noise(N, rng), tm)["energy_db"]
        assert abs(e - 10 * np.log10(1 + 10 ** (L / 10))) < 1.0, (L, e)


def test_weak_fm_broadcasts(tm):
    rng = np.random.default_rng(3)
    weak = _two(Y.fm(N, rng, 0, -3.0) + Y.noise(N, rng), Y.fm(N, rng, 0, -3.0) + Y.noise(N, rng), tm)
    assert weak["class"] in ("RF_OCCUPIED_UNIDENTIFIED", "BROADCAST_BEARING")          # RF present at -3 dB
    st = _two(Y.fm(N, rng, 0, 6.0) + Y.noise(N, rng), Y.noise(N, rng) + Y.fm(N, rng, 0, 6.0), tm)
    assert st["class"] == "BROADCAST_BEARING" and any("stereo pilot" in x for x in st["evidence"]["broadcast"])


def test_strong_mono_and_unmodulated_carriers_are_broadcast_bearing(tm):
    rng = np.random.default_rng(4)
    mono = _two(Y.fm(N, rng, 0, 25.0, pilot=False) + Y.noise(N, rng), Y.noise(N, rng), tm)
    assert mono["class"] == "BROADCAST_BEARING" and any("strong wideband" in x for x in mono["evidence"]["broadcast"])
    quiet = Y.fm(N, rng, 4_000, 35.0, pilot=False, dev=2_000.0) + Y.fm(N, rng, 0, 15.0, pilot=False)
    d = _two(quiet + Y.noise(N, rng), Y.noise(N, rng), tm)      # a carrier line dominates (the slot-110 case)
    assert d["class"] == "BROADCAST_BEARING"


@pytest.mark.parametrize("host", [200e3, -200e3])
def test_neighbour_digital_sideband_is_identified_on_its_side(tm, host):
    rng = np.random.default_rng(5)
    d = _two(Y.iboc_host(N, rng, host, 20.0, 3.0) + Y.noise(N, rng), Y.iboc_host(N, rng, host, 20.0, 3.0) + Y.noise(N, rng), tm)
    side = "+" if host > 0 else "-"
    assert d["class"] == "BROADCAST_BEARING"
    assert all(f"{side}200 kHz neighbour" in x for x in d["evidence"]["broadcast"])
    m = _m(Y.iboc_host(N, rng, host, 20.0, 3.0) + Y.noise(N, rng), tm)["neighbour_sideband"]
    assert m[side]["detected"] and not m["-" if side == "+" else "+"]["detected"]


def test_a_neighbour_without_sidebands_leaves_the_channel_noise_only(tm):
    rng = np.random.default_rng(6)
    d = _two(Y.fm(N, rng, 200e3, 25.0) + Y.noise(N, rng), Y.fm(N, rng, -200e3, 25.0) + Y.noise(N, rng), tm)
    assert d["class"] == "NOISE_ONLY"


def test_a_narrowband_carrier_is_occupied_unidentified(tm):
    rng = np.random.default_rng(7)
    d = _two(Y.tone(N, 30_000, -10.0) + Y.noise(N, rng), Y.tone(N, 30_000, -10.0) + Y.noise(N, rng), tm)
    assert d["class"] == "RF_OCCUPIED_UNIDENTIFIED" and any("narrowband line" in x for x in d["evidence"]["occupied"])


def test_a_signal_on_one_healthy_receiver_is_not_rejected(tm):
    rng = np.random.default_rng(8)
    d = _two(Y.fm(N, rng, 0, 6.0) + Y.noise(N, rng), Y.noise(N, rng), tm)
    assert d["class"] == "BROADCAST_BEARING" and d["occupied_receivers"] == ["RX-A"] and d["single_receiver"]
    d = _two(Y.noise(N, rng), Y.tone(N, -20_000, -5.0) + Y.noise(N, rng), tm)
    assert d["class"] == "RF_OCCUPIED_UNIDENTIFIED" and d["occupied_receivers"] == ["RX-B"] and d["single_receiver"]


def test_receiver_faults_are_excluded_not_counted_as_noise(tm):
    rng = np.random.default_rng(9)
    sig, quiet = Y.fm(N, rng, 0, 6.0) + Y.noise(N, rng), Y.noise(N, rng)
    d = _two(quiet, sig, tm, {"RX-A": "HEALTHY", "RX-B": "RECEIVER_FAULT"})
    assert d["class"] == "NOISE_ONLY" and d["usable"] == ["RX-A"] and any("RECEIVER_FAULT" in x for x in d["reasons"])
    d = _two(sig, quiet, tm, {"RX-A": "ACQUISITION_INVALID", "RX-B": "INSUFFICIENT_DATA"})
    assert d["class"] == "ACQUISITION_INVALID" and d["usable"] == []
    dead = np.zeros(N, complex)                                   # a dead stream next to a healthy quiet receiver
    d = O.decide({"RX-A": _m(dead, tm), "RX-B": _m(quiet, tm)}, OK)
    assert d["usable"] == ["RX-B"] and any("constant" in x for x in d["reasons"])
    raw = Y.to_u8(sig, scale=2.0)                                 # driven into the ADC rails
    m = _m(fmref.iq_to_complex(raw), tm, raw)
    assert m["clip_fraction"] > O.CLIP_MAX and not O.receiver_status(m, "HEALTHY")[0]
    assert O.decide({"RX-A": None, "RX-B": None}, OK)["class"] == "ACQUISITION_INVALID"
    d = O.decide({"RX-A": _m(sig, tm), "RX-B": _m(quiet, tm)}, {"RX-A": "DEGRADED_EVIDENCE", "RX-B": "HEALTHY"})
    assert d["usable"] == ["RX-A", "RX-B"] and any("DEGRADED_EVIDENCE" in x for x in d["reasons"])


def _shared_pair(rng, lag=1_126, weak_db=-7.0):
    """two receivers seeing the same RF (a strong reference station at +400 kHz and a weak centre signal below
    single-receiver detection) with independent noise; a sample at index i of za is at index i + lag of zb"""
    n = N + 2 * lag
    common = Y.fm(n, rng, 400e3, 25.0) + Y.fm(n, rng, 0, weak_db)
    za = common[lag:lag + N] + Y.noise(N, rng)
    zb = common[:N] + Y.noise(N, rng)
    return za, zb


def test_shared_rf_supports_occupancy_but_is_not_required(tm):
    rng = np.random.default_rng(10)
    za, zb = _shared_pair(rng)
    sh = O.shared_rf(za, zb, P.in_rate, coarse=1_126)
    assert sh["alignment_ok"] and sh["centre_coherence"] > O.COH_FACTOR * sh["null_mean"]
    d = _two(za, zb, tm, shared=sh)
    assert d["shared_rf"] is True and d["class"] == "RF_OCCUPIED_UNIDENTIFIED"
    assert d["rf_occupied"] is True and d["broadcast_characteristics"] == []         # shared RF is never broadcast origin
    assert not any(x["energy"] for x in d["per_receiver"].values())         # below single-receiver detection
    indep = O.shared_rf(Y.fm(N, rng, 400e3, 25.0) + Y.noise(N, rng), Y.fm(N, rng, 400e3, 25.0) + Y.noise(N, rng), P.in_rate)
    assert not (indep["alignment_ok"] and indep["centre_coherence"] > O.COH_FACTOR * indep["null_mean"])


def test_misalignment_is_not_counter_evidence(tm):
    rng = np.random.default_rng(12)
    za, zb = _shared_pair(rng)
    bad = O.shared_rf(za, zb, P.in_rate, coarse=60_000, max_lag=2_000)          # search window misses the true lag
    assert not bad["alignment_ok"]
    d = _two(za + Y.tone(N, 30_000, -5.0), zb, tm, shared=bad)
    assert d["shared_rf"] is None and d["class"] == "RF_OCCUPIED_UNIDENTIFIED"
    assert any("alignment failed" in x and "not counter-evidence" in x for x in d["reasons"])


def test_no_audio_similarity_input():
    src = inspect.getsource(O)
    assert "similarity" not in src.split('"""', 2)[2]                          # nothing after the module text
    assert set(inspect.signature(O.decide).parameters) == {"meas", "health", "shared"}


def test_session_run_on_the_synthetic_session(tmp_path):
    import test_vpr_response as T
    from test_vpr_response_m11 import GEOM
    saved = {k: getattr(T, k) for k in GEOM}
    try:
        for k, v in GEOM.items():
            setattr(T, k, v)
        s = evidence.Session(T.build_session(str(tmp_path / "s")))
    finally:
        for k, v in saved.items():
            setattr(T, k, v)
    r = O.run(s, health_rules={"version": "receiver_health_rules/1",
                               "slots": {"5": {"RX-A": {"class": "HEALTHY"}, "RX-B": {"class": "RECEIVER_FAULT"}}}})
    assert r["version"] == O.VERSION and r["template_slots"]["RX-A"] >= O.MIN_TEMPLATE_SLOTS
    assert set(r["slots"]) <= set(range(GEOM["IQ_SLOTS"])) and len(r["slots"]) >= O.MIN_TEMPLATE_SLOTS
    assert all(v["class"] in ("BROADCAST_BEARING", "NOISE_ONLY", "RF_OCCUPIED_UNIDENTIFIED", "INDETERMINATE",
                              "ACQUISITION_INVALID") for v in r["slots"].values())
    assert r["slots"][5]["usable"] == ["RX-A"]


def test_dossier_reports_both_classifications_side_by_side(tmp_path):
    import test_vpr_response as T
    from vpr_response import cli
    import json
    d = T.build_session(str(tmp_path / "s"))
    r = cli.analyse(d, str(tmp_path / "o"), selections=["0:4000"])
    occ = json.load(open(tmp_path / "o" / "fragment_class_v2.json"))
    assert occ["version"] == O.VERSION
    for e in r["dossiers"]:
        assert set(e["fragment_classes_v2"]) == set(e["fragment_classes"])        # /1 kept, /2 beside it
    one = json.load(open(tmp_path / "o" / "dossiers" / f"dossier_{r['dossiers'][0]['event_id']}.json"))
    for c in one["fragment_classes"].values():
        assert c["version"] == "fragment_class/1" and (c["fragment_class_v2"] is None or c["fragment_class_v2"]["version"] == O.VERSION)


def test_record_keeps_occupancy_sharing_characteristics_and_identity_apart(tm):
    rng = np.random.default_rng(13)
    st = _two(Y.fm(N, rng, 0, 6.0) + Y.noise(N, rng), Y.noise(N, rng), tm)
    assert st["record_schema"] == O.RECORD_SCHEMA and st["rf_occupied"] is True
    assert {c["kind"] for c in st["broadcast_characteristics"]} == {"stereo_pilot"}
    assert all(c["receiver"] == "RX-A" for c in st["broadcast_characteristics"])
    assert st["source_identity"]["status"] == "NOT VERIFIED"                          # characteristics, not a source
    q = _two(Y.noise(N, rng), Y.noise(N, rng), tm)
    assert q["rf_occupied"] is False and q["broadcast_characteristics"] == [] and q["source_identity"]["status"] == "NOT VERIFIED"
    bad = O.decide({"RX-A": None, "RX-B": None}, OK)
    assert bad["rf_occupied"] is None and bad["record_schema"] == O.RECORD_SCHEMA
