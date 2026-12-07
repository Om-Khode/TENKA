"""Seconds since the last keyboard or mouse input, system wide. One Win32 query,
no hook; `None` means "could not tell"."""
from __future__ import annotations

import ctypes


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


def seconds_since_any_input(user32=None, kernel32=None) -> "float | None":
    """`user32` and `kernel32` are test seams."""
    try:
        user32 = user32 or ctypes.windll.user32
        kernel32 = kernel32 or ctypes.windll.kernel32
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        # Both are 32-bit millisecond counters that wrap every 49.7 days.
        return ((kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except (AttributeError, OSError, ctypes.ArgumentError):
        return None
