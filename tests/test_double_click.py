"""test_double_click.py — "double click X" clicks twice.

Seen live: it clicked once, because only the text survived classification.

All-stub: the screen reader, the control list and the mouse are fakes.

Run: py -3.11 -m pytest tests/test_double_click.py -q
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from assistant.actions import da_handlers
from assistant.automation import ui_elements
from assistant.intent import IntentResult, _post_correct_intent
from assistant.io import screen


def corrected(text, params):
    result = IntentResult(intent="find_and_click", response="", params=dict(params))
    return _post_correct_intent(result, text).params


@pytest.mark.parametrize("said", [
    "double click USER_TIMEZONE", "Double-click USER_TIMEZONE",
    "please doubleclick on USER_TIMEZONE",
])
def test_a_double_click_is_noticed_in_what_was_said(said):
    assert corrected(said, {"text": "USER_TIMEZONE"}) == {"text": "USER_TIMEZONE", "double": True}


def test_the_words_double_click_are_not_part_of_the_target():
    assert corrected("double click Readme", {"text": "double click Readme"}) == \
        {"text": "Readme", "double": True}


@pytest.mark.parametrize("said", ["click Readme", "click Double click to edit"])
def test_a_single_click_stays_single(said):
    assert "double" not in corrected(said, {"text": "Readme"})


def click(params):
    done, named = [], []
    mouse = SimpleNamespace(click=lambda x, y: done.append("once"),
                            doubleClick=lambda x, y: done.append("twice"))

    async def press_named(text):
        named.append(text)
        return None

    with patch.dict(sys.modules, {"pyautogui": mouse}), \
         patch.object(ui_elements, "press_named", press_named), \
         patch.object(screen, "find_text_on_screen", lambda t: [(5, 6)]):
        reply = asyncio.run(asyncio.wait_for(
            da_handlers.handle_find_and_click(params, "", _from_planner=True), 20))
    return done, named, reply


def test_a_double_click_uses_the_mouse_not_a_single_press():
    done, named, reply = click({"text": "Readme", "double": True})
    assert done == ["twice"] and named == []
    assert reply.startswith("Found and double-clicked")


def test_a_single_click_is_unchanged():
    done, named, reply = click({"text": "Readme"})
    assert done == ["once"] and named == ["Readme"]
    assert reply.startswith("Found and clicked")


# Seen live: a file name sent the request to file handling, which opened the
# file from disk, or said it could not find it, instead of clicking it.


@pytest.mark.parametrize("intent", ["file_task", "unknown"])
def test_a_double_click_on_a_file_name_is_a_click_on_the_screen(intent):
    wrong = IntentResult(intent=intent, response="", params={"goal": "double click setup.py"})
    out = _post_correct_intent(wrong, "double click setup.py")
    assert out.intent == "find_and_click"
    assert out.params == {"text": "setup.py", "double": True}


@pytest.mark.parametrize("intent,said", [
    ("computer_task", "double click the first song on the music app"),
    ("file_task", "double click setup.py and then delete it"),
    ("file_task", "open setup.py"),
])
def test_other_requests_keep_their_route(intent, said):
    result = IntentResult(intent=intent, response="", params={"goal": said})
    assert _post_correct_intent(result, said).intent == intent
