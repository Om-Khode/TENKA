"""Read the text just before the caret in the focused control, or nothing.

UI Automation `TextPattern` on that one control: no tree walk, no clipboard, no
second method. Every doubt returns an empty string. Nothing here logs text.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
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
