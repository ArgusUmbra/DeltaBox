"""Phase 008F: live CAB tap (read-only follower of the frozen monitor's rows file).  Synthetic rows only."""
import json
import os

from deltabox.cab import interface as CI, tap as T


def row(k, valid=True):
    return {"k": k, "p": 266319 + 25600 * k, "t_s": 0.545154296875 + 0.05 * k, "D_hat": 1943.4 + 0.001 * k,
            "cfo_hat": -10.0, "pred_abs": 0.9986, "p2f_db": 36.0, "proc_ms": 9.5, "valid": valid,
            "status": "confident" if valid else "unresolved", "state": "tracking" if valid else "measurement_failed"}


def snap():
    return {"bes_id": "BES1_sim", "baseline": {"metrics": {"coherence_db": {"median": 25.0, "mad": 1.0}}}}


def test_rows_tail_never_parses_an_incomplete_line(tmp_path):
    p = tmp_path / "live_sync_rows.jsonl"
    tail = T.RowsTail(str(p))
    assert tail.poll() == []                                         # file not created yet
    line = (json.dumps(row(0)) + "\n").encode()
    with open(p, "wb") as f:
        f.write(line + line[:17])                                   # a flush that split the second row
    assert [r["k"] for r in tail.poll()] == [0]
    with open(p, "ab") as f:
        f.write(line[17:])
    assert [r["k"] for r in tail.poll()] == [0] and tail.bad_lines == 0
    tail.close()
    assert open(p, "rb").read() == line + line                      # read-only: the file is unchanged


def test_windows_preserve_monitor_timestamps_verbatim():
    wb = T.WindowBuilder("run", "BES1_sim", "bes-fixed:BES1_sim")
    out = wb.add([row(k) for k in range(0, 85)])
    assert [o.block_range for o in out] == [(0, 39), (40, 79)]      # window 80-119 not complete yet
    o = out[1]
    assert dict(o.sync["rows"]["first"]) == {k: row(40)[k] for k in ("k", "p", "t_s")}
    assert dict(o.sync["rows"]["last"]) == {k: row(79)[k] for k in ("k", "p", "t_s")}
    assert o.sample_range == (row(40)["p"], row(79)["p"] + 25600)
    assert o.stream_time_s == (round(row(40)["t_s"] - 0.025, 6), round(row(79)["t_s"] + 0.025, 6))
    assert o.source == "live" and [x.seq for x in out] == [0, 1]


def test_missing_and_invalid_blocks_are_counted_not_invented():
    wb = T.WindowBuilder("run", "BES1_sim", "v")
    rows = [row(k, valid=(k % 10 != 0)) for k in range(0, 40) if k not in (5, 6)] + [row(40)]
    (o,) = wb.add(rows)
    assert o.sync["blocks_missing"] == 2
    assert o.sync["valid_fraction"] == round((38 - 4) / 40, 4)      # missing blocks are not valid
    assert o.sample_range == (row(0)["p"], row(39)["p"] + 25600)    # block size from the rows, not from a gap


def test_live_observations_are_unassessable_and_never_scored_or_learned():
    wb = T.WindowBuilder("run", "BES1_sim", "bes-fixed:BES1_sim")
    obs = wb.add([row(k) for k in range(81)])
    ref = CI.BESReference(snap())
    ev = [CI.evaluate(o, ref, CI.QuarantinePolicy()) for o in obs]
    assert all(e["state"] == "UNASSESSABLE" and e["z"] is None for e in ev)
    assert all(T.LIVE_REASON in e["observation"]["quality"]["reasons"] for e in ev)
    assert CI.update_candidates(ev) == [] and all(e["drift_established"] is False for e in ev)
    assert obs[0].metrics == {}


def test_flush_emits_the_partial_last_window():
    wb = T.WindowBuilder("run", "B", "v")
    assert wb.add([row(k) for k in range(10)]) == []
    (o,) = wb.flush()
    assert o.block_range == (0, 39) and o.sync["blocks_missing"] == 30


def test_tap_touches_no_receiver_code():
    src = open(T.__file__, encoding="utf-8").read()
    for forbidden in ("deltabox.devices", "from ..devices", "import rtlsdr", "set_center_freq", "set_sample_rate",
                      "read_async(", "open(self.path, \"w", "open(self.path, \"a"):
        assert forbidden not in src, forbidden
    assert os.path.basename(T.__file__) == "tap.py"
