"""Delta Box test-session storage guard (Phase 009N).  Applies to every pytest session, launched or bare: before the
first test and after each test, if C: free space is below DELTABOX_TEST_C_FLOOR_BYTES (default 2 GiB) the session
stops (pytest.exit, return code 7) instead of filling the system drive.  Bulk runs belong on the operational drive:
use deltabox-test.cmd (scripts/safe_pytest.py)."""
import os
import shutil

import pytest

C_FLOOR = int(os.environ.get("DELTABOX_TEST_C_FLOOR_BYTES", str(2 * 2**30)))


def _check(when):
    free = shutil.disk_usage("C:\\").free if os.name == "nt" else None
    if free is not None and free < C_FLOOR:
        pytest.exit(f"C: protection ({when}): {free} B free is below the {C_FLOOR} B floor; run bulk tests with "
                    f"deltabox-test.cmd so their output goes to the operational drive", returncode=7)


def pytest_sessionstart(session):
    _check("session start")


def pytest_runtest_logfinish(nodeid, location):
    _check(f"after {nodeid}")
