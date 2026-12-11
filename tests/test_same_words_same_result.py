"""Requests that differ are told apart, and a request is read in full.

Nothing here opens an app or a browser: every launcher is replaced.
"""
import importlib
import subprocess
import webbrowser

import pytest

from assistant.core.known_apps import browser_named_in


# ─── Saved steps belong to one request only ──────────────────────────────────

@pytest.mark.parametrize("first, second", [
    ("type 25+17", "type 25-17"),
    ("copy from notes to report", "copy from report to notes"),
    ("turn it on", "turn it off"),
    ("set volume to 5", "set volume to 50"),
])
def test_different_requests_never_share_saved_steps(first, second):
    from assistant.automation.step_cache import _make_goal_slug
    assert _make_goal_slug(first) != _make_goal_slug(second)


@pytest.mark.parametrize("again", [
    "Type 25+17", "type  25+17", "  type 25+17  ", "type 25+17.",
])
def test_the_same_request_finds_its_saved_steps(again):
    from assistant.automation.step_cache import _make_goal_slug
    assert _make_goal_slug(again) == _make_goal_slug("type 25+17")


# ─── "open X" is only a shortcut when that is the whole request ──────────────

@pytest.mark.parametrize("goal, app", [
    ("open calculator", "calculator"),
    ("open the Calculator application", "Calculator"),
    ("Open Calculator app", "Calculator"),
    ("launch notepad.", "notepad"),
    ("start my music player", "music player"),
    ("open Android Studio", "Android Studio"),
    ("run command prompt", "command prompt"),
])
def test_the_app_name_is_taken_without_the_words_around_it(goal, app):
    from assistant.automation.router import _app_to_open
    assert _app_to_open(goal) == app


@pytest.mark.parametrize("goal", [
    "Open Calculator app, click button '2', click button 'Equals'",
    "open calculator and type 25+17",
    "open calculator then press equals",
    "open notepad type hello",
    "type hello",
])
def test_a_request_with_more_to_do_is_not_treated_as_just_opening(goal):
    from assistant.automation.router import _app_to_open
    assert _app_to_open(goal) is None


# ─── A browser asked for by name ─────────────────────────────────────────────

@pytest.mark.parametrize("text, browser", [
    ("open wikipedia.org in edge", "edge"),
    ("open wikipedia.org in Microsoft Edge.", "edge"),
    ("open youtube.com using firefox", "firefox"),
    ("open example.com in the chrome browser", "chrome"),
    ("open example.com in brave browser", "brave"),
])
def test_the_browser_named_in_a_request_is_read(text, browser):
    assert browser_named_in(text) == browser


@pytest.mark.parametrize("text", [
    "open wikipedia.org", "open the page about living on the edge",
    "open edge.com", "", None,
])
def test_no_browser_is_read_where_none_was_asked_for(text):
    assert browser_named_in(text) is None


@pytest.fixture
def launches(monkeypatch):
    """Replace everything that could open a browser, and record the calls."""
    # The module the handler's own import will find: conftest drops it from
    # sys.modules between tests, which leaves the package attribute stale.
    router = importlib.import_module("assistant.automation.router")

    calls = []
    monkeypatch.setattr(webbrowser, "open",
                        lambda url, *a, **k: calls.append(("default", url)))
    monkeypatch.setattr(subprocess, "Popen",
                        lambda args, **k: calls.append(("exe", list(args))))
    monkeypatch.setattr(router, "_find_browser_executable",
                        lambda name: f"{name}.exe" if name == "edge" else None)
    return calls


def _open(text):
    from assistant.actions.simple import handle_open_browser
    return handle_open_browser({"url": "https://www.wikipedia.org/"}, text)


def test_the_named_browser_is_the_one_opened(launches):
    reply = _open("open wikipedia.org in edge")
    assert launches == [("exe", ["edge.exe", "https://www.wikipedia.org/"])]
    assert "Edge" in reply


def test_a_missing_browser_is_admitted(launches):
    reply = _open("open wikipedia.org in firefox")
    assert launches == [("default", "https://www.wikipedia.org/")]
    assert "couldn't" in reply and "Firefox" in reply


def test_with_no_browser_named_the_default_opens(launches):
    _open("open wikipedia.org")
    assert launches == [("default", "https://www.wikipedia.org/")]
