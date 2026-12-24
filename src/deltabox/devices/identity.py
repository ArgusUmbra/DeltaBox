"""Stable receiver identity on Windows when EEPROM serials are duplicated.

Both V3 dongles report serial "00000001" (DualRTLDiagnostic finding), so
librtlsdr's index order is the only thing apps normally see, and it can change
after replugging.  Delta Box identifies a receiver by its **physical USB port
path** (DEVPKEY_Device_LocationPaths of the composite device).

Mapping librtlsdr index -> port path ("exclusive-open probe"):
  1. rtlsdr_open(index) claims the WinUSB interface (MI_00) of one dongle.
  2. For every RTL MI_00 interface we try CreateFile(GENERIC_READ|WRITE).
     WinUSB allows a single open handle, so exactly the claimed interface fails
     (ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION); the others succeed and are
     closed immediately.
No USB transfer is issued by the probe and nothing persistent is changed.
"""
import ctypes as C
import ctypes.wintypes as W
import json
import subprocess
import winreg

RTL_IFACE_PREFIX = "USB\\VID_0BDA&PID_2838&MI_00\\"

_PS_TOPOLOGY = r"""
$ErrorActionPreference='SilentlyContinue'
$out=@()
foreach($d in Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_0BDA&PID_2838&MI_00\*' }){
  $parent=(Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Parent).Data
  $chain=@(); $cur=$parent
  while($cur -and $cur -notlike 'PCI*' -and $chain.Count -lt 8){
    $pd=Get-PnpDevice -InstanceId $cur
    $chain+= [ordered]@{ id=$cur; name=$pd.FriendlyName;
       location=(Get-PnpDeviceProperty -InstanceId $cur -KeyName DEVPKEY_Device_LocationInfo).Data;
       desc=(Get-PnpDeviceProperty -InstanceId $cur -KeyName DEVPKEY_Device_BusReportedDeviceDesc).Data }
    $cur=(Get-PnpDeviceProperty -InstanceId $cur -KeyName DEVPKEY_Device_Parent).Data
  }
  $paths=(Get-PnpDeviceProperty -InstanceId $parent -KeyName DEVPKEY_Device_LocationPaths).Data
  $out+= [ordered]@{ interface_id=$d.InstanceId; status=$d.Status; service=(Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Service).Data;
     driver_version=(Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_DriverVersion).Data;
     driver_provider=(Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_DriverProvider).Data;
     composite_id=$parent; location_paths=@($paths); chain=$chain }
}
ConvertTo-Json -Depth 6 -InputObject @($out)
"""


def usb_topology():
    """Present RTL2832U WinUSB interfaces with parent chain (read-only PnP queries)."""
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_TOPOLOGY],
                       capture_output=True, text=True, timeout=60)
    data = json.loads(r.stdout or "[]")
    if isinstance(data, dict):
        data = [data]
    for d in data:
        d["port_path"] = (d.get("location_paths") or [None])[0]
        d["interface_paths"] = interface_paths(d["interface_id"])
    return sorted(data, key=lambda d: d["port_path"] or "")


def interface_paths(instance_id):
    """Device-interface symbolic links for one PnP instance (CM_Get_Device_Interface_List)."""
    key = "SYSTEM\\CurrentControlSet\\Enum\\" + instance_id + "\\Device Parameters"
    guids = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
            for name in ("DeviceInterfaceGUIDs", "DeviceInterfaceGUID"):
                try:
                    v, _ = winreg.QueryValueEx(k, name)
                    guids += v if isinstance(v, list) else [v]
                except OSError:
                    pass
    except OSError:
        return []
    cfg = C.windll.cfgmgr32
    out = []
    for g in guids:
        guid = (C.c_byte * 16)()
        C.windll.ole32.CLSIDFromString(C.c_wchar_p(g), guid)
        size = W.ULONG()
        if cfg.CM_Get_Device_Interface_List_SizeW(C.byref(size), guid, C.c_wchar_p(instance_id), 0) != 0:
            continue
        buf = C.create_unicode_buffer(size.value + 1)
        if cfg.CM_Get_Device_Interface_ListW(guid, C.c_wchar_p(instance_id), buf, size.value, 0) == 0:
            out += [s for s in C.wstring_at(buf, size.value).split("\0") if s]
    return out


def is_claimed(path):
    """True if another handle holds the WinUSB interface (CreateFile denied)."""
    k32 = C.windll.kernel32
    k32.CreateFileW.restype = W.HANDLE
    GENERIC_RW = 0x80000000 | 0x40000000
    h = k32.CreateFileW(path, GENERIC_RW, 0x1 | 0x2, None, 3, 0x40000000, None)  # OPEN_EXISTING, OVERLAPPED
    if h in (None, W.HANDLE(-1).value, -1):
        err = k32.GetLastError()
        return True, err
    k32.CloseHandle(h)
    return False, 0


def map_indices(lib, topology):
    """Return {index: port_path or None} using the exclusive-open probe."""
    from .rtlsdr import Device
    result, evidence = {}, []
    for i in range(lib.rtlsdr_get_device_count()):
        dev = Device(lib, i)
        try:
            claimed = []
            for t in topology:
                for p in t["interface_paths"]:
                    c, err = is_claimed(p)
                    evidence.append({"index": i, "port_path": t["port_path"], "claimed": c, "err": err})
                    if c:
                        claimed.append(t["port_path"])
            result[i] = claimed[0] if len(claimed) == 1 else None
        finally:
            dev.close()
    return result, evidence
