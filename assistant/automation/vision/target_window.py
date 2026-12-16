"""target_window.py — a run that names an app clicks only in that app (KI-79).

The request's app lived only in the goal text, so a click was allowed anywhere
on screen: looking for a button one app did not have, the loop clicked a line
of text in another.

Generic: which app is meant comes from the request and the app table. Its
dialogs and menus count, being the same program or a window it owns. Where the
windows cannot be read, or the app has not been open yet, clicks are allowed as
before. Once it has been, closing it does not free them.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("computer_agent")

_GA_ROOT, _GW_OWNER = 2, 4
# "... in <app>" at the end. Only "in": "on" as often names a website.
_APP_LAST_RE = re.compile(r"\bin\s+(?:the\s+)?(\S+)\s*[.!?]?\s*$", re.IGNORECASE)

_target: str | None = None
_seen_open = False        # the target has had a window during this run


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
    global _target, _seen_open
    _target = target_for(goal)
    _seen_open = False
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


def refusal(x: int, y: int) -> str | None:
    """Why a click at (x, y) must not happen, or None when it may."""
    return _refusal(lambda: _chain_at(x, y))


def refusal_for_window(hwnd: int) -> str | None:
    """The same for a control pressed by name in window `hwnd`."""
    return _refusal(lambda: _chain_of(hwnd))
