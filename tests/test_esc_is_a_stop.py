"""ESC on a desktop task is a stop, not a failure or a result (KI-55).

Three places swallowed it: the cached-step handlers read it as a stale cache and
replanned, two action handlers answered "Stopped." inside a plan where that
counts as the step's output, and the dispatcher's catch-all turned a re-raised
abort into an error sentence. Everything that could touch the desktop is stubbed.

Run with:  py -3.11 -m pytest tests/test_esc_is_a_stop.py -v
"""
import ast
import asyncio
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant import actions  # noqa: E402
from assistant.actions import da_handlers  # noqa: E402
from assistant.automation import router  # noqa: E402
from assistant.core.abort import UserAborted  # noqa: E402

_ROUTER_PY = _ROOT / "assistant" / "automation" / "router.py"


# ─── Cached steps ────────────────────────────────────────────────────────────

def _handlers_around_cached_steps() -> list[ast.ExceptHandler]:
    """Broad handlers on a `try` that replays or runs steps."""
    found = []
    for node in ast.walk(ast.parse(_ROUTER_PY.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Try):
            continue
        body = "\n".join(ast.unparse(n) for n in node.body)
        if "run_app_steps(" not in body and "run_browser_steps(" not in body:
            continue
        found += [h for h in node.handlers
                  if h.type is None or getattr(h.type, "id", None)
                  in ("Exception", "BaseException")]
    return found


def test_no_handler_around_running_steps_swallows_an_abort():
    handlers = _handlers_around_cached_steps()
    assert len(handlers) >= 4, f"walked only {len(handlers)} handlers"
    unguarded = [h.lineno for h in handlers
                 if "_reraise_if_user_aborted" not in ast.unparse(h)]
    assert unguarded == []


# ─── Handlers inside a plan ──────────────────────────────────────────────────

def _stub_router(monkeypatch):
    """Both functions the two handlers call, so no real step can run."""
    async def _aborted(*a, **k):
        raise UserAborted("esc_hold")

    for fn in ("_execute_native_task", "_execute_browser_task"):
        assert hasattr(router, fn)
        monkeypatch.setattr(router, fn, _aborted)


@pytest.mark.parametrize("name", ["handle_app_action", "handle_browser_action"])
@pytest.mark.asyncio
async def test_inside_a_plan_the_abort_is_raised(monkeypatch, name):
    _stub_router(monkeypatch)
    handler = getattr(da_handlers, name)
    with pytest.raises(UserAborted):
        await asyncio.wait_for(
            handler({"goal": "type hello"}, "", None, _from_planner=True), 10)


@pytest.mark.parametrize("name", ["handle_app_action", "handle_browser_action"])
@pytest.mark.asyncio
async def test_a_direct_command_still_answers_stopped(monkeypatch, name):
    _stub_router(monkeypatch)
    reply = await asyncio.wait_for(
        getattr(da_handlers, name)({"goal": "type hello"}, "", None), 10)
    assert "error" not in reply.lower() and "failed" not in reply.lower()


# ─── The dispatcher ──────────────────────────────────────────────────────────

def _register_aborting(monkeypatch):
    async def _aborting(params, llm_response, bridge=None,
                        _from_planner=False):
        raise UserAborted("esc_hold")

    monkeypatch.setattr(actions.tool_registry, "get", lambda name: _aborting)
    monkeypatch.setattr(actions, "capability_refusal", lambda c: None)


@pytest.mark.asyncio
async def test_the_dispatcher_passes_a_plan_step_abort_up(monkeypatch):
    _register_aborting(monkeypatch)
    with pytest.raises(UserAborted):
        await asyncio.wait_for(
            actions.execute("small_talk", {}, "", None, _from_planner=True), 10)


@pytest.mark.asyncio
async def test_the_dispatcher_still_answers_a_direct_call(monkeypatch):
    _register_aborting(monkeypatch)
    reply = await asyncio.wait_for(
        actions.execute("small_talk", {}, "", None), 10)
    assert isinstance(reply, str)
