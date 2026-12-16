"""test_vision_element_list.py — computer_task sees the named controls and presses one by number.

All-stub: the window, the control list, the driver, the model, the screen and
the checkpoint are fakes. Nothing reaches the mouse, the keyboard or a window.

Run: py -3.11 -m pytest tests/test_vision_element_list.py -q
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import assistant.config as config
import assistant.io.screen as screen_mod
import assistant.llm as llm_mod
from assistant.automation import quick_keys as qk
from assistant.automation import recovery
from assistant.automation import ui_elements as ui
from assistant.automation.vision import agent

from tests.test_ui_elements import Driver, raw

TOGGLE = dict(how="toggle", after={"Mute": raw("Mute", state="on")})


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(agent, "_check_abort", lambda: False)
    monkeypatch.setattr(config, "VISION_ELEMENT_LIST_ENABLED", True)
    agent._task_state.reset()
    yield
    agent._task_state.reset()


def listed(monkeypatch, driver):
    monkeypatch.setattr(ui, "_driver", lambda: driver)
    agent._task_state.elements = ui.snapshot(7, driver)
    return {e.name: e.id for e in agent._task_state.elements.elements}


def click(element_id, name):
    return {"type": "click_element", "id": element_id, "name": name}


# ─── Pressing by number ──────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["number", "hash", "params"])
def test_a_control_is_pressed_by_its_number(monkeypatch, shape):
    d = Driver([raw("Save")])
    n = listed(monkeypatch, d)["Save"]
    action = {"number": click(n, "Save"), "hash": click(f"#{n}", "Save"),
              "params": {"type": "click_element", "params": {"id": n, "name": "Save"}}}[shape]
    results = agent.execute_all_actions([action])
    assert results == ["Pressed the button 'Save'"] and d.acted == ["Save"]
    assert not agent._action_failed(results[0])


@pytest.mark.parametrize("bad", [999_999_999, "seven", None])
def test_a_number_that_is_not_listed_stops_the_batch(monkeypatch, bad):
    d = Driver([raw("Save")])
    listed(monkeypatch, d)
    results = agent.execute_all_actions([click(bad, "Save"), {"type": "wait", "seconds": 0}])
    assert agent._action_failed(results[0]) and results[1:] == ["SCREENSHOT_AND_CONTINUE"]
    assert d.acted == []


def test_a_click_by_number_ticks_the_matching_task(monkeypatch):
    agent._task_state.todo_list.append(
        {"id": 1, "kind": "click", "target": "Save", "description": "click Save", "done": False})
    action = click(5, "Save")
    assert agent._match_action_to_todo(action, "Pressed the button 'Save'", 0, [action]) == (1, True)


# ─── When the follow-up check can be skipped ─────────────────────────────────


def batch(monkeypatch, driver, *more):
    n = listed(monkeypatch, driver)["Mute"]
    actions = [click(n, "Mute"), *more]
    agent.execute_all_actions(actions)
    return agent._presses_confirmed(actions)


def test_a_press_whose_new_state_was_read_needs_no_check(monkeypatch):
    d = Driver([raw("Mute", state="off")], **TOGGLE)
    assert batch(monkeypatch, d, {"type": "screenshot_and_continue"}) is True


def test_a_plain_press_is_still_checked(monkeypatch):
    assert batch(monkeypatch, Driver([raw("Mute")])) is False


def test_anything_else_in_the_batch_is_still_checked(monkeypatch):
    d = Driver([raw("Mute", state="off")], **TOGGLE)
    monkeypatch.setitem(agent.ACTION_MAP, "scroll", lambda p: "Scrolled")
    assert batch(monkeypatch, d, {"type": "scroll", "clicks": -1}) is False


def test_an_earlier_batch_cannot_vouch_for_a_later_one(monkeypatch):
    d = Driver([raw("Mute", state="off")], **TOGGLE)
    batch(monkeypatch, d)
    agent.execute_all_actions([{"type": "screenshot_and_continue"}])
    assert agent._presses_confirmed([click(1, "Mute")]) is False


# ─── The loop ────────────────────────────────────────────────────────────────


def drive(monkeypatch, driver, plan_for, window=7):
    """One batch then a finished goal. Returns (prompts, checkpoints, focused)."""
    prompts, checks, focused = [], [], []

    async def fake_plan(*, image_base64, prompt, system_prompt, json_mode):
        prompts.append(prompt)
        plan = plan_for(prompt) if len(prompts) == 1 else {"thinking": "done", "actions": [], "done": True}
        return SimpleNamespace(text=json.dumps(plan))

    async def fake_verify(goal, llm_func):
        return {"achieved": True, "result": "Muted.", "remaining": ""}

    async def fake_todos(goal, shot):
        return []

    async def fake_checkpoint(**kwargs):
        checks.append(kwargs["last_action"])
        return SimpleNamespace(recovered=False, diagnosed_class="unknown")

    async def fake_front(hwnd):
        focused.append(hwnd)
        return True

    async def llm_func(*a, **k):
        return ""

    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    monkeypatch.setattr(screen_mod, "get_active_window", lambda: "zz window")
    monkeypatch.setattr(screen_mod, "get_open_windows", lambda: ["zz window"])
    monkeypatch.setattr(llm_mod, "get_vision_response", fake_plan)
    monkeypatch.setattr(agent, "_verify_goal", fake_verify)
    monkeypatch.setattr(agent, "_generate_initial_todos", fake_todos)
    monkeypatch.setattr(recovery, "checkpoint", fake_checkpoint)
    monkeypatch.setattr(config, "RECOVERY_CHECKPOINT_ENABLED", True, raising=False)
    monkeypatch.setattr(ui, "_driver", lambda: driver)
    monkeypatch.setattr(ui, "bring_to_front", fake_front)
    monkeypatch.setattr(qk, "front_window",
                        lambda: qk.Window(window, "w") if window else None)
    asyncio.run(asyncio.wait_for(
        agent._run_computer_task_inner("mute it", llm_func), 20))
    return prompts, checks, focused


def pick(name):
    """A plan that presses the listed control called `name`."""
    def plan_for(prompt):
        line = next(l for l in prompt.splitlines() if f'"{name}"' in l)
        return {"thinking": "press it", "actions": [click(line.split()[0], name)], "done": False}
    return plan_for


def test_the_planner_is_shown_the_controls_as_outside_text(monkeypatch):
    prompts, _, _ = drive(monkeypatch, Driver([raw("Mute")]), pick("Mute"))
    assert "click_element" in prompts[0]
    before, _, after = prompts[0].partition('button "Mute"')
    assert before.count("on_screen_controls") == 1 and "on_screen_controls" in after


@pytest.mark.parametrize("why", ["nothing exposed", "no window", "switched off"])
def test_without_a_list_the_prompt_says_nothing_about_controls(monkeypatch, why):
    if why == "switched off":
        monkeypatch.setattr(config, "VISION_ELEMENT_LIST_ENABLED", False)
    d = Driver([] if why == "nothing exposed" else [raw("Mute")])
    idle = lambda prompt: {"thinking": "n", "actions": [{"type": "wait", "seconds": 0}]}
    prompts, _, _ = drive(monkeypatch, d, idle, window=0 if why == "no window" else 7)
    assert "click_element" not in prompts[0] and "on_screen_controls" not in prompts[0]


def test_the_window_is_focused_before_a_press_and_only_then(monkeypatch):
    _, _, focused = drive(monkeypatch, Driver([raw("Mute")]), pick("Mute"))
    assert focused == [7]
    idle = lambda prompt: {"thinking": "n", "actions": [{"type": "wait", "seconds": 0}]}
    _, _, focused = drive(monkeypatch, Driver([raw("Mute")]), idle)
    assert focused == []


def test_the_check_is_skipped_only_for_a_confirmed_press(monkeypatch):
    _, checks, _ = drive(monkeypatch, Driver([raw("Mute", state="off")], **TOGGLE), pick("Mute"))
    assert checks == []
    agent._task_state.reset()
    _, checks, _ = drive(monkeypatch, Driver([raw("Mute")]), pick("Mute"))
    assert len(checks) == 1 and checks[0]["action"] == "click"


# ─── A click the planner aimed by sight, at a control that is listed ──────────
# Seen live: it named the control's number in its reasoning, then clicked a
# screen position anyway, and toggled the same switch four times.


def aimed(monkeypatch, driver, *actions):
    listed(monkeypatch, driver)
    return agent._use_named_controls(list(actions))


@pytest.mark.parametrize("action", [
    {"type": "vision_guided_click", "x": 1, "y": 2, "text": "autoplay is ON"},
    {"type": "find_and_click_text", "params": {"text": "Autoplay is on"}},
    {"type": "mouse_click", "target_description": "Autoplay is on", "x_pct": 0.1},
])
def test_a_click_on_a_listed_name_presses_that_control(monkeypatch, action):
    out = aimed(monkeypatch, Driver([raw("Autoplay is on")]), action,
                {"type": "screenshot_and_continue"})
    element = agent._task_state.elements.elements[0]
    assert out == [click(element.id, "Autoplay is on"), {"type": "screenshot_and_continue"}]


@pytest.mark.parametrize("action", [
    {"type": "vision_guided_click", "text": "Autoplay"},                    # part of it
    {"type": "vision_guided_click", "text": "Autoplay is on", "double": True},
    {"type": "find_and_double_click_text", "text": "Autoplay is on"},
    {"type": "mouse_click", "x_pct": 0.5},                                  # names nothing
    {"type": "keyboard_type", "text": "Autoplay is on"},
])
def test_anything_less_certain_is_left_as_planned(monkeypatch, action):
    assert aimed(monkeypatch, Driver([raw("Autoplay is on")]), action) == [action]


def test_two_controls_of_one_name_are_left_to_sight(monkeypatch):
    action = {"type": "vision_guided_click", "text": "Go"}
    d = Driver([raw("Go", handle="a"), raw("Go", handle="b")])
    assert aimed(monkeypatch, d, action) == [action]


def test_only_the_click_that_opens_the_batch_is_redirected(monkeypatch):
    # After another action the screen may hold a newer control of the same name.
    later = [{"type": "keyboard_press", "key": "enter"},
             {"type": "vision_guided_click", "text": "Save"}]
    assert aimed(monkeypatch, Driver([raw("Save")]), *later) == later
    out = aimed(monkeypatch, Driver([raw("Save")]), {"type": "wait", "seconds": 1}, later[1])
    assert out[1]["type"] == "click_element"


def test_without_a_list_nothing_changes():
    action = {"type": "vision_guided_click", "text": "Save"}
    agent._task_state.elements = None
    assert agent._use_named_controls([action]) == [action]


def test_the_loop_presses_instead_of_clicking_by_sight(monkeypatch):
    clicked = []
    monkeypatch.setitem(agent.ACTION_MAP, "vision_guided_click",
                        lambda p: clicked.append(p) or "Clicked")
    d = Driver([raw("Mute")])
    by_sight = lambda prompt: {"thinking": "n", "actions": [
        {"type": "vision_guided_click", "x": 1, "y": 2, "text": "Mute"}]}
    _, _, focused = drive(monkeypatch, d, by_sight)
    assert d.acted == ["Mute"] and clicked == [] and focused == [7]
