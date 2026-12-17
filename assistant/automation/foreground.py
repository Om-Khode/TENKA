"""Bring a window to the front, and say whether it got there (KI-56).

Windows may refuse `SetForegroundWindow` from a process that does not hold the
foreground, and it refuses quietly. So every attempt is checked, and a stronger
one is tried only after the weaker one has failed.
"""

import asyncio
import ctypes
import logging
from ctypes import wintypes

logger = logging.getLogger("foreground")

FOCUS_ERROR = "Error: could not bring the window to the front"
FOCUS_FAILED_WORDS = "I couldn't bring that window to the front"

_SW_RESTORE = 9
_VK_MENU = 0x12
_VK_UNASSIGNED = 0xE8  # no key; only keeps Alt from counting as a lone tap
_KEYEVENTF_KEYUP = 0x0002
_GA_ROOTOWNER = 3
_SETTLE_SECS = 0.15

_GW_HWNDPREV = 3
_GW_OWNER = 4
_DWMWA_CLOAKED = 14
_SM_VIRTUALSCREEN = (76, 77, 78, 79)  # left, top, width, height
# Windows Store apps live in a frame window of this class, hosted by a shared
# process. It is a Windows mechanism, not an app: every such app has one.
_UWP_FRAME_CLASS = "ApplicationFrameWindow"
# Seconds to wait before each re-check of a window that looked hidden.
_WATCH_DELAYS = (1.0, 2.0, 5.0)
_watchers: set = set()


def _in_front(user32, hwnd) -> bool:
    """Is `hwnd`, or a dialog it owns, the foreground window?"""
    current = user32.GetForegroundWindow()
    return bool(current) and (
        current == hwnd or user32.GetAncestor(current, _GA_ROOTOWNER) == hwnd)


def waiting_dialog(user32=None) -> str | None:
    """Title of the modal dialog in front, or None.

    Modal is Windows' own arrangement: the window has an owner, and the owner is
    disabled until the dialog is answered. No app or dialog is named here.
    """
    try:
        user32 = user32 or ctypes.windll.user32
        front = user32.GetForegroundWindow()
        owner = user32.GetWindow(front, _GW_OWNER) if front else None
        if not owner or user32.IsWindowEnabled(owner):
            return None
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(front, title, 256)
        return title.value.strip() or "dialog"
    except Exception as e:
        logger.debug(f"could not look for a waiting dialog: {e}")
        return None


# ─── Has a window gone? ──────────────────────────────────────────────────────

def handle_of(title: str) -> int | None:
    """The one window called `title`; None when there is none or no telling."""
    try:
        import pygetwindow as gw

        found = gw.getWindowsWithTitle(title)
        found = [w for w in found if w.title == title] or found
        return found[0]._hWnd if len(found) == 1 else None
    except Exception as e:
        logger.debug(f"could not look up the window '{title}': {e}")
        return None


def front_handle() -> int | None:
    try:
        return ctypes.windll.user32.GetForegroundWindow() or None
    except Exception as e:
        logger.debug(f"could not read the front window: {e}")
        return None


def is_gone(hwnd: int, user32=None) -> bool:
    """Destroyed, or hidden as a program closed to the tray is. A minimised
    window is neither."""
    try:
        user32 = user32 or ctypes.windll.user32
        return not (user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd))
    except Exception as e:
        logger.debug(f"could not ask about window {hwnd}: {e}")
        return False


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


# ─── Is it really on screen? ─────────────────────────────────────────────────
#
# Windows says a window is "in front" when it is the foreground window. That can
# be true of a window nothing is drawn for: cloaked by the shell, minimized,
# off every monitor, or under another window. A window brought to front is
# looked at once more, and only a suspicious one (or a Store-app frame, whose
# first draw is the usual suspect) is written to the log.

def _cloaked(hwnd):
    """0 when shown; otherwise the reason the shell is hiding it. None: unknown."""
    value = ctypes.c_int(0)
    failed = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return None if failed else value.value


def _rect(user32, hwnd):
    box = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(box)):
        return None
    return (box.left, box.top, box.right, box.bottom)


def _text(fn, hwnd) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    fn(hwnd, buffer, 256)
    return buffer.value


def _process_name(user32, hwnd):
    import psutil
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return psutil.Process(pid.value).name() if pid.value else None


def _area(rect) -> int:
    return max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])


def _overlap(a, b) -> int:
    return _area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def _covered_by(user32, hwnd, rect):
    """(class, process) of the first visible window above `hwnd` that hides most
    of it, or None."""
    if not rect or not _area(rect):
        return None
    above = user32.GetWindow(hwnd, _GW_HWNDPREV)
    for _ in range(100):
        if not above:
            return None
        if (user32.IsWindowVisible(above) and not user32.IsIconic(above)
                and not _cloaked(above)):
            other = _rect(user32, above)
            if other and _overlap(other, rect) * 2 > _area(rect):
                return (_text(user32.GetClassNameW, above), _process_name(user32, above))
        above = user32.GetWindow(above, _GW_HWNDPREV)
    return None


def _children(user32, hwnd):
    """(class, visible, cloaked, process) of each child window."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(child, _lparam):
        try:
            found.append((_text(user32.GetClassNameW, child),
                          bool(user32.IsWindowVisible(child)),
                          _cloaked(child), _process_name(user32, child)))
        except Exception:
            pass
        return True

    user32.EnumChildWindows(hwnd, collect, 0)
    return found[:6]


def window_state(user32, hwnd) -> dict:
    """What `hwnd` looks like right now. A value that cannot be read is None."""
    state = {"hwnd": hwnd}

    def read(key, fn):
        try:
            state[key] = fn()
        except Exception:
            state[key] = None

    read("visible", lambda: bool(user32.IsWindowVisible(hwnd)))
    read("iconic", lambda: bool(user32.IsIconic(hwnd)))
    read("cloaked", lambda: _cloaked(hwnd))
    read("rect", lambda: _rect(user32, hwnd))
    read("foreground", lambda: _in_front(user32, hwnd))
    read("class", lambda: _text(user32.GetClassNameW, hwnd))
    read("title", lambda: _text(user32.GetWindowTextW, hwnd))
    read("process", lambda: _process_name(user32, hwnd))
    read("covered_by", lambda: _covered_by(user32, hwnd, state["rect"]))
    try:
        left, top, width, height = (user32.GetSystemMetrics(m) for m in _SM_VIRTUALSCREEN)
        state["screen"] = (left, top, left + width, top + height)
    except Exception:
        state["screen"] = None
    if state.get("class") == _UWP_FRAME_CLASS:
        read("children", lambda: _children(user32, hwnd))
    return state


def hidden_reasons(state: dict) -> list[str]:
    """Why this window may not be on screen. Empty when it is, or when nothing
    could be read: an unknown is not a suspicion."""
    reasons = []
    if state.get("visible") is False:
        reasons.append("not visible")
    if state.get("iconic"):
        reasons.append("minimized")
    if state.get("cloaked"):
        reasons.append(f"cloaked({state['cloaked']})")
    rect = state.get("rect")
    if rect is not None:
        if _area(rect) == 0:
            reasons.append("empty rect")
        elif state.get("screen"):
            screen = state["screen"]
            if (rect[2] <= screen[0] or rect[0] >= screen[2]
                    or rect[3] <= screen[1] or rect[1] >= screen[3]):
                reasons.append("off screen")
    if state.get("foreground") is False:
        reasons.append("not the foreground window")
    if state.get("covered_by"):
        reasons.append("covered by %s (%s)" % tuple(state["covered_by"]))
    return reasons


def _describe(state: dict) -> str:
    parts = [f"{key}={state.get(key)!r}" for key in (
        "hwnd", "class", "title", "process", "visible", "iconic", "cloaked",
        "rect", "foreground", "covered_by")]
    if state.get("children"):
        parts.append(f"children={state['children']!r}")
    return " ".join(parts)


async def _watch(user32, hwnd) -> None:
    """Look again after a moment: does a hidden window come good by itself?"""
    waited = 0.0
    reasons: list[str] = []
    state: dict = {}
    for delay in _WATCH_DELAYS:
        await asyncio.sleep(delay)
        waited += delay
        try:
            state = window_state(user32, hwnd)
        except Exception:
            return
        reasons = hidden_reasons(state)
        if not reasons:
            logger.info(f"[FOCUS] window {hwnd} became visible after {waited:g}s")
            return
    logger.warning(f"[FOCUS] window {hwnd} still hidden after {waited:g}s "
                   f"({', '.join(reasons)}): {_describe(state)}")


def _report(user32, hwnd) -> None:
    """Log a window that may not be on screen. Never raises, never blocks."""
    try:
        state = window_state(user32, hwnd)
        reasons = hidden_reasons(state)
        if reasons:
            logger.warning("[FOCUS] brought to front but may not be on screen "
                           f"({', '.join(reasons)}): {_describe(state)}")
            task = asyncio.get_running_loop().create_task(_watch(user32, hwnd))
            _watchers.add(task)
            task.add_done_callback(_watchers.discard)
        elif state.get("class") == _UWP_FRAME_CLASS:
            logger.info(f"[FOCUS] Store-app window state: {_describe(state)}")
    except Exception as e:
        logger.debug(f"[FOCUS] could not read the window state: {type(e).__name__}: {e}")


async def bring_to_front(hwnd, user32=None) -> bool:
    user32 = user32 or ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    if _in_front(user32, hwnd):
        _report(user32, hwnd)
        return True
    for label, attempt in _ATTEMPTS:
        try:
            attempt(user32, hwnd)
        except Exception as e:
            logger.debug(f"[FOCUS] {label} raised: {type(e).__name__}: {e}")
        await asyncio.sleep(_SETTLE_SECS)
        if _in_front(user32, hwnd):
            logger.info(f"[FOCUS] window brought to front ({label})")
            _report(user32, hwnd)
            return True
        logger.info(f"[FOCUS] window not in front after {label}")
    return False
