"""Loads the installed driver DLL only (no device is opened): DLL identity/isolation record."""
import os

import pytest

from deltabox.devices import rtlsdr

BLOG = os.path.join(rtlsdr.DEFAULT_TOOLS, "rtlsdr.dll")


@pytest.mark.skipif(not os.path.exists(BLOG), reason="installed rtlsdr.dll not present")
def test_dll_info_reports_hash_loaded_path_and_isolation():
    lib = rtlsdr.load_lib(rtlsdr.DEFAULT_TOOLS)
    info = rtlsdr.dll_info(lib)
    assert len(info["sha256"]) == 64
    assert os.path.normcase(info["loaded_module_path"]) == os.path.normcase(BLOG)
    assert info["isolated"] and len(info["rtlsdr_modules_in_process"]) == 1
