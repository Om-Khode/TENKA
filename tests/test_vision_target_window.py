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


# ─── Closing ─────────────────────────────────────────────────────────────────
# Seen live: asked to click a button in one app, it took that app for a pop-up
# and closed it.

PAD_DIALOG = [("Save As", "notepad"), PAD]


def at_close_button(monkeypatch, chain, is_close=True):
    windows(monkeypatch, chain)
    monkeypatch.setattr(target_window, "_is_close_button", lambda x, y: is_close)
    monkeypatch.setattr(target_window, "_foreground_chain", lambda: list(chain))


@pytest.mark.parametrize("name", list(CLICKS))
def test_the_apps_close_button_is_not_clicked_unasked(monkeypatch, mouse, name):
    at_close_button(monkeypatch, [PAD])
    target_window.set_goal("in notepad click the Publish button")
    result = act(monkeypatch, name)
    assert mouse.did == []
    assert agent._action_failed(result) and "close" in result


@pytest.mark.parametrize("goal,chain,is_close", [
    ("in notepad close the window", [PAD], True),     # asked to
    ("in notepad quit", [PAD], True),
    ("in notepad click OK", PAD_DIALOG, True),        # a dialog's close button
    ("in notepad click OK", [PAD], False),            # anywhere else in the app
    ("click OK", [PAD], True),                        # no app named
])
def test_every_other_click_near_it_goes_through(monkeypatch, mouse, goal, chain, is_close):
    at_close_button(monkeypatch, chain, is_close)
    target_window.set_goal(goal)
    act(monkeypatch, "mouse_click")
    assert mouse.did == ["click"]


def test_recovery_does_not_close_the_app_either(monkeypatch, mouse):
    at_close_button(monkeypatch, [PAD])
    target_window.set_goal("in notepad click the Publish button")
    import assistant.llm as llm_mod
    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    monkeypatch.setattr(llm_mod, "locate_element_bbox", lambda *a: (5, 5))
    monkeypatch.setattr(recovery, "pyautogui", mouse, raising=False)
    succeeded, _ = asyncio.run(asyncio.wait_for(
        recovery._recover_overlay("click Publish", None, None, target_hint="Close"), 20))
    assert not succeeded and mouse.did == []


def test_a_listed_close_control_is_not_pressed(monkeypatch, mouse):
    at_close_button(monkeypatch, [PAD])
    target_window.set_goal("in notepad click the Publish button")
    monkeypatch.setattr(target_window, "_chain_of", lambda hwnd: [PAD])
    pressed = []
    monkeypatch.setattr(ui_elements, "call_on_ui_thread",
                        lambda *a, **k: pressed.append(a))
    close = ui_elements.Element(id=7, kind="button", name="zz", x=99, y=1,
                                state="", handle=None)
    monkeypatch.setattr(agent._task_state, "elements",
                        ui_elements.Snapshot(hwnd=1, elements=(close,)))
    result = agent.click_element("7", "zz")
    assert pressed == []
    assert agent._action_failed(result) and "close" in result


KEY_ACTIONS = {
    "keyboard_hotkey": lambda keys: {"keys": keys.split("+")},
    "keyboard_press": lambda keys: {"key": keys},
}


def press(monkeypatch, action, keys):
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    return agent.ACTION_MAP[action](KEY_ACTIONS[action](keys))


@pytest.mark.parametrize("action", list(KEY_ACTIONS))
@pytest.mark.parametrize("keys", ["alt+f4", "ctrl+w", "ctrl+f4", "ctrl+q", "Ctrl+Shift+W"])
@pytest.mark.parametrize("front", [PAD, EDITOR])
def test_a_closing_shortcut_is_not_pressed_unasked(monkeypatch, mouse, action, keys, front):
    at_close_button(monkeypatch, [front])
    target_window.set_goal("in notepad click the Publish button")
    result = press(monkeypatch, action, keys)
    assert mouse.did == []
    assert agent._action_failed(result) and "close" in result


@pytest.mark.parametrize("action", list(KEY_ACTIONS))
@pytest.mark.parametrize("goal,keys,chain", [
    ("in notepad close the tab", "ctrl+w", [PAD]),
    ("in notepad click OK", "alt+f4", PAD_DIALOG),
    ("in notepad click OK", "ctrl+s", [PAD]),
    ("click OK", "alt+f4", [PAD]),
])
def test_every_other_shortcut_goes_through(monkeypatch, mouse, action, goal, keys, chain):
    at_close_button(monkeypatch, chain)
    target_window.set_goal(goal)
    press(monkeypatch, action, keys)
    assert mouse.did == [keys]
