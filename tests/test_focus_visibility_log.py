"""When a window is brought to front, the log says if it might not be on screen.

Added for a window that the taskbar showed as focused while nothing was drawn
(it appeared when a screenshot was taken). The log has to hold what that moment
looked like: cloaked, minimized, off screen, covered. It must stay quiet for a
window that is fine, so one line per ordinary focus is the budget.

Every Win32 call here goes to a fake: nothing in this file touches the desktop.

Run: py -3.11 -m pytest tests/test_focus_visibility_log.py -v
"""

from __future__ import annotations

import asyncio
import logging
import types

import pytest

from assistant.automation import foreground

TARGET = 111
SCREEN = (0, 0, 1920, 1080)
GOOD = {
    "hwnd": TARGET, "visible": True, "iconic": False, "cloaked": 0,
    "rect": (100, 100, 700, 600), "foreground": True, "covered_by": None,
    "class": "Notepad", "title": "Untitled", "screen": SCREEN,
}


def _state(**changes):
    return {**GOOD, **changes}


# ─── What counts as "might not be on screen" ─────────────────────────────────

@pytest.mark.parametrize("changes, word", [
    ({"visible": False}, "not visible"),
    ({"iconic": True}, "minimized"),
    ({"cloaked": 2}, "cloaked"),
    ({"rect": (0, 0, 0, 0)}, "empty"),
    ({"rect": (5000, 5000, 5600, 5500)}, "off screen"),
    ({"foreground": False}, "not the foreground"),
    ({"covered_by": ("Overlay", "ToolTip")}, "covered by"),
])
def test_each_way_a_window_can_be_hidden_is_named(changes, word):
    reasons = foreground.hidden_reasons(_state(**changes))
    assert any(word in r for r in reasons), reasons


def test_a_window_that_is_fine_has_no_reasons():
    assert foreground.hidden_reasons(GOOD) == []


def test_what_could_not_be_read_is_not_called_hidden():
    unknown = {k: None for k in GOOD}
    unknown["screen"] = SCREEN
    assert foreground.hidden_reasons(unknown) == []


# ─── What gets logged ────────────────────────────────────────────────────────

class _User32:
    """A user32 where the window is already in front."""

    def IsIconic(self, _h):
        return False

    def GetForegroundWindow(self):
        return TARGET

    def GetAncestor(self, h, _f):
        return h


@pytest.fixture
def world(monkeypatch):
    """Control what the window looks like, and run the re-checks at once."""
    holder = {"states": [GOOD]}
    seen = []

    def fake_state(_user32, hwnd):
        seen.append(hwnd)
        states = holder["states"]
        return states.pop(0) if len(states) > 1 else states[0]

    monkeypatch.setattr(foreground, "window_state", fake_state)
    monkeypatch.setattr(foreground, "_WATCH_DELAYS", (0, 0, 0))
    monkeypatch.setattr(foreground, "_SETTLE_SECS", 0)
    holder["seen"] = seen
    return holder


def _run(caplog):
    caplog.set_level(logging.DEBUG, logger="foreground")

    async def go():
        ok = await foreground.bring_to_front(TARGET, _User32())
        if foreground._watchers:
            await asyncio.wait_for(asyncio.gather(*foreground._watchers), 5)
        return ok

    ok = asyncio.run(go())
    return ok, [(r.levelno, r.getMessage()) for r in caplog.records
                if r.name == "foreground"]


def test_an_ordinary_window_adds_no_log_line(world, caplog):
    ok, lines = _run(caplog)
    assert ok is True
    assert lines == []


def test_a_cloaked_window_is_logged_as_a_warning_with_its_state(world, caplog):
    world["states"] = [_state(cloaked=2)]
    ok, lines = _run(caplog)
    assert ok is True
    # The first line, not any line: the re-check warns too, and would pass this.
    level, first = lines[0]
    assert level == logging.WARNING, lines
    assert "may not be on screen" in first and "cloaked" in first
    assert "Notepad" in first and str(TARGET) in first


def test_a_window_that_stays_hidden_is_reported_again(world, caplog):
    world["states"] = [_state(cloaked=2)]
    _ok, lines = _run(caplog)
    assert any("still hidden" in m for _lvl, m in lines), lines


def test_a_window_that_appears_later_says_how_long_it_took(world, caplog):
    world["states"] = [_state(cloaked=2), _state(cloaked=2), GOOD]
    _ok, lines = _run(caplog)
    assert any("became visible" in m for _lvl, m in lines), lines
    assert not any("still hidden" in m and lvl == logging.WARNING
                   for lvl, m in lines[-1:]), lines


def test_a_uwp_frame_is_always_described_once(world, caplog):
    world["states"] = [_state(**{"class": "ApplicationFrameWindow", "title": "Tool"})]
    _ok, lines = _run(caplog)
    described = [m for lvl, m in lines if lvl == logging.INFO]
    assert len(described) == 1 and "ApplicationFrameWindow" in described[0], lines


def test_a_hidden_window_is_watched_only_while_it_stays_hidden(world, caplog):
    world["states"] = [_state(cloaked=2), GOOD]
    _run(caplog)
    assert len(world["seen"]) == 2, "kept checking after it became visible"


def test_reading_the_state_can_never_break_the_focus_request(monkeypatch, caplog):
    def boom(*_a):
        raise OSError("win32 said no")

    monkeypatch.setattr(foreground, "window_state", boom)
    caplog.set_level(logging.DEBUG, logger="foreground")
    assert asyncio.run(foreground.bring_to_front(TARGET, _User32())) is True


def test_a_user32_that_knows_nothing_gives_no_reasons():
    state = foreground.window_state(_User32(), TARGET)
    assert foreground.hidden_reasons(state) == []
