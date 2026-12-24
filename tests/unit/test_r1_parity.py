"""011A-R1d preparation: the committed Kotlin parity fixtures (android/app/src/test/resources/r1_parity) must be exactly
what the unchanged Python receiver_health_rules/1 produces today."""
import filecmp
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import r1_parity  # noqa: E402

FIX = os.path.join(ROOT, "android", "app", "src", "test", "resources", "r1_parity")


def test_committed_fixtures_are_reproduced_by_the_python_rules(tmp_path):
    out = tmp_path / "r1_parity"
    r1_parity.fixtures(str(out))
    cases = sorted(os.listdir(FIX))
    assert cases == sorted(os.listdir(out))
    for c in cases:
        names = sorted(os.listdir(os.path.join(FIX, c)))
        assert names == sorted(os.listdir(out / c)), c
        match, mismatch, errors = filecmp.cmpfiles(os.path.join(FIX, c), str(out / c),
                                                   [n for n in names if os.path.isfile(os.path.join(FIX, c, n))], shallow=False)
        assert not mismatch and not errors, (c, mismatch, errors)


def test_the_fixtures_cover_every_r1_class():
    import json
    seen = set()
    for c in os.listdir(FIX):
        seen |= {k for k, v in json.load(open(os.path.join(FIX, c, "expected.json")))["slot_class_counts"].items() if v}
    assert seen == {"ACQUISITION_INVALID", "RECEIVER_FAULT", "INSUFFICIENT_DATA", "DEGRADED_EVIDENCE", "HEALTHY_WITH_RF_CHANGE", "HEALTHY"}
