"""A focus request is checked, and a refusal is reported (KI-56).

Every Win32 call here goes to a fake: nothing in this file can move focus or
press a key on the real desktop.

Run: py -3.11 -m pytest tests/test_foreground.py -v
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402

from assistant.automation import foreground, native  # noqa: E402
from assistant.automation.verification import (  # noqa: E402
    format_failure_for_user, parse_verify_failed)

TARGET, EDITOR, DIALOG = 111, 222, 333


class _User32:
    """Windows with a foreground lock that gives way to `yields_to`."""

    def __init__(self, yields_to=None, becomes=TARGET):
        self.yields_to, self.becomes = yields_to, becomes
        self.front = EDITOR
        self.alt_down = self.attached = False
        self.calls: list[str] = []

    def IsIconic(self, _hwnd):
        return False

    def ShowWindow(self, *_):
        pass

    def GetForegroundWindow(self):
        return self.front

    def GetAncestor(self, hwnd, _flag):
        return TARGET if hwnd == DIALOG else hwnd

    def GetWindowThreadProcessId(self, *_):
        return 999999

    def AttachThreadInput(self, _a, _b, on):
        self.attached = on
        self.calls.append(f"attach={on}")
        return True

    def BringWindowToTop(self, _hwnd):
        pass

    def keybd_event(self, key, _scan, flags, _extra):
        name = {0x12: "alt", 0xE8: "mask"}[key]
        if key == 0x12:
            self.alt_down = not flags
        self.calls.append(f"{name}-{'up' if flags else 'down'}")

    def SetForegroundWindow(self, hwnd):
        self.calls.append("set")
        how = "attach" if self.attached else "alt" if self.alt_down else "request"
        if self.yields_to in ("request", how):
            self.front = self.becomes


@pytest.fixture(autouse=True)
def no_real_desktop(monkeypatch):
    monkeypatch.setattr(foreground, "_SETTLE_SECS", 0)
    monkeypatch.setattr(foreground.ctypes, "windll", types.SimpleNamespace(
        kernel32=types.SimpleNamespace(GetCurrentThreadId=lambda: 1),
        user32=None), raising=False)


def _front(user32):
    return asyncio.run(foreground.bring_to_front(TARGET, user32))


def test_a_granted_request_presses_no_key():
    user32 = _User32(yields_to="request")
    assert _front(user32) is True
    assert user32.calls == ["set"]


def test_a_window_already_in_front_is_left_alone():
    user32 = _User32()
    user32.front = TARGET
    assert _front(user32) is True
    assert user32.calls == []


def test_a_refused_request_is_retried_without_a_key_first():
    user32 = _User32(yields_to="attach")
    assert _front(user32) is True
    assert user32.calls == ["set", "attach=True", "set", "attach=False"]


def test_alt_is_the_last_resort_and_cannot_open_a_menu():
    user32 = _User32(yields_to="alt")
    assert _front(user32) is True
    assert user32.calls[-5:] == [
        "alt-down", "set", "mask-down", "mask-up", "alt-up"]


def test_a_dialog_owned_by_the_window_counts_as_in_front():
    assert _front(_User32(yields_to="request", becomes=DIALOG)) is True


def test_a_window_that_never_moves_is_reported():
    user32 = _User32()
    assert _front(user32) is False
    assert not user32.alt_down and not user32.attached, "left a key or thread held"


# ─── the callers say so ──────────────────────────────────────────────────────


@pytest.fixture()
def refused(monkeypatch):
    window = types.SimpleNamespace(title="Untitled - Pad", _hWnd=TARGET)
    gw = types.ModuleType("pygetwindow")
    gw.getAllWindows = lambda: [window]
    gw.getActiveWindow = lambda: None
    monkeypatch.setitem(sys.modules, "pygetwindow", gw)
    monkeypatch.setattr(foreground, "bring_to_front",
                        AsyncMock(return_value=False))
    monkeypatch.setattr(native, "is_available", lambda: True)
    # No automation backend and no model: a path this file did not expect must
    # fail here, not fall through to the real desktop.
    monkeypatch.setattr(native, "_backend", None)
    monkeypatch.setattr(native, "ensure_desktop",
                        AsyncMock(side_effect=AssertionError("real desktop")))
    monkeypatch.setattr(native.config, "VERIFY_VISION_FALLBACK", False)


@pytest.mark.parametrize("call", [native.open_app, native.focus_window])
def test_a_refused_focus_is_not_called_focused(refused, call):
    assert asyncio.run(call("pad")) == foreground.FOCUS_ERROR


@pytest.mark.parametrize("action", ["open", "focus"])
def test_a_plan_stops_before_typing_and_says_why(refused, monkeypatch, action):
    from assistant.automation import verification

    typed = AsyncMock(return_value="Typed")
    monkeypatch.setattr(native, "type_text", typed)
    monkeypatch.setattr(verification, "pre_check", AsyncMock(
        return_value=verification.VerifyResult.skip("not under test")))

    out = asyncio.run(native.run_app_steps([
        {"action": action, "params": {"name": "pad"}},
        {"action": "type", "params": {"text": "hello"}},
    ]))

    typed.assert_not_awaited()
    said = format_failure_for_user(parse_verify_failed(out))
    assert said == foreground.FOCUS_FAILED_WORDS + "."
