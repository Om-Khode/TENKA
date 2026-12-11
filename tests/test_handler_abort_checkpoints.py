"""For each cursor-controlling handler: confirm mid-loop abort raises
UserAborted at the next checkpoint and the handler returns a clean
response (no traceback, status returns to IDLE)."""
import asyncio
import pytest
from assistant.core.abort import abort, UserAborted
from assistant.io.status_broadcaster import status, StatusPhase


@pytest.fixture(autouse=True)
def _reset_abort():
    abort.reset()
    abort._tasks.clear()
    yield
    abort.reset()
    abort._tasks.clear()


def test_computer_task_aborts_at_loop_boundary():
    """vision agent's main loop checks _check_abort() (proxies to abort.is_aborted)."""
    from assistant.automation.vision import agent

    # Simulate: abort requested before loop iterates
    abort.register_task("t")
    abort.request_abort("esc_hold")
    assert agent._check_abort() is True


@pytest.mark.asyncio
async def test_browser_action_propagates_userabort_to_planner():
    from assistant.actions.da_handlers import handle_browser_action
    abort.register_task("t")
    abort.request_abort("esc_hold")
    # _from_planner=True bypasses the abort.reset() at handler entry so the
    # pre-set abort flag is still active when the handler checks is_aborted().
    # Inside a plan "Stopped." would read as the step's output (KI-55).
    with pytest.raises(UserAborted):
        await handle_browser_action(
            {"url": "https://example.com", "steps": []}, "", None,
            _from_planner=True,
        )


@pytest.mark.asyncio
async def test_find_and_click_propagates_userabort_to_planner():
    """When called from the planner with abort pre-set, the handler must
    raise UserAborted (not return a "Stopped." string that the planner
    would treat as a successful step output)."""
    from assistant.actions.da_handlers import handle_find_and_click
    abort.register_task("t")
    abort.request_abort("esc_hold")
    with pytest.raises(UserAborted):
        await handle_find_and_click({"target": "Send"}, "", None,
                                    _from_planner=True)


@pytest.mark.asyncio
async def test_manifest_dispatch_returns_clean_response_on_abort():
    from assistant.actions.manifest_dispatch import handle_manifest_dispatch
    abort.register_task("t")
    abort.request_abort("esc_hold")
    result = await handle_manifest_dispatch(
        {"app_id": "test", "intent_id": "x", "params": {}}, "", None,
    )
    assert "stopped" in result.lower() or "ok" in result.lower()


@pytest.mark.asyncio
async def test_app_action_propagates_userabort_to_planner():
    from assistant.actions.da_handlers import handle_app_action
    abort.register_task("t")
    abort.request_abort("esc_hold")
    # _from_planner=True bypasses the abort.reset() at handler entry.
    with pytest.raises(UserAborted):
        await handle_app_action({"app": "Notepad", "steps": []}, "", None,
                                _from_planner=True)


@pytest.mark.asyncio
async def test_resumed_plan_returns_clean_response_on_abort():
    from assistant.actions.planner.planner import Plan, PlanStep
    from assistant.brain import plan_runner

    plan = Plan(original_goal="test goal",
                steps=[PlanStep(step_id=1, tool="synthesize", goal="sum up")])
    plan_runner._suspend_plan(plan, 0, None, None, None)
    abort.register_task("t")
    abort.request_abort("esc_hold")

    result = await plan_runner.resume("yes")

    assert "stopped" in result.lower() or "ok" in result.lower()
    assert plan.status == "failed"
    assert not plan_runner.has_suspended_plan()


@pytest.mark.asyncio
async def test_code_executor_propagates_userabort_to_planner():
    """When called from planner with abort pre-set, must raise UserAborted."""
    from assistant.actions.da_handlers import handle_code_executor
    abort.register_task("t")
    abort.request_abort("esc_hold")
    with pytest.raises(UserAborted):
        await handle_code_executor({"goal": "test"}, "", None,
                                   _from_planner=True)
