"""A step that cannot receive an earlier step's output does not run (KI-45).

Live: "open notepad and write about india in 1500 words" typed "the text
generated in the output of step two into the currently open Notepad window."
and reported success. The fence rightly withheld the essay; the step then ran
on the words left behind.

Run with:  py -3.11 -m pytest tests/test_planner_dropped_output.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions.planner import planner as pl  # noqa: E402
from assistant.actions.planner.planner import Plan, PlanStep  # noqa: E402

_REFUSING = sorted(
    name for name, row in pl.TOOL_MANIFEST.items()
    if not row.get("inline_refs") and not row.get("context_key"))


async def _run(monkeypatch, tool, goal):
    """The real executor, with the one door to a handler recorded."""
    import assistant.actions as actions_mod
    from assistant.actions.planner.executor import execute_step

    ran: list[tuple[str, dict]] = []

    async def _execute(intent, params, llm_response, **kw):
        ran.append((intent, params))
        return "ok"

    monkeypatch.setattr(actions_mod, "execute", _execute)

    # Pseudo-tools bypass `execute`, and one of them opens the camera.
    from assistant.actions.planner import pseudo_tools

    for name in ("run_synthesize_step", "run_vision_analyze_step",
                 "run_camera_preview_step", "run_prompt_user_step"):
        async def _pseudo(*a, _name=name, **kw):
            ran.append((_name, {}))
            return "ok"

        monkeypatch.setattr(pseudo_tools, name, _pseudo)
    done = PlanStep(step_id=1, tool="synthesize", goal="x", status="success",
                    output="a long essay")
    step = PlanStep(step_id=2, tool=tool, goal=goal)
    plan = Plan(original_goal="g", steps=[done, step])
    await execute_step(step, plan, llm_func=None)
    return ran, step


def test_the_tools_that_take_nothing_include_the_ones_that_type():
    assert {"computer_task", "app_action", "browser_action"} <= set(_REFUSING)


@pytest.mark.parametrize("tool", _REFUSING)
@pytest.mark.asyncio
async def test_a_step_whose_reference_would_be_dropped_does_not_run(
        monkeypatch, tool):
    ran, step = await _run(monkeypatch, tool,
                           "type $step_1 into the open window")
    assert ran == [], f"{tool} ran on the leftover words: {ran}"
    assert step.status == "failed"
    assert step.error.startswith("blocked:"), (
        "only a blocked step is kept out of recovery, which would just "
        "reword it")
    assert "a long essay" not in step.error


@pytest.mark.asyncio
async def test_the_same_tool_without_a_reference_still_runs(monkeypatch):
    ran, step = await _run(monkeypatch, "computer_task", "open notepad")
    assert [i for i, _ in ran] == ["computer_task"], step.error


@pytest.mark.parametrize("tool", ["code_executor", "create_note"])
@pytest.mark.asyncio
async def test_a_tool_that_can_receive_output_still_runs(monkeypatch, tool):
    ran, step = await _run(monkeypatch, tool, "save $step_1")
    assert [i for i, _ in ran] == [tool], step.error
