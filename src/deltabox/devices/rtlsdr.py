"""ctypes binding to the installed librtlsdr (rtlsdr.dll), plus driver-message capture.

Nothing here writes EEPROM, changes drivers or alters persistent device state.

Driver-message capture
----------------------
librtlsdr reports some conditions only on stderr - most importantly
``[R82XX] PLL not locked!`` from ``r82xx_set_pll()``, which is printed while
``rtlsdr_set_center_freq()`` still returns 0 (see reports/r820t2_driver_research.md).
``DriverLog`` points C-runtime fd 2 at an anonymous pipe and drains it
*synchronously* (PeekNamedPipe) right after each timed call.  Because fprintf
to a pipe completes before the call returns, every message read after call N
and before call N+1 belongs to call N - no timestamp race.
"""
import ctypes as C
import ctypes.wintypes as W
import msvcrt
import os
import sys

DEFAULT_TOOLS = os.environ.get("RTL_TOOLS", r"C:\rtl-sdr-tools\x64")

CB_TYPE = C.CFUNCTYPE(None, C.POINTER(C.c_ubyte), C.c_uint32, C.c_void_p)
TUNERS = {0: "UNKNOWN", 1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}


def load_lib(tools_dir=DEFAULT_TOOLS):
    os.add_dll_directory(tools_dir)
    path = os.path.join(tools_dir, "rtlsdr.dll")
    lib = C.CDLL(path)
    lib._path = path
    v = C.c_void_p
    sig = {
        "rtlsdr_get_device_count": ([], C.c_uint32),
        "rtlsdr_get_device_name": ([C.c_uint32], C.c_char_p),
        "rtlsdr_get_device_usb_strings": ([C.c_uint32, C.c_char_p, C.c_char_p, C.c_char_p], C.c_int),
        "rtlsdr_open": ([C.POINTER(v), C.c_uint32], C.c_int),
        "rtlsdr_close": ([v], C.c_int),
        "rtlsdr_get_usb_strings": ([v, C.c_char_p, C.c_char_p, C.c_char_p], C.c_int),
        "rtlsdr_get_tuner_type": ([v], C.c_int),
        "rtlsdr_set_center_freq": ([v, C.c_uint32], C.c_int),
        "rtlsdr_get_center_freq": ([v], C.c_uint32),
        "rtlsdr_set_sample_rate": ([v, C.c_uint32], C.c_int),
        "rtlsdr_get_sample_rate": ([v], C.c_uint32),
        "rtlsdr_set_tuner_gain_mode": ([v, C.c_int], C.c_int),
        "rtlsdr_set_tuner_gain": ([v, C.c_int], C.c_int),
        "rtlsdr_get_tuner_gain": ([v], C.c_int),
        "rtlsdr_get_tuner_gains": ([v, C.POINTER(C.c_int)], C.c_int),
        "rtlsdr_set_agc_mode": ([v, C.c_int], C.c_int),
        "rtlsdr_set_testmode": ([v, C.c_int], C.c_int),
        "rtlsdr_reset_buffer": ([v], C.c_int),
        "rtlsdr_read_sync": ([v, C.c_void_p, C.c_int, C.POINTER(C.c_int)], C.c_int),
        "rtlsdr_read_async": ([v, CB_TYPE, C.c_void_p, C.c_uint32, C.c_uint32], C.c_int),
        "rtlsdr_cancel_async": ([v], C.c_int),
        "rtlsdr_get_xtal_freq": ([v, C.POINTER(C.c_uint32), C.POINTER(C.c_uint32)], C.c_int),
        "rtlsdr_get_freq_correction": ([v], C.c_int),
        "rtlsdr_get_direct_sampling": ([v], C.c_int),
        "rtlsdr_get_offset_tuning": ([v], C.c_int),
    }
    for name, (args, res) in sig.items():
        f = getattr(lib, name)
        f.argtypes, f.restype = args, res
    return lib


def loaded_rtlsdr_modules():
    """Full paths of every module in this process whose file name contains 'rtlsdr' (EnumProcessModules)."""
    psapi, k32 = C.WinDLL("psapi"), C.windll.kernel32
    k32.GetCurrentProcess.restype = W.HANDLE
    psapi.EnumProcessModules.argtypes = [W.HANDLE, C.POINTER(W.HMODULE), W.DWORD, C.POINTER(W.DWORD)]
    k32.GetModuleFileNameW.argtypes = [W.HMODULE, W.LPWSTR, W.DWORD]
    proc, mods, need = k32.GetCurrentProcess(), (W.HMODULE * 1024)(), W.DWORD()
    psapi.EnumProcessModules(proc, mods, C.sizeof(mods), C.byref(need))
    out = []
    for i in range(need.value // C.sizeof(W.HMODULE)):
        buf = C.create_unicode_buffer(1024)
        k32.GetModuleFileNameW(mods[i], buf, 1024)
        if "rtlsdr" in os.path.basename(buf.value).lower():
            out.append(buf.value)
    return out


def dll_info(lib):
    """Identity of the loaded driver DLL: requested path, the path Windows actually mapped for this handle,
    SHA-256 of that file, version resource, and every rtlsdr* module in the process (must be exactly one)."""
    import hashlib
    p = lib._path
    info = {"path": p, "size": os.path.getsize(p), "mtime": os.path.getmtime(p)}
    buf = C.create_unicode_buffer(1024)
    C.windll.kernel32.GetModuleFileNameW.argtypes = [W.HMODULE, W.LPWSTR, W.DWORD]
    C.windll.kernel32.GetModuleFileNameW(W.HMODULE(lib._handle), buf, 1024)
    info["loaded_module_path"] = buf.value
    with open(buf.value or p, "rb") as fh:
        info["sha256"] = hashlib.sha256(fh.read()).hexdigest()
    info["rtlsdr_modules_in_process"] = loaded_rtlsdr_modules()
    info["isolated"] = (len(info["rtlsdr_modules_in_process"]) == 1
                        and os.path.normcase(info["rtlsdr_modules_in_process"][0]) == os.path.normcase(os.path.abspath(p)))
    ver = C.windll.version
    n = ver.GetFileVersionInfoSizeW(p, None)
    if n:
        buf = C.create_string_buffer(n)
        ver.GetFileVersionInfoW(p, 0, n, buf)
        for key in ("FileVersion", "FileDescription", "ProductName"):
            ptr, ln = C.c_void_p(), W.UINT()
            if ver.VerQueryValueW(buf, f"\\StringFileInfo\\040904b0\\{key}", C.byref(ptr), C.byref(ln)) and ln.value:
                info[key] = C.wstring_at(ptr, ln.value).rstrip("\0")
    return info


def enumerate_devices(lib):
    devs = []
    for i in range(lib.rtlsdr_get_device_count()):
        m, p, s = (C.create_string_buffer(256) for _ in range(3))
        rc = lib.rtlsdr_get_device_usb_strings(i, m, p, s)
        devs.append({"index": i, "name": (lib.rtlsdr_get_device_name(i) or b"").decode(errors="replace"),
                     "manufacturer": m.value.decode(errors="replace"), "product": p.value.decode(errors="replace"),
                     "serial": s.value.decode(errors="replace"), "usb_strings_rc": rc})
    return devs


class DriverLog:
    """Redirect C-runtime stderr (fd 2) into a pipe; drain without blocking."""

    def __init__(self):
        self._k32 = C.windll.kernel32
        self._k32.PeekNamedPipe.argtypes = [W.HANDLE, C.c_void_p, W.DWORD, C.c_void_p, C.POINTER(W.DWORD), C.c_void_p]
        sys.stderr.flush()
        self._saved = os.dup(2)
        self._r, w = os.pipe()
        os.dup2(w, 2)
        os.close(w)
        # Python's own stderr keeps going to the real console
        sys.stderr = os.fdopen(os.dup(self._saved), "w", buffering=1)
        self._h = msvcrt.get_osfhandle(self._r)
        self.all = []

    def drain(self):
        """Return list of complete lines written since the last drain."""
        avail = W.DWORD(0)
        if not self._k32.PeekNamedPipe(self._h, None, 0, None, C.byref(avail), None) or avail.value == 0:
            return []
        text = os.read(self._r, avail.value).decode(errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        self.all.extend(lines)
        return lines

    def close(self):
        rest = self.drain()
        os.dup2(self._saved, 2)
        os.close(self._saved)
        os.close(self._r)
        return rest


class Device:
    """Thin owner of one opened rtlsdr handle."""

    def __init__(self, lib, index):
        self.lib, self.index = lib, index
        self.h = C.c_void_p()
        rc = lib.rtlsdr_open(C.byref(self.h), index)
        if rc != 0:
            raise OSError(f"rtlsdr_open({index}) failed rc={rc}")

    def info(self):
        lib, h = self.lib, self.h
        m, p, s = (C.create_string_buffer(256) for _ in range(3))
        lib.rtlsdr_get_usb_strings(h, m, p, s)
        rx, tx = C.c_uint32(), C.c_uint32()
        lib.rtlsdr_get_xtal_freq(h, C.byref(rx), C.byref(tx))
        n = lib.rtlsdr_get_tuner_gains(h, None)
        gains = (C.c_int * max(n, 1))()
        lib.rtlsdr_get_tuner_gains(h, gains)
        return {"index": self.index, "manufacturer": m.value.decode(errors="replace"),
                "product": p.value.decode(errors="replace"), "serial": s.value.decode(errors="replace"),
                "tuner": TUNERS.get(lib.rtlsdr_get_tuner_type(h), "?"),
                "rtl_xtal_hz": rx.value, "tuner_xtal_hz": tx.value,
                "freq_correction_ppm": lib.rtlsdr_get_freq_correction(h),
                "gains_tenth_db": list(gains[:n])}

    def configure(self, rate, freq, gain_tenth_db=None):
        """Sample rate, centre frequency and gain (None = tuner AGC)."""
        lib, h = self.lib, self.h
        if lib.rtlsdr_set_sample_rate(h, rate) != 0:
            raise OSError(f"sample rate {rate} rejected")
        if gain_tenth_db is None:
            lib.rtlsdr_set_tuner_gain_mode(h, 0)
        else:
            lib.rtlsdr_set_tuner_gain_mode(h, 1)
            lib.rtlsdr_set_tuner_gain(h, gain_tenth_db)
        lib.rtlsdr_set_agc_mode(h, 0)
        rc = lib.rtlsdr_set_center_freq(h, freq)
        lib.rtlsdr_reset_buffer(h)
        return {"actual_rate": lib.rtlsdr_get_sample_rate(h), "set_freq_rc": rc,
                "center_freq": lib.rtlsdr_get_center_freq(h), "gain_tenth_db": lib.rtlsdr_get_tuner_gain(h)}

    def close(self):
        if self.h:
            self.lib.rtlsdr_close(self.h)
            self.h = C.c_void_p()
