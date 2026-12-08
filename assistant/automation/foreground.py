"""Bring a window to the front, and say whether it got there (KI-56).

Windows may refuse `SetForegroundWindow` from a process that does not hold the
foreground, and it refuses quietly. So every attempt is checked, and a stronger
one is tried only after the weaker one has failed.
"""

import asyncio
import ctypes
import logging

logger = logging.getLogger("foreground")

FOCUS_ERROR = "Error: could not bring the window to the front"
FOCUS_FAILED_WORDS = "I couldn't bring that window to the front"

_SW_RESTORE = 9
_VK_MENU = 0x12
_VK_UNASSIGNED = 0xE8  # no key; only keeps Alt from counting as a lone tap
_KEYEVENTF_KEYUP = 0x0002
_GA_ROOTOWNER = 3
_SETTLE_SECS = 0.15


def _in_front(user32, hwnd) -> bool:
    """Is `hwnd`, or a dialog it owns, the foreground window?"""
    current = user32.GetForegroundWindow()
    return bool(current) and (
        current == hwnd or user32.GetAncestor(current, _GA_ROOTOWNER) == hwnd)


def _plain(user32, hwnd) -> None:
    user32.SetForegroundWindow(hwnd)


def _with_alt(user32, hwnd) -> None:
    # A held Alt counts as input, which lifts the foreground lock.
    user32.keybd_event(_VK_MENU, 0, 0, 0)
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        # The release lands in the window that now has focus. On its own it
        # opens that window's menu, and the next keystrokes drive the menu.
        user32.keybd_event(_VK_UNASSIGNED, 0, 0, 0)
        user32.keybd_event(_VK_UNASSIGNED, 0, _KEYEVENTF_KEYUP, 0)
        user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)


def _attached(user32, hwnd) -> None:
    # Share the foreground thread's input state for the length of the request.
    ours = ctypes.windll.kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    joined = bool(theirs) and theirs != ours and bool(
        user32.AttachThreadInput(ours, theirs, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if joined:
            user32.AttachThreadInput(ours, theirs, False)


# Alt last: it is the only one that presses a key.
_ATTEMPTS = (("request", _plain), ("attach", _attached), ("alt", _with_alt))


async def bring_to_front(hwnd, user32=None) -> bool:
    user32 = user32 or ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    if _in_front(user32, hwnd):
        return True
    for label, attempt in _ATTEMPTS:
        try:
            attempt(user32, hwnd)
        except Exception as e:
            logger.debug(f"[FOCUS] {label} raised: {type(e).__name__}: {e}")
        await asyncio.sleep(_SETTLE_SECS)
        if _in_front(user32, hwnd):
            logger.info(f"[FOCUS] window brought to front ({label})")
            return True
        logger.info(f"[FOCUS] window not in front after {label}")
    return False
