"""target_window.py — a run that names an app clicks only in that app (KI-79).

The request's app lived only in the goal text, so a click was allowed anywhere
on screen: looking for a button one app did not have, the loop clicked a line
of text in another.

Generic: which app is meant comes from the request and the app table. Its
dialogs and menus count, being the same program or a window it owns. Where the
windows cannot be read, or the app has not been open yet, clicks are allowed as
before. Once it has been, closing it does not free them.

Nor may the run close that app unless the request asks: its main window's
close button, which Windows itself points out, and the closing shortcuts.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("computer_agent")

_GA_ROOT, _GW_OWNER = 2, 4
_WM_NCHITTEST, _HTCLOSE, _SMTO_ABORTIFHUNG = 0x84, 20, 2
_CLOSE_ASKED_RE = re.compile(r"\b(close|quit|exit|kill|shut)\b", re.IGNORECASE)
_CLOSING_KEYS = tuple(set(k.split("+")) for k in (
    "alt+f4", "ctrl+w", "ctrl+f4", "ctrl+q", "ctrl+shift+w"))
# "... in <app>" at the end. Only "in": "on" as often names a website.
_APP_LAST_RE = re.compile(r"\bin\s+(?:the\s+)?(\S+)\s*[.!?]?\s*$", re.IGNORECASE)

_target: str | None = None
_seen_open = False        # the target has had a window during this run
_may_close = False        # the request asks for something to be closed


def target_for(goal: str) -> str | None:
    """The one app a request says to work in, by its table name, or None."""
    from ...core.known_apps import KNOWN_APPS, resolve_app
    from ..router import _app_named_first

    name = _app_named_first(goal)[0]
    if not name:
        last = _APP_LAST_RE.search(goal)
        name = last.group(1).strip(".!?'\"").lower() if last else None
    found = resolve_app(name) if name else None
    if not found:
        return None
    text = goal.lower()
    mentioned = {
        app for app, entry in KNOWN_APPS.items()
        if any(re.search(rf"(?<![\w+]){re.escape(n)}(?![\w+])", text)
               for n in (app, *entry.aliases))}
    # A request about two apps has to click in both.
    return found[0] if mentioned <= {found[0]} else None


def set_goal(goal: str) -> None:
    global _target, _seen_open, _may_close
    _target = target_for(goal)
    _seen_open = False
    _may_close = bool(_CLOSE_ASKED_RE.search(goal))
    if _target:
        logger.info(f"[AGENT] clicks are kept inside: {_target}")
        try:
            _seen_open = _is_open(_target)
        except Exception as e:
            logger.debug(f"[AGENT] could not list windows: {e}")


def _is_open(app: str) -> bool:
    return any(_is_app(w, app) for w in _open_windows())


def clear() -> None:
    global _target
    _target = None


def target() -> str | None:
    return _target


def _is_app(window: tuple[str, str], app: str) -> bool:
    """Is (title, program) the app? A title is judged by its last part: a file
    can be named after any app."""
    from ...core.known_apps import KNOWN_APPS
    title, program = window
    entry = KNOWN_APPS.get(app)
    names = (app, *(entry.aliases if entry else ()))
    last = title.lower().rsplit(" - ", 1)[-1]
    for name in names:
        if re.search(rf"(?<![\w+]){re.escape(name)}(?![\w+])", last):
            return True
        short = name.replace(" ", "")
        if program == short or (len(short) >= 4 and short in program):
            return True
    return False


def _describe(hwnd: int) -> tuple[str, str]:
    import ctypes

    import psutil

    user32 = ctypes.windll.user32
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, len(title))
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    program = psutil.Process(pid.value).name().lower().removesuffix(".exe")
    return title.value, program


def _chain_of(hwnd: int) -> list[tuple[str, str]]:
    """The window's top-level window, then each window that owns it."""
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
    chain: list[tuple[str, str]] = []
    while hwnd and len(chain) < 8:
        chain.append(_describe(hwnd))
        hwnd = user32.GetWindow(hwnd, _GW_OWNER)
    return chain


def _chain_at(x: int, y: int) -> list[tuple[str, str]]:
    import ctypes
    from ctypes import wintypes

    hwnd = ctypes.windll.user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    return _chain_of(hwnd) if hwnd else []


def _foreground_chain() -> list[tuple[str, str]]:
    import ctypes

    hwnd = ctypes.windll.user32.GetForegroundWindow()
    return _chain_of(hwnd) if hwnd else []


def _is_close_button(x: int, y: int) -> bool:
    """Ask the window at (x, y) what is there. Programs that draw their own
    title bar answer too, since Windows needs it to treat the button as one."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return False
    hwnd = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
    where = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
    answer = ctypes.c_size_t()
    sent = user32.SendMessageTimeoutW(
        hwnd, _WM_NCHITTEST, 0, where, _SMTO_ABORTIFHUNG, 200, ctypes.byref(answer))
    return bool(sent) and answer.value == _HTCLOSE


def _open_windows() -> list[tuple[str, str]]:
    import pygetwindow as gw

    found: list[tuple[str, str]] = []
    for window in gw.getAllWindows():
        if not window.title.strip():
            continue
        try:
            found.append(_describe(window._hWnd))
        except Exception:        # one that closed, or may not be asked about
            continue
    return found


def _refusal(read_chain) -> str | None:
    global _seen_open
    if not _target:
        return None
    try:
        chain = read_chain()
        if not chain:
            return None
        if any(_is_app(w, _target) for w in chain):
            _seen_open = True
            return None
        still_open = _is_open(_target)
        if not still_open and not _seen_open:
            return None      # not open yet: opening it may take clicks elsewhere
        _seen_open = True
    except Exception as e:
        logger.warning(f"[AGENT] could not tell which window that is: {e}")
        return None
    where = chain[0][0] or chain[0][1]
    logger.warning(f"[AGENT] click refused: '{where}' is not {_target}")
    if not still_open:
        return (f"Failed: not clicked. {_target} is no longer open, and that is in "
                f"'{where}'. Open it again, or report that it was closed.")
    return (f"Failed: not clicked. That is in '{where}', not in {_target}. Use "
            f"focus_application(\"{_target}\"), or report that it is not in {_target}.")


def close_button_refusal(x: int, y: int) -> str | None:
    """Why (x, y) must not be clicked: it would close the named app unasked.
    A dialog of that app may be closed; its window is owned by another."""
    if not _target or _may_close:
        return None
    try:
        chain = _chain_at(x, y)
        if len(chain) != 1 or not _is_app(chain[0], _target) or not _is_close_button(x, y):
            return None
    except Exception as e:
        logger.warning(f"[AGENT] could not tell whether that closes the window: {e}")
        return None
    logger.warning(f"[AGENT] click refused: it is {_target}'s close button")
    return (f"Failed: not clicked. That is the close button of {_target}, and the "
            f"request does not ask to close it. Work inside the window.")


def keys_refusal(keys) -> str | None:
    """Why a closing shortcut must not be pressed: unasked, it would close a
    main window or one of its documents. In a dialog it may."""
    if not _target or _may_close:
        return None
    pressed = {"ctrl" if k == "control" else k
               for k in (str(k).strip().lower() for k in keys)}
    if pressed not in _CLOSING_KEYS:
        return None
    try:
        if len(_foreground_chain()) > 1:
            return None
    except Exception as e:
        logger.warning(f"[AGENT] could not tell which window is in front: {e}")
    name = "+".join(str(k) for k in keys)
    logger.warning(f"[AGENT] key refused: {name} would close a window")
    return (f"Failed: not pressed. {name} would close a window or document, and "
            f"the request does not ask to close anything.")


def belongs(hwnd: int) -> bool:
    """Is window `hwnd` part of the named app? True when no app was named."""
    if not _target:
        return True
    try:
        return any(_is_app(w, _target) for w in _chain_of(hwnd))
    except Exception as e:
        logger.debug(f"[AGENT] could not tell whose window that is: {e}")
        return False


def refusal(x: int, y: int) -> str | None:
    """Why a click at (x, y) must not happen, or None when it may."""
    return _refusal(lambda: _chain_at(x, y)) or close_button_refusal(x, y)


def refusal_for_window(hwnd: int) -> str | None:
    """The same for a control pressed by name in window `hwnd`."""
    return _refusal(lambda: _chain_of(hwnd))
