"""A stop (ESC) is honoured right before anything acts.

Everything that would touch a screen, a keyboard, a page or a process is a fake.
Automation modules are imported inside the tests, so the tests marked by name
`source_` or `turn_` can run without loading any of them.
"""

import ast
import asyncio
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from assistant.core.abort import UserAborted, abort

ROOT = Path(__file__).resolve().parents[1] / "assistant"


@pytest.fixture(autouse=True)
def clean_flag():
    abort.reset()
    yield
    abort.reset()


@pytest.fixture
def keyboard():
    """Stands in for pyautogui; a plain `import pyautogui` finds it first."""
    fake = MagicMock(name="pyautogui")
    with patch.dict(sys.modules, {"pyautogui": fake}):
        yield fake


def press_esc(*_args, **_kwargs):
    abort.request_abort("esc_hold")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=10))


# ─── The flag across turns ──────────────────────────────────────────────

def test_turn_forgets_a_stop_left_over_from_the_last_one():
    press_esc()
    abort.new_turn()
    assert not abort.is_aborted()


def test_turn_keeps_a_stop_while_a_task_is_still_running():
    abort.register_task("running")
    try:
        press_esc()
        abort.new_turn()
        assert abort.is_aborted()
    finally:
        abort.unregister_task("running")


def _run_a_turn(work):
    """`run_turn` with the authority setters faked; only the flag matters."""
    from assistant.brain.turn import run_turn
    fake = MagicMock(name="assistant.actions")
    with patch.dict(sys.modules, {"assistant.actions": fake}):
        return run(run_turn(grants=frozenset(), principal=None,
                            raise_context=None, work=work))


def test_turn_starts_with_a_clean_flag():
    press_esc()

    async def work():
        return abort.is_aborted()

    assert _run_a_turn(work) is False


def test_source_nothing_clears_a_stop_in_the_middle_of_a_turn():
    """Clearing it just before acting drops an ESC pressed while she was still
    thinking. Only `new_turn`, at the start of the turn, may clear it."""
    registered, clears = 0, []
    paths = [*(ROOT / "actions").rglob("*.py"), *(ROOT / "brain").rglob("*.py"),
             ROOT / "main.py", ROOT / "procedure_executor.py"]
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and "abort" in getattr(node.func.value, "id", "")):
                continue
            registered += node.func.attr == "register_task"
            if node.func.attr == "reset":
                clears.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert registered, "walked nothing"
    assert clears == []


# ─── Nothing swallows the stop ──────────────────────────────────────────

_CAN_RAISE_STOP = {"fill_form", "checkpoint", "attempt_recovery", "open_app",
                   "run_script", "_run_discovery", "_run"}


def _called_name(call):
    func = call.func
    return getattr(func, "attr", None) or getattr(func, "id", None)


def _lets_stop_through(node):
    for handler in node.handlers:
        caught = ast.dump(handler.type) if handler.type else "bare"
        if "UserAborted" in caught:
            return True
        if "'Exception'" in caught or caught == "bare":
            return "UserAborted" in ast.dump(handler).replace(
                "_reraise_if_user_aborted", "UserAborted") or \
                "_reraise_if_user_aborted" in ast.dump(handler)
    return True


def test_source_no_broad_except_swallows_a_stop():
    checked, offenders = 0, []
    for path in ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            body = [n for stmt in node.body for n in ast.walk(stmt)]
            if not any(isinstance(n, ast.Call) and _called_name(n) in _CAN_RAISE_STOP
                       for n in body):
                continue
            checked += 1
            if not _lets_stop_through(node):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert checked, "walked nothing"
    assert offenders == []


# ─── Form filling ───────────────────────────────────────────────────────

class Field:
    """A page element that records what was done to it."""

    def __init__(self, on_fill=None):
        self.filled = []
        self.clicks = 0
        self._on_fill = on_fill

    async def fill(self, value, timeout=0):
        self.filled.append(value)
        if self._on_fill:
            self._on_fill()

    async def input_value(self, timeout=0):
        return self.filled[-1]

    async def click(self, timeout=0):
        self.clicks += 1


def element(ref, role="textbox", **extra):
    base = dict(ref=ref, name=ref, role=role, tag="input", options=[],
                autocomplete="", visible=True, enabled=True, form_id="")
    base.update(extra)
    return SimpleNamespace(**base)


def page_tree(elements, locators):
    return SimpleNamespace(elements=elements, ref_to_locator=locators)


def mapping(*refs, submit="go", skip_submit=False):
    from assistant.automation.browser.dom_mapper import FillInstruction, FormMapping
    return FormMapping(
        fills=[FillInstruction(ref=r, field_name=r, value="v") for r in refs],
        submit_ref=submit, thinking="", skip_submit=skip_submit,
    )


def test_stop_during_a_form_fill_fills_nothing_more():
    from assistant.automation.browser import dom_filler
    first, second, submit = Field(on_fill=press_esc), Field(), Field()
    tree = page_tree([element("a"), element("b")],
                     {"a": first, "b": second, "go": submit})
    with pytest.raises(UserAborted):
        run(dom_filler.fill_form(mapping("a", "b"), tree, None))
    assert second.filled == []
    assert submit.clicks == 0


def test_stop_on_the_last_field_does_not_submit():
    from assistant.automation.browser import dom_filler
    only, submit = Field(on_fill=press_esc), Field()
    tree = page_tree([element("a")], {"a": only, "go": submit})
    with pytest.raises(UserAborted):
        run(dom_filler.fill_form(mapping("a"), tree, None))
    assert submit.clicks == 0


def test_stop_while_a_dropdown_loads_picks_no_option():
    from assistant.automation.browser import dom_filler
    box, option = Field(), Field()
    options = page_tree([element("opt", role="option", name="v")], {"opt": option})

    async def load_options(*_a, **_k):
        press_esc()
        return options

    with patch.object(dom_filler.browser_dom, "read_page_dom", load_options), \
         patch.object(dom_filler.browser_dom, "invalidate_tree_cache"), \
         patch.object(dom_filler, "_COMBOBOX_OPTION_WAIT_MS", 0), \
         pytest.raises(UserAborted):
        run(dom_filler.fill_combobox(box, element("a", role="combobox"), "v",
                                     page=None))
    assert option.clicks == 0


@contextlib.contextmanager
def form_page(trees, mappings):
    from assistant.automation.browser import dom_orchestrator as orch
    with patch.object(orch.browser_dom, "read_page_dom", AsyncMock(side_effect=trees)), \
         patch.object(orch.browser_dom, "invalidate_tree_cache"), \
         patch.object(orch.browser_dom_mapper, "map_goal_to_fields",
                      AsyncMock(side_effect=mappings)), \
         patch.object(orch, "_select_target_form", return_value=None), \
         patch.object(orch, "_extract_pinned_field_names", return_value={}):
        yield orch


def test_stop_before_the_form_is_submitted():
    only, submit = Field(on_fill=press_esc), Field()
    tree = page_tree([element("a")], {"a": only, "go": submit})
    with form_page([tree], [mapping("a")]) as orch, pytest.raises(UserAborted):
        run(orch.run_dom_form_fill("fill the form", None))
    assert submit.clicks == 0


def test_stop_while_filling_dependent_fields_is_not_swallowed():
    state, city, area = Field(), Field(on_fill=press_esc), Field()
    before = page_tree([element("state"), element("city", enabled=False),
                        element("area", enabled=False)], {"state": state})
    after = page_tree([element("state"), element("city"), element("area")],
                      {"state": state, "city": city, "area": area})
    plans = [mapping("state", submit="", skip_submit=True),
             mapping("city", "area", submit="", skip_submit=True)]
    with form_page([before, after], plans) as orch, pytest.raises(UserAborted):
        run(orch.run_dom_form_fill("fill the form", None))
    assert area.filled == []


# ─── Recovery and healing clicks ────────────────────────────────────────

def test_stop_during_the_recovery_lookup_means_no_click(keyboard):
    import assistant.io.screen
    import assistant.llm
    from assistant.automation import recovery

    def find(*_a):
        press_esc()
        return (5, 5)

    with patch.object(assistant.io.screen, "capture_screenshot_base64",
                      return_value="x"), \
         patch.object(assistant.llm, "locate_element_bbox", side_effect=find), \
         pytest.raises(UserAborted):
        run(recovery._recover_overlay("close it", None, None))
    keyboard.click.assert_not_called()


def test_stopped_recovery_asks_no_model():
    from assistant.automation import recovery
    press_esc()
    with patch.object(recovery, "_diagnose", AsyncMock()) as diagnose:
        with pytest.raises(UserAborted):
            run(recovery.checkpoint(goal="g", last_action={}))
        with pytest.raises(UserAborted):
            run(recovery.attempt_recovery(step={}, goal="g", verify_result=None))
    diagnose.assert_not_awaited()


def test_stop_during_a_heal_means_no_click(keyboard):
    import assistant.core.asyncio_utils
    import assistant.llm.contracts
    from assistant.automation.healer import Healer

    def ground(_coro):
        press_esc()
        return {"confidence": 1.0, "x": 1, "y": 1}

    healer = Healer(store=MagicMock(), terminator_provider=MagicMock(),
                    vision_cap=MagicMock())
    thing = SimpleNamespace(display_name="d", app_id="a", id="i",
                            handler_selectors=[MagicMock()])
    with patch.object(assistant.core.asyncio_utils, "call_async", side_effect=ground), \
         patch.object(assistant.llm.contracts, "ask_for_vision_ground_coords",
                      new=MagicMock()), \
         pytest.raises(UserAborted):
        healer._try_tier2(thing, thing, 0, "window")
    keyboard.click.assert_not_called()


def test_stop_during_a_heal_means_no_retry():
    from assistant.automation import manifest_dispatcher as md

    def heal(**_k):
        press_esc()
        return SimpleNamespace(ok=True)

    intent = SimpleNamespace(id="play", handler_selectors=[MagicMock()])
    store = MagicMock()
    store.get.return_value = SimpleNamespace(app_id="a", intents=[intent])
    dispatcher = md.ManifestDispatcher(
        registry=MagicMock(), store=store, terminator_provider=MagicMock(),
        healer=SimpleNamespace(try_heal=heal))
    failed = SimpleNamespace(ok=False, error="gone")
    with patch.object(md, "execute_primitive", return_value=failed) as act, \
         patch.object(dispatcher, "_on_selector_failure"), \
         pytest.raises(UserAborted):
        dispatcher.dispatch(app_id="a", intent_id="play", slots={},
                            active_window="w")
    assert act.call_count == 1


# ─── Running scripts and opening apps ───────────────────────────────────

def test_stop_means_no_script_is_started():
    from assistant.code_executor import runner
    press_esc()
    with patch.object(runner.subprocess, "Popen") as unwalled, \
         patch.object(runner.win_sandbox, "run_contained") as contained, \
         pytest.raises(UserAborted):
        runner.run_script("print(1)", "online")
    unwalled.assert_not_called()
    contained.assert_not_called()


@contextlib.contextmanager
def no_windows(on_launch=None):
    from assistant.automation import native
    windows = MagicMock(name="pygetwindow")
    windows.getAllWindows.return_value = []
    desktop = MagicMock()
    desktop.open_application.side_effect = on_launch
    with patch.dict(sys.modules, {"pygetwindow": windows}), \
         patch.object(native, "is_available", return_value=True), \
         patch.object(native, "_backend", "terminator"), \
         patch.object(native, "ensure_desktop", return_value=desktop), \
         patch.object(native, "_suppress_hotkey_hook", contextlib.nullcontext), \
         patch.object(native, "asyncio", SimpleNamespace(sleep=AsyncMock())):
        yield native


def test_stop_while_an_app_loads_does_not_open_the_start_menu(keyboard):
    with no_windows(on_launch=press_esc) as native, pytest.raises(UserAborted):
        run(native.open_app("someapp"))
    keyboard.hotkey.assert_not_called()


def test_stop_with_the_start_menu_open_types_nothing(keyboard):
    keyboard.hotkey.side_effect = press_esc
    with no_windows() as native, pytest.raises(UserAborted):
        run(native.open_app("someapp"))
    keyboard.write.assert_not_called()


def test_stop_while_typing_the_app_name_does_not_press_enter(keyboard):
    keyboard.write.side_effect = press_esc
    with no_windows() as native, pytest.raises(UserAborted):
        run(native.open_app("someapp"))
    keyboard.press.assert_not_called()


def test_without_a_stop_the_app_still_opens(keyboard):
    with no_windows() as native:
        assert run(native.open_app("someapp")) == "Opened application: someapp"
    keyboard.press.assert_called_once_with("enter")
