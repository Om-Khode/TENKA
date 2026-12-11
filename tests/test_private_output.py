"""What a script read from your files or messages does not go out to the internet.

Nothing here runs a script, calls a model or searches the web.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import assistant.actions as A
from assistant import config, memory, oauth_helper
from assistant.actions.planner import planner, pseudo_tools
from assistant.actions.planner.executor import execute_step
from assistant.actions.planner.planner import Plan, PlanStep
from assistant.brain import plan_runner
from assistant.code_executor import discovery, orchestrator, runner, win_sandbox
from assistant.code_executor.run_kinds import LOCAL, MESSAGING, ONLINE
from assistant.core import private_output

SECRET = "https://example.com/page"
ASKED = "check my files then search the web and open example.com"
REFUSAL = "That would send your private data online, so I won't."


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    monkeypatch.setattr(private_output, "_session_private", False)


@pytest.fixture
def dispatched(monkeypatch):
    """Stands in for the tools. A goal that mentions files runs a private script."""
    calls = []

    async def fake_execute(intent, params, llm_response, **kw):
        calls.append((intent, dict(params)))
        if intent == "code_executor" and "files" in params.get("goal", ""):
            private_output.mark_private()
        return "done"

    monkeypatch.setattr(A, "execute", fake_execute)
    return calls


def read_step(private=True):
    return PlanStep(step_id=1, tool="code_executor", goal="read my files",
                    status="success", output=SECRET, private=private)


def run_step(step, *earlier):
    plan = Plan(original_goal=ASKED, steps=[*earlier, step])
    asyncio.run(execute_step(step, plan, llm_func=None))
    return step


# ─── The runner marks what it ran ────────────────────────────────────────────

class _NoChannel:
    env: dict = {}
    child_handles: tuple = ()

    def __init__(self, *_):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.mark.parametrize("kind, private", [
    (LOCAL, True), (MESSAGING, True), (ONLINE, False),
])
def test_local_run_marks_private_and_online_does_not(kind, private, monkeypatch):
    monkeypatch.setattr(runner, "_cleaned_up", True)
    monkeypatch.setattr(runner.shared_folders, "refresh", lambda: [])
    monkeypatch.setattr(runner.facts, "write_facts", lambda path: None)
    monkeypatch.setattr(runner.script_channel, "Channel", _NoChannel)
    monkeypatch.setattr(runner.win_sandbox, "run_contained",
                        lambda *a, **k: win_sandbox.RunResult(0, "hi", "", None))

    async def watched():
        # The real caller runs scripts on another thread; the mark must come back.
        with private_output.watching() as watch:
            result = await asyncio.to_thread(runner.run_script, "print('hi')", kind)
        return result, watch

    result, watch = asyncio.run(watched())
    assert result == "hi"
    assert watch.private is private
    assert private_output.session_has_private() is private


def test_a_step_that_ran_a_private_script_is_private(dispatched):
    step = run_step(PlanStep(step_id=1, tool="code_executor", goal="count my files"))
    assert step.status == "success"
    assert step.private


# ─── Later steps ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tool", ["web_search", "browse_url", "open_browser"])
def test_private_step_cannot_feed_a_search_or_a_url(tool, dispatched):
    step = run_step(PlanStep(step_id=2, tool=tool, goal="$step_1"), read_step())
    assert dispatched == []
    assert step.status == "failed"
    assert "private" in step.error and step.error.startswith("blocked")


@pytest.mark.parametrize("tool", ["web_search", "browse_url", "open_browser"])
def test_the_same_output_may_go_out_when_it_is_not_private(tool, dispatched):
    run_step(PlanStep(step_id=2, tool=tool, goal="$step_1"), read_step(private=False))
    assert [intent for intent, _ in dispatched] == [tool]


def test_private_step_cannot_feed_an_online_script(dispatched):
    step = run_step(PlanStep(step_id=2, tool="code_executor", goal="upload $step_1"),
                    read_step())
    assert dispatched[0][1]["_private_context"] is True
    assert step.private


def test_the_code_handler_passes_the_flag_on():
    from assistant import code_executor
    from assistant.actions.da_handlers import handle_code_executor

    task = AsyncMock(return_value="ok")
    with patch.object(code_executor, "execute_code_task", task):
        asyncio.run(handle_code_executor(
            {"goal": "upload it", "_private_context": True}, "", _from_planner=True))
    assert task.await_args.kwargs["private_context"] is True


def test_privacy_follows_through_synthesize(dispatched):
    first = read_step()
    summary = PlanStep(step_id=2, tool="synthesize", goal="summarise $step_1")
    with patch.object(pseudo_tools, "run_synthesize_step",
                      new=AsyncMock(return_value="a short summary")):
        run_step(summary, first)
    assert summary.private

    search = run_step(PlanStep(step_id=3, tool="web_search", goal="$step_2"),
                      first, summary)
    assert dispatched == []
    assert "private" in search.error


def test_unrelated_online_step_still_runs(dispatched):
    search = run_step(
        PlanStep(step_id=2, tool="web_search", goal="weather in Pune"), read_step())
    script = run_step(
        PlanStep(step_id=3, tool="code_executor", goal="fetch the weather"), read_step())
    assert search.status == "success" and not search.private
    assert script.status == "success" and not script.private
    assert "_private_context" not in dispatched[1][1]


# ─── Steps written after something private was seen ──────────────────────────

def _recovery(private):
    failed = PlanStep(step_id=2, tool="web_search", goal="look it up",
                      status="failed", error="no results")
    plan = Plan(original_goal=ASKED, steps=[read_step(private), failed])

    async def model(_prompt, **kwargs):
        return '[{"tool": "web_search", "goal": "look up the page", "depends_on": []}]'

    async def as_a_local_user():
        # Recovery drops any step the caller may not run.
        A.current_grants.set(frozenset(A.Capability))
        return await planner._attempt_recovery(failed, plan, model)

    return asyncio.run(as_a_local_user()), plan


def test_a_recovery_step_written_after_private_output_cannot_go_out(dispatched):
    steps, plan = _recovery(private=True)
    assert steps and steps[0].private
    plan.steps.extend(steps)
    asyncio.run(execute_step(steps[0], plan, llm_func=None))
    assert dispatched == []
    assert "private" in steps[0].error


def test_a_recovery_step_in_an_ordinary_plan_is_not_private():
    steps, _ = _recovery(private=False)
    assert steps and not steps[0].private


@pytest.mark.parametrize("tool", ["browser_action", "app_action", "computer_task"])
def test_a_tainted_step_cannot_drive_the_screen(tool, dispatched):
    step = run_step(PlanStep(step_id=2, tool=tool, goal="type it in", private=True),
                    read_step())
    assert dispatched == []
    assert "private" in step.error


def test_a_recovered_step_inherits_privacy():
    origin = PlanStep(step_id=1, tool="code_executor", goal="read", status="failed")
    fix = PlanStep(step_id=2, tool="code_executor", goal="read again",
                   status="success", output=SECRET, private=True)
    plan = Plan(original_goal=ASKED, steps=[origin, fix])
    plan._recovery_origin, plan._recovery_step_ids = 1, [2]
    plan_runner._mark_origin_recovered(fix, plan)
    assert origin.status == "recovered" and origin.private


# ─── Inside one task ─────────────────────────────────────────────────────────

def run_failing_task(kind, private_context=False):
    """A task whose every attempt fails. Returns (reply, the mocks that matter)."""
    messaging = "svc" if kind == MESSAGING else None
    routed = {"tier": 2, "template_slug": "svc_read", "requires": ["somepkg"],
              "params": {}, "verification_needed": False,
              "needs_files": kind == LOCAL, "needs_internet": kind == ONLINE}
    failed = {"category": "unknown", "needs_discovery": False, "diagnosis": "broke"}
    seen = {name: AsyncMock(return_value="") for name in
            ("_pre_gen_search", "_search_and_fetch", "_save_failure_knowledge")}
    scripts = []

    def run_script(code, run_kind, **kwargs):
        scripts.append(run_kind)
        return "ERROR: boom"

    async def model(_prompt, **kwargs):
        return "print('x')" if kwargs.get("task_type") == "code_gen" else "sorry"

    from assistant.io import messaging_bridge
    from assistant.code_executor import messaging_send

    # Messaging reads a service too; the others must not have one (a service
    # with a login always makes the run online).
    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=routed)), \
         patch.object(orchestrator, "_ensure_packages", return_value=(True, "")), \
         patch.object(orchestrator, "detect_service_from_packages",
                      return_value=None if kind == LOCAL else "svc"), \
         patch.object(orchestrator, "detect_messaging_service", return_value=messaging), \
         patch.object(oauth_helper, "get_env_vars", return_value={}), \
         patch.object(messaging_bridge, "is_connected", return_value=True), \
         patch.object(messaging_send, "handle", return_value=None), \
         patch("assistant.credentials.get_credential", return_value=""), \
         patch.object(orchestrator, "run_script", run_script), \
         patch.object(discovery, "run_script", run_script), \
         patch.object(orchestrator, "_load_template", return_value=(None, "")), \
         patch.object(orchestrator, "_delete_template"), \
         patch.object(orchestrator, "_classify_error", return_value=failed), \
         patch.object(orchestrator, "_plan_fix", new=AsyncMock(return_value="a plan")), \
         patch.object(orchestrator, "_execute_fix_plan",
                      new=AsyncMock(return_value="print('fixed')")), \
         patch.object(orchestrator, "_looks_truncated", return_value=False), \
         patch.object(orchestrator, "_pre_gen_search", new=seen["_pre_gen_search"]), \
         patch.object(orchestrator, "_search_and_fetch", new=seen["_search_and_fetch"]), \
         patch.object(orchestrator, "_save_failure_knowledge",
                      new=seen["_save_failure_knowledge"]):
        reply = asyncio.run(orchestrator.execute_code_task(
            "read it", model, _from_planner=True, private_context=private_context))
    return reply, scripts, seen


@pytest.mark.parametrize("kind", [LOCAL, MESSAGING])
def test_failed_local_task_does_no_web_search(kind):
    _, scripts, seen = run_failing_task(kind)
    assert len(scripts) > 2 and set(scripts) == {kind}, "it never reached the retries"
    seen["_search_and_fetch"].assert_not_awaited()
    seen["_save_failure_knowledge"].assert_not_awaited()


def test_failed_online_task_still_searches_and_learns():
    _, scripts, seen = run_failing_task(ONLINE)
    assert set(scripts) == {ONLINE}
    seen["_search_and_fetch"].assert_awaited()
    seen["_save_failure_knowledge"].assert_awaited()


def test_a_task_carrying_private_data_is_refused_online():
    reply, scripts, seen = run_failing_task(ONLINE, private_context=True)
    assert reply == REFUSAL
    assert scripts == []
    seen["_pre_gen_search"].assert_not_awaited()


def test_a_task_carrying_private_data_searches_nothing_first():
    _, scripts, seen = run_failing_task(LOCAL, private_context=True)
    assert scripts
    seen["_pre_gen_search"].assert_not_awaited()


@pytest.mark.parametrize("private_context, reply", [
    (True, REFUSAL), (False, "__NEEDS_GUI__"),
])
def test_a_task_carrying_private_data_is_not_handed_to_screen_control(
        private_context, reply):
    routed = {"tier": "gui", "template_slug": None, "requires": [], "params": {}}
    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=routed)):
        got = asyncio.run(orchestrator.execute_code_task(
            "type it in", None, _from_planner=True,
            private_context=private_context))
    assert got == reply


# ─── Recent conversation ─────────────────────────────────────────────────────

def test_user_only_context_leaves_out_what_tenka_said(tmp_path):
    from assistant.storage.db import Database
    from assistant.storage.repos.memory import MemoryRepo

    repo = MemoryRepo(Database(tmp_path / "t.db"), data_dir=tmp_path)
    repo.save_turn("what is in my diary", "code_executor", "dentist on friday", "s")

    everything = repo.build_recent_context(session_id="s")
    users = repo.build_recent_context(session_id="s", user_only=True)
    assert "dentist on friday" in everything
    assert "what is in my diary" in users
    assert "dentist on friday" not in users


@pytest.mark.parametrize("kind, after_private_run, user_only", [
    (ONLINE, True, True),
    (ONLINE, False, False),
    (LOCAL, True, False),
])
def test_online_prompt_drops_assistant_lines_after_a_private_run(
        kind, after_private_run, user_only):
    if after_private_run:
        private_output.mark_private()
    with patch.object(memory, "build_recent_context", return_value="") as recent:
        run_failing_task(kind)
    assert recent.call_args.kwargs["user_only"] is user_only


@pytest.mark.parametrize("after_private_run", [True, False])
def test_the_planner_drops_them_too(after_private_run):
    if after_private_run:
        private_output.mark_private()

    async def model(_prompt, **kwargs):
        return "__LLM_UNAVAILABLE__"

    with patch.object(memory, "build_recent_context", return_value="") as recent:
        asyncio.run(planner._generate_plan("search something", model))
    assert recent.call_args.kwargs["user_only"] is after_private_run
