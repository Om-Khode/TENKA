"""test_script_refusal_wording.py — a refused system command is said in plain words.

Seen live: the model answered with an explanation instead of a command, the
first word of it failed the allow list, and TENKA said "Blocked: 'you' not
allowed."

All-stub: the command runner is a fake and nothing is executed.

Run: py -3.11 -m pytest tests/test_script_refusal_wording.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from assistant.automation import system_commands
from assistant.code_executor import orchestrator


def say(result):
    """What `execute_code_task` answers when the system command returns `result`."""
    async def command(goal, llm_func):
        return result

    async def route(goal, llm_func, preference_hints=""):
        return {"tier": 1, "template_slug": None, "requires": [], "params": {}}

    with patch.object(system_commands, "run_system_command", command), \
         patch.object(orchestrator, "_route_goal", route), \
         patch.object(orchestrator, "_is_system_command", lambda g: True):
        return asyncio.run(asyncio.wait_for(
            orchestrator.execute_code_task("zz", None), 20))


@pytest.mark.parametrize("blocked", [
    "Blocked: 'you' not allowed.", "Blocked: compound commands not allowed",
    "Blocked: unbalanced quotes.", "Blocked: that use of 'sc' is not allowed.",
])
def test_a_refused_command_is_a_plain_sentence(blocked):
    reply = say(blocked)
    assert reply == "Sorry, I couldn't do that with a safe system command."


def test_a_banned_command_still_says_it_was_refused_for_safety():
    assert say("Blocked: command is banned for safety.") == \
        "Sorry, I couldn't run that: the command is banned for safety."


def test_real_output_is_left_alone():
    assert say("Volume set to 40%.") == "Volume set to 40%."
