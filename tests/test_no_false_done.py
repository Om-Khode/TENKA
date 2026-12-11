"""A step that did not happen is never counted as done.

Tests named `condition_` and `cancel_` load no automation module. Everything in
the others that would touch a window or the keyboard is a fake.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from assistant.core.verdict import Outcome

ROOT = Path(__file__).resolve().parents[1] / "assistant"


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=10))


# ─── Conditions on a step ───────────────────────────────────────────────

def _met(condition, output):
    from assistant.actions.planner.planner import Plan, PlanStep, _evaluate_condition
    step = PlanStep(step_id=1, tool="t", goal="", status="success", output=output)
    plan = Plan(original_goal="g", steps=[step], context={"step_1": output})
    return _evaluate_condition(condition, plan)


@pytest.mark.parametrize("condition", [
    "if $step_1 is empty",
    "only when Mom has written",
    "if $step_1 contains Mom",
    "if $step_1 contains 'Mom' or 'Dad'  and more",
])
def test_condition_that_cannot_be_read_skips_the_step(condition):
    assert _met(condition, "nothing here") is False


def test_condition_is_checked_against_every_line_of_the_output():
    output = "Inbox:\nfrom Sam: hi\nfrom Alex: hello"
    assert _met("if $step_1 contains 'Alex'", output) is True
    assert _met("if $step_1 contains 'Mom'", output) is False
    assert _met("if $step_1 does not contain 'Alex'", output) is False
    assert _met("if $step_1 does not contain 'Mom'", output) is True


def test_condition_is_not_rewritten_by_the_output_it_reads():
    assert _met("if $step_1 contains 'Mom'", "x contains 'x'") is False


# ─── A cancelled question ───────────────────────────────────────────────

def _cancel_lines():
    """Every personality's wording for "you said no", at any depth."""
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "msg_cancelled":
                    yield from value
                else:
                    yield from walk(value)

    lines = []
    for path in (ROOT / "personalities").glob("*/responses.json"):
        lines.extend(walk(json.loads(path.read_text(encoding="utf-8-sig"))))
    assert lines, "walked nothing"
    return lines


@pytest.mark.parametrize("line", _cancel_lines())
def test_cancel_reply_fails_the_waiting_step(line):
    from assistant.actions.planner.planner import Plan, PlanStep
    from assistant.brain import plan_runner

    step = PlanStep(step_id=1, tool="t", goal="send it", status="waiting")
    plan = Plan(original_goal="g", steps=[step])
    loader = SimpleNamespace(get_responses=lambda: {"msg_cancelled": [line]})
    done = SimpleNamespace(suspended=False, output="")
    with patch("assistant.personalities.get_active_loader", return_value=loader), \
         patch.object(plan_runner, "_suspended_plan", plan), \
         patch.object(plan_runner, "_suspended_step_index", 1), \
         patch.object(plan_runner, "_suspended_speak", None), \
         patch.object(plan_runner, "run_steps", AsyncMock(return_value=done)), \
         patch("assistant.actions.planner.planner._synthesize_result",
               AsyncMock(return_value="ok")):
        run(plan_runner.resume(line))
    assert step.status == "failed"


# ─── The vision agent's own results ─────────────────────────────────────

@pytest.mark.parametrize("result", [
    "Could not find window for 'someapp'",
    "Could not bring 'someapp' to foreground — window exists but focus failed",
    'find_and_click_text FAILED: "Send" not found on screen',
    "focus_application failed: boom",
    "WARNING: Typed 'hi' but active window changed to 'A - B' — keypresses lost",
    "ABORTED_WRONG_FOCUS: Expected window containing 'x' not found.",
    "Failed: boom",
])
def test_a_vision_action_that_did_nothing_is_a_failure(result):
    from assistant.automation.vision import agent
    assert agent._action_failed(result) is True


@pytest.mark.parametrize("result", [
    'Typed: "error: file not found"',
    "Clicked 'Page not found' at (1, 2)",
    "Pressed enter",
])
def test_a_success_that_quotes_an_error_is_still_a_success(result):
    from assistant.automation.vision import agent
    assert agent._action_failed(result) is False


# ─── A list of app steps ────────────────────────────────────────────────

def _run_steps(steps, **actions):
    """`run_app_steps` with the named actions faked and verification passing."""
    from assistant.automation import native, verification

    passed = SimpleNamespace(outcome=Outcome.SUCCEEDED, confidence=1.0,
                             tier="code", observation="")
    keyboard = MagicMock(name="pyautogui")
    patches = [
        patch.dict(sys.modules, {"pyautogui": keyboard}),
        patch.object(native, "is_available", return_value=True),
        patch.object(native, "_suppress_hotkey_hook", MagicMock()),
        patch.object(verification, "pre_check", AsyncMock(return_value=passed)),
        patch.object(verification, "post_verify", AsyncMock(return_value=passed)),
        *[patch.object(native, name, AsyncMock(return_value=value))
          for name, value in actions.items()],
    ]
    for p in patches:
        p.start()
    try:
        return run(native.run_app_steps(steps)), keyboard
    finally:
        for p in reversed(patches):
            p.stop()


_ENTER = {"action": "press_key", "params": {"key": "enter"}}
_CLICK = {"action": "click", "params": {"selector": "name:Send"}}
_OPEN = {"action": "open", "params": {"name": "someapp"}}


@pytest.mark.parametrize("failure", [
    "Not found: name:Send in window 'someapp'",
    "Failed to click name:Send: boom",
    "Error clicking name:Send: boom",
])
def test_nothing_runs_after_a_failed_step(failure):
    result, keyboard = _run_steps([_OPEN, _CLICK, _ENTER],
                                  open_app="Opened application: someapp",
                                  click_element=failure)
    keyboard.press.assert_not_called()
    assert result.startswith("VERIFY_FAILED|step=2|")


def test_an_error_on_the_first_step_still_lets_the_caller_try_another_way():
    result, keyboard = _run_steps([_CLICK, _ENTER],
                                  click_element="Error clicking name:Send: boom")
    keyboard.press.assert_not_called()
    assert result.startswith("Error")


def test_steps_that_work_all_run():
    result, keyboard = _run_steps([_CLICK, _ENTER],
                                  click_element="Clicked name:Send")
    keyboard.press.assert_called_once_with("enter")
    assert "VERIFY_FAILED" not in result
