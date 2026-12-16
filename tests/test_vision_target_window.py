"""test_vision_target_window.py — KI-78 and KI-79.

KI-79, seen live: asked to click a button in one app, the vision loop clicked a
line of text in a different app behind it.

KI-78: bringing a saved file's editor forward crashed, and the rule it was
running opens a new tab, which a click must never do.

All-stub. The windows, the mouse and the screen are fakes.

Run: py -3.11 -m pytest tests/test_vision_target_window.py -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import assistant.io.screen as screen_mod
from assistant.automation import recovery, ui_elements
from assistant.automation.vision import agent, target_window

PAD = ("*hello - Notepad", "notepad")
EDITOR = ("plan.md - Visual Studio Code", "code")


class Mouse:
    def __init__(self):
        self.did = []

    def size(self):
        return (1920, 1080)

    def click(self, *a, **k):
        self.did.append("click")

    def doubleClick(self, *a, **k):
        self.did.append("double")

    def rightClick(self, *a, **k):
        self.did.append("right")

    def hotkey(self, *keys):
        self.did.append("+".join(keys))


@pytest.fixture
def mouse(monkeypatch):
    fake = Mouse()
    monkeypatch.setattr(agent, "pyautogui", fake)
    yield fake
    target_window.clear()


def windows(monkeypatch, under_pointer, open_now=(PAD, EDITOR)):
    monkeypatch.setattr(target_window, "_chain_at", lambda x, y: list(under_pointer))
    monkeypatch.setattr(target_window, "_open_windows", lambda: list(open_now))


CLICKS = {
    "mouse_click": {"x": 5, "y": 5},
    "mouse_double_click": {"x": 5, "y": 5},
    "mouse_right_click": {"x": 5, "y": 5},
    "find_and_click_text": {"text": "Publish"},
    "find_and_double_click_text": {"text": "Publish"},
    "vision_guided_click": {"x": 500, "y": 500, "text": "Publish"},
}


def act(monkeypatch, name):
    monkeypatch.setattr(screen_mod, "find_text_on_screen", lambda t: [(5, 500)])
    monkeypatch.setattr(agent, "_find_on_screen", lambda x, y, t: (x + 1, y))
    return agent.ACTION_MAP[name](CLICKS[name])


# ─── Which app a request names ───────────────────────────────────────────────


@pytest.mark.parametrize("goal,app", [
    ("in notepad click the Publish button", "notepad"),
    ("click the Publish button in notepad", "notepad"),
    ("in vscode click run", "code"),
])
def test_the_app_named_with_in_is_the_target(goal, app):
    assert target_window.target_for(goal) == app


@pytest.mark.parametrize("goal", [
    "click the Publish button",
    "play lofi on youtube",                       # "on" names websites too
    "copy the title from chrome into a note in notepad",   # two apps
    "click save in the dialog",
])
def test_any_other_request_has_no_target(goal):
    assert target_window.target_for(goal) is None


# ─── Clicking ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", list(CLICKS))
def test_a_click_in_another_app_is_refused(monkeypatch, mouse, name):
    windows(monkeypatch, [EDITOR])
    target_window.set_goal("in notepad click the Publish button")
    result = act(monkeypatch, name)
    assert mouse.did == []
    assert agent._action_failed(result) and "Visual Studio Code" in result


@pytest.mark.parametrize("name", list(CLICKS))
def test_a_click_in_the_named_app_goes_through(monkeypatch, mouse, name):
    windows(monkeypatch, [PAD])
    target_window.set_goal("in notepad click the Publish button")
    act(monkeypatch, name)
    assert len(mouse.did) == 1


@pytest.mark.parametrize("chain", [
    [("Save as", "notepad")],                    # its dialog, same program
    [("Confirm", "pickerhost"), PAD],            # a window it owns
])
def test_its_dialogs_count_as_the_app(monkeypatch, mouse, chain):
    windows(monkeypatch, chain)
    target_window.set_goal("in notepad click OK")
    act(monkeypatch, "mouse_click")
    assert mouse.did == ["click"]


def test_a_file_named_like_the_app_is_not_the_app(monkeypatch, mouse):
    windows(monkeypatch, [("notepad - Visual Studio Code", "code")])
    target_window.set_goal("in notepad click OK")
    act(monkeypatch, "mouse_click")
    assert mouse.did == []


def test_before_the_app_is_open_clicks_are_allowed(monkeypatch, mouse):
    windows(monkeypatch, [EDITOR], open_now=[EDITOR])
    target_window.set_goal("in notepad type hello")
    act(monkeypatch, "mouse_click")
    assert mouse.did == ["click"]


def test_with_no_target_nothing_changes(monkeypatch, mouse):
    windows(monkeypatch, [EDITOR])
    target_window.set_goal("click the Publish button")
    act(monkeypatch, "mouse_click")
    assert mouse.did == ["click"]


def test_a_listed_control_of_another_app_is_not_pressed(monkeypatch, mouse):
    windows(monkeypatch, [PAD])
    monkeypatch.setattr(target_window, "_chain_of", lambda hwnd: [EDITOR])
    pressed = []
    monkeypatch.setattr(ui_elements, "call_on_ui_thread", lambda *a: pressed.append(a))
    monkeypatch.setattr(agent._task_state, "elements", SimpleNamespace(hwnd=7))
    target_window.set_goal("in notepad click Publish")
    result = agent.click_element(1, "Publish")
    assert pressed == [] and agent._action_failed(result)


def test_recovery_does_not_click_outside_it_either(monkeypatch, mouse):
    import sys
    from assistant import llm
    windows(monkeypatch, [EDITOR])
    monkeypatch.setitem(sys.modules, "pyautogui", mouse)
    monkeypatch.setattr(llm, "locate_element_bbox", lambda *a: (5, 5))
    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    target_window.set_goal("in notepad click Publish")
    done, _ = asyncio.run(asyncio.wait_for(
        recovery._recover_overlay("close it", None, None, target_hint="Close"), 20))
    assert mouse.did == [] and done is False


# ─── A new tab, only before writing ──────────────────────────────────────────


@pytest.mark.parametrize("goal,keys", [
    ("in notepad type hello", ["ctrl+n"]),
    ("in notepad click the Publish button", []),
    ("in notepad press enter", []),
])
def test_an_open_file_gets_a_new_tab_only_when_text_is_coming(
        monkeypatch, mouse, goal, keys):
    title = "zz-not-on-disk-7731.txt - Notepad"
    monkeypatch.setattr(screen_mod, "get_open_windows", lambda: [title])
    monkeypatch.setattr(screen_mod, "get_active_window", lambda: title)
    monkeypatch.setattr(agent, "focus_application", lambda name: "Focused")
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent._task_state, "writes_text", agent._writes_text(goal))
    assert agent.open_application("notepad") == "Focused"
    assert mouse.did == keys


# Seen live: the run closed the app it was asked to work in, and was then free
# to click in the app behind it.


@pytest.mark.parametrize("open_at_start", [True, False])
def test_an_app_that_was_open_and_has_gone_does_not_free_the_clicks(
        monkeypatch, mouse, open_at_start):
    windows(monkeypatch, [PAD], open_now=[PAD, EDITOR] if open_at_start else [EDITOR])
    target_window.set_goal("in notepad click the Publish button")
    if not open_at_start:
        windows(monkeypatch, [PAD])
        act(monkeypatch, "mouse_click")          # it opened, and was used
        mouse.did.clear()
    windows(monkeypatch, [EDITOR], open_now=[EDITOR])
    result = act(monkeypatch, "mouse_click")
    assert mouse.did == []
    assert agent._action_failed(result) and "no longer open" in result


def test_the_next_run_starts_fresh(monkeypatch, mouse):
    windows(monkeypatch, [PAD])
    target_window.set_goal("in notepad click OK")
    windows(monkeypatch, [EDITOR], open_now=[EDITOR])

    def unreadable():
        raise OSError("zz")

    # Even where the windows cannot be listed as the run starts.
    monkeypatch.setattr(target_window, "_open_windows", unreadable)
    target_window.set_goal("in notepad type hello")
    windows(monkeypatch, [EDITOR], open_now=[EDITOR])
    act(monkeypatch, "mouse_click")
    assert mouse.did == ["click"]
