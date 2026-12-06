"""Is a full-screen window in front, on its own monitor? Pure geometry plus a
one-shot Win32 query. No Qt, no state; `None` means "could not tell"."""
from __future__ import annotations

import ctypes

try:
    from ctypes import wintypes as _wt

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", _wt.DWORD), ("rcMonitor", _wt.RECT),
                    ("rcWork", _wt.RECT), ("dwFlags", _wt.DWORD)]
except (ImportError, ValueError):     # wintypes is Windows-only
    _wt = None
    _MONITORINFO = None

_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_GWL_STYLE = -16
_MONITOR_DEFAULTTONULL = 0
# The desktop itself (wallpaper and icons) is a borderless window the size of
# the screen; it is the shell, not a full-screen app.
_SHELL_CLASSES = frozenset({"Progman", "WorkerW"})


def covers_monitor(window: "tuple[int, int, int, int]",
                   monitor: "tuple[int, int, int, int]", style: int,
                   zoomed: bool = False) -> bool:
    """A window rect (left, top, right, bottom) is full screen on a monitor
    rect: it covers all of it and is not a maximised window. A maximised
    window keeps its title bar -- or, drawing its own, its sizing frame --
    and only covers the screen when the taskbar auto-hides."""
    if style & _WS_CAPTION == _WS_CAPTION:
        return False
    if zoomed and style & _WS_THICKFRAME:
        return False
    return (window[0] <= monitor[0] and window[1] <= monitor[1]
            and window[2] >= monitor[2] and window[3] >= monitor[3])


def _real_user32():
    if _wt is None:
        return None
    try:
        u = ctypes.WinDLL("user32", use_last_error=True)
        HWND, BOOL, RECT = _wt.HWND, _wt.BOOL, _wt.RECT
        for name, args, res in (
                ("GetForegroundWindow", [], HWND),
                ("GetShellWindow", [], HWND),
                ("GetWindowRect", [HWND, ctypes.POINTER(RECT)], BOOL),
                ("GetWindowLongW", [HWND, ctypes.c_int], ctypes.c_long),
                ("IsZoomed", [HWND], BOOL),
                ("GetClassNameW", [HWND, _wt.LPWSTR, ctypes.c_int], ctypes.c_int),
                ("MonitorFromWindow", [HWND, _wt.DWORD], _wt.HMONITOR),
                ("GetMonitorInfoW", [_wt.HMONITOR, ctypes.POINTER(_MONITORINFO)], BOOL)):
            fn = getattr(u, name)
            fn.argtypes, fn.restype = args, res
        return u
    except (AttributeError, OSError):
        return None


def foreground_covers_monitor(user32=None) -> "bool | None":
    """Does the foreground window cover its own monitor as a full-screen app?
    `user32` is a test seam. `None` on any failure or off Windows."""
    u = user32 if user32 is not None else _real_user32()
    if not u or _wt is None:
        return None
    try:
        fg = u.GetForegroundWindow()
        if not fg or fg == u.GetShellWindow():
            return False
        name = ctypes.create_unicode_buffer(64)
        if u.GetClassNameW(fg, name, 64) and name.value in _SHELL_CLASSES:
            return False
        monitor = u.MonitorFromWindow(fg, _MONITOR_DEFAULTTONULL)
        if not monitor:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        rect = _wt.RECT()
        if not (u.GetMonitorInfoW(monitor, ctypes.byref(info))
                and u.GetWindowRect(fg, ctypes.byref(rect))):
            return None
        m = info.rcMonitor
        return covers_monitor((rect.left, rect.top, rect.right, rect.bottom),
                              (m.left, m.top, m.right, m.bottom),
                              u.GetWindowLongW(fg, _GWL_STYLE) & 0xFFFFFFFF,
                              bool(u.IsZoomed(fg)))
    except (OSError, ValueError, TypeError, ctypes.ArgumentError):
        return None
