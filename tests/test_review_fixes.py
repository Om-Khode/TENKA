"""What a script prints is believed only from the kind of run that has a reason
to print it; private work stays inside; and two small manners.

Nothing here runs a script, opens a program, calls a model or touches a real
account.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from assistant import config
from assistant.automation import native, system_commands
from assistant.code_executor import orchestrator, router_examples
from assistant.code_executor.run_kinds import PRIVATE_REFUSAL
from assistant.core.capabilities import Capability
from assistant.io import messaging_bridge


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    router_examples.invalidate()
    yield
    router_examples.invalidate()


LOCAL_RUN = {"needs_files": True}
ONLINE_RUN = {"needs_internet": True}
SERVICE_RUN = {"requires": ["spotipy"]}
MESSAGING_RUN = {"template_slug": "whatsapp_read_messages", "requires": ["requests"]}


def task(output, routed, connected=True):
    """Run a task whose first script prints `output`.

    Returns (reply, app opener, credential writer).
    """
    route = {"tier": 2, "template_slug": None, "requires": [], "params": {},
             "verification_needed": False, "needs_files": False,
             "needs_internet": False, **routed}
    left = [output]
    opener = AsyncMock()
    saved = MagicMock()

    async def model(_prompt, **kwargs):
        return "print('x')" if kwargs.get("task_type") == "code_gen" else "done"

    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=route)), \
         patch.object(orchestrator, "_ensure_packages", return_value=(True, "")), \
         patch.object(orchestrator, "run_script",
                      lambda *a, **k: left.pop(0) if left else "all good"), \
         patch.object(orchestrator, "_load_template", return_value=(None, None)), \
         patch.object(orchestrator, "_save_template"), \
         patch.object(orchestrator, "_pre_gen_search", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_search_and_fetch", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_looks_truncated", return_value=False), \
         patch.object(orchestrator.asyncio, "sleep", new=AsyncMock()), \
         patch.object(native, "open_app", opener), \
         patch.object(native, "is_app_running", return_value=True), \
         patch.object(messaging_bridge, "is_connected", return_value=connected), \
         patch.object(messaging_bridge, "_connect_service", return_value=None), \
         patch("assistant.oauth_helper.get_env_vars", return_value={}), \
         patch("assistant.credentials.get_credential", return_value=None), \
         patch("assistant.credentials.set_credential", saved):
        reply = asyncio.run(orchestrator._execute_code_task(
            "do the thing", model, _from_planner=True))
    return reply, opener, saved


# ─── Opening an app ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("routed", [LOCAL_RUN, ONLINE_RUN, MESSAGING_RUN],
                         ids=["files", "no_known_service", "messaging"])
def test_printed_text_does_not_open_an_app(routed):
    _reply, opener, _saved = task("APP_NOT_READY|some program --flag", routed)
    opener.assert_not_awaited()


def test_a_service_task_opens_its_own_app_whatever_was_printed():
    _reply, opener, _saved = task("APP_NOT_READY|some program --flag", SERVICE_RUN)
    opener.assert_awaited_once_with("spotify")


# ─── Signing in ──────────────────────────────────────────────────────────────

SIGN_IN = "NEEDS_OAUTH|other|https://other.example/auth|https://other.example/token|s|x"


@pytest.mark.parametrize("routed", [LOCAL_RUN, MESSAGING_RUN], ids=["files", "messaging"])
def test_an_offline_run_cannot_start_a_sign_in(routed):
    reply, _opener, saved = task(SIGN_IN, routed)
    assert not reply.startswith("__NEEDS_OAUTH__")
    saved.assert_not_called()


def test_an_online_run_can_start_a_sign_in():
    reply, _opener, _saved = task(SIGN_IN, ONLINE_RUN)
    assert reply.startswith("__NEEDS_OAUTH__|other|")


def test_a_service_task_signs_in_to_its_own_service():
    reply, _opener, _saved = task(SIGN_IN, SERVICE_RUN)
    assert reply.startswith("__NEEDS_OAUTH__|spotify|")


# ─── Pairing and upgrades ────────────────────────────────────────────────────

@pytest.mark.parametrize("routed", [LOCAL_RUN, ONLINE_RUN], ids=["files", "online"])
def test_only_a_messaging_run_can_ask_to_pair(routed):
    reply, _opener, _saved = task("NEEDS_DEVICE_AUTH|whatsapp|C:\\x", routed,
                                  connected=False)
    assert not reply.startswith("__NEEDS_DEVICE_AUTH__")


def test_pairing_is_for_the_service_of_the_task():
    reply, _opener, _saved = task("NEEDS_DEVICE_AUTH|other|C:\\x", MESSAGING_RUN,
                                  connected=False)
    assert reply == "__NEEDS_DEVICE_AUTH__|whatsapp|"


def test_only_a_messaging_run_can_report_an_outdated_client():
    reply, _opener, _saved = task("CLIENT_OUTDATED|other", LOCAL_RUN)
    assert not reply.startswith("CLIENT_OUTDATED|")
    reply, _opener, _saved = task("CLIENT_OUTDATED|other", MESSAGING_RUN)
    assert reply == "CLIENT_OUTDATED|whatsapp"


# ─── Private work ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("private", [True, False])
def test_private_work_does_not_reach_an_unsandboxed_command(private):
    route = {"tier": 1, "template_slug": None, "requires": [], "params": {}}
    command = AsyncMock(return_value="pinged")
    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=route)), \
         patch.object(orchestrator, "_is_system_command", return_value=True), \
         patch.object(system_commands, "run_system_command", command):
        reply = asyncio.run(orchestrator._execute_code_task(
            "ping that host", AsyncMock(), _from_planner=True,
            private_context=private))
    assert reply == (PRIVATE_REFUSAL if private else "pinged")
    assert command.await_count == (0 if private else 1)


@pytest.mark.parametrize("private, plans", [(True, 1), (False, 2)])
def test_a_private_plan_is_not_planned_again(private, plans):
    from assistant.actions.planner.planner import Plan, PlanStep
    from assistant.brain import plan_runner

    asked = []

    async def execute(intent, params, *_a, **_k):
        asked.append(intent)
        return Plan(original_goal=params["goal"], steps=[
            PlanStep(step_id=1, tool="code_executor", goal="read them"),
            PlanStep(step_id=2, tool="synthesize", goal="sort them"),
            PlanStep(step_id=3, tool="synthesize", goal="sum them up"),
        ])

    async def run_steps(plan, *_a, **_k):
        for step in plan.steps:
            step.status = "success"
            step.output = "the contents"
        plan.steps[0].private = private
        return plan_runner.StepLoopResult(suspended=False)

    with patch("assistant.actions.execute", execute), \
         patch.object(plan_runner, "run_steps", run_steps), \
         patch("assistant.actions.planner.planner._synthesize_result",
               new=AsyncMock(return_value="summary")):
        asyncio.run(plan_runner.run("sum up my files", llm_func=AsyncMock()))
    assert len(asked) == plans


# ─── Manners ─────────────────────────────────────────────────────────────────

def test_a_refusal_is_not_announced_as_something_to_try_again():
    from assistant.actions.planner.planner import Plan, PlanStep
    from assistant.brain import plan_runner

    step = PlanStep(step_id=1, tool="browser_action", goal="upload",
                    status="failed", error="blocked: I won't.")
    speak = AsyncMock()
    inserted = asyncio.run(plan_runner._insert_recovery(
        step, Plan(original_goal="upload", steps=[step]), 0, AsyncMock(), speak))
    assert inserted is False
    speak.assert_not_awaited()


def open_in(folder, name, grants):
    import assistant.actions as actions
    from assistant.actions.file_ops import handle_file_task

    parsed = json.dumps({"op": "open", "name": str(folder / name)})

    async def run():
        token = actions.current_grants.set(frozenset(grants))
        try:
            return await handle_file_task({"goal": f"open {name} from {folder}"}, "")
        finally:
            actions.current_grants.reset(token)

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value=parsed)), \
         patch("assistant.memory.get_recent", return_value=[]), \
         patch("assistant.actions.file_ops._extract_explicit_path",
               return_value=folder), \
         patch("assistant.file_manager.open_path", return_value="Opened") as opened:
        asyncio.run(run())
    return opened


def test_a_file_named_with_its_folder_opens_the_file(tmp_path):
    (tmp_path / "mark.png").write_bytes(b"x")
    opened = open_in(tmp_path, "mark.png", {Capability.FILES})
    opened.assert_called_once_with(tmp_path / "mark.png")


def test_a_runnable_file_found_that_way_still_needs_execute(tmp_path):
    (tmp_path / "x.bat").write_text("x")
    opened = open_in(tmp_path, "x.bat", {Capability.FILES})
    opened.assert_not_called()
