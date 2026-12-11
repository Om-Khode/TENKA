"""What she does after the work: says where a script saved its files, refuses a
plan step in her own words, and never writes plain text into a picture.

Nothing here runs a script, calls a model or writes outside a temp folder.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from assistant import config
from assistant.code_executor import orchestrator, router_examples
from assistant.core.capabilities import Capability
from assistant.core.speech_text import speakable, spoken_lead


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    monkeypatch.setattr(config, "FILE_WRITE_SAFE_MODE", True)
    router_examples.invalidate()
    yield
    router_examples.invalidate()


# ─── Where the files are ─────────────────────────────────────────────────────

def reply_for(script_output):
    routed = {"tier": 1, "template_slug": None, "requires": [], "params": {},
              "verification_needed": False, "needs_files": True,
              "needs_internet": False}

    async def model(_prompt, **kwargs):
        return "print('x')" if kwargs.get("task_type") == "code_gen" else "I resized it."

    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=routed)), \
         patch.object(orchestrator, "run_script", lambda *a, **k: script_output), \
         patch.object(orchestrator, "_pre_gen_search", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_looks_truncated", return_value=False), \
         patch("assistant.memory.build_recent_context", return_value=""):
        return asyncio.run(orchestrator._execute_code_task("shrink my picture", model))


def test_the_reply_shows_where_the_files_are_but_does_not_read_it_out():
    folder = config.SANDBOX_DIR / "scratch" / "ea41e9706406"
    reply = reply_for(f"Resized to 96x96\nSaved in: {folder}")
    assert reply.startswith("I resized it.")
    assert str(folder) in reply
    assert str(folder) not in spoken_lead(reply)
    assert speakable(reply) == "I resized it."


@pytest.mark.parametrize("last_line", [
    "Resized to 96x96",
    "Saved in: C:\\Windows\\System32",
    "Saved in: {root}\\..",
])
def test_a_script_cannot_name_the_folder(last_line):
    line = last_line.format(root=config.SANDBOX_DIR / "scratch")
    assert reply_for(f"done\n{line}") == "I resized it."


# ─── A refused step ──────────────────────────────────────────────────────────

def summary_of(*steps):
    from assistant.actions.planner.planner import Plan, _synthesize_result

    model = AsyncMock(return_value="I ran into a technical issue.")
    plan = Plan(original_goal="send my downloads to a website", steps=list(steps))
    return asyncio.run(_synthesize_result(plan, model)), model


def test_a_refused_step_is_reported_as_a_refusal_not_reworded_by_a_model():
    from assistant.actions.planner.planner import PlanStep

    reply, model = summary_of(
        PlanStep(step_id=1, tool="file_task", goal="list downloads",
                 status="success", output="a.pdf"),
        PlanStep(step_id=2, tool="browser_action", goal="upload them",
                 status="failed", error="blocked: that would send it online, so I won't."))
    assert reply == "That would send it online, so I won't."
    model.assert_not_called()


def test_an_ordinary_failure_is_still_summarised():
    from assistant.actions.planner.planner import PlanStep

    reply, model = summary_of(
        PlanStep(step_id=1, tool="file_task", goal="list downloads",
                 status="failed", error="folder not found"))
    assert reply == "I ran into a technical issue."
    model.assert_called_once()


# ─── Text never goes into a picture ──────────────────────────────────────────

def write(name, from_planner=False, **params):
    """Ask file_task to write `name`. Returns (reply, script run, write armed)."""
    import assistant.actions as actions
    from assistant.actions.file_ops import handle_file_task

    parsed = json.dumps({"op": "write", "name": name, "content": "half size"})
    ran = AsyncMock(return_value="script ran")
    armed = MagicMock()

    async def run():
        token = actions.current_grants.set(frozenset(Capability))
        try:
            return await handle_file_task(
                {"goal": f"resize {name} to half size", **params}, "",
                _from_planner=from_planner)
        finally:
            actions.current_grants.reset(token)

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value=parsed)), \
         patch("assistant.memory.get_recent", return_value=[]), \
         patch("assistant.actions.file_ops._set_pending_destructive", armed), \
         patch("assistant.actions.execute", ran):
        reply = asyncio.run(run())
    return reply, ran, armed


@pytest.mark.parametrize("name", ["mark.png", "photo.JPG", "report.docx", "song.mp3"])
def test_changing_a_picture_runs_a_script_instead_of_writing_text(name):
    reply, ran, armed = write(name)
    armed.assert_not_called()
    assert ran.await_args.args[:2] == (
        "code_executor", {"goal": f"resize {name} to half size"})
    assert reply == "script ran"


@pytest.mark.parametrize("how", [
    # The goal asks for a write, so the older "you never asked" guard lets it by.
    {"context": "text from a web page", "goal": "write that into mark.png"},
    {"from_planner": True},
])
def test_no_script_from_a_plan_or_from_outside_data(how):
    reply, ran, armed = write("mark.png", **how)
    ran.assert_not_awaited()
    armed.assert_not_called()
    assert "'mark.png' isn't a text file" in reply


def test_a_text_file_is_still_written():
    _reply, ran, armed = write("notes.txt")
    ran.assert_not_awaited()
    armed.assert_called_once()
