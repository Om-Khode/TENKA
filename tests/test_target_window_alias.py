"""test_target_window_alias.py — an app named by a short name finds its window.

Seen live: "in vscode" decided the editor was not running, because its window
says "Visual Studio Code", and went to open it through Start search.

All-stub: the window list and the opener are fakes.

Run: py -3.11 -m pytest tests/test_target_window_alias.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

import assistant.io.screen as screen
from assistant.automation import native, router
from assistant.core import known_apps


def resolve(name, windows):
    opened = []

    async def opener(app):
        opened.append(app)
        raise OSError("not opening anything in a test")

    with patch.object(screen, "get_open_windows", lambda: windows), \
         patch.object(native, "open_app", opener):
        found = asyncio.run(asyncio.wait_for(router._resolve_target_window(name), 20))
    return found, opened


@pytest.fixture
def app(monkeypatch):
    """An app taught at runtime, so no built-in row is what makes this pass."""
    monkeypatch.setitem(known_apps.KNOWN_APPS, "zed",
                        known_apps.AppEntry("text_editor", ["zz", "zebra editor studio"]))


@pytest.mark.parametrize("said", ["zz", "zed", "zebra editor studio"])
def test_any_of_an_apps_names_finds_its_window(app, said):
    title = "notes.txt - Zebra Editor Studio"
    assert resolve(said, ["Other - Thing", title]) == (title, [])


@pytest.mark.parametrize("title", [
    "zebra editor studio.txt - Other Thing",   # a file of that name is not the app
    "notes.txt - Zebra Editor Studios",        # part of a longer word
])
def test_another_window_is_not_mistaken_for_it(app, title):
    found, opened = resolve("zz", [title])
    assert found is None and opened == ["zz"]


def test_an_unknown_name_still_matches_as_before():
    assert resolve("qqpad", ["a - QQPad Plus"]) == ("a - QQPad Plus", [])
