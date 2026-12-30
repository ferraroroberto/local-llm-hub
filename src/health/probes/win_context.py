"""What tells a waiting Windows process from a stuck or leftover one.

Two reads: which processes are services, and which own a window on this desktop
and whether it still answers. Each raises ``OSError`` when it could not be
taken, so a caller never mistakes "could not look" for "none".
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Dict, FrozenSet

_SC_MANAGER_ENUMERATE_SERVICE = 0x0004
_SERVICE_WIN32 = 0x30
_SERVICE_ACTIVE = 0x1
_ERROR_MORE_DATA = 234
_ENUM_BUFFER = 256 * 1024  # the most one EnumServicesStatusEx call accepts
_DWMWA_CLOAKED = 14


class _ServiceStatusProcess(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "dwServiceType", "dwCurrentState", "dwControlsAccepted", "dwWin32ExitCode", "dwServiceSpecificExitCode",
        "dwCheckPoint", "dwWaitHint", "dwProcessId", "dwServiceFlags")]


class _EnumServiceStatusProcess(ctypes.Structure):
    _fields_ = [("lpServiceName", ctypes.c_void_p), ("lpDisplayName", ctypes.c_void_p),
                ("status", _ServiceStatusProcess)]


def available() -> bool:
    return sys.platform == "win32"


def service_pids() -> FrozenSet[int]:
    """The pid of every running Windows service, from one service-manager enumeration.

    One call rather than a query per service: a service that refuses to be opened
    would otherwise go missing and read as an ordinary process."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenSCManagerW.restype = wintypes.HANDLE
    advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]
    advapi32.EnumServicesStatusExW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        wintypes.LPCWSTR]
    manager = advapi32.OpenSCManagerW(None, None, _SC_MANAGER_ENUMERATE_SERVICE)
    if not manager:
        raise ctypes.WinError(ctypes.get_last_error())
    pids = set()
    try:
        buf = ctypes.create_string_buffer(_ENUM_BUFFER)
        needed, count, resume = wintypes.DWORD(0), wintypes.DWORD(0), wintypes.DWORD(0)
        while True:
            done = advapi32.EnumServicesStatusExW(
                manager, 0, _SERVICE_WIN32, _SERVICE_ACTIVE, buf, len(buf),
                ctypes.byref(needed), ctypes.byref(count), ctypes.byref(resume), None)
            error = ctypes.get_last_error()
            if not done and error != _ERROR_MORE_DATA:
                raise ctypes.WinError(error)
            rows = ctypes.cast(buf, ctypes.POINTER(_EnumServiceStatusProcess))
            pids.update(int(rows[i].status.dwProcessId) for i in range(count.value))
            if done:
                break
    finally:
        advapi32.CloseServiceHandle(manager)
    pids.discard(0)
    if not pids:
        raise OSError("the service manager listed no running service")
    return frozenset(pids)


def windows_responding() -> Dict[int, bool]:
    """``{pid: whether every window it shows still answers}`` on this desktop.

    A cloaked window is skipped: a suspended Store app keeps one that never
    answers, and it is asleep, not stuck. No window at all means this process
    cannot see the desktop (a service session), which is a failed read."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    responding: Dict[int, bool] = {}

    def visit(hwnd: int, _param: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            cloaked, pid = wintypes.DWORD(0), wintypes.DWORD(0)
            dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not cloaked.value and pid.value:
                responding[pid.value] = responding.get(pid.value, True) and not user32.IsHungAppWindow(hwnd)
        return True

    if not user32.EnumWindows(callback_type(visit), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not responding:
        raise OSError("no window is visible from this session")
    return responding
