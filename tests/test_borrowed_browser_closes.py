"""A browser opened only to read a page is closed once the page has been read.

A failed read can be retried in a real browser. That window was borrowed for
reading, so it should not be left behind. One the user's goal asked for, or
one that was already open, stays.

Nothing here launches a browser: the step runner, the recovery planner and the
two page functions are all replaced.

Run with:  py -3.11 -m pytest tests/test_borrowed_browser_closes.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions.planner import executor, planner  # noqa: E402
from assistant.actions.planner.planner import Plan, PlanStep  # noqa: E402
from assistant.automation.browser import automation as browser  # noqa: E402
from assistant.brain import plan_runner  # noqa: E402


async def _run(monkeypatch, first_tool="browse_url", already_open=False,
               recovery_works=True):
    """Run a plan whose first step fails and is retried in a browser.

    Returns how many times the browser page was closed.
    """
    closed = []

    async def fake_execute(step, plan, **kwargs):
        ok = step.step_id == 2 or (step.step_id == 3 and recovery_works)
        step.status = "success" if ok else "failed"
        step.output = "text" if ok else "no"

    async def fake_recovery(failed, plan, llm_func):
        if failed.step_id != 1:
            return []
        return [PlanStep(step_id=3, tool="browser_action", goal="read it")]

    async def fake_info():
        return {"url": "https://example.org", "title": "x"} if already_open else None

    async def fake_close():
        closed.append(1)

    monkeypatch.setattr(executor, "execute_step", fake_execute)
    monkeypatch.setattr(planner, "_attempt_recovery", fake_recovery)
    monkeypatch.setattr(browser, "get_planner_page_info", fake_info)
    monkeypatch.setattr(browser, "close_planner_page", fake_close)

    plan = Plan(original_goal="when is the show", steps=[
        PlanStep(step_id=1, tool=first_tool, goal="read the page"),
        PlanStep(step_id=2, tool="synthesize", goal="answer"),
    ])
    await plan_runner.run_steps(plan, 0, llm_func=None)
    return len(closed)


@pytest.mark.asyncio
async def test_a_browser_borrowed_to_read_is_closed(monkeypatch):
    assert await _run(monkeypatch) == 1


@pytest.mark.asyncio
async def test_a_browser_that_was_already_open_stays(monkeypatch):
    assert await _run(monkeypatch, already_open=True) == 0


@pytest.mark.asyncio
async def test_a_browser_the_plan_asked_for_stays(monkeypatch):
    assert await _run(monkeypatch, first_tool="browser_action") == 0


@pytest.mark.asyncio
async def test_a_browser_that_could_not_read_the_page_stays(monkeypatch):
    assert await _run(monkeypatch, recovery_works=False) == 0
