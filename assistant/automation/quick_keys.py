"""quick_keys.py — press a standard key command in the window the person is using.

"scroll down" or "next tab" is one keystroke that Windows and browsers already
agree on, so it needs no screenshot and no model. `regex_router.key_command`
says which keys; this decides which window gets them and presses once.

The reply says what was pressed. Input being sent is all that is known here, so
no effect is claimed.
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from dataclasses import dataclass

from ..core.abort import abort
from ..core.known_apps import APP_FACTS, get_apps_by_category
from .activity_watcher import _own_process
from .foreground import _cloaked, _process_name, _text, bring_to_front, waiting_dialog
from .outcome import waiting_note

logger = logging.getLogger("quick_keys")

_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
# The desktop itself: a Windows mechanism, present on every machine.
_DESKTOP_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd"})

# Tabs mean the browser, wherever the person is: other programs give these keys
# their own meanings, or none. Which programs are browsers is KNOWN_APPS data.
_TAB_KEYS = frozenset({"ctrl+t", "ctrl+w", "ctrl+tab", "ctrl+shift+tab"})

_KEY_NAMES = {
    "pagedown": "Page Down", "pageup": "Page Up", "left": "Left Arrow",
    "right": "Right Arrow", "f5": "F5", "=": "Plus", "-": "Minus",
}


@dataclass(frozen=True)
class Window:
    hwnd: int
    title: str = ""
    cls: str = ""
    own: bool = False
    visible: bool = True
    minimized: bool = False
    cloaked: bool = False
    topmost: bool = False
    tool: bool = False
    exe: str = ""


_FLAGS = ("own", "minimized", "cloaked", "topmost", "tool")


def _usable(w: Window) -> bool:
    return (w.visible and not w.own and not w.minimized and not w.cloaked
            and not w.tool and bool(w.title) and w.cls not in _DESKTOP_CLASSES)


def _browser_exes() -> "frozenset[str]":
    return frozenset(APP_FACTS[n].exe for n in get_apps_by_category("browser")
                     if n in APP_FACTS and APP_FACTS[n].exe)


def _exe(user32, hwnd) -> str:
    try:
        return (_process_name(user32, hwnd) or "").lower()
    except Exception:  # gone, or not ours to inspect
        return ""


def pick_target(windows: "list[Window]", foreground: int) -> "Window | None":
    """The window in front, unless it is TENKA's own (the notch has focus while
    the person types to her); then the highest ordinary window under it.
    Always-on-top windows are overlays unless the person is in one."""
    for w in windows:
        if w.hwnd == foreground and _usable(w):
            return w
    return next((w for w in windows if _usable(w) and not w.topmost), None)


def _console_window() -> int:
    return ctypes.windll.kernel32.GetConsoleWindow() or 0


def list_windows(user32=None) -> "tuple[list[Window], int]":
    """Top-level windows from the front backwards, and the foreground handle."""
    user32 = user32 or ctypes.windll.user32
    # A console window of her own is not a child of hers, so Windows is asked.
    # Only that window: inside an editor or a terminal app this is a hidden
    # stand-in, and the window hosting it is the person's, not TENKA's.
    console = _console_window()
    own: dict[int, bool] = {}
    handles: list[int] = []
    # EnumWindows, not a GetWindow walk: a window closing mid-walk (a tab just
    # shut) ends that walk early and hides everything behind it.
    collect = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(
        lambda hwnd, _: handles.append(hwnd) or True)
    user32.EnumWindows(collect, 0)
    windows: list[Window] = []
    for hwnd in handles:
        if user32.IsWindowVisible(hwnd):
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in own:
                own[pid.value] = _own_process(pid.value)
            style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            windows.append(Window(
                hwnd=hwnd,
                title=_text(user32.GetWindowTextW, hwnd),
                cls=_text(user32.GetClassNameW, hwnd),
                own=own[pid.value] or hwnd == console,
                minimized=bool(user32.IsIconic(hwnd)),
                cloaked=bool(_cloaked(hwnd)),
                topmost=bool(style & _WS_EX_TOPMOST),
                tool=bool(style & _WS_EX_TOOLWINDOW),
                exe=_exe(user32, hwnd),
            ))
    return windows, user32.GetForegroundWindow()


def front_window() -> "Window | None":
    """The window the person is using."""
    return pick_target(*list_windows())


def _press(keys: str) -> str:
    # The vision agent's presser, so TENKA's own typing is marked as hers.
    from .vision.agent import keyboard_press
    return keyboard_press(keys)


def _aborted() -> bool:
    return abort.is_aborted()


def _label(keys: str) -> str:
    return "+".join(_KEY_NAMES.get(k, k.title()) for k in keys.split("+"))


def _failed(reason: str, reply: str) -> str:
    """Mark the turn as failed, so it is not stored as one that worked."""
    try:
        from .. import telemetry
        telemetry.mark_action_failure("QuickKeyFailed", reason)
    except Exception as e:
        logger.debug(f"[keys] failure marking failed: {e}")
    return reply


async def run(keys: str) -> str:
    """Focus the person's window and press `keys` once."""
    windows, foreground = list_windows()
    wanted = _browser_exes() if keys in _TAB_KEYS else None
    target = pick_target(
        [w for w in windows if wanted is None or w.exe in wanted], foreground)
    if target is None:
        # Class and flags only: a title is the person's own content.
        logger.info("[keys] no window for %s among %d: %s", keys, len(windows), "; ".join(
            f"{w.cls}[{' '.join(f for f in _FLAGS if getattr(w, f)) or 'untitled' * (not w.title)}]"
            for w in windows[:30]))
        kind = "a window to send that to" if wanted is None else "a browser window"
        return _failed("no window", f"I couldn't find {kind}.")
    if not await bring_to_front(target.hwnd):
        return _failed("no focus", "Sorry, I couldn't bring that window to the front.")
    if _aborted():
        return "Stopped before pressing anything."
    result = _press(keys)
    if result.startswith("Failed"):
        return _failed(result, "Sorry, I couldn't press that key.")
    reply = f"Pressed {_label(keys)}."
    title = waiting_dialog()
    if title:
        reply = f"{reply[:-1]}, but {waiting_note(title)}."
    logger.info(f"[keys] {keys} -> {reply}")
    return reply
