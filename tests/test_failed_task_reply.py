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
    "verify_failed (post): step 3 click — no dialog appeared"
)
FAILED_BEFORE = (
    "VERIFY_FAILED|step=2|tier=pre_check|obs=the window lost focus\n"
    "Typed text into focus\n"
    "verify_failed (pre): step 2 press — the window lost focus"
)


# ─── The sentence ────────────────────────────────────────────────────────────


def test_what_was_done_is_said_and_the_step_that_failed_is_not_among_it():
    assert outcome.failed_reply(FAILED_AFTER) == (
        "Done: typed text into the window in front; pressed ctrl+s. "
        "Then step 3 didn't take: no dialog appeared.")


def test_a_step_that_never_ran_removes_nothing():
    assert outcome.failed_reply(FAILED_BEFORE) == (
        "Done: typed text into the window in front. "
        "Then step 2 didn't take: the window lost focus.")


def test_a_step_that_errored_is_not_counted_as_done():
    result = ("VERIFY_FAILED|step=2|tier=post_verify|obs=Error pressing key f5: no\n"
              "Typed text into focus\nError pressing key f5: no")
    assert outcome.failed_reply(result).startswith(
        "Done: typed text into the window in front. Then step 2 didn't take")


def test_nothing_done_is_said_as_that():
    result = ("VERIFY_FAILED|step=1|tier=post_verify|obs=no dialog appeared\n"
              "Clicked name:Export\nverify_failed (post): step 1 click — no dialog appeared")
    assert outcome.failed_reply(result) == "Step 1 didn't take: no dialog appeared."


def test_a_crash_keeps_what_was_completed():
    result = "Error running steps: boom\nCompleted: Typed text into focus\nPressed key: tab"
    assert outcome.failed_reply(result) == (
        "Done: typed text into the window in front; pressed tab. "
        "Then it stopped: boom.")


def test_an_unconfirmed_step_is_still_disclosed():
    result = FAILED_BEFORE.replace(
        "Typed text into focus\n",
        "Typed text into focus\nunconfirmed: step 1 type — could not read it back\n")
    assert outcome.failed_reply(result).endswith(
        "I couldn't confirm: could not read it back.")


def test_a_long_run_stays_short_enough_to_say():
    steps = "\n".join(f"Pressed key: f{n}" for n in range(1, 8))
    result = ("VERIFY_FAILED|step=8|tier=pre_check|obs=gone\n" + steps +
              "\nClicked " + "x" * 400 + "\nverify_failed (pre): step 9 click — gone")
    said = outcome.failed_reply(result)
    assert said.startswith("Done 8 steps, ending: pressed f6; pressed f7; clicked xxx")
    assert len(said) < 250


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
