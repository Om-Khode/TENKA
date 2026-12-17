"""Read text a program offers through UI Automation `TextPattern`, or nothing.

Two readers: the text just before the caret in the focused control, and the text
the user highlighted. No clipboard and no key presses. Every doubt returns an
empty string, a password field is never asked, and nothing here logs text.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
from dataclasses import dataclass
from typing import Callable

from .event_sources.base import normalize_process_name


@dataclass(frozen=True)
class FocusText:
    status: str
    app: str            # process of the focused element
    text: str
    window_app: str = ""  # process of the window the user sees


class _Constants:
    """UI Automation ids, as the generated `comtypes` module defines them."""
    UIA_TextPatternId = 10014
    TextPatternRangeEndpoint_Start = 0
    TextUnit_Character = 0
    IUIAutomationTextPattern = None


def read_element(element, *, limit: int, uia) -> tuple[str, str]:
    """`(status, text)` for one element. `text` is empty unless status is ok."""
    try:
        protected = element.CurrentIsPassword
    except Exception:  # noqa: BLE001
        return "protection_unknown", ""
    if protected:
        return "protected", ""
    try:
        raw = element.GetCurrentPattern(uia.UIA_TextPatternId)
        if not raw:
            return "no_text_pattern", ""
        pattern = raw.QueryInterface(uia.IUIAutomationTextPattern)
        selection = pattern.GetSelection()
        if not selection or selection.Length < 1:
            return "no_caret", ""
        span = selection.GetElement(0).Clone()
        start = uia.TextPatternRangeEndpoint_Start
        span.MoveEndpointByUnit(start, uia.TextUnit_Character, -limit)
        # Walking back can leave the control and collect neighbouring UI.
        # Never start before the control's own range.
        own = pattern.DocumentRange
        if span.CompareEndpoints(start, own, start) < 0:
            span.MoveEndpointByRange(start, own, start)
        text = span.GetText(limit * 4)
    except Exception as e:  # noqa: BLE001 -- type only: a message can quote text
        return f"error:{type(e).__name__}", ""
    # Spaces collapsed within each line; line breaks kept, so a secret that
    # sits on a line of its own can still be told apart from the rest.
    lines = (" ".join(line.split()) for line in text.splitlines())
    text = "\n".join(line for line in lines if line)[-limit:]
    return ("ok", text) if text else ("empty", "")


# ─── The live desktop ────────────────────────────────────────────────────────

def _process_name(pid: int) -> str:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = ctypes.wintypes.DWORD(520)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return normalize_process_name(buf.value)
    finally:
        kernel32.CloseHandle(handle)


def _foreground_name() -> str:
    user32 = ctypes.windll.user32
    pid = ctypes.wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    return _process_name(pid.value) if pid.value else ""


def _get_focused():
    """`(element, constants)`. COM must be initialised on the calling thread."""
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as uia

    automation = comtypes.client.CreateObject(
        uia.CUIAutomation, interface=uia.IUIAutomation)
    return automation.GetFocusedElement(), uia


def read_focused_control(
    *,
    limit: int,
    allowed: Callable[[str], bool],
    get_focused: Callable = _get_focused,
    process_name: Callable[[int], str] = _process_name,
    foreground_name: Callable[[], str] = _foreground_name,
    skip_pid: Callable[[int], bool] = lambda pid: False,
) -> FocusText:
    """`allowed(app)` is asked before the control's content is touched, for the
    process of the element about to be read and for the foreground window's.
    Focus can move after a trigger, and some apps render through a host process,
    so the app the user configured may be either one. `skip_pid(pid)` refuses
    an element by its process id before anything else is asked of it."""
    app = window = ""
    try:
        element, uia = get_focused()
        pid = element.CurrentProcessId
        if skip_pid(pid):
            return FocusText("own_process", "", "")
        app = process_name(pid)
        window = foreground_name()
        if not app or not window or not allowed(app) or not allowed(window):
            return FocusText("not_allowed", app, "", window)
        status, text = read_element(element, limit=limit, uia=uia)
    except Exception as e:  # noqa: BLE001
        return FocusText(f"error:{type(e).__name__}", app, "", window)
    return FocusText(status, app, text, window)


# ─── What the user highlighted ───────────────────────────────────────────────

_TEXT_AVAILABLE = 30040     # IsTextPatternAvailable
_CONTROL_TYPE = 30003
_DOCUMENT, _EDIT = 50030, 50004
_SEARCH_LIMIT = 40          # documents and text boxes looked at in one window
_GW_HWNDNEXT, _GWL_EXSTYLE, _DWMWA_CLOAKED = 2, -20, 14
_WS_EX_TOPMOST, _WS_EX_TOOLWINDOW = 0x8, 0x80


def own_process(pid: int) -> bool:
    """TENKA itself, or a process it started -- the notch, where the person
    types to TENKA. What is there is TENKA's own input."""
    me = os.getpid()
    if pid == me:
        return True
    try:
        import psutil
        return any(p.pid == me for p in psutil.Process(pid).parents())
    except Exception:  # noqa: BLE001 -- gone, or not ours to inspect
        return False


def _selection_of(element, *, limit: int, uia) -> tuple[str, str]:
    try:
        if element.CurrentIsPassword:
            return "protected", ""
        raw = element.GetCurrentPattern(uia.UIA_TextPatternId)
        if not raw:
            return "none", ""
        ranges = raw.QueryInterface(uia.IUIAutomationTextPattern).GetSelection()
        pieces = [ranges.GetElement(i).GetText(limit)
                  for i in range(ranges.Length if ranges else 0)]
    except Exception:  # noqa: BLE001
        return "none", ""
    text = "\n".join(p.strip() for p in pieces if p and p.strip())[:limit]
    return ("ok", text) if text else ("none", "")


def _windows_top_down():
    """`(hwnd, pid, facts)` for each top-level window, front first."""
    from types import SimpleNamespace

    user32 = ctypes.windll.user32
    hwnd = user32.GetTopWindow(None)
    while hwnd:
        pid, cloaked = ctypes.wintypes.DWORD(), ctypes.c_int(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        yield hwnd, pid.value, SimpleNamespace(
            visible=bool(user32.IsWindowVisible(hwnd)),
            minimised=bool(user32.IsIconic(hwnd)),
            cloaked=bool(cloaked.value),
            title=user32.GetWindowTextLengthW(hwnd) > 0,
            tool=bool(style & _WS_EX_TOOLWINDOW),
            topmost=bool(style & _WS_EX_TOPMOST))
        hwnd = user32.GetWindow(hwnd, _GW_HWNDNEXT)


def window_behind(own: Callable[[int], bool], *, windows: Callable = _windows_top_down):
    """The front-most ordinary window that is not TENKA's: where the user was,
    whether or not TENKA's text box has taken the keyboard since."""
    for hwnd, pid, w in windows():
        if (w.visible and not w.minimised and not w.cloaked and w.title
                and not w.tool and not w.topmost and not own(pid)):
            return hwnd
    return None


def _elements_in(hwnd, uia, *, automation=None):
    """The documents and text boxes of window `hwnd`. Not every control with
    text: a web page has one for each line, and the document reports the
    selection across all of them."""
    if automation is None:
        import comtypes.client

        automation = comtypes.client.CreateObject(
            uia.CUIAutomation, interface=uia.IUIAutomation)
    condition = automation.CreateAndCondition(
        automation.CreatePropertyCondition(_TEXT_AVAILABLE, True),
        automation.CreateOrCondition(
            automation.CreatePropertyCondition(_CONTROL_TYPE, _DOCUMENT),
            automation.CreatePropertyCondition(_CONTROL_TYPE, _EDIT)))
    found = automation.ElementFromHandle(hwnd).FindAll(uia.TreeScope_Subtree, condition)
    for i in range(min(found.Length, _SEARCH_LIMIT) if found else 0):
        yield found.GetElement(i)


def read_selection(
    *,
    limit: int,
    own_process: Callable[[int], bool] = own_process,
    get_focused: Callable = _get_focused,
    window_behind: Callable = window_behind,
    elements_in: Callable = _elements_in,
) -> tuple[str, str]:
    """`(status, text)`: "ok", "none", "protected" or "error:<type>".

    The focused control first. When that has nothing, or is TENKA's own text
    box, the text controls of the window the user was in."""
    try:
        element, uia = get_focused()
        if not own_process(element.CurrentProcessId):
            got = _selection_of(element, limit=limit, uia=uia)
            if got[0] != "none":
                return got
        hwnd = window_behind(own_process)
        for element in elements_in(hwnd, uia) if hwnd else ():
            try:
                if own_process(element.CurrentProcessId):
                    continue
            except Exception:  # noqa: BLE001
                continue
            got = _selection_of(element, limit=limit, uia=uia)
            if got[0] == "ok":
                return got
    except Exception as e:  # noqa: BLE001 -- type only: a message can quote text
        return f"error:{type(e).__name__}", ""
    return "none", ""
