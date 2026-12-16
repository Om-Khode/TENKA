"""test_click_by_name.py — "click X" presses the named control, with no model or OCR.

All-stub: the window, the control list, the press and the screen reader are
fakes. Nothing is read from the screen, clicked or typed.

Run: py -3.11 -m pytest tests/test_click_by_name.py -q
"""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

from assistant.automation import quick_keys as qk
from assistant.automation import ui_elements as ui

from tests.test_ui_elements import Driver, raw


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


class Desk:
    """The window in front and what focusing it does."""

    def __init__(self, window=7, focus=True, dialog=None):
        self.window, self.focus, self.dialog, self.focused = window, focus, dialog, []

    async def bring(self, hwnd):
        self.focused.append(hwnd)
        return self.focus


def press_named(text, driver, desk=None):
    desk = desk or Desk()
    target = qk.Window(desk.window, "w") if desk.window else None
    with patch.object(qk, "front_window", lambda: target), \
         patch.object(ui, "_driver", lambda: driver), \
         patch.object(ui, "bring_to_front", desk.bring), \
         patch.object(ui, "waiting_dialog", lambda: desk.dialog), \
         patch.object(ui.config, "VISION_ELEMENT_LIST_ENABLED", True):
        return run(ui.press_named(text))


def test_the_named_control_is_pressed_after_its_window_is_focused():
    d, desk = Driver([raw("Submit"), raw("Cancel")]), Desk()
    assert press_named("Submit", d, desk) == "Pressed the button 'Submit'."
    assert d.acted == ["Submit"] and desk.focused == [7]


@pytest.mark.parametrize("said", ["the Submit button", "submit button", "Submit"])
def test_the_way_it_is_said_does_not_matter(said):
    d = Driver([raw("Submit")])
    assert press_named(said, d) and d.acted == ["Submit"]


def test_saying_the_kind_picks_between_two_of_the_same_name():
    d = Driver([raw("Help", "button", handle="b"), raw("Help", "tab", handle="t")])
    assert press_named("help tab", d) == "Pressed the tab 'Help'." and d.acted == ["t"]


@pytest.mark.parametrize("said", ["Nothing like it", "Go", ""])
def test_no_match_or_two_matches_is_left_to_the_screen_reader(said):
    d = Driver([raw("Go", handle="g1"), raw("Go", handle="g2")])
    assert press_named(said, d) is None and d.acted == []


def test_no_window_or_no_focus_is_left_to_the_screen_reader():
    for desk in (Desk(window=0), Desk(focus=False)):
        d = Driver([raw("Submit")])
        assert press_named("Submit", d, desk) is None and d.acted == []


def test_a_control_that_changed_is_left_to_the_screen_reader():
    d = Driver([raw("Submit")], gone={"Submit"})
    assert press_named("Submit", d) is None and d.acted == []


def test_a_press_that_failed_midway_is_not_tried_again():
    class Broken(Driver):
        def activate(self, handle):
            raise OSError("zz")
    assert press_named("Submit", Broken([raw("Submit")])) == \
        "Sorry, I couldn't press the button 'Submit'."


def test_an_unanswered_dialog_is_mentioned():
    reply = press_named("Submit", Driver([raw("Submit")]), Desk(dialog="Save?"))
    assert reply.startswith("Pressed the button 'Submit', but ") and "Save?" in reply


def test_abort_between_reading_and_pressing_presses_nothing():
    d = Driver([raw("Submit")])
    with patch.object(ui.abort, "is_aborted", lambda: True):
        assert press_named("Submit", d) == "Stopped before clicking anything."
    assert d.acted == []


def test_the_setting_turns_it_off():
    d = Driver([raw("Submit")])
    with patch.object(ui.config, "VISION_ELEMENT_LIST_ENABLED", False), \
         patch.object(qk, "front_window", lambda: qk.Window(7, "w")), \
         patch.object(ui, "_driver", lambda: d):
        assert run(ui.press_named("Submit")) is None
    assert d.acted == []


def test_no_other_test_can_reach_a_real_control():
    """conftest turns the feature off, so a test that only fakes the screen
    reader never presses a button on the desktop it runs on."""
    assert ui.config.VISION_ELEMENT_LIST_ENABLED is False


# ─── One thread, and never stuck on it ───────────────────────────────────────


def test_reading_and_pressing_happen_on_the_same_thread():
    seen = []

    class Watching(Driver):
        def read(self, hwnd):
            seen.append(threading.get_ident())
            return super().read(hwnd)

        def activate(self, handle):
            seen.append(threading.get_ident())
            return super().activate(handle)

    press_named("Submit", Watching([raw("Submit")]))
    assert len(set(seen)) == 1 and seen[0] != threading.get_ident()


def test_a_call_that_hangs_is_given_up_on_and_the_next_one_still_runs():
    async def both():
        stuck = await ui.on_ui_thread(time.sleep, 1.0, timeout=0.05, default="gave up")
        after = await ui.on_ui_thread(lambda: "ran", timeout=0.5, default="blocked")
        return stuck, after
    assert run(both()) == ("gave up", "ran")


# ─── The handler ─────────────────────────────────────────────────────────────


def click_handler(by_name):
    from assistant.actions import da_handlers
    from assistant.io import screen

    looked = []

    async def fake(text):
        return by_name

    with patch.object(ui, "press_named", fake), \
         patch.object(screen, "find_text_on_screen", lambda t: looked.append(t) or []):
        reply = run(da_handlers.handle_find_and_click({"text": "Submit"}, "",
                                                      _from_planner=True))
    return reply, looked


def test_the_handler_does_not_read_the_screen_once_a_control_was_pressed():
    assert click_handler("Pressed the button 'Submit'.") == ("Pressed the button 'Submit'.", [])


def test_the_handler_reads_the_screen_when_no_control_matched():
    reply, looked = click_handler(None)
    assert looked == ["Submit"] and "couldn't find" in reply
