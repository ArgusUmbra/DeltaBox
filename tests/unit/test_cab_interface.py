"""Phase 008C: CAB architectural foundation (observation interface, bounded queue, quarantine, provenance).
Synthetic observations only.  No adaptive learning exists to test; the tests check that it cannot happen.
Phase 008E changed expected values here, by design: the state names WITHIN_BASELINE / OUT_OF_BASELINE became
WITHIN_PROVISIONAL_LIMITS / EXCEEDS_PROVISIONAL_LIMIT (drift policy: the |z| limit is provisional), and the log
became the versioned O(1)-append format, whose append() no longer re-reads earlier lines (tamper of an earlier line
is caught by verify() and on reopen; see test_bes_cab_stabilization for the full R1 tests)."""
import dataclasses
import json
import threading
import time

import pytest

from deltabox.cab import interface as CI
from deltabox.dsp import rem as M

METRICS = ("coherence_db", "background_far_db")


def snapshot(bes_id="BES1_sim"):
    return {"bes_id": bes_id, "baseline": {"fingerprint": "f", "metrics": {
        "coherence_db": {"median": 25.0, "mad": 1.0}, "background_far_db": {"median": -80.0, "mad": 0.5}}}}


def obs(seq, coh=25.0, assessable=True, valid=1.0, bes_id="BES1_sim", n=1024_000):
    return CI.Observation(seq=seq, source="replay", run_id="sim", sample_range=(seq * n, (seq + 1) * n),
                          block_range=(seq * 40, seq * 40 + 39), stream_time_s=(seq * 2.0, seq * 2.0 + 2.0),
                          sync={"valid_fraction": valid, "D_hat": 2000.0}, metrics={"coherence_db": coh,
                                                                                     "background_far_db": -80.0},
                          quality={"assessable": assessable, "reasons": []}, bes_id=bes_id, baseline_version="bes-fixed")


def test_observation_is_validated_and_immutable():
    o = obs(0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        o.seq = 5
    with pytest.raises(TypeError):
        o.metrics["coherence_db"] = 0.0
    assert o.sync["framework"] == CI.SYNC_FRAMEWORK
    with pytest.raises(ValueError, match="outside the REM baseline set"):
        dataclasses.replace(o, metrics={"made_up_metric": 1.0})
    with pytest.raises(ValueError, match="increasing"):
        dataclasses.replace(o, sample_range=(10, 5))
    assert set(METRICS) <= set(M.BASELINE_METRICS)


@pytest.mark.parametrize("policy", ["drop_newest", "drop_oldest"])
def test_queue_overflow_is_accounted_and_conserved(policy):
    q = CI.BoundedQueue(3, policy=policy)
    res = [q.offer(obs(i)) for i in range(10)]
    st = q.stats()
    assert st["offered"] == 10 and st["dropped"] == 7 and st["queued"] == 3 and st["conservation_ok"]
    assert st["dropped_samples"] == 7 * 1024_000
    kept = [q.poll().seq for _ in range(3)]
    if policy == "drop_newest":
        assert kept == [0, 1, 2] and res == [True] * 3 + [False] * 7
        assert [d["seq"] for d in st["drop_log"]] == list(range(3, 10))
    else:
        assert kept == [7, 8, 9] and all(res)
        assert [d["seq"] for d in st["drop_log"]] == list(range(0, 7))
    assert q.poll() is None and q.stats()["conservation_ok"]
    with pytest.raises(ValueError):
        CI.BoundedQueue(0)
    assert not hasattr(q, "put") and not hasattr(q, "get")                    # no blocking API exists


def test_producer_never_blocks_on_a_stalled_consumer():
    q = CI.BoundedQueue(8)
    stall = threading.Event()

    def consumer():
        stall.wait(5)                                                         # simulates a slow CAB worker
        while q.poll() is not None:
            pass
    th = threading.Thread(target=consumer)
    th.start()
    t0 = time.perf_counter()
    worst = 0.0
    for i in range(5000):
        a = time.perf_counter()
        q.offer(obs(i))
        worst = max(worst, time.perf_counter() - a)
    elapsed = time.perf_counter() - t0
    stall.set()
    th.join()
    st = q.stats()
    assert st["dropped"] == 5000 - 8 and st["conservation_ok"]
    assert elapsed < 2.0 and worst < 0.05


def test_quarantined_observations_never_become_update_candidates():
    ref = CI.BESReference(snapshot())
    pol = CI.QuarantinePolicy()
    ev = [CI.evaluate(obs(0), ref, pol),                                     # within baseline
          CI.evaluate(obs(1, coh=40.0), ref, pol),                           # out of baseline
          CI.evaluate(obs(2, valid=0.3), ref, pol),                          # sync invalid
          CI.evaluate(obs(3, assessable=False), ref, pol),                   # unassessable
          CI.evaluate(obs(4), ref, pol, adjacent_drop=True)]                 # next to a dropped window
    assert [e["state"] for e in ev] == ["WITHIN_PROVISIONAL_LIMITS", "EXCEEDS_PROVISIONAL_LIMIT", "QUARANTINED",
                                        "UNASSESSABLE", "QUARANTINED"]
    cand = CI.update_candidates(ev)
    assert [c["observation"]["seq"] for c in cand] == [0]
    with pytest.raises(NotImplementedError):
        CI.AdaptiveUpdater().update(cand)


def test_evaluations_carry_the_observation_and_the_baseline_version_used():
    ref = CI.BESReference(snapshot())
    e = CI.evaluate(obs(0, coh=26.0), ref, CI.QuarantinePolicy())
    assert e["observation"]["seq"] == 0 and e["observation"]["metrics"]["coherence_db"] == 26.0
    assert e["bes_id"] == "BES1_sim" and e["baseline_version"] == "bes-fixed" and len(e["baseline_sha256"]) == 64
    assert e["z"]["coherence_db"] == 1.0
    with pytest.raises(CI.ProvenanceError):
        CI.evaluate(obs(0, bes_id="BES1_other"), ref, CI.QuarantinePolicy())
    with pytest.raises(CI.ProvenanceError):
        CI.BESReference({"bes_id": "x", "baseline": None})


def test_bes_reference_cannot_be_modified():
    snap = snapshot()
    ref = CI.BESReference(snap)
    snap["baseline"]["metrics"]["coherence_db"]["median"] = 0.0             # caller's copy changes...
    assert ref.baseline["metrics"]["coherence_db"]["median"] == 25.0         # ...the pinned reference does not
    with pytest.raises(TypeError):
        ref.baseline["metrics"]["coherence_db"]["median"] = 0.0
    ref.check()


def test_state_vocabulary_never_asserts_absence():
    for s in CI.STATES:
        assert not any(w in s for w in ("CLEAR", "EMPTY", "NONE", "NO_TARGET", "ABSENT"))
    e = CI.evaluate(obs(0), CI.BESReference(snapshot()), CI.QuarantinePolicy())
    assert "not evidence of absence" in e["note"]


def test_append_only_log_keeps_history_and_refuses_tampered_files(tmp_path):
    p = str(tmp_path / "evals.jsonl")
    log = CI.AppendOnlyLog(p)
    ref = CI.BESReference(snapshot())
    for i in range(3):
        log.append(CI.evaluate(obs(i), ref, CI.QuarantinePolicy()))
    first = open(p, "rb").read()
    log.append(CI.evaluate(obs(3, coh=40.0), ref, CI.QuarantinePolicy()))
    assert open(p, "rb").read().startswith(first)                             # earlier decisions byte-identical
    assert log.verify()["ok"] and log.verify()["lines"] == 4
    assert [r["state"] for r in log.read()] == ["WITHIN_PROVISIONAL_LIMITS"] * 3 + ["EXCEEDS_PROVISIONAL_LIMIT"]
    for name in ("update", "delete", "rewrite", "remove", "edit"):
        assert not hasattr(log, name)
    lines = open(p, encoding="utf-8").read().splitlines()
    rec = json.loads(lines[1])
    rec["record"]["state"] = "EXCEEDS_PROVISIONAL_LIMIT"                     # retroactive change of a decision
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    open(p, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")
    assert not log.verify()["ok"]                                            # caught by verification...
    with pytest.raises(CI.ProvenanceError):
        CI.AppendOnlyLog(p)                                                  # ...and on reopen
    lines[-1] = lines[-1].replace('"seq":3', '"seq": 3')                     # the last record changed as well
    open(p, "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")
    with pytest.raises(CI.ProvenanceError):
        log.append({"x": 1})                                                 # append refuses a changed tail


def test_cab_modules_do_not_touch_receivers():
    import os
    import deltabox.cab.interface as mod
    src = open(mod.__file__, encoding="utf-8").read()
    for forbidden in ("deltabox.devices", "from ..devices", "import rtlsdr", "set_center_freq", "set_sample_rate",
                      "read_async("):
        assert forbidden not in src
    assert os.path.basename(mod.__file__) == "interface.py"
