"""test_failed_task_reply.py — a failed run is reported from what it did (KI-69).

Seen live: a run typed the text and then failed, and the reply said the text
had never been typed. A model was writing it from the request and one
observation.

All-stub: the automation and the model are fakes, nothing is driven.

Run: py -3.11 -m pytest tests/test_failed_task_reply.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from assistant.actions import da_handlers
from assistant.automation import outcome
from assistant.automation import router as desktop
from assistant.llm import contracts

FAILED_AFTER = (
    "VERIFY_FAILED|step=3|tier=post_verify|obs=no dialog appeared\n"
    "Focused window: Untitled\n"
    "Typed text into focus\n"
    "Pressed key: ctrl+s\n"
    "Clicked name:Export\n"
    "verify_failed (post): step 3 click [name:Export] — no dialog appeared"
)
FAILED_BEFORE = (
    "VERIFY_FAILED|step=2|tier=pre_check|obs=focus drift: active window is 'Mail', expected 'Pad'\n"
    "Typed text into focus\n"
    "verify_failed (pre): step 2 press [enter] — focus drift: active window is 'Mail', expected 'Pad'"
)


def failed(phase, action, obs, target=""):
    note = f" [{target}]" if target else ""
    return (f"VERIFY_FAILED|step=1|tier=x|obs={obs}\n" + ("Did it\n" if phase == "post" else "")
            + f"verify_failed ({phase}): step 1 {action}{note} — {obs}")


# ─── The sentence ────────────────────────────────────────────────────────────


def test_it_leads_with_what_failed_and_then_what_was_done():
    assert outcome.failed_reply(FAILED_AFTER) == (
        "I tried to click Export, but it didn't work: no dialog appeared. "
        "Before that I did: typed text into the window in front; pressed ctrl+s.")


def test_a_step_that_never_ran_is_something_it_could_not_do():
    assert outcome.failed_reply(FAILED_BEFORE) == (
        "I couldn't press enter: 'Mail' was in front instead. "
        "Before that I did: typed text into the window in front.")


@pytest.mark.parametrize("phase,action,target,obs,said", [
    ("pre", "click", "#go", "target '#go' not visible before click",
     "I couldn't click the button: it is not visible."),
    ("pre", "fill", "name:Email", "target 'name:Email' disabled before fill",
     "I couldn't fill in Email: it is greyed out."),
    ("post", "open", "Pad", "no window matching 'Pad' after open",
     "I tried to open Pad, but it didn't work: no window for it appeared."),
    ("post", "close", "Pad", "window 'Pad' still present after close",
     "I tried to close Pad, but it didn't work: its window is still open."),
    ("post", "type", "name:Search", "element reads 'abc', typed 'my secret'",
     "I tried to type into Search, but it didn't work: "
     "the box doesn't show what I typed."),
    ("post", "fill", "input[name='q']", "field \"input[name='q']\" reads '', typed 'zz'",
     "I tried to fill in the field, but it didn't work: "
     "the box doesn't show what I typed."),
    ("post", "navigate", "https://a.example", "URL is 'b.example', expected 'a.example'",
     "I tried to open https://a.example, but it didn't work: "
     "the page ended up at a different address."),
    ("pre", "type", "", "the field went away",
     "I couldn't type the text: the field went away."),
    ("pre", "wobble", "", "no", "I couldn't do the wobble step: no."),
])
def test_the_failure_is_said_in_plain_words(phase, action, target, obs, said):
    assert outcome.failed_reply(failed(phase, action, obs, target)) == said


def test_a_window_that_would_not_come_forward_is_said_once():
    words = "I couldn't bring that window to the front"
    result = f"VERIFY_FAILED|step=1|tier=post_verify|obs={words}\nError: could not"
    assert outcome.failed_reply(result) == words + "."


def test_a_step_that_errored_is_not_counted_as_done():
    result = ("VERIFY_FAILED|step=2|tier=post_verify|obs=Error: no such key\n"
              "Typed text into focus\nError: no such key")
    assert outcome.failed_reply(result) == (
        "It stopped at step 2: no such key. "
        "Before that I did: typed text into the window in front.")


def test_a_crash_keeps_what_was_completed():
    result = "Error running steps: boom\nCompleted: Typed text into focus\nPressed key: tab"
    assert outcome.failed_reply(result) == (
        "It stopped partway: boom. "
        "Before that I did: typed text into the window in front; pressed tab.")


def test_an_unconfirmed_step_is_still_disclosed():
    result = FAILED_BEFORE.replace(
        "Typed text into focus\n",
        "Typed text into focus\nunconfirmed: step 1 type — could not read it back\n")
    assert outcome.failed_reply(result).endswith(
        "I couldn't confirm: could not read it back.")


def test_a_long_run_stays_short_enough_to_say():
    steps = "\n".join(f"Pressed key: f{n}" for n in range(1, 8))
    result = ("VERIFY_FAILED|step=9|tier=pre_check|obs=gone\n" + steps +
              "\nClicked " + "x" * 400 + "\nverify_failed (pre): step 9 click ["
              + "y" * 400 + "] — gone")
    said = outcome.failed_reply(result)
    assert "Before that, 8 steps worked, the last: pressed f6; pressed f7; clicked xxx" in said
    assert len(said) < 300


# ─── The runners say what the step was aimed at ──────────────────────────────


def test_the_step_runner_names_the_target_and_never_the_typed_text(monkeypatch):
    from assistant.automation import foreground, native, verification
    from assistant.core.verdict import Outcome

    async def refuse(step, **kw):
        return verification.VerifyResult(
            outcome=Outcome.FAILED, tier="pre_check", observation="gone", confidence=1.0)

    monkeypatch.setattr(native, "is_available", lambda: True)
    monkeypatch.setattr(verification, "pre_check", refuse)
    monkeypatch.setattr(foreground, "waiting_dialog", lambda: None)
    result = asyncio.run(asyncio.wait_for(native.run_app_steps(
        [{"action": "wait", "params": {"selector": "name:Export", "text": "secret"}}]), 20))
    assert "step 1 wait [name:Export] — gone" in result and "secret" not in result


@pytest.mark.parametrize("result", [
    "Typed text into focus\nPressed key: ctrl+s", "Extracted: VERIFY nothing", "",
])
def test_a_run_that_did_not_fail_has_no_failure_reply(result):
    assert outcome.failed_reply(result) is None


# ─── The handlers ────────────────────────────────────────────────────────────


def run(handler, goal, result, *, backend="native", from_planner=False):
    """(reply, prompts a model was asked), with the automation faked."""
    asked = []

    async def model(prompt, **kw):
        asked.append(prompt)
        return "I did everything you asked."

    async def steps(*a, **kw):
        return result

    async def can(goal):
        return True, backend

    with patch.object(contracts, "ask_for_synthesis", model), \
         patch.object(desktop, "can_handle", can), \
         patch.object(desktop, "execute_automation", steps), \
         patch.object(desktop, "_execute_native_task", steps), \
         patch.object(desktop, "_execute_browser_task", steps):
        reply = asyncio.run(asyncio.wait_for(
            handler({"goal": goal}, "", _from_planner=from_planner), 20))
    return reply, asked


@pytest.mark.parametrize("handler", [
    da_handlers.handle_computer_task, da_handlers.handle_app_action,
    da_handlers.handle_browser_action,
])
def test_no_model_writes_a_failed_reply(handler):
    reply, asked = run(handler, "zz the qq", FAILED_AFTER)
    assert reply == outcome.failed_reply(FAILED_AFTER) and asked == []


@pytest.mark.parametrize("handler", [
    da_handlers.handle_computer_task, da_handlers.handle_app_action,
    da_handlers.handle_browser_action,
])
def test_a_plan_is_given_the_raw_failure_to_read(handler):
    reply, asked = run(handler, "zz the qq", FAILED_AFTER, from_planner=True)
    assert reply == FAILED_AFTER and asked == []


def test_a_native_run_that_worked_is_reported_from_its_step_list():
    reply, asked = run(da_handlers.handle_computer_task, "zz the qq",
                       "Typed text into focus")
    assert len(asked) == 1 and "this list is complete" in asked[0]
    assert "typed text into the window in front" in asked[0]


def test_a_page_result_is_still_summarised_as_a_page():
    reply, asked = run(da_handlers.handle_computer_task, "zz the qq",
                       "Extracted Text: the page", backend="browser")
    assert len(asked) == 1 and "this list is complete" not in asked[0]


def test_a_one_step_plan_reports_a_failure_the_same_way():
    from assistant import actions
    from assistant.brain import plan_runner

    async def execute(*a, **kw):
        return FAILED_AFTER

    with patch.object(actions, "execute", execute):
        reply = asyncio.run(asyncio.wait_for(
            plan_runner._bypass("app_action", "zz", "zz", {}, "", None), 20))
    assert reply == outcome.failed_reply(FAILED_AFTER)


# ─── A step that reports its own error ───────────────────────────────────────
# Seen live: "It stopped at step 2: Not found: name:Publish in window '*hello -
# Notepad'."


def test_a_control_that_is_not_there_is_named(monkeypatch):
    from assistant.automation import foreground, native, verification

    async def passes(step, **kw):
        return verification.VerifyResult.skip("not under test")

    async def missing(selector, window=None):
        return f"Not found: {selector} in window '*hello - Pad'"

    async def focused(name):
        return "Focused window: " + name

    async def fine(step, **kw):
        return verification.VerifyResult.ok_()

    monkeypatch.setattr(native, "is_available", lambda: True)
    monkeypatch.setattr(native, "focus_window", focused)
    monkeypatch.setattr(native, "click_element", missing)
    monkeypatch.setattr(verification, "pre_check", passes)
    monkeypatch.setattr(verification, "post_verify", fine)
    monkeypatch.setattr(foreground, "waiting_dialog", lambda: None)
    result = asyncio.run(asyncio.wait_for(native.run_app_steps(
        [{"action": "focus", "params": {"name": "Pad"}},
         {"action": "click", "params": {"selector": "name:Publish"}}]), 20))
    assert outcome.failed_reply(result) == (
        "I couldn't click Publish: I couldn't find it in 'hello - Pad'.")


def test_a_missing_control_with_no_window_named():
    result = ("VERIFY_FAILED|step=1|tier=post_verify|obs=Not found: name:Go\n"
              "Not found: name:Go\n"
              "verify_failed (run): step 1 click [name:Go] — Not found: name:Go")
    assert outcome.failed_reply(result) == "I couldn't click Go: I couldn't find it."
