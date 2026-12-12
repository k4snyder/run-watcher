"""Windows host readers (no thresholds here): stdlib ctypes only, every call injectable for tests.

Windows has no load average: CPU busy percent comes from GetSystemTimes deltas (kernel time includes idle).
Thermal data is not available without WMI or vendor drivers: reported as unsupported.
"""
import ctypes
import os
import time

_K32 = None


def _k32():
    """kernel32 with explicit signatures: default c_int return types truncate 64-bit HANDLEs."""
    global _K32
    if _K32 is None:
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        k.GetExitCodeProcess.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        k.CloseHandle.restype = w.BOOL
        for name in ("GlobalMemoryStatusEx", "GetSystemPowerStatus"):
            getattr(k, name).argtypes = [ctypes.c_void_p]
            getattr(k, name).restype = w.BOOL
        k.GetSystemTimes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        k.GetSystemTimes.restype = w.BOOL
        _K32 = k
    return _K32


def _mem_status():
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not _k32().GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx failed")
    return {"total_phys": st.ullTotalPhys, "avail_phys": st.ullAvailPhys,
            "total_page": st.ullTotalPageFile, "avail_page": st.ullAvailPageFile}


def _power_status():
    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    st = SYSTEM_POWER_STATUS()
    if not _k32().GetSystemPowerStatus(ctypes.byref(st)):
        raise OSError("GetSystemPowerStatus failed")
    return {"ac": st.ACLineStatus, "flag": st.BatteryFlag, "percent": st.BatteryLifePercent}


def _system_times():
    class FILETIME(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]
    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    if not _k32().GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError("GetSystemTimes failed")
    v = lambda f: (f.hi << 32) | f.lo  # noqa: E731
    return v(idle), v(kernel), v(user)


def pid_alive(pid):
    """OpenProcess + GetExitCodeProcess (os.kill(pid, 0) would send CTRL_C_EVENT on Windows)."""
    pid = int(pid)
    if pid <= 0 or pid > 0xFFFFFFFF:
        return False
    k = _k32()
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists, we may not look (as POSIX EPERM)
    try:
        from ctypes import wintypes
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def memory_from(ms):
    """Free % of RAM, and the page file's own use (commit beyond RAM), not the whole commit limit."""
    free_pct = round(100.0 * ms["avail_phys"] / ms["total_phys"], 1) if ms["total_phys"] else None
    page_total = max(0, ms["total_page"] - ms["total_phys"])
    commit_used = ms["total_page"] - ms["avail_page"]
    phys_used = ms["total_phys"] - ms["avail_phys"]
    page_used = max(0, commit_used - phys_used)
    gb = 1024 ** 3
    return ({"free_pct": free_pct, "source": "GlobalMemoryStatusEx"},
            {"total_gb": round(page_total / gb, 2), "used_gb": round(min(page_used, page_total) / gb, 2)})


def battery_from(ps):
    if ps["flag"] == 128 or (ps["flag"] == 255 and ps["percent"] == 255):  # no system battery (desktops, VMs)
        return {"present": False, "on_ac": ps["ac"] != 0}
    return {"present": True, "on_ac": ps["ac"] == 1, "percent": None if ps["percent"] == 255 else ps["percent"],
            "state": "charging" if ps["flag"] & 8 else ("discharging" if ps["ac"] == 0 else "ac")}


def busy_pct(t0, t1):
    i0, k0, u0 = t0
    i1, k1, u1 = t1
    total = (k1 - k0) + (u1 - u0)  # kernel time includes idle time
    if total <= 0:
        return None
    return round(100.0 * (total - (i1 - i0)) / total, 1)


def read(ctx, mem=None, power=None, times=None, sleep=time.sleep):
    mem = mem or _mem_status
    power = power or _power_status
    times = times or _system_times
    out = {}
    out["memory"], out["swap"] = memory_from(mem())
    out["battery"] = battery_from(power())
    out["thermal"] = {"unsupported": True}
    prev = (ctx.get("state") or {}).get("win_cpu_times")
    cur = times()
    if not prev:
        sleep(0.5)
        prev, cur = cur, times()
    out["cpu_busy_pct"] = busy_pct(prev, cur)
    if ctx.get("state") is not None:
        ctx["state"]["win_cpu_times"] = list(cur)
    return out


def supported():
    return os.name == "nt"
