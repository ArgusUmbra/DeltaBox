"""Phase 009K: deterministic reproduction of the intermittent failure of
test_spectral_obs.py::test_sample_loss_is_flagged_and_unmeasured (Phase 009J full suite).

Root cause (009K part 4): attribution_v2 flags a slot as discontinuous when a localised step's host interval
[t_host_before, t_host_after] OVERLAPS the slot +- 10 ms, while spectral_obs lists that step in sample_loss.steps_ms
only when t_host_after lies INSIDE the slot +- 10 ms.  When the callback right after a step is delivered more than
10 ms after the slot end (host scheduling), the slot is flagged but steps_ms is empty.  The simulated run of that test
places t_host_after 7.6-9.0 ms after the slot end, 1-2.4 ms from the boundary, hence the intermittency.

spectral_obs.py is pinned by the frozen v3 and v4 hardware protocols and is NOT modified; this test documents the
defect deterministically (strict xfail: it must keep failing until a versioned fix aligns the two rules, and will
then report XPASS).  test_sample_loss_is_flagged_and_unmeasured is unchanged."""
import json
import os
import shutil

import numpy as np
import pytest

from deltabox.sweep import attribution_v2 as AV
from deltabox.sweep import spectral_obs as SO

from test_spectral_obs import _sim_run  # noqa: E402  (the original test's own helper)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="009K: spectral_obs steps_ms uses a point test on t_host_after; attribution_v2 "
                                       "flags by interval overlap (frozen module, documented defect)")
def test_flagged_slot_lists_its_step_when_the_next_callback_is_late(tmp_path):
    run, att = _sim_run(tmp_path, drop={0: [(1.2, 3000)]})
    d0 = json.load(open(os.path.join(att, "attribution_summary.json")))["discontinuities"]["S0"][0]
    c = tmp_path / "late"
    shutil.copytree(run, c / "run")
    tl = c / "run" / "timeline_S0.npz"
    z = dict(np.load(tl))
    i = int(np.argmin(np.abs(z["cb_time"] - d0["t_host_after"])))
    z["cb_time"] = z["cb_time"].copy()
    z["cb_time"][i] += 0.005                                      # that single callback delivered 5 ms later
    np.savez(tl, **z)
    AV.analyse(str(c / "run"), str(c / "attr"), None)
    _, recs = SO.process(str(c / "run"), str(c / "attr"), str(c / "obs"))
    ev = [json.loads(x) for x in open(c / "attr" / "events_v2.jsonl")]
    flagged = {e["seq"] for e in ev if e["discontinuity"]}
    assert flagged
    assert all(r["sample_loss"]["discontinuity"] and r["sample_loss"]["steps_ms"] for r in recs if r["seq"] in flagged)
