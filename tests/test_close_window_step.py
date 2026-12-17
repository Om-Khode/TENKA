"""test_close_window_step.py — a window that was closed is not reported as a failure.

Seen live: asked to close a window, it closed it, then the screenshot check said
the window was not visible and the reply was "it didn't work".

All-stub. The step executors, the checks, the windows and the keyboard are
fakes; nothing is clicked or pressed.

Run: py -3.11 -m pytest tests/test_close_window_step.py -q
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
from types import SimpleNamespace

import pytest

from assistant.automation import foreground, native, outcome, verification
from assistant.automation.verification import VerifyResult

TITLE = "Zz - Pad"
CLICK = {"action": "click", "params": {"selector": "name:Close", "window": TITLE}}
KEY = {"action": "press_key", "params": {"key": "alt+f4"}}
GONE = VerifyResult.fail("the window is not visible", tier="vision")


def run(monkeypatch, steps, gone, verdict=GONE, handle=7):
    """`gone` is what each look at the window answers; the last one repeats."""
    looks, checked, keys = [], [], []

    def is_gone(hwnd):
        looks.append(hwnd)
        return gone[min(len(looks), len(gone)) - 1]

    async def passes(*a, **k):
        return VerifyResult.ok_()

    async def post(step, **k):
        checked.append(step)
        return verdict

    async def click(selector, window=None):
        return f"Clicked {selector}"

    monkeypatch.setattr(native, "is_available", lambda: True)
    monkeypatch.setattr(native, "click_element", click)
    monkeypatch.setattr(native, "_follow_renamed_window", lambda w: w)
    monkeypatch.setattr(native, "_suppress_hotkey_hook", contextlib.nullcontext)
    monkeypatch.setattr(verification, "pre_check", passes)
    monkeypatch.setattr(verification, "post_verify", post)
    monkeypatch.setattr(foreground, "handle_of", lambda title: handle)
    monkeypatch.setattr(foreground, "front_handle", lambda: handle)
    monkeypatch.setattr(foreground, "is_gone", is_gone)
    monkeypatch.setattr(foreground, "waiting_dialog", lambda *a: None)
    monkeypatch.setitem(sys.modules, "pyautogui", SimpleNamespace(
        hotkey=lambda *k: keys.append(k), press=lambda k: keys.append(k)))
    result = asyncio.run(asyncio.wait_for(native.run_app_steps(steps), 20))
    return result, checked, looks


@pytest.mark.parametrize("step", [CLICK, KEY], ids=["click", "key"])
def test_a_window_that_is_gone_after_the_step_was_closed(monkeypatch, step):
    result, checked, looks = run(monkeypatch, [step], [True])
    assert "VERIFY_FAILED" not in result and "verify_failed" not in result
    assert "window is now closed" in result
    assert checked == [] and looks[0] == 7


def test_a_window_that_goes_while_it_is_being_checked_counts_too(monkeypatch):
    result, checked, _ = run(monkeypatch, [CLICK], [False, True])
    assert len(checked) == 1
    assert "VERIFY_FAILED" not in result and "window is now closed" in result


def test_a_window_still_there_keeps_the_failure(monkeypatch):
    result, _, _ = run(monkeypatch, [CLICK], [False])
    assert result.startswith("VERIFY_FAILED") and "now closed" not in result


def test_a_step_that_worked_is_not_said_to_have_closed_anything(monkeypatch):
    result, _, _ = run(monkeypatch, [CLICK], [False], verdict=VerifyResult.ok_())
    assert "VERIFY_FAILED" not in result and "now closed" not in result


def test_with_no_window_to_watch_nothing_changes(monkeypatch):
    result, _, looks = run(monkeypatch, [CLICK], [True], handle=None)
    assert result.startswith("VERIFY_FAILED") and looks == []


def test_the_reply_may_say_closed_on_the_strength_of_that_line(monkeypatch):
    result, _, _ = run(monkeypatch, [CLICK], [True])
    line = next(l for l in result.splitlines() if "now closed" in l)
    assert re.search(outcome.EFFECT_EVIDENCE["closed"], line, re.IGNORECASE)


# ─── Looking at the window ───────────────────────────────────────────────────


def user32(exists, visible):
    return SimpleNamespace(IsWindow=lambda h: exists, IsWindowVisible=lambda h: visible)


@pytest.mark.parametrize("exists,visible,gone", [
    (False, False, True),        # destroyed
    (True, False, True),         # hidden, as when closed to the tray
    (True, True, False),         # shown, or minimised
])
def test_gone_means_destroyed_or_hidden(exists, visible, gone):
    assert foreground.is_gone(7, user32(exists, visible)) is gone


def test_a_window_that_cannot_be_asked_about_is_not_called_gone():
    def boom(h):
        raise OSError("zz")

    assert foreground.is_gone(7, SimpleNamespace(IsWindow=boom)) is False


@pytest.mark.parametrize("titles,found", [
    (["Zz - Pad"], 0),
    (["notes on Zz - Pad", "Zz - Pad"], 1),        # the exact one
    (["a Zz - Pad b", "c Zz - Pad d"], None),      # cannot tell which
    ([], None),
])
def test_only_one_window_is_ever_watched(monkeypatch, titles, found):
    windows = [SimpleNamespace(title=t, _hWnd=100 + i) for i, t in enumerate(titles)]
    monkeypatch.setitem(sys.modules, "pygetwindow", SimpleNamespace(
        getWindowsWithTitle=lambda t: list(windows)))
    assert foreground.handle_of(TITLE) == (None if found is None else 100 + found)
