"""test_app_named_first.py — "in <app> …" sends the task to that app (KI-77).

Seen live: "in notepad type hello", with Notepad closed, typed into a video
site's search box and reported it as typed into Notepad.

All-stub: the window list and the app lookup are fakes.

Run: py -3.11 -m pytest tests/test_app_named_first.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from assistant.automation import native, router
from assistant.io import screen

BROWSER_OPEN = ["Some video — Mozilla Firefox"]


@pytest.fixture(autouse=True)
def nothing_running(monkeypatch):
    monkeypatch.setattr(router, "_check_routing_preference", lambda g: None)
    monkeypatch.setattr(router, "_detect_running_app", lambda g: None)
    monkeypatch.setattr(screen, "get_open_windows", lambda: list(BROWSER_OPEN))


@pytest.mark.parametrize("goal,app", [
    ("in notepad type hello", "notepad"),
    ("In the notepad, type hello", "notepad"),
    ("please in visual studio code type hello", "visual studio code"),
    ("in notepad click the button on top", "notepad"),  # not an app called "top"
])
def test_a_known_app_named_first_is_the_target(goal, app):
    assert router.detect_backend(goal) == (
        "native", {"reason": "app_context_pattern", "app": app})


@pytest.mark.parametrize("goal", [
    "in the search box type hello",   # part of a page, not an app
    "in notepad",                     # nothing to do there
    "type hello into the form",
])
def test_anything_else_keeps_its_route(goal):
    assert router._app_named_first(goal) == (None, goal)


def test_the_native_task_goes_to_that_app_and_drops_it_from_the_goal():
    asked = []

    async def resolve(name):
        asked.append(name)
        return None

    async def no_model(*a, **kw):
        raise AssertionError("nothing to plan without the app")

    with patch.object(router, "_resolve_target_window", resolve), \
         patch.object(native, "is_available", lambda: True):
        result = asyncio.run(asyncio.wait_for(router._execute_native_task(
            "in notepad click the button on top", no_model), 20))
    assert asked == ["notepad"] and result == "__FALLBACK__"
    assert router._app_named_first("in notepad click the button on top") == (
        "notepad", "click the button on top")
