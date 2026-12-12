"""Steps are remembered only when nothing about their run was left in doubt.

Nothing here touches the desktop: every native call is replaced.
"""
import asyncio
import importlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ─── A read that comes back with nothing is reported ─────────────────────────

def _run_read_step(read):
    native = importlib.import_module("assistant.automation.native")
    verification = importlib.import_module("assistant.automation.verification")
    skip = AsyncMock(return_value=verification.VerifyResult.skip("test"))
    steps = [{"action": "get_text", "params": {"selector": "name:Display"}}]
    with patch.object(native, "is_available", return_value=True), \
         patch.object(native, "get_text", read), \
         patch.object(verification, "pre_check", skip), \
         patch.object(verification, "post_verify", skip):
        return asyncio.run(native.run_app_steps(steps))


@pytest.mark.parametrize("read", [
    AsyncMock(side_effect=asyncio.TimeoutError),
    AsyncMock(return_value=""),
    AsyncMock(return_value="Error: element not found"),
], ids=["timed out", "empty", "error"])
def test_a_failed_read_is_marked_unconfirmed(read):
    assert "unconfirmed: step 1 get_text" in _run_read_step(read)


def test_a_read_that_works_is_not_marked():
    result = _run_read_step(AsyncMock(return_value="Display is 42"))
    assert result == "Extracted: Display is 42"


# ─── What counts as a clean run ──────────────────────────────────────────────

@pytest.mark.parametrize("result", [
    "Focused window: X\nunconfirmed: step 2 get_text — nothing",
    "VERIFY_FAILED|step=1|tier=vision|obs=wrong window",
    "Focused window: X\n[ABORT] Aborted by user.",
])
def test_a_run_with_any_doubt_is_not_clean(result):
    from assistant.automation.step_cache import ran_clean
    assert not ran_clean(result)


def test_an_ordinary_run_is_clean():
    from assistant.automation.step_cache import ran_clean
    assert ran_clean("Focused window: X\nTyped text into focus\nExtracted: 42")


# ─── The router acts on it ───────────────────────────────────────────────────

_DOUBT = "Typed text into focus\nunconfirmed: step 2 get_text — nothing"
_STEPS = [{"action": "press_key", "params": {"key": "ctrl+s"}}]


def _native_task(result, saved_steps):
    """Run one native task; return (reply, save, delete, planner)."""
    from assistant.automation.router import _execute_native_task

    planner = AsyncMock(return_value=json.dumps(_STEPS))
    run = AsyncMock(return_value=result)
    with patch("assistant.automation.router._detect_running_app", return_value="Notepad"), \
         patch("assistant.automation.router._extract_target_app", return_value=(None, "save the document")), \
         patch("assistant.automation.step_cache.load_cached_steps", return_value=saved_steps), \
         patch("assistant.automation.step_cache.save_cached_steps") as save, \
         patch("assistant.automation.step_cache.delete_cached_steps") as delete, \
         patch("assistant.automation.native.list_elements", new_callable=AsyncMock, return_value=None), \
         patch("assistant.automation.native.run_app_steps", run), \
         patch("assistant.automation.native.open_app", new_callable=AsyncMock), \
         patch("assistant.automation.native.focus_window", new_callable=AsyncMock, return_value="Focused"):
        reply = asyncio.run(_execute_native_task("save the document", planner))
    assert run.await_count == 1, "the steps must run exactly once"
    return reply, save, delete, planner


def test_a_doubtful_run_is_not_saved():
    reply, save, _, _ = _native_task(_DOUBT, saved_steps=None)
    assert reply == _DOUBT
    save.assert_not_called()


def test_a_clean_run_is_saved():
    _, save, _, _ = _native_task("Pressed key: ctrl+s", saved_steps=None)
    save.assert_called_once()


def test_saved_steps_that_leave_doubt_are_forgotten_without_running_again():
    reply, _, delete, planner = _native_task(_DOUBT, saved_steps=_STEPS)
    assert reply == _DOUBT
    delete.assert_called_once()
    planner.assert_not_awaited()


def test_saved_steps_that_work_are_kept():
    _, _, delete, planner = _native_task("Pressed key: ctrl+s", saved_steps=_STEPS)
    delete.assert_not_called()
    planner.assert_not_awaited()


@pytest.mark.parametrize("saved_steps", [None, _STEPS], ids=["new", "replayed"])
def test_a_doubtful_browser_run_is_not_kept(saved_steps):
    from assistant.automation.router import _execute_browser_task

    steps = [{"action": "navigate", "params": {"url": "https://example.com"}}]
    browser = MagicMock()
    browser.run_browser_steps = AsyncMock(return_value=_DOUBT)
    # The router imports the driver inside the function, from the package, so
    # that attribute is the one to replace. Patching a name on the router would
    # miss and start a real browser.
    package = importlib.import_module("assistant.automation.browser")
    with patch.object(package, "automation", browser, create=True), \
         patch("assistant.automation.step_cache.load_cached_steps",
               return_value=saved_steps and steps), \
         patch("assistant.automation.step_cache.save_cached_steps") as save, \
         patch("assistant.automation.step_cache.delete_cached_steps") as delete, \
         patch("assistant.automation.router._url_recon", new_callable=AsyncMock,
               return_value=None), \
         patch("assistant.automation.router._maybe_await", new_callable=AsyncMock,
               return_value=json.dumps(steps)), \
         patch("assistant.automation.router._extract_json_array", return_value=steps):
        reply = asyncio.run(_execute_browser_task(
            "open example website and extract info", AsyncMock()))

    assert reply == _DOUBT
    assert browser.run_browser_steps.await_count == 1
    save.assert_not_called()
    assert delete.call_count == (1 if saved_steps else 0)
