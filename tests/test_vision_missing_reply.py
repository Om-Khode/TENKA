"""test_vision_missing_reply.py — a failed click says what could not be found.

Seen live: asked to click a button that did not exist, it answered with the task
read back ("Here's where I got to: Click the Publish button"), which tells the
user nothing and reads as though it had been done.

All-stub. The screen, the model and the action executor are replaced; nothing
reaches the mouse or the keyboard.

Run: py -3.11 -m pytest tests/test_vision_missing_reply.py -q
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import assistant.config as config
import assistant.io.screen as screen_mod
import assistant.llm as llm_mod
from assistant.automation import ui_elements
from assistant.automation.vision import agent, target_window

MISSING = "I couldn't find \"Publish\" in notepad."
ECHO = "Click the Publish button in Notepad."
CLAIM = {"thinking": "no such button", "actions": [], "done": True}
ACT = {"thinking": "look", "actions": [{"type": "wait", "seconds": 0}], "done": False}


def control(name):
    return ui_elements.Element(id=1, kind="button", name=name, x=5, y=5,
                               state="", handle=None)


def drive(monkeypatch, plan, goal="in notepad click the Publish button",
          names=("File", "Edit"), run=lambda actions: ["ok"], ours=True):
    async def fake_plan(*, image_base64, prompt, system_prompt, json_mode):
        return SimpleNamespace(text=json.dumps(plan))

    async def fake_verify(goal, llm_func):
        return {"achieved": False, "result": "", "remaining": ECHO}

    async def fake_todos(goal, shot):
        return ["click the Publish button"]

    async def fake_update(*a, **k):
        return 0, 0

    async def fake_controls():
        return ui_elements.Snapshot(hwnd=1, elements=tuple(map(control, names)))

    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    monkeypatch.setattr(screen_mod, "get_active_window", lambda: "zz window")
    monkeypatch.setattr(screen_mod, "get_open_windows", lambda: ["zz window"])
    monkeypatch.setattr(llm_mod, "get_vision_response", fake_plan)
    monkeypatch.setattr(agent, "_verify_goal", fake_verify)
    monkeypatch.setattr(agent, "_generate_initial_todos", fake_todos)
    monkeypatch.setattr(agent, "_update_todos_after_batch", fake_update)
    monkeypatch.setattr(agent, "_read_named_controls", fake_controls)
    monkeypatch.setattr(agent, "execute_all_actions", run)
    monkeypatch.setattr(agent, "_check_abort", lambda: False)
    monkeypatch.setattr(target_window, "_open_windows", lambda: [])
    monkeypatch.setattr(target_window, "belongs", lambda hwnd: ours)
    monkeypatch.setattr(config, "RECOVERY_CHECKPOINT_ENABLED", False, raising=False)
    agent._task_state.reset()
    target_window.set_goal(goal)

    async def llm_func(*a, **k):
        return ""

    try:
        return asyncio.run(agent._run_computer_task_inner(goal, llm_func))
    finally:
        target_window.clear()


@pytest.mark.parametrize("plan", [CLAIM, ACT], ids=["rejected-claim", "step-limit"])
def test_both_ways_of_failing_say_what_is_missing(monkeypatch, plan):
    assert drive(monkeypatch, plan) == MISSING


@pytest.mark.parametrize("goal", [
    "click the Publish button in notepad",
    "in notepad click on the Publish link.",
])
def test_the_label_is_read_out_of_the_request(monkeypatch, goal):
    assert drive(monkeypatch, CLAIM, goal=goal) == MISSING


def test_no_app_named_still_names_the_label(monkeypatch):
    assert drive(monkeypatch, CLAIM, goal="click the Publish button") == (
        "I couldn't find \"Publish\".")


@pytest.mark.parametrize("goal", [
    "in notepad type hello",
    "in notepad press enter",
    "in notepad click File and then Publish",
    "in notepad click the third thing from the top of the list",
])
def test_a_request_that_is_not_one_named_click_keeps_the_usual_reply(monkeypatch, goal):
    assert "couldn't find" not in drive(monkeypatch, CLAIM, goal=goal)


def test_a_label_that_is_on_screen_is_not_called_missing(monkeypatch):
    reply = drive(monkeypatch, CLAIM, names=("Publish to web",))
    assert "couldn't find" not in reply


def test_a_label_it_did_click_is_not_called_missing(monkeypatch):
    def run(actions):
        agent._task_state.clicked.append("Publish")
        return ["ok"]

    assert "couldn't find" not in drive(monkeypatch, ACT, run=run)


def test_without_having_looked_nothing_is_called_missing(monkeypatch):
    """No list of the app's controls and no search: it never looked."""
    assert "couldn't find" not in drive(monkeypatch, CLAIM, names=())


def test_another_apps_controls_are_not_looking(monkeypatch):
    assert "couldn't find" not in drive(monkeypatch, CLAIM, ours=False)


def test_a_search_that_came_up_empty_counts_as_looking(monkeypatch):
    def run(actions):
        agent._task_state.missed.append("Publish")
        return ["Failed: not found"]

    assert drive(monkeypatch, ACT, names=(), run=run) == MISSING


# ─── What the click actions record ───────────────────────────────────────────


class Mouse:
    def size(self):
        return (1920, 1080)

    def click(self, *a, **k):
        pass

    doubleClick = click


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.setattr(agent, "pyautogui", Mouse())
    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    monkeypatch.setattr(llm_mod, "locate_element_bbox", lambda *a: None)
    monkeypatch.setattr(target_window, "refusal", lambda x, y: None)
    agent._task_state.reset()

    def show(found):
        monkeypatch.setattr(screen_mod, "find_text_on_screen",
                            lambda t: [(5, 500)] if found else [])
        monkeypatch.setattr(agent, "_find_on_screen",
                            lambda x, y, t: (x + 1, y) if found else None)
    return show


CLICKS = {
    "find_and_click_text": lambda: agent.find_and_click_text("Publish"),
    "find_and_double_click_text": lambda: agent.find_and_double_click_text("Publish"),
    "vision_guided_click": lambda: agent.vision_guided_click(5, 5, "Publish"),
}


@pytest.mark.parametrize("name", list(CLICKS))
@pytest.mark.parametrize("found", [True, False])
def test_each_click_by_label_records_how_it_went(screen, name, found):
    screen(found)
    CLICKS[name]()
    assert agent._task_state.clicked == (["Publish"] if found else [])
    assert agent._task_state.missed == ([] if found else ["Publish"])


def test_a_pressed_control_is_recorded(monkeypatch, screen):
    monkeypatch.setattr(target_window, "refusal_for_window", lambda hwnd: None)
    monkeypatch.setattr(target_window, "close_button_refusal", lambda x, y: None)
    monkeypatch.setattr(ui_elements, "call_on_ui_thread",
                        lambda *a, **k: ui_elements.PressResult(True, "Pressed it"))
    agent._task_state.elements = ui_elements.Snapshot(hwnd=1, elements=(control("Publish"),))
    agent.click_element("1", "Publish")
    assert agent._task_state.clicked == ["Publish"]


def test_the_record_does_not_carry_into_the_next_run():
    agent._task_state.clicked.append("Publish")
    agent._task_state.missed.append("Publish")
    agent._task_state.listed.add("Publish")
    agent._task_state.reset()
    assert not (agent._task_state.clicked or agent._task_state.missed
                or agent._task_state.listed)
